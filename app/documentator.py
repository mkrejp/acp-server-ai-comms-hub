"""Opt-in, bounded Documentator worker on the existing Hub task/volume."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import fleet_acl, gates, store

ROLE = "grokdocs"
SKILL = "docs-pilot-v1"
PUBLIC_SOURCE_MARKER = "[public-source]\n"
MODEL = "grok-4.20-0309-non-reasoning"
MAX_SOURCE_BYTES = 8000
MAX_OUTPUT_TOKENS = 800
MAX_CALLS_PER_24H = 5
MAX_ATTEMPTS = 2
LEASE_SECONDS = 120
BRIEF = Path(__file__).with_name("role_briefs").joinpath("documentator-v1.txt").read_text(encoding="utf-8")
BRIEF_SHA = hashlib.sha256(BRIEF.encode()).hexdigest()
SCHEMA = """
CREATE TABLE IF NOT EXISTS documentator_attempts (
    seq INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    created_at TEXT NOT NULL,
    lease_until TEXT NOT NULL,
    source_sha TEXT NOT NULL,
    brief_sha TEXT NOT NULL,
    model TEXT NOT NULL,
    outcome TEXT NOT NULL,
    usage_json TEXT
);
CREATE INDEX IF NOT EXISTS documentator_recent ON documentator_attempts(created_at);
CREATE INDEX IF NOT EXISTS documentator_task ON documentator_attempts(task_id);
"""
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Job:
    seq: int
    task_id: str
    source: str
    lease_until: str


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def configured() -> bool:
    # Do not let an internal worker bypass an active fleet ACL policy.
    return (os.getenv("HUB_DOCUMENTATOR_ENABLED") == "true" and bool(os.getenv("HUB_DOCUMENTATOR_XAI_KEY"))
            and fleet_acl.mode() == "off")


def _allowed_senders() -> set[str]:
    return {agent.strip() for agent in os.getenv("HUB_DOCUMENTATOR_SENDERS", "").split(",") if agent.strip()}


def _day_cap() -> int:
    try:
        return max(0, min(MAX_CALLS_PER_24H, int(os.getenv("HUB_DOCUMENTATOR_DAY_CAP", MAX_CALLS_PER_24H))))
    except ValueError:
        return 0


def _pace_allows(conn) -> bool:
    levers = store._read_pace(conn)["levers"]
    return (levers.get("spawn") is True
            and min(levers.get("maxHour", 0), levers.get("maxDay", 0)) > 0
            and ROLE not in levers["pausedAgents"])


def reserve(task_id: str) -> tuple[Job | None, str]:
    if not configured():
        return None, "disabled"
    with store.tx() as conn:
        task = store._load(conn, task_id)
        if (task["to_agent"] != ROLE or task["skill"] != SKILL or task["gate"]
                or task["from_agent"] not in _allowed_senders()):
            return None, "ineligible"
        ts = store.now()
        if not (task["state"] == store.SUBMITTED or
                (task["state"] == store.WORKING and task["lease_owner"] == store.DOCUMENTATOR_LEASE_OWNER
                 and task["lease_until"] < ts)):
            return None, "not_ready"
        if not _pace_allows(conn):
            return None, "paused"
        if conn.execute(
            "SELECT 1 FROM tasks WHERE to_agent=? AND state=? AND lease_until >= ? LIMIT 1",
            (ROLE, store.WORKING, ts),
        ).fetchone():
            return None, "busy"
        # Cancellation frees the task lease, not an already running provider request.
        if conn.execute(
            "SELECT 1 FROM documentator_attempts WHERE outcome='reserved' AND lease_until >= ? LIMIT 1", (ts,)
        ).fetchone():
            return None, "busy"
        policy = store._read_pace(conn)["levers"]
        hourly = conn.execute(
            "SELECT COUNT(*) FROM documentator_attempts WHERE created_at > ?", (store._ago(3600),)
        ).fetchone()[0]
        daily = conn.execute(
            "SELECT COUNT(*) FROM documentator_attempts WHERE created_at > ?", (store._ago(86400),)
        ).fetchone()[0]
        attempts = conn.execute(
            "SELECT COUNT(*) FROM documentator_attempts WHERE task_id=?", (task_id,)
        ).fetchone()[0]
        if (hourly >= policy["maxHour"] or daily >= min(_day_cap(), policy["maxDay"])
                or attempts >= MAX_ATTEMPTS):
            return None, "budget"
        # Resume from the original bounded request, not the whole transcript or new replies.
        msg = conn.execute(
            "SELECT parts_json FROM messages WHERE task_id=? ORDER BY seq LIMIT 1", (task_id,)
        ).fetchone()
        parts = json.loads(msg["parts_json"]) if msg else []
        if not parts or any(not isinstance(p, dict) or set(p) != {"text"} or not isinstance(p["text"], str)
                            for p in parts):
            return None, "text_only"
        source = "\n".join(p["text"] for p in parts)
        meta = json.loads(task["metadata_json"])
        marked = source.startswith(PUBLIC_SOURCE_MARKER)
        if meta.get("publicSource") is not True and ("publicSource" in meta or not marked):
            return None, "ineligible"
        if marked:
            source = source.removeprefix(PUBLIC_SOURCE_MARKER)
        try:
            raw = source.encode("utf-8")
        except UnicodeError:
            return None, "invalid_source"
        _, secret = gates.redact_message({"parts": [{"text": source}]})
        if secret or not 1 <= len(raw) <= MAX_SOURCE_BYTES or not source.strip():
            return None, "invalid_source"
        lease = store._later(LEASE_SECONDS)
        conn.execute(
            """UPDATE documentator_attempts SET outcome='interrupted'
               WHERE task_id=? AND outcome='reserved'""", (task_id,)
        )
        seq = conn.execute(
            """INSERT INTO documentator_attempts(task_id, created_at, lease_until, source_sha, brief_sha, model, outcome)
               VALUES (?,?,?,?,?,?,'reserved')""",
            (task_id, ts, lease, hashlib.sha256(raw).hexdigest(), BRIEF_SHA, MODEL),
        ).lastrowid
        conn.execute(
            """UPDATE tasks SET state=?, lease_owner=?, lease_until=?, updated_at=? WHERE id=?""",
            (store.WORKING, store.DOCUMENTATOR_LEASE_OWNER, lease, ts, task_id),
        )
        store._event(conn, task_id, ROLE, "claimed", {"leaseSeconds": LEASE_SECONDS, "runner": SKILL})
        return Job(seq, task_id, source, lease), "reserved"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _generate(source: str) -> tuple[str, dict]:
    request = Request(
        "https://api.x.ai/v1/responses",
        data=json.dumps({
            "model": MODEL, "input": [{"role": "system", "content": BRIEF},
                                         {"role": "user", "content": source}],
            "max_output_tokens": MAX_OUTPUT_TOKENS, "store": False,
        }).encode(),
        headers={"Authorization": "Bearer " + os.environ["HUB_DOCUMENTATOR_XAI_KEY"],
                 "Content-Type": "application/json"},
    )
    deadline = time.monotonic() + 30
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=15) as response:
        chunks = bytearray()
        while len(chunks) <= 64 * 1024:
            if time.monotonic() > deadline:
                raise TimeoutError
            chunk = response.read1(8192)
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) > 64 * 1024:
            raise ValueError("provider response too large")
        body = json.loads(chunks)
    if body.get("status") != "completed":
        raise ValueError("provider did not complete")
    text = "\n".join(part["text"] for item in body.get("output", [])
                     if item.get("type") == "message" and item.get("role") == "assistant"
                     for part in item.get("content", []) if part.get("type") == "output_text").strip()
    if not text or len(text.encode()) > 12000:
        raise ValueError("invalid draft")
    reported = body.get("usage") or {}
    usage = {k: reported[k] for k in ("input_tokens", "output_tokens", "total_tokens")
             if type(reported.get(k)) is int and reported[k] >= 0}
    return text, usage


def _owned(task, job) -> bool:
    return (task["state"] == store.WORKING and task["lease_owner"] == store.DOCUMENTATOR_LEASE_OWNER
            and task["lease_until"] == job.lease_until and job.lease_until > store.now() and not task["gate"])


def _finish(job: Job, outcome: str, text: str | None = None, usage: dict | None = None) -> None:
    with store.tx() as conn:
        task = store._load(conn, job.task_id)
        if not _owned(task, job):
            outcome = "stale"
        changed = conn.execute(
            """UPDATE documentator_attempts SET outcome=?, usage_json=?
               WHERE seq=? AND outcome='reserved'""", (outcome, json.dumps(usage) if usage else None, job.seq)
        ).rowcount
        if outcome == "stale" or not changed:
            return
        ts = store.now()
        state, gate = store.SUBMITTED, None
        if outcome == "completed":
            conn.execute(
                """INSERT INTO artifacts(artifact_id,task_id,name,parts_json,created_at) VALUES (?,?,?,?,?)""",
                (f"documentator-{job.seq}", job.task_id, "Documentation draft for review",
                 json.dumps([{"text": text}]), ts),
            )
            state = store.COMPLETED
        elif outcome == "secret":
            state, gate = store.AUTH_REQUIRED, "secret"
        elif outcome == "provider_error" and conn.execute(
            "SELECT COUNT(*) FROM documentator_attempts WHERE task_id=?", (job.task_id,)
        ).fetchone()[0] >= MAX_ATTEMPTS:
            state = store.FAILED
        conn.execute(
            """UPDATE tasks SET state=?, gate=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?""",
            (state, gate, ts, job.task_id),
        )
        store._event(conn, job.task_id, ROLE, "documentator.checkpoint",
                     {"outcome": outcome, "state": state, "model": MODEL, "usage": usage or {}})


def run(job: Job) -> None:
    try:
        # Re-read current policy at the paid-call boundary; cancel/pause can land after reservation.
        with store.connect() as conn:
            allowed = (configured() and _owned(store._load(conn, job.task_id), job) and _pace_allows(conn))
        if not allowed:
            _finish(job, "blocked")
            return
        try:
            text, usage = _generate(job.source)
        except Exception:
            # Avoid logging provider bodies, source text, or credentials. All attempts count.
            _finish(job, "provider_error")
            return
        _, secret = gates.redact_message({"parts": [{"text": text}]})
        _finish(job, "secret" if secret else "completed", text if not secret else None, usage)
    except Exception:
        log.error("documentator.checkpoint_failed task=%s", job.task_id)
