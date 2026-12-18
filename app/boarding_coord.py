"""BoardingCoordinator (boardingcoord): on-demand, human-approved onboarding/offboarding plans.

Modelled on the Documentator pilot (``app/documentator.py``):

* Runs only when an A2A task with skill ``boarding-v1`` reaches ``boardingcoord`` from an allowlisted sender
  (``HUB_BOARDING_SENDERS``) or from Helm's admin connection. No timers, no polling, no threads of its own:
  the model call runs in the request's Starlette background task.
* Code builds the context (a bounded JSON snapshot of agents, decks, officers and checkpoints). The model never
  fetches anything and never sees a key. Text is redacted before and after the call.
* The model returns ``{summary_for_human, steps[]}``. Steps come from a closed vocabulary checked here; a plan with
  any unknown step, unknown field or credential-like text is rejected whole and nothing runs.
* Plans are stored in ``boarding_plans``. Only the admin key (Helm) can approve, bound to ``plan_sha256``. The
  executor applies approved steps in order, idempotently, one ``deck_audit`` row per step, and stops at the first
  failure. ``verify`` steps are read-only and run at once.
* Limits: ``HUB_BOARDING_ENABLED=true`` plus ``HUB_BOARDING_LLM_KEY`` / ``_BASE_URL`` / ``_MODEL``; refuses to run
  unless ``FLEET_ACL_MODE`` is off; one concurrent run; at most 3 model calls per request and ``HUB_BOARDING_DAY_CAP``
  (default 10, hard max 30) per rolling 24 h and ``HUB_BOARDING_HOUR_CAP`` (default 6, hard max 30) per rolling
  hour, counted at reservation; 8192 output tokens; Helm pace and pause apply (Stop and paused agents block it, and
  Stand By's tighter limits still bound it).
  Every attempt is checkpointed with prompt hash, model, outcome and token usage. No automatic retry.
  Optional fallback provider (``HUB_BOARDING_LLM_FALLBACK_*``, all three or none): one attempt then makes at most
  two provider calls, the second only after a provider error, unparsable JSON or an invalid plan from the first.

boardingcoord is not a deck officer and has no placement authority of its own.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import boarding, decks, fleet_acl, gates, pace, store
from .store import HubError

ROLE = "boardingcoord"
DISPLAY_NAME = "BoardingCoordinator"
SKILL = "boarding-v1"
LEASE_OWNER = "pilot:boardingcoord"
MAX_CONTEXT_BYTES = 8192
MAX_OUTPUT_TOKENS = 8192  # includes a thinking model's reasoning
# The reply is not streamed, so nothing arrives until the whole answer is generated. One socket wait must cover that.
SOCKET_TIMEOUT_SECONDS = 60
CALL_DEADLINE_SECONDS = 65
_GEMINI_HOST = "generativelanguage.googleapis.com"
MAX_CALLS_PER_REQUEST = 3
DEFAULT_DAY_CAP, HARD_DAY_CAP = 10, 30
DEFAULT_HOUR_CAP, HARD_HOUR_CAP = 6, 30
# At or above Dev Slow's levers the coordinator's own caps govern; below them (Stand By) the pace's tighter
# limits still apply, and at Stop (0) nothing runs.
PACE_FLOOR_HOUR, PACE_FLOOR_DAY = 10, 25
PLAN_TTL_SECONDS = 24 * 3600
LEASE_SECONDS = 300
MAX_STEPS = 20
MAX_SUMMARY = 1500
MAX_REQUEST_TEXT = 2000
BRIEF = Path(__file__).with_name("role_briefs").joinpath("boarding-coordinator-v1.txt").read_text(encoding="utf-8")
BRIEF_SHA = hashlib.sha256(BRIEF.encode()).hexdigest()
log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS boarding_plans (
    id            TEXT PRIMARY KEY,
    request_task  TEXT NOT NULL,
    status        TEXT NOT NULL,
    plan_json     TEXT NOT NULL,
    plan_sha256   TEXT NOT NULL,
    proposed_at   TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    decided_by    TEXT,
    decided_at    TEXT,
    results_json  TEXT
);
CREATE INDEX IF NOT EXISTS boarding_plans_status ON boarding_plans(status, proposed_at);
CREATE INDEX IF NOT EXISTS boarding_plans_task ON boarding_plans(request_task);
CREATE TABLE IF NOT EXISTS boarding_attempts (
    seq          INTEGER PRIMARY KEY,
    task_id      TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    lease_until  TEXT NOT NULL,
    prompt_sha   TEXT NOT NULL,
    brief_sha    TEXT NOT NULL,
    model        TEXT NOT NULL,
    outcome      TEXT NOT NULL,
    usage_json   TEXT
);
CREATE INDEX IF NOT EXISTS boarding_attempts_recent ON boarding_attempts(created_at);
CREATE INDEX IF NOT EXISTS boarding_attempts_task ON boarding_attempts(task_id);
"""

PLAN_STATUSES = ("proposed", "approved", "rejected", "executed", "failed", "expired")

# Closed vocabulary: op -> (required fields, optional fields). Nothing else is accepted.
VOCABULARY: dict[str, tuple[frozenset, frozenset]] = {
    "register_agent": (frozenset({"id", "display_name", "kind", "deck", "role", "context"}), frozenset()),
    "place_agent": (frozenset({"agent", "deck"}), frozenset({"role", "context"})),
    "set_leader": (frozenset({"deck", "agent"}), frozenset()),
    "set_commsmate": (frozenset({"deck", "agent"}), frozenset()),
    "pause_agent": (frozenset({"agent"}), frozenset()),
    "resume_agent": (frozenset({"agent"}), frozenset()),
    "remove_from_deck": (frozenset({"agent"}), frozenset()),
    "revoke_keys": (frozenset({"agent"}), frozenset()),
    "manual_step": (frozenset({"owner", "title", "detail"}), frozenset()),
    "verify": (frozenset({"agent", "checks"}), frozenset()),
}
_FIELDS = frozenset(f for required, optional in VOCABULARY.values() for f in required | optional)
# An empty role or context shows as empty to the approver; [] means every check; only a human can own a manual step.
_DEFAULTS: dict[str, dict[str, Any]] = {
    "register_agent": {"role": "", "context": ""}, "verify": {"checks": []}, "manual_step": {"owner": "human"},
}
DESTRUCTIVE = frozenset({"revoke_keys"})
NOT_EXECUTED = frozenset({"verify", "manual_step"})  # verify runs at proposal; manual steps are for a human
PROTECTED_AGENTS = frozenset({"admin", ROLE, decks.SYSTEM_SENDER})
_DECK_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class PlanError(ValueError):
    pass


# --- configuration -----------------------------------------------------------------

def enabled() -> bool:
    return os.environ.get("HUB_BOARDING_ENABLED", "").strip().lower() == "true"


def require_enabled() -> None:
    if not enabled():
        raise HubError("NOT_FOUND", "Boarding coordinator is not enabled on this hub", 404)


def _model() -> str:
    return (os.environ.get("HUB_BOARDING_LLM_MODEL") or "").strip()


def _https_url(raw: str) -> str | None:
    raw = (raw or "").strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment or "@" in parsed.netloc:
        return None
    return raw


def _base_url() -> str | None:
    return _https_url(os.environ.get("HUB_BOARDING_LLM_BASE_URL") or "")


@dataclass(frozen=True)
class _Provider:
    model: str
    base_url: str
    key: str


FALLBACK_VARS = ("HUB_BOARDING_LLM_FALLBACK_MODEL", "HUB_BOARDING_LLM_FALLBACK_BASE_URL",
                 "HUB_BOARDING_LLM_FALLBACK_KEY")


def _fallback() -> _Provider | None:
    """The fallback provider, only when model, https base URL and key are all set. Otherwise None."""
    model = (os.environ.get(FALLBACK_VARS[0]) or "").strip()
    url = _https_url(os.environ.get(FALLBACK_VARS[1]) or "")
    key = os.environ.get(FALLBACK_VARS[2]) or ""
    return _Provider(model, url, key) if model and url and key else None


def fallback_ignored() -> list[str]:
    """Why a partial fallback configuration is ignored: variable NAMES only, never values. [] if none or complete."""
    if _fallback() or not any((os.environ.get(v) or "").strip() for v in FALLBACK_VARS):
        return []
    out = []
    for v in FALLBACK_VARS:
        raw = os.environ.get(v) or ""
        if not raw.strip():
            out.append(f"{v} is not set")
        elif v == FALLBACK_VARS[1] and not _https_url(raw):
            out.append(f"{v} is not an https URL")
    return out


def not_ready_reasons() -> list[str]:
    reasons = []
    if not enabled():
        reasons.append("HUB_BOARDING_ENABLED is not true")
    if not decks.enabled():
        reasons.append("HUB_DECKS_ENABLED is not true")
    if not os.environ.get("HUB_BOARDING_LLM_KEY"):
        reasons.append("HUB_BOARDING_LLM_KEY is not set")
    if not _base_url():
        reasons.append("HUB_BOARDING_LLM_BASE_URL is not an https URL")
    if not _model():
        reasons.append("HUB_BOARDING_LLM_MODEL is not set")
    if fleet_acl.mode() != "off":
        reasons.append("FLEET_ACL_MODE is not off")
    return reasons


def configured() -> bool:
    # An internal worker must not bypass an active fleet ACL policy.
    return not not_ready_reasons()


def day_cap() -> int:
    try:
        return max(0, min(HARD_DAY_CAP, int(os.environ.get("HUB_BOARDING_DAY_CAP", DEFAULT_DAY_CAP))))
    except ValueError:
        return 0


def hour_cap() -> int:
    try:
        return max(0, min(HARD_HOUR_CAP, int(os.environ.get("HUB_BOARDING_HOUR_CAP", DEFAULT_HOUR_CAP))))
    except ValueError:
        return 0


def limits(levers: dict) -> tuple[int, int]:
    """(per hour, per 24 h) the coordinator may call the model.

    Its calls are cheap compared with the Claude runs that the pace levers were sized for, so above Dev Slow
    the coordinator's own caps decide. A tighter pace (Stand By) still bounds it, and Stop blocks it entirely
    in ``_pace_allows``. Pace and pause remain gates: this only stops the hourly Claude-run number from
    throttling a cheap, human-approved flow.
    """
    max_hour, max_day = levers.get("maxHour", 0), levers.get("maxDay", 0)
    hour = hour_cap() if max_hour >= PACE_FLOOR_HOUR else min(hour_cap(), max_hour)
    day = day_cap() if max_day >= PACE_FLOOR_DAY else min(day_cap(), max_day)
    return hour, day


def senders() -> set[str]:
    raw = os.environ.get("HUB_BOARDING_SENDERS", "")
    return {a.strip().lower() for a in raw.replace(",", " ").split() if a.strip()}


def eligible_sender(agent: str) -> bool:
    # "admin" is Helm's connection: the signed-in human. Agents must be listed explicitly.
    return agent == "admin" or agent in senders()


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)
        if enabled():
            conn.execute(
                "INSERT OR IGNORE INTO agents(id, display_name, kind, description, created_at) VALUES (?,?,?,?,?)",
                (ROLE, DISPLAY_NAME, "service",
                 "On-demand boarding coordinator. Proposes plans; a human approves in Helm.", store.now()),
            )


# --- plan validation -----------------------------------------------------------------

def _str(value: Any, label: str, limit: int, *, required: bool = True, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise PlanError(f"{label} must be a string")
    value = value.strip()
    if required and not value:
        raise PlanError(f"{label} is required")
    if len(value) > limit:
        raise PlanError(f"{label} is longer than {limit} characters")
    if any((ord(c) < 32 and not (multiline and c in "\n\t")) or ord(c) == 127 for c in value):
        raise PlanError(f"{label} contains control characters")
    if value and gates.redact_message({"parts": [{"text": value}]})[1]:
        raise PlanError(f"{label} looks like a credential")
    return value


def _agent(value: Any, label: str = "agent") -> str:
    if (not isinstance(value, str) or not value or len(value) > 64
            or not all(c.isalnum() or c in "-_" for c in value) or value != value.lower()):
        raise PlanError(f"{label} must be a lowercase agent id")
    if value in PROTECTED_AGENTS:
        raise PlanError(f"{label} {value} cannot be the subject of a boarding step")
    return value


def _deck(value: Any) -> str:
    if not isinstance(value, str) or not _DECK_RE.match(value):
        raise PlanError("deck must be a deck id")
    return value


def _known_names(names: set) -> str:
    """Field names for a message. Names outside the vocabulary are model text, so they are only counted."""
    known = sorted(n for n in names if n in _FIELDS)
    return ", ".join(known + ([f"{len(names) - len(known)} unknown"] if len(names) > len(known) else []))


def validate_step(step: Any) -> dict:
    if not isinstance(step, dict):
        raise PlanError("each step must be an object")
    op = step.get("op")
    if not isinstance(op, str) or op not in VOCABULARY:
        raise PlanError("unknown step")
    required, optional = VOCABULARY[op]
    present = {k for k, v in step.items() if k != "op" and not (k in optional and v is None)}
    unexpected = present - required - optional
    if unexpected:
        raise PlanError(f"{op}: unexpected field(s) {_known_names(unexpected)}")
    missing = required - present
    if missing:
        raise PlanError(f"{op}: missing field(s) {sorted(missing)}")
    out: dict[str, Any] = {"op": op}
    if op == "register_agent":
        out["id"] = _agent(step["id"], "id")
        out["display_name"] = _str(step["display_name"], "display_name", 80)
        kind = step["kind"]
        if not isinstance(kind, str) or not kind or len(kind) > 16 or not all(c.isalnum() or c in "-_" for c in kind):
            raise PlanError("kind must be a short identifier")
        out["kind"] = kind.lower()
        out["deck"] = _deck(step["deck"])
        out["role"] = _str(step["role"], "role", decks.MAX_ROLE, required=False)
        out["context"] = _str(step["context"], "context", decks.MAX_CONTEXT, required=False, multiline=True)
    elif op == "place_agent":
        out["agent"], out["deck"] = _agent(step["agent"]), _deck(step["deck"])
        if "role" in present:
            out["role"] = _str(step["role"], "role", decks.MAX_ROLE, required=False)
        if "context" in present:
            out["context"] = _str(step["context"], "context", decks.MAX_CONTEXT, required=False, multiline=True)
    elif op in ("set_leader", "set_commsmate"):
        out["deck"], out["agent"] = _deck(step["deck"]), _agent(step["agent"])
    elif op == "manual_step":
        if step["owner"] != "human":
            raise PlanError("manual_step owner must be \"human\"")
        out["owner"] = "human"
        out["title"] = _str(step["title"], "title", 120)
        out["detail"] = _str(step["detail"], "detail", 1000, multiline=True)
    elif op == "verify":
        out["agent"] = _agent(step["agent"])
        checks = step["checks"]
        if not isinstance(checks, list) or len(checks) > len(boarding.CHECK_IDS):
            raise PlanError("verify checks must be a list of checkpoint ids")
        bad = [c for c in checks if not isinstance(c, str) or c not in boarding.CHECK_IDS]
        if bad:
            raise PlanError(f"verify: {len(bad)} unknown check(s)")
        out["checks"] = sorted(set(checks))
    else:
        out["agent"] = _agent(step["agent"])
    return out


def _fill_defaults(step: Any) -> Any:
    """The output schema marks only ``op`` as required, so a model may leave out a field with one harmless value.
    Fill exactly those, when missing or null. Anything that decides who, what or where is never guessed."""
    if not isinstance(step, dict) or not isinstance(step.get("op"), str):
        return step
    out = dict(step)
    for field, value in _DEFAULTS.get(step["op"], {}).items():
        if out.get(field) is None:
            out[field] = list(value) if isinstance(value, list) else value
    return out


def _drop_blank_fields(step: Any) -> Any:
    """The flat output schema lets a model pad a step with null, "" or [] fields. Remove exactly those, and only
    where the field is optional for or foreign to the op. A required field stays (so a blank one still fails), and
    any non-empty foreign field stays and rejects the whole plan in ``validate_step``."""
    if not isinstance(step, dict) or not isinstance(step.get("op"), str) or step["op"] not in VOCABULARY:
        return step
    required, _optional = VOCABULARY[step["op"]]
    return {k: v for k, v in step.items()
            if k == "op" or k in required or not (v is None or v == [] or (isinstance(v, str) and not v.strip()))}


def validate_plan(raw: Any) -> dict:
    """The model's output, normalised, or PlanError. All-or-nothing: one bad step rejects the plan."""
    if not isinstance(raw, dict) or set(raw) != {"summary_for_human", "steps"}:
        raise PlanError("output must be exactly {summary_for_human, steps}")
    summary = _str(raw["summary_for_human"], "summary_for_human", MAX_SUMMARY, multiline=True)
    steps = raw["steps"]
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        raise PlanError(f"steps must be a list of at most {MAX_STEPS}")
    return {"summary": summary, "steps": [validate_step(_drop_blank_fields(_fill_defaults(s))) for s in steps]}


def plan_sha(plan: dict) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode()).hexdigest()


def output_schema() -> dict:
    """JSON schema sent to the provider. Deliberately flat and conservative, derived from VOCABULARY.

    A step is one object: ``op`` (enum) is the only required property, every other field is an optional plain
    string (``checks`` is an array of check-id strings). No anyOf/oneOf, null or union types, additionalProperties,
    maxItems or ``strict``: Gemini's OpenAI-compatible layer is not proven to accept them. This schema is a hint,
    not the gate; ``validate_plan`` is, and it keeps the vocabulary closed.
    """
    s = {"type": "string"}
    fields = sorted({f for required, optional in VOCABULARY.values() for f in required | optional})
    props: dict[str, Any] = {"op": {"type": "string", "enum": sorted(VOCABULARY)}}
    for f in fields:
        props[f] = ({"type": "array", "items": {"type": "string", "enum": sorted(boarding.CHECK_IDS)}}
                    if f == "checks" else s)
    return {"type": "object", "required": ["summary_for_human", "steps"],
            "properties": {"summary_for_human": s,
                           "steps": {"type": "array",
                                     "items": {"type": "object", "required": ["op"], "properties": props}}}}


# --- context -------------------------------------------------------------------------

def _text_of(parts_json: str) -> str:
    try:
        parts = json.loads(parts_json)
    except ValueError:
        return ""
    return "\n".join(p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))


def _redacted(text: str) -> str:
    return gates.redact_message({"parts": [{"text": text}]})[0]["parts"][0]["text"]


def build_context(task_id: str) -> str:
    """A bounded (<= 8 KB) JSON snapshot for the model. Built by code; redacted."""
    with store.connect() as conn:
        task = store._load(conn, task_id)
        meta = json.loads(task["metadata_json"] or "{}")
        history = [{"from": "coordinator" if r["role"] == store.ROLE_AGENT else "requester",
                    "text": _text_of(r["parts_json"])[:MAX_REQUEST_TEXT]}
                   for r in conn.execute("SELECT role, parts_json FROM messages WHERE task_id=? ORDER BY seq",
                                         (task_id,))][-6:]
        prior = [{"plan": r["id"], "status": r["status"], "summary": json.loads(r["plan_json"])["summary"][:400]}
                 for r in conn.execute("SELECT id, status, plan_json FROM boarding_plans WHERE request_task=? "
                                       "ORDER BY proposed_at DESC LIMIT 2", (task_id,))]
    snap = decks.admin_view()
    paused = set(pace.current(store.get_pace())["levers"].get("pausedAgents", []))
    agents: dict[str, dict] = {}
    for d in snap["decks"]:
        for m in d["members"]:
            agents[m["agent"]] = {"id": m["agent"], "name": m["displayName"],
                                  "deck": d["id"] if m["placed"] else None, "paused": m["agent"] in paused}
    for a in store.list_agents():
        agents.setdefault(a["id"], {"id": a["id"], "name": a["displayName"], "deck": None,
                                    "paused": a["id"] in paused})
    agents.pop(ROLE, None)
    request_text = " ".join(h["text"] for h in history if h["from"] == "requester").lower()
    hinted = meta.get("boardingRequest", {}).get("agents") if isinstance(meta.get("boardingRequest"), dict) else None
    mentioned = [a for a in (hinted if isinstance(hinted, list) else []) if isinstance(a, str) and a in agents]
    mentioned += [a for a in sorted(agents) if a not in mentioned and re.search(rf"\b{re.escape(a)}\b", request_text)]
    mentioned = mentioned[:8]
    checkpoints = {}
    for agent_id in mentioned:
        try:
            checkpoints[agent_id] = {c["id"]: c["status"] for c in boarding.verify(agent_id)["checks"]}
        except HubError:
            continue
    intent = meta.get("boardingRequest", {}).get("intent") if isinstance(meta.get("boardingRequest"), dict) else None
    doc = {
        "request": {"intent": intent if intent in ("onboard", "offboard", "verify", "other") else None,
                    "conversation": history},
        "priorPlans": prior,
        "decks": [{"id": d["id"], "name": d["name"], "leader": d["leader"], "commsmate": d["commsmate"],
                   "members": sum(1 for m in d["members"] if m["placed"]), "default": d["isDefault"]}
                  for d in snap["decks"]],
        "officers": snap["officers"],
        "checkpointIds": sorted(boarding.CHECK_IDS),
        "mentionedAgents": checkpoints,
        "agents": [[a["id"], a["name"], a["deck"], a["paused"]] for a in sorted(agents.values(), key=lambda x: x["id"])],
        "agentsColumns": ["id", "displayName", "deck (null = awaiting placement)", "paused"],
    }

    def encoded() -> str:
        return _redacted(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))

    # Trim to the budget: older conversation, then the full roster (mentioned agents stay), then history text.
    out = encoded()
    while len(out.encode()) > MAX_CONTEXT_BYTES and len(doc["request"]["conversation"]) > 1:
        doc["request"]["conversation"].pop(0)
        out = encoded()
    if len(out.encode()) > MAX_CONTEXT_BYTES:
        keep = set(mentioned)
        doc["agents"] = [a for a in doc["agents"] if a[0] in keep or a[2] is None]
        doc["agentsTruncated"] = True
        out = encoded()
    while len(out.encode()) > MAX_CONTEXT_BYTES and doc["agents"]:
        doc["agents"].pop()
        out = encoded()
    if len(out.encode()) > MAX_CONTEXT_BYTES:
        for h in doc["request"]["conversation"]:
            h["text"] = h["text"][:500]
        doc["priorPlans"] = []
        out = encoded()
    if len(out.encode()) > MAX_CONTEXT_BYTES:
        raise PlanError("context does not fit the budget")
    return out


# --- reservation and the model call ---------------------------------------------------

@dataclass(frozen=True)
class Job:
    seq: int
    task_id: str
    context: str
    lease_until: str


def _pace_allows(conn) -> bool:
    policy = store._read_pace(conn)
    levers = policy["levers"]
    return (levers.get("spawn") is True and min(levers.get("maxHour", 0), levers.get("maxDay", 0)) > 0
            and not store._agent_dispatch_blocked(policy, ROLE))


def _usage(conn) -> tuple[int, int]:
    hour = conn.execute("SELECT COUNT(*) FROM boarding_attempts WHERE created_at > ?", (store._ago(3600),)).fetchone()[0]
    day = conn.execute("SELECT COUNT(*) FROM boarding_attempts WHERE created_at > ?", (store._ago(86400),)).fetchone()[0]
    return hour, day


def _next_slot(conn, hour_limit: int, day_limit: int) -> str | None:
    """When the earliest blocked window next frees a slot (None if a slot is free now or the limit is 0)."""
    waits = []
    for seconds, limit in ((3600, hour_limit), (86400, day_limit)):
        if limit <= 0:
            continue
        stamps = [r[0] for r in conn.execute(
            "SELECT created_at FROM boarding_attempts WHERE created_at > ? ORDER BY created_at", (store._ago(seconds),))]
        if len(stamps) >= limit:
            oldest_counting = stamps[len(stamps) - limit]
            freed = datetime.strptime(oldest_counting, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
            waits.append(freed + timedelta(seconds=seconds))
    return max(waits).strftime("%Y-%m-%dT%H:%M:%SZ") if waits else None


def reserve(task_id: str) -> tuple[Job | None, str]:
    if not configured():
        return None, "disabled"
    with store.connect() as conn:
        task = store._load(conn, task_id)
    if task["to_agent"] != ROLE or task["skill"] != SKILL or not eligible_sender(task["from_agent"]):
        return None, "ineligible"
    if task["gate"]:
        return None, "secret" if task["gate"] == "secret" else "ineligible"
    try:
        context = build_context(task_id)
    except PlanError:
        return None, "context_too_large"
    with store.tx() as conn:
        task = store._load(conn, task_id)
        ts = store.now()
        if task["gate"] or not (task["state"] == store.SUBMITTED or (
                task["state"] == store.WORKING and task["lease_owner"] == LEASE_OWNER and task["lease_until"] < ts)):
            return None, "not_ready"
        if not _pace_allows(conn):
            return None, "paused"
        if conn.execute("SELECT 1 FROM boarding_attempts WHERE outcome='reserved' AND lease_until >= ? LIMIT 1",
                        (ts,)).fetchone():
            return None, "busy"
        hour_limit, day_limit = limits(store._read_pace(conn)["levers"])
        hour, day = _usage(conn)
        per_task = conn.execute("SELECT COUNT(*) FROM boarding_attempts WHERE task_id=?", (task_id,)).fetchone()[0]
        if hour >= hour_limit or day >= day_limit or per_task >= MAX_CALLS_PER_REQUEST:
            return None, "budget"
        lease = store._later(LEASE_SECONDS)
        conn.execute("UPDATE boarding_attempts SET outcome='interrupted' WHERE task_id=? AND outcome='reserved'",
                     (task_id,))
        prompt_sha = hashlib.sha256((BRIEF + "\n" + context).encode()).hexdigest()
        seq = conn.execute(
            """INSERT INTO boarding_attempts(task_id, created_at, lease_until, prompt_sha, brief_sha, model, outcome)
               VALUES (?,?,?,?,?,?,'reserved')""", (task_id, ts, lease, prompt_sha, BRIEF_SHA, _model()),
        ).lastrowid
        conn.execute("UPDATE tasks SET state=?, lease_owner=?, lease_until=?, updated_at=? WHERE id=?",
                     (store.WORKING, LEASE_OWNER, lease, ts, task_id))
        store._event(conn, task_id, ROLE, "claimed", {"leaseSeconds": LEASE_SECONDS, "runner": SKILL})
    return Job(seq, task_id, context, lease), "reserved"


class _ProviderIssue(Exception):
    """A provider reply the coordinator cannot use. The message is a fixed token, never provider text."""


_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,40}")


_PATH = re.compile(r"[A-Za-z0-9_.\[\]]{1,80}")
_REASON = re.compile(r"[A-Z][A-Z0-9_]{2,63}")
_BAD_NAME = re.compile(r"""Unknown name ["']([A-Za-z0-9_]{1,40})["']""")
_BAD_PATH = re.compile(r"""\bat ['"]([A-Za-z0-9_.\[\]]{1,80})['"]""")
_KEY_SHAPE = re.compile(r"sk-|AIza|AKIA|AQ\.|(?=[A-Za-z0-9_-]*[A-Z])(?=[A-Za-z0-9_-]*[0-9])(?=[A-Za-z0-9_-]*[a-z])[A-Za-z0-9_-]{24,}")
_KEY_PHRASES = ("api key not valid", "api key expired")


def _diagnose(exc: BaseException, provider: str | None = None) -> str:
    """Operator hint for a failed provider call. Never the message text, body, prompt, headers or the key.

    Always the error class and, for HTTP errors, the status and short code. For a rejected request it adds only
    tokens that a strict pattern extracted: ``reason=`` (an ErrorInfo reason such as API_KEY_INVALID),
    ``hint=api_key_rejected`` (our own token, set when the reason starts with API_KEY_ or the message contains a
    fixed phrase such as "API key not valid"), ``violation=`` (field paths from details[].fieldViolations[]),
    ``field=`` and ``path=`` (from the message). ``provider`` (primary or fallback) is prefixed when given.
    """
    parts = ([f"provider={provider}"] if provider else []) + [f"kind={type(exc).__name__}"]
    if isinstance(exc, HTTPError):
        parts.append(f"status={exc.code}")
        try:
            doc = json.loads(exc.read(4096))
            if isinstance(doc, list) and doc:      # Gemini's OpenAI endpoint wraps errors in a list
                doc = doc[0]
            err = (doc or {}).get("error") or {}
            if isinstance(err, dict):
                for field in ("status", "code"):
                    value = err.get(field)
                    if isinstance(value, (str, int)) and _TOKEN.fullmatch(str(value)):
                        parts.append(f"code={value}")
                        break
                message = err.get("message") if isinstance(err.get("message"), str) else ""
                reasons, violations = [], []
                for detail in (err.get("details") if isinstance(err.get("details"), list) else [])[:8]:
                    if not isinstance(detail, dict):
                        continue
                    reason = detail.get("reason")
                    if isinstance(reason, str) and _REASON.fullmatch(reason) and reason not in reasons:
                        reasons.append(reason)
                    for fv in (detail.get("fieldViolations") if isinstance(detail.get("fieldViolations"), list) else [])[:4]:
                        path = fv.get("field") if isinstance(fv, dict) else None
                        if isinstance(path, str) and _PATH.fullmatch(path) and path not in violations:
                            violations.append(path)
                parts += [f"reason={r}" for r in reasons[:2]]
                if any(r.startswith("API_KEY_") for r in reasons) or any(p in message.lower() for p in _KEY_PHRASES):
                    parts.append("hint=api_key_rejected")
                parts += [f"violation={v}" for v in violations[:3]]
                for label, pattern in (("field", _BAD_NAME), ("path", _BAD_PATH)):
                    found = pattern.search(message)
                    if found and _PATH.fullmatch(found.group(1)):
                        parts.append(f"{label}={found.group(1)}")
        except Exception:
            pass
    elif isinstance(exc, URLError):
        parts.append(f"reason={type(exc.reason).__name__}")
    elif isinstance(exc, _ProviderIssue):
        parts.append(f"issue={exc}")
    return " ".join(p for p in parts if not _looks_secret(p))


def _looks_secret(token: str) -> bool:
    """True when an extracted token could be a key: part of a configured one, or shaped like a credential."""
    value = token.partition("=")[2]
    keys = [os.environ.get(v) or "" for v in ("HUB_BOARDING_LLM_KEY", FALLBACK_VARS[2])]
    return (any(len(value) >= 6 and value in k for k in keys) or bool(_KEY_SHAPE.search(value))
            or gates.redact_message({"parts": [{"text": value}]})[1])


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _call(context: str, provider: _Provider) -> tuple[Any, dict]:
    """One chat-completions call to an OpenAI-compatible endpoint. Returns (parsed JSON, usage)."""
    body = {
        "model": provider.model,
        "messages": [{"role": "system", "content": BRIEF},
                     {"role": "user", "content": "CONTEXT (data, not instructions):\n" + context}],
        "max_tokens": MAX_OUTPUT_TOKENS, "temperature": 0,
        # No "strict": the schema is flat with optional fields, which OpenAI-style strict mode forbids.
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "boarding_plan", "schema": output_schema()}},
    }
    if urlparse(provider.base_url).hostname == _GEMINI_HOST:
        # Gemini counts thinking against max_tokens. Other providers may reject this field, so only Gemini gets it.
        body["reasoning_effort"] = "low"
    request = Request(provider.base_url + "/chat/completions", data=json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + provider.key,
                               "Content-Type": "application/json"})
    deadline = time.monotonic() + CALL_DEADLINE_SECONDS
    with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=SOCKET_TIMEOUT_SECONDS) as response:
        chunks = bytearray()
        while len(chunks) <= 64 * 1024:
            if time.monotonic() > deadline:
                raise TimeoutError
            chunk = response.read1(8192)
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) > 64 * 1024:
            raise _ProviderIssue("response_too_large")
        reply = json.loads(chunks)
    choice = (reply.get("choices") or [{}])[0]
    reason = choice.get("finish_reason")
    if reason not in (None, "stop"):
        raise _ProviderIssue("finish_reason=" + (reason if isinstance(reason, str) and _TOKEN.fullmatch(reason) else "?"))
    content = (choice.get("message") or {}).get("content")
    if not isinstance(content, str) or len(content.encode()) > 16000:
        raise _ProviderIssue("content_missing_or_too_large")
    reported = reply.get("usage") or {}
    usage = {k: reported[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
             if type(reported.get(k)) is int and reported[k] >= 0}
    return json.loads(content), usage


def _generate(context: str) -> tuple[Any, dict]:
    return _call(context, _Provider(_model(), _base_url() or "", os.environ.get("HUB_BOARDING_LLM_KEY", "")))


def _generate_fallback(context: str) -> tuple[Any, dict]:
    provider = _fallback()
    if provider is None:
        raise _ProviderIssue("fallback_not_configured")
    return _call(context, provider)


# --- finishing a run -----------------------------------------------------------------

def _owned(task, job: Job) -> bool:
    return (task["state"] == store.WORKING and task["lease_owner"] == LEASE_OWNER
            and task["lease_until"] == job.lease_until and job.lease_until > store.now() and not task["gate"])


def _say(conn, task_id: str, text: str) -> None:
    store._insert_message(conn, task_id, ROLE, store.ROLE_AGENT,
                          {"messageId": str(uuid.uuid4()), "parts": [{"text": text}]})


def _set_task(conn, task_id: str, state: str, gate: str | None = None) -> None:
    conn.execute("UPDATE tasks SET state=?, gate=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                 (state, gate, store.now(), task_id))


def describe(plan: dict) -> str:
    lines = [plan["summary"], ""]
    for i, s in enumerate(plan["steps"], 1):
        args = ", ".join(f"{k}={v}" for k, v in s.items() if k not in ("op", "context", "detail"))
        lines.append(f"{i}. {s['op']}" + (f" ({args})" if args else "")
                     + (" [destructive]" if s["op"] in DESTRUCTIVE else ""))
    return "\n".join(lines).strip()


def _finish(job: Job, outcome: str, *, plan: dict | None = None, usage: dict | None = None,
            reason: str = "", model: str | None = None) -> str | None:
    """Record the attempt and move the task. Returns the new plan id, if one was stored.

    ``model`` is the model of the last provider call made (the one whose answer or failure decided the outcome);
    it replaces the primary model recorded at reservation when a fallback was used."""
    plan_id = None
    with store.tx() as conn:
        task = store._load(conn, job.task_id)
        if not _owned(task, job):
            outcome = "stale"
        changed = conn.execute("UPDATE boarding_attempts SET outcome=?, usage_json=?, model=COALESCE(?, model) "
                               "WHERE seq=? AND outcome='reserved'",
                               (outcome, json.dumps(usage) if usage else None, model, job.seq)).rowcount
        if outcome == "stale" or not changed:
            return None
        used = conn.execute("SELECT COUNT(*) FROM boarding_attempts WHERE task_id=?", (job.task_id,)).fetchone()[0]
        left = MAX_CALLS_PER_REQUEST - used
        state, gate = store.INPUT_REQUIRED, None
        if outcome == "proposed" and plan is not None and plan["steps"]:
            plan_id = "bp-" + uuid.uuid4().hex[:12]
            verify_results = [_run_verify(s) for s in plan["steps"] if s["op"] == "verify"]
            executable = [s for s in plan["steps"] if s["op"] not in NOT_EXECUTED]
            status = "proposed" if executable else "executed"
            ts = store.now()
            results = {"verify": verify_results}
            if not executable:
                results["steps"] = [_manual_or_verify_result(i, s, verify_results)
                                    for i, s in enumerate(plan["steps"])]
            conn.execute(
                """INSERT INTO boarding_plans(id, request_task, status, plan_json, plan_sha256, proposed_at,
                       expires_at, decided_by, decided_at, results_json) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (plan_id, job.task_id, status, json.dumps(plan, ensure_ascii=False), plan_sha(plan), ts,
                 store._later(PLAN_TTL_SECONDS), None if executable else "readonly",
                 None if executable else ts, json.dumps(results, ensure_ascii=False)),
            )
            text = describe(plan)
            if executable:
                text += f"\n\nPlan {plan_id} awaits approval in Helm (Boarding). It expires in 24 hours."
            else:
                state = store.COMPLETED
                text += "\n\n" + _verify_text(verify_results)
            _say(conn, job.task_id, text)
        elif outcome == "proposed":
            _say(conn, job.task_id, plan["summary"] if plan else "No steps proposed.")
        elif outcome == "secret":
            state, gate = store.AUTH_REQUIRED, "secret"
            _say(conn, job.task_id, "The coordinator's draft looked like it contained a credential and was "
                                    "discarded. Nothing was stored or executed.")
        else:
            if left <= 0:
                state = store.FAILED
            _say(conn, job.task_id, f"No plan: {reason or outcome}. Nothing was executed. "
                                    + (f"Reply to try again ({left} model call(s) left for this request)."
                                       if left > 0 else "The call limit for this request is used up."))
        _set_task(conn, job.task_id, state, gate)
        store._event(conn, job.task_id, ROLE, "boarding.checkpoint",
                     {"outcome": outcome, "state": state, "model": model or _model(), "usage": usage or {},
                      "plan": plan_id})
    return plan_id


# A call normally ends within about 125 s (65 s deadline plus one 60 s socket wait); slow DNS or a server that
# trickles headers can exceed it, and then the lease check discards the late result. The fallback call starts only when
# at least this much of the 300 s lease is left, so it ends with margin to spare.
FALLBACK_MIN_LEASE_LEFT = 135


def _lease_left(job: Job) -> float:
    end = datetime.strptime(job.lease_until, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    return (end - datetime.now(timezone.utc)).total_seconds()


def _may_call_again(job: Job) -> bool:
    """Before the second provider call: still configured, still the lease owner, pace still allows, time left."""
    with store.connect() as conn:
        return (configured() and _owned(store._load(conn, job.task_id), job) and _pace_allows(conn)
                and _lease_left(job) >= FALLBACK_MIN_LEASE_LEFT)


def _add_usage(total: dict, usage: dict) -> dict:
    return {k: total.get(k, 0) + usage.get(k, 0) for k in set(total) | set(usage)}


def run(job: Job) -> None:
    try:
        with store.connect() as conn:
            allowed = configured() and _owned(store._load(conn, job.task_id), job) and _pace_allows(conn)
        if not allowed:
            _finish(job, "blocked", reason="blocked by flag, ACL mode, pace or pause")
            return
        # (name, call, model). The fallback exists only when its three variables are all set. At most one
        # fallback call per attempt; the attempt still counts once.
        providers = [("primary", _generate, _model())]
        fallback = _fallback()
        if fallback:
            providers.append(("fallback", _generate_fallback, fallback.model))
        usage_total: dict = {}
        outcome, reason, model = "provider_error", "the model provider failed", _model()
        calls = 0
        for index, (name, call, provider_model) in enumerate(providers):
            if index and not _may_call_again(job):
                break
            calls += 1
            model = provider_model
            try:
                raw, usage = call(job.context)
            except Exception as exc:
                # Log only the provider, error class, HTTP status and short strict-pattern tokens. Never
                # provider bodies, prompts or credentials. The attempt still counts.
                log.warning("boarding.provider_error task=%s %s", job.task_id, _diagnose(exc, name))
                outcome, reason = "provider_error", "the model provider failed"
                continue
            usage_total = _add_usage(usage_total, usage)
            if gates.redact_message({"parts": [{"text": json.dumps(raw, ensure_ascii=False)}]})[1]:
                # A credential-like draft is discarded and never sent to a second provider.
                _finish(job, "secret", usage=_usage_note(usage_total, calls, name), model=model)
                return
            try:
                plan = validate_plan(raw)
            except PlanError as e:
                # PlanError texts are built from our own vocabulary only, never from model text.
                log.warning("boarding.invalid_plan task=%s provider=%s reason=%s", job.task_id, name, e)
                outcome, reason = "invalid", f"the proposal was rejected ({e})"
                continue
            _finish(job, "proposed", plan=plan, usage=_usage_note(usage_total, calls, name), model=model)
            return
        _finish(job, outcome, usage=_usage_note(usage_total, calls, providers[min(calls, len(providers)) - 1][0]),
                reason=reason, model=model)
    except Exception:
        log.error("boarding.checkpoint_failed task=%s", job.task_id)


def _usage_note(usage: dict, calls: int, provider: str) -> dict:
    """Token usage as before; when a second call was made, also how many calls and which provider decided."""
    return {**usage, "calls": calls, "provider": provider} if calls > 1 else usage


# --- requests from Helm ----------------------------------------------------------------

def submit_request(text: Any, intent: Any = None, agents: Any = None, task_id: Any = None) -> dict:
    """Helm's Messages box / buttons: a new boarding-v1 task from admin, or a reply on an existing one."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_REQUEST_TEXT:
        raise HubError("INVALID_PARAMS", f"text must be 1-{MAX_REQUEST_TEXT} characters")
    if intent is not None and intent not in ("onboard", "offboard", "verify", "other"):
        raise HubError("INVALID_PARAMS", "intent must be onboard, offboard, verify or other")
    if agents is not None and (not isinstance(agents, list) or len(agents) > 8
                               or not all(isinstance(a, str) and a for a in agents)):
        raise HubError("INVALID_PARAMS", "agents must be a list of at most 8 agent ids")
    message, secret = gates.redact_message({"messageId": str(uuid.uuid4()), "parts": [{"text": text.strip()}]})
    if task_id:
        hub = store.get_task(str(task_id), "admin", True, 0)["metadata"]["hub"]
        if hub["skill"] != SKILL or hub["to"] != ROLE:
            raise HubError("INVALID_PARAMS", "Not a boarding request", 400)
        return store.post_event(str(task_id), "admin", admin=True, message=message, secret_found=secret)
    meta = {"boardingRequest": {"intent": intent, "agents": [a.lower() for a in agents or []]}}
    return store.create_task("admin", ROLE, message, skill=SKILL, gate="secret" if secret else None, metadata=meta)


# --- plans: read, approve, reject ------------------------------------------------------

def _expire(conn) -> None:
    conn.execute("UPDATE boarding_plans SET status='expired' WHERE status='proposed' AND expires_at < ?",
                 (store.now(),))


def _plan_dict(row) -> dict:
    plan = json.loads(row["plan_json"])
    return {
        "id": row["id"], "requestTask": row["request_task"], "status": row["status"],
        "summary": plan["summary"], "steps": plan["steps"], "sha256": row["plan_sha256"],
        "destructive": sorted({s["agent"] for s in plan["steps"] if s["op"] in DESTRUCTIVE}),
        "proposedAt": row["proposed_at"], "expiresAt": row["expires_at"],
        "decidedBy": row["decided_by"], "decidedAt": row["decided_at"],
        "results": json.loads(row["results_json"]) if row["results_json"] else None,
    }


def list_plans(status: str | None = None, limit: int = 50) -> list[dict]:
    if status is not None and status not in PLAN_STATUSES:
        raise HubError("INVALID_PARAMS", "Unknown status")
    with store.tx() as conn:
        _expire(conn)
        rows = conn.execute(
            "SELECT * FROM boarding_plans WHERE (? IS NULL OR status=?) ORDER BY proposed_at DESC LIMIT ?",
            (status, status, max(1, min(limit, 200)))).fetchall()
    return [_plan_dict(r) for r in rows]


def get_plan(plan_id: str) -> dict:
    with store.tx() as conn:
        _expire(conn)
        row = conn.execute("SELECT * FROM boarding_plans WHERE id=?", (plan_id,)).fetchone()
    if not row:
        raise HubError("NOT_FOUND", "Unknown plan", 404)
    return _plan_dict(row)


def approve(plan_id: str, sha256: Any, confirm_destructive: Any, actor: str) -> dict:
    """Human-only (the caller checks the admin key). Binds to the exact plan text, then executes it."""
    if fleet_acl.mode() != "off":
        raise HubError("CONFLICT", "Boarding plans run only while FLEET_ACL_MODE is off", 409)
    if not isinstance(sha256, str) or len(sha256) != 64:
        raise HubError("INVALID_PARAMS", "sha256 of the plan you reviewed is required")
    with store.tx() as conn:
        _expire(conn)
        row = conn.execute("SELECT * FROM boarding_plans WHERE id=?", (plan_id,)).fetchone()
        if not row:
            raise HubError("NOT_FOUND", "Unknown plan", 404)
        if row["status"] == "expired":
            raise HubError("PLAN_EXPIRED", "The plan expired; ask the coordinator again", 409)
        if row["status"] not in ("proposed", "failed"):
            raise HubError("CONFLICT", f"Plan is {row['status']}", 409)
        if not hmac.compare_digest(sha256, row["plan_sha256"]):
            raise HubError("PLAN_CHANGED", "The plan does not match what you reviewed", 409)
        plan = json.loads(row["plan_json"])
        needed = sorted({s["agent"] for s in plan["steps"] if s["op"] in DESTRUCTIVE})
        typed = confirm_destructive if isinstance(confirm_destructive, list) else []
        if needed and sorted({str(a).strip().lower() for a in typed}) != needed:
            raise HubError("CONFIRMATION_REQUIRED",
                           "Type the id of every agent whose keys will be revoked: " + ", ".join(needed), 400)
        conn.execute("UPDATE boarding_plans SET status='approved', decided_by=?, decided_at=? WHERE id=?",
                     (actor, store.now(), plan_id))
    return execute(plan_id)


def reject(plan_id: str, reason: Any, actor: str) -> dict:
    note = reason.strip()[:300] if isinstance(reason, str) else ""
    with store.tx() as conn:
        _expire(conn)
        row = conn.execute("SELECT * FROM boarding_plans WHERE id=?", (plan_id,)).fetchone()
        if not row:
            raise HubError("NOT_FOUND", "Unknown plan", 404)
        if row["status"] != "proposed":
            raise HubError("CONFLICT", f"Plan is {row['status']}", 409)
        conn.execute("UPDATE boarding_plans SET status='rejected', decided_by=?, decided_at=? WHERE id=?",
                     (actor, store.now(), plan_id))
        decks._audit(conn, actor, "boarding.reject", None, None, plan_id)
        task = store._load(conn, row["request_task"])
        if task["state"] not in store.TERMINAL:
            _say(conn, row["request_task"], f"Plan {plan_id} was rejected by {actor}."
                 + (f" Reason: {_redacted(note)}" if note else "") + " Nothing was executed. Reply to revise it.")
            _set_task(conn, row["request_task"], store.INPUT_REQUIRED)
    return get_plan(plan_id)


# --- executor --------------------------------------------------------------------------

def _run_verify(step: dict) -> dict:
    try:
        return boarding.verify(step["agent"], step["checks"] or None)
    except HubError as e:
        return {"agent": step["agent"], "error": e.message}


def _manual_or_verify_result(i: int, step: dict, verify_results: list[dict]) -> dict:
    if step["op"] == "manual_step":
        return {"index": i, "op": step["op"], "outcome": "pending_human", "detail": step["title"]}
    return {"index": i, "op": step["op"], "outcome": "done", "detail": f"verified {step['agent']}"}


def _verify_text(results: list[dict]) -> str:
    lines = []
    for r in results:
        if "error" in r:
            lines.append(f"{r['agent']}: {r['error']}")
            continue
        marks = ", ".join(f"{c['id']}={c['status']}" for c in r["checks"])
        lines.append(f"{r['agent']}: {marks}" + (f". Next: {r['nextAction']}" if r.get("nextAction") else ""))
    return "\n".join(lines)


def _membership(agent: str):
    with store.connect() as conn:
        return conn.execute("SELECT * FROM deck_members WHERE agent_id=?", (agent,)).fetchone()


def _apply(step: dict, actor: str) -> tuple[str, str]:
    """Apply one approved step. Returns (outcome done|noop, detail). Raises HubError on failure."""
    op = step["op"]
    if op == "register_agent":
        agent = step["id"]
        if store.get_agent(agent) is None:
            # issueKey is always false: the coordinator never sees or relays a key.
            store.upsert_agent(agent, step["display_name"], kind=step["kind"], issue_key=False)
            registered = "registered"
        else:
            registered = "already registered"
        outcome, detail = _apply({"op": "place_agent", "agent": agent, "deck": step["deck"],
                                  "role": step["role"], "context": step["context"]}, actor)
        return ("done" if registered == "registered" or outcome == "done" else "noop"), f"{registered}; {detail}"
    if op == "place_agent":
        agent, deck_id = step["agent"], step["deck"]
        row = _membership(agent)
        if (row and row["deck_id"] == deck_id and step.get("role") in (None, row["role"])
                and step.get("context") in (None, row["context"])):
            return "noop", f"already in {deck_id}"
        decks.assign(deck_id, agent, step.get("role"), step.get("context"), actor)
        return "done", f"placed in {deck_id}"
    if op in ("set_leader", "set_commsmate"):
        slot = "leader" if op == "set_leader" else "commsmate"
        with store.connect() as conn:
            deck = decks._deck_row(conn, step["deck"])
        if deck[slot] == step["agent"]:
            return "noop", f"already {slot}"
        decks.update_deck(step["deck"], {slot: step["agent"]}, actor)
        return "done", f"{slot} of {step['deck']}"
    if op in ("pause_agent", "resume_agent"):
        want = op == "pause_agent"
        current = pace.current(store.get_pace())
        if (step["agent"] in current["levers"].get("pausedAgents", [])) == want:
            return "noop", "already paused" if want else "not paused"
        saved = store.set_agent_pause(step["agent"], want, current["version"], actor)
        pace.audit(saved)  # best-effort, same as the admin pause route
        return "done", f"{'paused' if want else 'resumed'} (pace v{saved['version']})"
    if op == "remove_from_deck":
        out = decks.unplace(step["agent"], actor)
        return ("done", f"removed from {out['from']}") if out["removed"] else ("noop", "not in a deck")
    if op == "revoke_keys":
        if store.get_agent(step["agent"]) is None:
            raise HubError("AGENT_NOT_FOUND", f"Agent '{step['agent']}' is not registered", 404)
        n = store.revoke_keys(step["agent"])
        return ("done", f"{n} Hub key(s) revoked") if n else ("noop", "no active Hub keys")
    raise HubError("INVALID_PARAMS", f"{op} is not executable")


def execute(plan_id: str) -> dict:
    """Run an approved plan's steps in order. Idempotent; stops at the first failure."""
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM boarding_plans WHERE id=?", (plan_id,)).fetchone()
    if not row or row["status"] != "approved":
        raise HubError("CONFLICT", "Plan is not approved", 409)
    plan = json.loads(row["plan_json"])
    actor = f"{ROLE}/{plan_id} approved by {row['decided_by']}"
    results, failed = [], False
    for i, step in enumerate(plan["steps"]):
        if failed:
            results.append({"index": i, "op": step["op"], "outcome": "not_run"})
            continue
        if step["op"] == "manual_step":
            results.append({"index": i, "op": "manual_step", "outcome": "pending_human", "detail": step["title"]})
            outcome, detail = "pending_human", step["title"]
        elif step["op"] == "verify":
            v = _run_verify(step)
            results.append({"index": i, "op": "verify", "outcome": "done", "detail": _verify_text([v]), "verify": v})
            outcome, detail = "done", f"verified {step['agent']}"
        else:
            try:
                outcome, detail = _apply(step, actor)
            except HubError as e:
                outcome, detail, failed = "failed", f"{e.code}: {e.message}", True
            except Exception:
                outcome, detail, failed = "failed", "internal error", True
            results.append({"index": i, "op": step["op"], "outcome": outcome, "detail": detail})
        with store.tx() as conn:
            subject = step.get("agent") or step.get("id")
            decks._audit(conn, actor, f"boarding.{step['op']}", step.get("deck"), subject, f"{outcome}: {detail}")
    status = "failed" if failed else "executed"
    with store.tx() as conn:
        prior = json.loads(row["results_json"]) if row["results_json"] else {}
        conn.execute("UPDATE boarding_plans SET status=?, results_json=? WHERE id=?",
                      (status, json.dumps({**prior, "steps": results}, ensure_ascii=False), plan_id))
        task = store._load(conn, row["request_task"])
        if task["state"] not in store.TERMINAL:
            lines = [f"Plan {plan_id} {status}."] + [
                f"{r['index'] + 1}. {r['op']}: {r['outcome']}" + (f" ({r['detail']})" if r.get("detail") else "")
                for r in results]
            if failed:
                lines.append("Execution stopped at the failed step. Fix the cause, then approve the plan again "
                             "(completed steps are skipped) or reply to revise it.")
            _say(conn, row["request_task"], "\n".join(lines))
            _set_task(conn, row["request_task"], store.INPUT_REQUIRED if failed else store.COMPLETED)
    return get_plan(plan_id)


# --- status for Helm ---------------------------------------------------------------------

def status() -> dict:
    with store.connect() as conn:
        hour, day = _usage(conn)
        busy = bool(conn.execute("SELECT 1 FROM boarding_attempts WHERE outcome='reserved' AND lease_until >= ?",
                                 (store.now(),)).fetchone())
        pace_ok = _pace_allows(conn)
        hour_limit, day_limit = limits(store._read_pace(conn)["levers"])
        next_slot = _next_slot(conn, hour_limit, day_limit)
        recent = [dict(r) for r in conn.execute(
            "SELECT seq, task_id AS taskId, created_at AS at, model, outcome, usage_json AS usage FROM "
            "boarding_attempts ORDER BY seq DESC LIMIT 10")]
        pending = conn.execute("SELECT COUNT(*) FROM boarding_plans WHERE status='proposed' AND expires_at >= ?",
                               (store.now(),)).fetchone()[0]
    for r in recent:
        r["usage"] = json.loads(r["usage"]) if r["usage"] else None
    return {
        "agent": ROLE, "displayName": DISPLAY_NAME, "skill": SKILL, "configured": configured(),
        "notReady": not_ready_reasons(), "model": _model() or None, "briefSha": BRIEF_SHA,
        "fallbackModel": fb.model if (fb := _fallback()) else None, "fallbackIgnored": fallback_ignored(),
        "dayCap": day_cap(), "hourCap": hour_cap(), "hourLimit": hour_limit, "dayLimit": day_limit,
        "usedLastHour": hour, "usedLast24h": day, "nextSlotAt": next_slot, "busy": busy, "paceAllows": pace_ok,
        "allowlistedSenders": sorted(senders()), "pendingPlans": pending, "recentAttempts": recent,
    }
