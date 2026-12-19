"""Persistence for the hub: one SQLite file on the service's volume.

Design constraints (Railway serverless / app sleep):
- No connection pool and no background threads. Every operation opens the
  file, does its work and closes it, so an idle hub sends no packets and can
  sleep.
- Lease expiry is evaluated lazily at query time instead of by a timer.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from . import pace

# --- A2A v1.0 task states (wire values) ------------------------------------
SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
AUTH_REQUIRED = "TASK_STATE_AUTH_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
FAILED = "TASK_STATE_FAILED"
CANCELED = "TASK_STATE_CANCELED"
REJECTED = "TASK_STATE_REJECTED"

TERMINAL = {COMPLETED, FAILED, CANCELED, REJECTED}
WORKER_SETTABLE = {WORKING, INPUT_REQUIRED, AUTH_REQUIRED, COMPLETED, FAILED, REJECTED}
GATES = {"merge", "deploy", "secret"}

DOCUMENTATOR_LEASE_OWNER = "pilot:grokdocs"

ROLE_USER = "ROLE_USER"
ROLE_AGENT = "ROLE_AGENT"

DEFAULT_SCOPES = ["tasks:send", "tasks:receive", "agents:read"]
ALL_SCOPES = DEFAULT_SCOPES + ["approvals:decide", "admin"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id            TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'agent',
    description   TEXT NOT NULL DEFAULT '',
    skills_json   TEXT NOT NULL DEFAULT '[]',
    direct_url    TEXT,
    created_at    TEXT NOT NULL,
    last_seen_at  TEXT
);
CREATE TABLE IF NOT EXISTS agent_keys (
    key_hash    TEXT PRIMARY KEY,
    agent_id    TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    scopes      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    revoked_at  TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,
    context_id    TEXT NOT NULL,
    from_agent    TEXT NOT NULL,
    to_agent      TEXT NOT NULL,
    skill         TEXT,
    state         TEXT NOT NULL,
    gate          TEXT,
    lease_owner   TEXT,
    lease_until   TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_to_state ON tasks(to_agent, state);
CREATE INDEX IF NOT EXISTS tasks_from_state ON tasks(from_agent, state);
CREATE INDEX IF NOT EXISTS tasks_context ON tasks(context_id);
CREATE INDEX IF NOT EXISTS tasks_updated ON tasks(updated_at);
-- deck queues (app/deck_queue.py)
CREATE TABLE IF NOT EXISTS deck_queues (
    deck_id     TEXT PRIMARY KEY,
    policy_json TEXT NOT NULL DEFAULT '{}',
    running     INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    updated_by  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deck_queue_items (
    task_id   TEXT PRIMARY KEY,
    deck_id   TEXT NOT NULL,
    batch_id  TEXT,
    priority  INTEGER NOT NULL DEFAULT 0,
    tried     TEXT NOT NULL DEFAULT '[]',
    stuck     INTEGER NOT NULL DEFAULT 0,
    wake      TEXT,
    queued_at TEXT NOT NULL,
    fed_at    TEXT,
    fed_to    TEXT
);
CREATE INDEX IF NOT EXISTS deck_queue_items_deck ON deck_queue_items(deck_id);
CREATE INDEX IF NOT EXISTS deck_queue_items_batch ON deck_queue_items(batch_id);
CREATE TABLE IF NOT EXISTS deck_batches (
    id          TEXT PRIMARY KEY,
    deck_id     TEXT NOT NULL,
    title       TEXT NOT NULL,
    from_agent  TEXT NOT NULL,
    key         TEXT,
    total       INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(from_agent, key)
);
CREATE TABLE IF NOT EXISTS messages (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id    TEXT NOT NULL,
    task_id       TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    role          TEXT NOT NULL,
    author_agent  TEXT NOT NULL,
    parts_json    TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_task ON messages(task_id, seq);
CREATE TABLE IF NOT EXISTS artifacts (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_id  TEXT NOT NULL,
    task_id      TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    name         TEXT,
    parts_json   TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS artifacts_task ON artifacts(task_id, seq);
CREATE TABLE IF NOT EXISTS approvals (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    gate        TEXT NOT NULL,
    decision    TEXT NOT NULL,
    decided_by  TEXT NOT NULL,
    reason      TEXT,
    decided_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    actor        TEXT NOT NULL,
    type         TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, seq);
CREATE TABLE IF NOT EXISTS spawns (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    role         TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    status       TEXT NOT NULL,          -- pending | ok | failed
    detail       TEXT,
    session_url  TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS spawns_role ON spawns(role, created_at);
CREATE INDEX IF NOT EXISTS spawns_created ON spawns(created_at);
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    updated_by  TEXT
);
CREATE TABLE IF NOT EXISTS agent_pause_receipts (
    agent_id TEXT PRIMARY KEY,
    command_version INTEGER NOT NULL,
    receipt_json TEXT
);
CREATE TABLE IF NOT EXISTS agent_pause_times (
    agent_id   TEXT PRIMARY KEY,
    paused_at  TEXT,                       -- last time the agent was put on pausedAgents, by a human or auto-pause
    resumed_at TEXT                        -- last time it was taken off
);
CREATE INDEX IF NOT EXISTS events_actor ON events(actor, created_at);

CREATE TABLE IF NOT EXISTS pace_acks (
    agent_id         TEXT PRIMARY KEY,
    last_seen_at     TEXT NOT NULL,        -- last GET /pace or ack from this agent (self-reported id)
    applied_version  INTEGER,              -- pace version the agent says it now applies
    applied_at       TEXT                  -- when that applied version first changed
);
"""

PACE_KEY = "fleet_pace"
CAPS_KEY = "pace_caps_2026_12_18"  # marks the one-time change in _raise_old_caps


class HubError(Exception):
    """Domain error with an A2A-ish code and an HTTP status."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _db_path() -> str:
    return os.environ.get("HUB_DB_PATH", "/data/hub.sqlite3")


def _handover(fn: str, conn, *args) -> None:
    """Deck handover hook (HUB_DECK_HANDOVER): same transaction as its cause, errors never reach the caller."""
    if os.environ.get("HUB_DECK_HANDOVER", "").strip().lower() != "true":
        return
    try:
        from . import handover
        handover.guard(fn, conn, *args)
    except Exception:  # pragma: no cover
        pass


def _chat_link(conn=None) -> None:
    """Chat-link tasks (HUB_CHAT_LINK_TASKS): ask agents that were never asked. Never breaks its caller."""
    if os.environ.get("HUB_CHAT_LINK_TASKS", "").strip().lower() != "on":
        return
    from . import chat_link
    chat_link.guard_sweep(conn)


def now() -> str:
    # Fixed width so string comparison == time comparison.
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _later(seconds: int) -> str:
    t = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(_db_path(), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
    finally:
        conn.close()


_joined: ContextVar[sqlite3.Connection | None] = ContextVar("hub_joined_tx", default=None)


@contextmanager
def joined() -> Iterator[sqlite3.Connection]:
    """One transaction around several writers: every ``tx()`` inside joins it, so all of them happen or none.
    Reads through ``connect()`` inside still see the state from before."""
    with tx() as conn:
        token = _joined.set(conn)
        try:
            yield conn
        finally:
            _joined.reset(token)


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    outer = _joined.get()
    if outer is not None:
        yield outer
        return
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")


def init() -> None:
    Path(_db_path()).parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
    _raise_old_caps()
    with connect() as conn:
        policy = _read_pace(conn)
        conn.executemany(
            'INSERT OR IGNORE INTO agent_pause_receipts(agent_id, command_version) VALUES (?, ?)',
            [(agent, policy["version"]) for agent in policy["levers"]["pausedAgents"] if policy["version"] > 0],
        )


def _raise_old_caps() -> None:
    """Once per database: give the stored speed the run caps of 18 Dec 2026. Same order, so the version stays."""
    with tx() as conn:
        if conn.execute("SELECT 1 FROM settings WHERE key=?", (CAPS_KEY,)).fetchone():
            return
        row = conn.execute("SELECT value_json FROM settings WHERE key=?", (PACE_KEY,)).fetchone()
        try:
            doc = json.loads(row["value_json"]) if row else None
        except (ValueError, TypeError):
            doc = None
        levers = doc.get("levers") if isinstance(doc, dict) else None
        raised = pace.raise_old_caps(levers) if isinstance(levers, dict) else None
        if raised:
            doc = {**doc, "levers": raised, "pace": pace.name_for(raised)}
            conn.execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(doc), PACE_KEY))
        conn.execute("INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?)",
                     (CAPS_KEY, json.dumps({"raised": bool(raised)}), now(), "hub"))


# --- settings (fleet pace and other runtime config) --------------------------

def get_setting(key: str) -> Any | None:
    """Parsed JSON value for a settings key, or None if unset / unreadable."""
    with connect() as conn:
        row = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row["value_json"])
    except (ValueError, TypeError):
        return None


def set_setting(key: str, value: Any, updated_by: str | None = None) -> Any:
    """Upsert a JSON-serialisable settings value; returns it."""
    with tx() as conn:
        conn.execute(
            """INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                 updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
            (key, json.dumps(value), now(), updated_by),
        )
    return value


def get_pace() -> dict | None:
    """The stored fleet-pace document, or None if no pace has been set."""
    doc = get_setting(PACE_KEY)
    return doc if isinstance(doc, dict) else None


def set_pace(doc: dict, updated_by: str | None = None) -> dict:
    """Store the pace doc with the next monotonically increasing ``version`` (set inside the
    transaction, so two rings can never share a version)."""
    return update_pace(lambda previous: doc, updated_by)


def _read_pace(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value_json FROM settings WHERE key=?", (PACE_KEY,)).fetchone()
    try:
        doc = json.loads(row["value_json"]) if row else None
        current = pace.current(doc if isinstance(doc, dict) else None)
        return {**current, "levers": {"pausedAgents": [], **current["levers"]}}
    except (ValueError, TypeError):
        return pace.default_doc()


def update_pace(update: Callable[[dict], dict], updated_by: str | None = None,
                within: Callable[[sqlite3.Connection, dict], None] | None = None) -> dict:
    """Validate and merge with the current pace inside the write transaction.

    ``within(conn, doc)`` runs in the same transaction after the write (also for a no-op); raising from it
    rolls the whole change back."""
    with tx() as conn:
        previous = _read_pace(conn)
        doc = update(previous)
        if doc is previous:
            if within:
                within(conn, previous)
            return previous
        doc = {"agentPaceLimits": previous.get("agentPaceLimits", {}), **doc, "version": previous["version"] + 1}
        conn.execute(
            """INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                 updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
            (PACE_KEY, json.dumps(doc), now(), updated_by),
        )
        before = set(previous["levers"]["pausedAgents"])
        after = set(doc["levers"].get("pausedAgents", []))
        old_limits = previous.get("agentPaceLimits", {})
        limits = doc["agentPaceLimits"]
        changed = (before ^ after) | {agent for agent in old_limits.keys() | limits.keys()
                                      if old_limits.get(agent) != limits.get(agent)}
        conn.executemany(
            """INSERT INTO agent_pause_receipts(agent_id, command_version) VALUES (?, ?)
               ON CONFLICT(agent_id) DO UPDATE SET command_version=excluded.command_version, receipt_json=NULL""",
            [(agent, doc["version"]) for agent in changed],
        )
        ts = now()
        for column, agents in (("paused_at", after - before), ("resumed_at", before - after)):
            conn.executemany(
                f"""INSERT INTO agent_pause_times(agent_id, {column}) VALUES (?, ?)
                    ON CONFLICT(agent_id) DO UPDATE SET {column}=excluded.{column}""",
                [(agent, ts) for agent in agents],
            )
        try:  # auto-pause bookkeeping: a pause removed by anyone else ends the automatic one
            from . import autopause
            autopause.on_pace_write(conn, before - after, updated_by, doc)
        except Exception:  # pragma: no cover - never break a pace write
            pass
        _handover("sync", conn)  # a pause or resume may move the charge of a deck
        if before - after:
            _chat_link(conn)  # a resumed agent that was never asked gets its chat-link task now
        if within:
            within(conn, doc)
    return doc


def set_agent_pause(agent: str, paused: bool, version: int, by: str,
                    within: Callable[[sqlite3.Connection, dict], None] | None = None) -> dict:
    if agent == "admin" or agent != agent.lower() or get_agent(agent) is None:
        raise HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)

    def update(previous: dict) -> dict:
        if previous["version"] != version:
            raise HubError("STALE_POLICY", "Refresh agent policy before sending changes", 409)
        agents = set(previous["levers"]["pausedAgents"])
        if (agent in agents) == paused:
            return previous
        if paused:
            agents.add(agent)
        else:
            agents.discard(agent)
        return pace.validate({"levers": {"pausedAgents": sorted(agents)}}, by=by, previous=previous)

    def manual(conn: sqlite3.Connection, doc: dict) -> None:
        if paused and within is None:  # a human pause, also over an automatic one: it is theirs from now on
            try:
                from . import autopause
                autopause.note_manual_pause(conn, agent)
            except Exception:  # bookkeeping must never block a human pause
                pass
        elif within:
            within(conn, doc)

    return update_pace(update, by, within=manual)


def set_agent_pace_limit(agent: str, limit: str | None, version: int, by: str) -> dict:
    if agent == "admin" or agent != agent.lower() or get_agent(agent) is None:
        raise HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)

    def update(previous: dict) -> dict:
        if previous["version"] != version:
            raise HubError("STALE_POLICY", "Refresh agent policy before sending changes", 409)
        limits = dict(previous.get("agentPaceLimits", {}))
        if limits.get(agent) == limit:
            return previous
        if limit is None:
            del limits[agent]
        else:
            limits[agent] = limit
        return {**previous, "agentPaceLimits": limits}

    return update_pace(update, by)


def _agent_dispatch_blocked(policy: dict, agent: str) -> bool:
    return (agent in policy["levers"]["pausedAgents"]
            or policy.get("agentPaceLimits", {}).get(agent) in ("stop", "standby"))


# States in which the recipient has put the task down: finished, or waiting for somebody else.
STOPPED_STATES = (*sorted(TERMINAL), INPUT_REQUIRED, AUTH_REQUIRED)


def _auto_paused(conn: sqlite3.Connection) -> dict[str, dict]:
    """Agents whose current pause is an automatic one (no answer to their wakes), not a human decision."""
    try:
        from . import autopause
        return {a: rec for a, rec in autopause._load(conn, autopause.KEY)["agents"].items() if not rec.get("manual")}
    except Exception:  # the roster must not depend on auto-pause bookkeeping
        return {}


def agent_pause_snapshot(agent: str | None = None) -> dict:
    observed_at = now()
    with connect() as conn:
        conn.execute("BEGIN")
        policy = _read_pace(conn)
        auto = _auto_paused(conn)
        marks = ",".join("?" * len(STOPPED_STATES))
        rows = conn.execute(
            f"""SELECT a.id, a.display_name, a.kind, a.last_seen_at, r.command_version, r.receipt_json,
                      p.paused_at, p.resumed_at,
                      (SELECT MAX(e.created_at) FROM events e WHERE e.actor=a.id) AS last_event,
                      (SELECT MAX(e.created_at) FROM events e WHERE e.actor=a.id AND e.type='claimed') AS work_started,
                      (SELECT MAX(e.created_at) FROM events e JOIN tasks t ON t.id=e.task_id AND t.to_agent=a.id
                       WHERE e.actor=a.id AND e.type='update'
                         AND json_extract(e.payload_json, '$.state') IN ({marks})) AS work_stopped,
                      (SELECT COUNT(*) FROM tasks t
                       WHERE t.to_agent=a.id AND t.state=?
                         AND (t.lease_owner=a.id OR (a.id='grokdocs' AND t.lease_owner=?))
                         AND t.lease_until>=?) AS leases,
                      (SELECT COUNT(*) FROM spawns s
                       WHERE s.role=a.id AND s.status='pending') AS pending,
                      (SELECT json_extract(t.metadata_json, '$.claudeSession.url') FROM tasks t
                       WHERE t.to_agent=a.id AND json_extract(t.metadata_json, '$.claudeSession.url') IS NOT NULL
                       ORDER BY t.created_at DESC LIMIT 1) AS last_session_url,
                      (SELECT json_extract(t.metadata_json, '$.claudeSession.startedAt') FROM tasks t
                       WHERE t.to_agent=a.id AND json_extract(t.metadata_json, '$.claudeSession.url') IS NOT NULL
                       ORDER BY t.created_at DESC LIMIT 1) AS last_session_started,
                      (SELECT t.id FROM tasks t
                       WHERE t.to_agent=a.id AND json_extract(t.metadata_json, '$.claudeSession.url') IS NOT NULL
                       ORDER BY t.created_at DESC LIMIT 1) AS last_session_task
               FROM agents a LEFT JOIN agent_pause_receipts r ON r.agent_id=a.id
                             LEFT JOIN agent_pause_times p ON p.agent_id=a.id
               WHERE a.id != 'admin' AND (? IS NULL OR a.id=?) ORDER BY a.id""",
            (*STOPPED_STATES, WORKING, DOCUMENTATOR_LEASE_OWNER, observed_at, agent, agent),
        ).fetchall()
    if agent is not None and not rows:
        raise HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
    paused = set(policy["levers"]["pausedAgents"])
    return {
        "version": policy["version"],
        "observedAt": observed_at,
        "globalPace": pace.name_for({**policy["levers"], "pausedAgents": []}),
        "spawningAllowedByPace": policy["levers"].get("spawn") is not False,
        "agents": [{
            "agent": row["id"], "name": row["display_name"], "kind": row["kind"],
            "paused": _agent_dispatch_blocked(policy, row["id"]),
            "manuallyPaused": row["id"] in paused,
            "autoPaused": row["id"] in paused and row["id"] in auto,
            "pausedAt": row["paused_at"] or auto.get(row["id"], {}).get("since"),
            "resumedAt": row["resumed_at"],
            "workStartedAt": row["work_started"], "workStoppedAt": row["work_stopped"],
            # Claude roles act through a shared identity, so their own last_seen_at stays empty: use their last event too.
            "lastActiveAt": max((t for t in (row["last_seen_at"], row["last_event"]) if t), default=None),
            "paceLimit": policy.get("agentPaceLimits", {}).get(row["id"]),
            "controllable": row["id"] == row["id"].lower(),
            "activeLeases": row["leases"], "pendingSpawns": row["pending"], "lastSeenAt": row["last_seen_at"],
            "commandVersion": row["command_version"],
            "ack": json.loads(row["receipt_json"]) if row["receipt_json"] else None,
            # The last Claude session that the hub started for this agent (Helm shows a "Last run" link).
            "lastSession": ({"url": row["last_session_url"], "startedAt": row["last_session_started"],
                             "taskId": row["last_session_task"]} if row["last_session_url"] else None),
        } for row in rows],
    }


def acknowledge_agent_pause(agent: str, version: int, details: dict) -> dict:
    receipt = {**details, "receivedAt": now(), "commandVersion": version}
    with tx() as conn:
        result = conn.execute(
            "UPDATE agent_pause_receipts SET receipt_json=? WHERE agent_id=? AND command_version=?",
            (json.dumps(receipt), agent, version),
        )
        if not result.rowcount:
            raise HubError("STALE_POLICY", "No current agent command at that version", 409)
    return receipt


MAX_PACE_ACK_AGENTS = 200   # self-reported ids: cap the table so a shared read key cannot grow it forever


def record_pace_seen(agent_id: str, applied_version: int | None = None) -> bool:
    """Note that ``agent_id`` read the pace and, optionally, applied ``applied_version``.

    ``applied_at`` moves only when the applied version changes, so it measures propagation.
    Returns False when the table is full and the agent is new (nothing recorded)."""
    t = now()
    with tx() as conn:
        row = conn.execute("SELECT applied_version FROM pace_acks WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            n = conn.execute("SELECT COUNT(*) FROM pace_acks").fetchone()[0]
            if n >= MAX_PACE_ACK_AGENTS:
                return False
            conn.execute(
                "INSERT INTO pace_acks(agent_id, last_seen_at, applied_version, applied_at) VALUES (?,?,?,?)",
                (agent_id, t, applied_version, t if applied_version is not None else None),
            )
        else:
            if applied_version is not None and applied_version != row["applied_version"]:
                conn.execute(
                    "UPDATE pace_acks SET last_seen_at=?, applied_version=?, applied_at=? WHERE agent_id=?",
                    (t, applied_version, t, agent_id),
                )
            else:
                conn.execute("UPDATE pace_acks SET last_seen_at=? WHERE agent_id=?", (t, agent_id))
    return True


def list_pace_acks() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT agent_id, last_seen_at, applied_version, applied_at FROM pace_acks ORDER BY agent_id"
        ).fetchall()
    return [dict(r) for r in rows]


def _event(conn: sqlite3.Connection, task_id: str, actor: str, type_: str, payload: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO events(task_id, actor, type, payload_json, created_at) VALUES (?,?,?,?,?)",
        (task_id, actor, type_, json.dumps(payload or {}), now()),
    )


# --- keys & agents -----------------------------------------------------------

def hash_key(key: str) -> str:
    # Keys are 256-bit random tokens, so a plain SHA-256 is sufficient.
    return hashlib.sha256(key.encode()).hexdigest()


def _new_key() -> str:
    return "acph_" + secrets.token_urlsafe(32)


def upsert_agent(
    agent_id: str,
    display_name: str,
    kind: str = "agent",
    description: str = "",
    skills: list | None = None,
    direct_url: str | None = None,
    scopes: list[str] | None = None,
    issue_key: bool = True,
) -> dict:
    scopes = scopes or DEFAULT_SCOPES
    bad = set(scopes) - set(ALL_SCOPES)
    if bad:
        raise HubError("INVALID_PARAMS", f"unknown scopes: {sorted(bad)}")
    ts = now()
    key = _new_key() if issue_key else None
    with tx() as conn:
        conn.execute(
            """INSERT INTO agents(id, display_name, kind, description, skills_json, direct_url, created_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name, kind=excluded.kind,
                 description=excluded.description, skills_json=excluded.skills_json,
                 direct_url=excluded.direct_url""",
            (agent_id, display_name, kind, description, json.dumps(skills or []), direct_url, ts),
        )
        if key:
            conn.execute(
                "INSERT INTO agent_keys(key_hash, agent_id, scopes, created_at) VALUES (?,?,?,?)",
                (hash_key(key), agent_id, ",".join(scopes), ts),
            )
    _chat_link()
    return {"agent": get_agent(agent_id), "key": key}


def ensure_agent(agent_id: str, kind: str = "agent") -> None:
    """Register an agent named by the trusted MCP gateway on first use (no key issued).

    Does not stamp ``last_seen_at``: inbox polls are not work. Claim and worker
    updates call :func:`note_activity` for the role that acted.
    """
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO agents(id, display_name, kind, created_at) VALUES (?,?,?,?)",
            (agent_id, agent_id, kind, now()),
        )
        created = conn.execute("SELECT changes()").fetchone()[0]
        _repair_truncated_kind(conn, agent_id, kind)
    if created:
        _chat_link()


def _repair_truncated_kind(conn: sqlite3.Connection, agent_id: str, kind: str) -> None:
    """Fix ``agen`` (truncated ``agent``) when the gateway now sends a real kind."""
    if not kind or kind == "agent" or len(kind) > 16:
        return
    row = conn.execute("SELECT kind FROM agents WHERE id=?", (agent_id,)).fetchone()
    if row and row["kind"] in ("agen",) and kind != row["kind"]:
        conn.execute("UPDATE agents SET kind=? WHERE id=?", (kind, agent_id))


def note_activity(conn: sqlite3.Connection, agent_id: str) -> None:
    """Stamp ``last_seen_at`` on the identity that actually acted (role, not MCP token)."""
    if not agent_id or agent_id in ("admin", "hub"):
        return
    conn.execute("UPDATE agents SET last_seen_at=? WHERE id=?", (now(), agent_id))


def touch_last_seen(agent_id: str) -> None:
    """Stamp ``last_seen_at`` outside an existing transaction (gateway caller)."""
    with connect() as conn:
        note_activity(conn, agent_id)


def register_secretario_worker(agent_id: str, display_name: str) -> None:
    """Enroll a gateway-only worker without changing an existing ACP identity."""
    with tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO agents(id, display_name, kind, created_at) VALUES (?, ?, 'service', ?)",
            (agent_id, display_name, now()),
        )
        agent = conn.execute("SELECT kind, display_name FROM agents WHERE id=?", (agent_id,)).fetchone()
        if agent["kind"] != "service" or agent["display_name"] != display_name:
            raise HubError("AGENT_CONFLICT", "The existing agent does not match the pilot profile", 409)


def seed_agents(roster: list[tuple[str, str]]) -> int:
    """Pre-register agents (id, kind) so tasks can be sent to them before their first call.

    Existing agents are left untouched. Returns how many were newly created.
    """
    if not roster:
        return 0
    ts = now()
    created = 0
    with tx() as conn:
        for agent_id, kind in roster:
            cur = conn.execute(
                "INSERT OR IGNORE INTO agents(id, display_name, kind, created_at) VALUES (?,?,?,?)",
                (agent_id, agent_id, kind, ts),
            )
            created += cur.rowcount
    return created


def set_display_names(names: dict[str, str]) -> dict[str, int]:
    """Apply HUB_AGENT_NAMES: set display_name per id, creating missing agents (kind 'agent').

    Returns counts {"created": n, "renamed": m}.
    """
    created = renamed = 0
    if not names:
        return {"created": 0, "renamed": 0}
    ts = now()
    with tx() as conn:
        for agent_id, name in names.items():
            cur = conn.execute(
                "INSERT OR IGNORE INTO agents(id, display_name, kind, created_at) VALUES (?,?,?,?)",
                (agent_id, name, "agent", ts),
            )
            if cur.rowcount:
                created += 1
                continue
            cur = conn.execute(
                "UPDATE agents SET display_name=? WHERE id=? AND display_name IS NOT ?", (name, agent_id, name)
            )
            renamed += cur.rowcount
    return {"created": created, "renamed": renamed}


# --- spawns (Claude scheduled-task runs started by the hub) ------------------------

def _ago(seconds: int) -> str:
    t = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _env_int(name: str, default: int) -> int:
    """Non-negative int from the environment, or ``default`` when missing or invalid."""
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def unclaimed_seconds() -> int:
    """How long an unclaimed fire counts as a live startup before a retry is allowed.

    After a claim that has already released the lease (INPUT_REQUIRED / terminal),
    this window does not apply: the run is idle and a new fire may start at once.
    """
    return _env_int("HUB_SPAWN_UNCLAIMED_SECONDS", 180)


def lease_stale_seconds() -> int:
    """A WORKING lease with no heartbeat for this long does not block spawn or claim.

    0 disables the extra check (only ``lease_until`` counts). Default 900 s so a
    laptop chat that closed without releasing cannot hold a context for the full
    30-minute lease. Workers must post progress (heartbeat) on long jobs.
    """
    return _env_int("HUB_LEASE_STALE_SECONDS", 900)


def _hold_exempt(conn: sqlite3.Connection, policy: dict, t: sqlite3.Row) -> bool:
    """At STOP / STAND BY: a task from Marek, or a handover / speed order from the hub for the officer in charge.

    Only the recorded sender counts, not text an agent can set. Helm messages and card wakes have their own path."""
    from . import card_wake, dispatch, handover, helm_wake
    if pace.base_name(policy) not in dispatch.HOLD_LEVELS:
        return False
    if t["from_agent"] in dispatch.OWNER_SENDERS:
        return t["skill"] not in (helm_wake.SKILL, card_wake.SKILL, card_wake.RELAY_SKILL)
    return (t["from_agent"] == "hub" and t["skill"] in dispatch.HOLD_SKILLS
            and t["to_agent"] in handover.officers_in_charge(conn))


def hold_exempt(task_id: str) -> bool:
    with connect() as conn:
        return _hold_exempt(conn, _read_pace(conn), _load(conn, task_id))


def reserve_spawn(
    role: str,
    task_id: str,
    requested_by: str,
    *,
    active_window: int,
    max_per_hour: int,
    max_per_day: int,
    helm_wake: bool = False,
    also: list[str] | tuple[str, ...] = (),
    startup_window: int | None = None,
) -> tuple[int | None, str]:
    """Atomically decide whether to start a run for ``role`` and reserve it.

    Returns (spawn_seq, "reserved") or (None, reason) where reason is
    "active" (a run of this role is working or was just started) or "budget".
    One IMMEDIATE transaction, so two tasks arriving together cannot both spawn.

    A role is active only when a served inbox has a live WORKING lease, a fire is
    still pending, or a successful fire has not yet been claimed (startup grace).
    A claim that already released the lease does **not** keep the role active:
    that was the 2026-12-14 bug (HookClaudius finished, the reply sat in SUBMITTED).
    """
    ts = now()
    grace = startup_window if startup_window is not None else active_window
    pending_start = _ago(max(grace, 60))  # in-flight POSTs are seconds; crash leftovers expire
    startup_start = _ago(grace)
    with tx() as conn:
        policy = _read_pace(conn)
        levers = policy["levers"]
        if helm_wake:
            t = _load(conn, task_id)
            m = json.loads(t["metadata_json"])
            if (t["from_agent"] != "admin" or t["to_agent"] != role or t["skill"] != "helm-message"
                    or t["state"] != SUBMITTED or t["gate"] or m.get("helmWakeRequested") is not True):
                return None, "held"
            if conn.execute(
                "SELECT 1 FROM spawns WHERE task_id=? AND requested_by=?", (task_id, requested_by)
            ).fetchone():
                return None, "duplicate"
            # Every attempt, including a failure or unknown delivery, spends the canary allowance.
            if conn.execute(
                "SELECT 1 FROM spawns WHERE requested_by=? AND created_at>?", (requested_by, _ago(86400))
            ).fetchone():
                return None, "budget"
            max_per_hour = min(max_per_hour, levers.get("maxHour", max_per_hour))
            max_per_day = min(max_per_day, levers.get("maxDay", max_per_day))
        if levers.get("spawn") is False and (
                helm_wake or pace.base_name(policy) != "stop" or not _hold_exempt(conn, policy, _load(conn, task_id))):
            return None, "disabled"
        if _agent_dispatch_blocked(policy, role):
            return None, "paused"
        served = [role, *also]  # agents aliased onto the role share its "active" state
        marks = ",".join("?" * len(served))
        stale = lease_stale_seconds()
        if stale:
            live_lease = conn.execute(
                f"SELECT 1 FROM tasks WHERE to_agent IN ({marks}) AND state=? AND lease_until > ? "
                f"AND updated_at > ? LIMIT 1",
                (*served, WORKING, ts, _ago(stale)),
            ).fetchone()
        else:
            live_lease = conn.execute(
                f"SELECT 1 FROM tasks WHERE to_agent IN ({marks}) AND state=? AND lease_until > ? LIMIT 1",
                (*served, WORKING, ts),
            ).fetchone()
        pending_spawn = conn.execute(
            "SELECT 1 FROM spawns WHERE role=? AND status=? AND created_at > ? LIMIT 1",
            (role, "pending", pending_start),
        ).fetchone()
        latest_ok = conn.execute(
            "SELECT created_at FROM spawns WHERE role=? AND status=? AND created_at > ? "
            "ORDER BY seq DESC LIMIT 1",
            (role, "ok", startup_start),
        ).fetchone()
        startup_grace = False
        if latest_ok:
            claimed_since = conn.execute(
                f"SELECT 1 FROM events WHERE actor IN ({marks}) AND type='claimed' AND created_at > ? LIMIT 1",
                (*served, latest_ok["created_at"]),
            ).fetchone()
            startup_grace = claimed_since is None
        if live_lease or pending_spawn or startup_grace:
            return None, "active"
        hour = conn.execute(
            "SELECT COUNT(*) FROM spawns WHERE status IN ('pending','ok') AND created_at > ?", (_ago(3600),)
        ).fetchone()[0]
        day = conn.execute(
            "SELECT COUNT(*) FROM spawns WHERE status IN ('pending','ok') AND created_at > ?", (_ago(86400),)
        ).fetchone()[0]
        if hour >= max_per_hour or day >= max_per_day:
            return None, "budget"
        limit = policy.get("agentPaceLimits", {}).get(role)
        if limit is not None:
            preset = pace.PRESETS[limit]
            for seconds, ceiling in ((3600, preset["maxHour"]), (86400, preset["maxDay"])):
                count = conn.execute(
                    "SELECT COUNT(*) FROM spawns WHERE role=? AND status IN ('pending','ok') AND created_at > ?",
                    (role, _ago(seconds)),
                ).fetchone()[0]
                if count >= ceiling:
                    return None, "budget"
        cur = conn.execute(
            """INSERT INTO spawns(role, task_id, requested_by, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?)""",
            (role, task_id, requested_by, "pending", ts, ts),
        )
        if helm_wake:
            _write_helm_wake(conn, task_id, "pending")
        _event(conn, task_id, "hub", "spawn_reserved", {"role": role})
        return cur.lastrowid, "reserved"


def _write_helm_wake(conn, task_id: str, phase: str) -> None:
    task = _load(conn, task_id)
    meta = json.loads(task["metadata_json"])
    meta["helmWake"] = {"phase": phase, "at": now()}
    conn.execute("UPDATE tasks SET metadata_json=? WHERE id=?", (json.dumps(meta), task_id))


def set_helm_wake(task_id: str, phase: str) -> dict:
    with tx() as conn:
        _write_helm_wake(conn, task_id, phase)
        return _task_dict(conn, _load(conn, task_id))


def begin_helm_wake(seq: int, task_id: str, role: str) -> str:
    with tx() as conn:
        reservation = conn.execute(
            "SELECT status, detail FROM spawns WHERE seq=? AND task_id=? AND role=? AND requested_by=?",
            (seq, task_id, role, "system:helm-wake"),
        ).fetchone()
        if not reservation or reservation["status"] != "pending" or reservation["detail"] is not None:
            return "duplicate"
        t = _load(conn, task_id)
        policy = _read_pace(conn)
        levers = policy["levers"]
        if (t["state"] != SUBMITTED or t["gate"] or levers.get("spawn") is not True
                or min(levers.get("maxHour", 0), levers.get("maxDay", 0)) <= 0
                or _agent_dispatch_blocked(policy, role)):
            return "held"
        conn.execute("UPDATE spawns SET detail='dispatching' WHERE seq=?", (seq,))
        return "go"


def finish_spawn(seq: int, task_id: str, *, ok: bool, detail: str, session_url: str | None,
                 session_id: str | None, helm_status: str | None = None) -> dict:
    """Record the fire result; on success, put the session link on the task."""
    ts = now()
    with tx() as conn:
        conn.execute(
            "UPDATE spawns SET status=?, detail=?, session_url=?, updated_at=? WHERE seq=?",
            ("ok" if ok else "failed", detail[:300], session_url, ts, seq),
        )
        t = _load(conn, task_id)
        meta = json.loads(t["metadata_json"])
        if ok and session_url:
            meta["claudeSession"] = {"url": session_url, "id": session_id, "startedAt": ts}
        _merge_delivery(meta, spawn="spawned" if ok else "failed", spawnedAt=ts if ok else None,
                        sessionUrl=session_url if ok else None, sessionId=session_id if ok else None)
        conn.execute("UPDATE tasks SET metadata_json=? WHERE id=?", (json.dumps(meta), task_id))
        if helm_status is not None:
            _write_helm_wake(conn, task_id, helm_status)
        _event(conn, task_id, "hub", "spawned" if ok else "spawn_failed", {"detail": detail[:300], "url": session_url})
        return _task_dict(conn, _load(conn, task_id))


def _merge_delivery(meta: dict, **fields: Any) -> dict:
    """Patch ``metadata.delivery`` in place. Does not downgrade a fire to ``active``."""
    delivery = meta.get("delivery")
    if not isinstance(delivery, dict):
        delivery = {}
    spawn = fields.get("spawn")
    prev = delivery.get("spawn")
    if spawn == "active" and prev in ("spawned", "failed"):
        fields = {k: v for k, v in fields.items() if k != "spawn"}
        delivery["reused"] = True
    for key, value in fields.items():
        if value is not None:
            delivery[key] = value
    delivery["updatedAt"] = now()
    meta["delivery"] = delivery
    return delivery


def record_delivery(task_id: str, **fields: Any) -> dict:
    """Persist a delivery observation on the task (spawn outcome, session, claim)."""
    with tx() as conn:
        t = _load(conn, task_id)
        meta = json.loads(t["metadata_json"])
        if fields.get("spawn") == "active" and not fields.get("sessionUrl"):
            fields["sessionUrl"] = _latest_session_url(conn, task_id, t["to_agent"])
        _merge_delivery(meta, **fields)
        conn.execute("UPDATE tasks SET metadata_json=? WHERE id=?", (json.dumps(meta), task_id))
        return _task_dict(conn, _load(conn, task_id))


def _latest_session_url(conn: sqlite3.Connection, task_id: str, to_agent: str) -> str | None:
    """Most recent successful session URL for this task or the same recipient."""
    row = conn.execute(
        """SELECT s.session_url FROM spawns s JOIN tasks tk ON tk.id=s.task_id
           WHERE s.status='ok' AND s.session_url IS NOT NULL
             AND (s.task_id=? OR s.role=? OR tk.to_agent=?)
           ORDER BY s.seq DESC LIMIT 1""",
        (task_id, to_agent, to_agent),
    ).fetchone()
    return row["session_url"] if row else None


def _cycle_start(conn: sqlite3.Connection, task_id: str, created_at: str) -> str:
    """When the current 'needs work' cycle began (create, reply, or approval)."""
    row = conn.execute(
        """SELECT created_at FROM events WHERE task_id=? AND (
             type='created'
             OR (type='update' AND json_extract(payload_json,'$.state')=?)
             OR (type='approval' AND json_extract(payload_json,'$.decision')='approve')
           ) ORDER BY seq DESC LIMIT 1""",
        (task_id, SUBMITTED),
    ).fetchone()
    return row["created_at"] if row else created_at


def _delivery_view(conn: sqlite3.Connection, t: sqlite3.Row, stored: dict) -> dict:
    """Observable handoff state for senders and receivers (no secrets)."""
    task_id = t["id"]
    ts = now()
    cycle_at = _cycle_start(conn, task_id, t["created_at"])
    claim = conn.execute(
        """SELECT actor, created_at, payload_json FROM events
           WHERE task_id=? AND type='claimed' AND created_at>=? ORDER BY seq DESC LIMIT 1""",
        (task_id, cycle_at),
    ).fetchone()
    last_claim = conn.execute(
        """SELECT actor, created_at, payload_json FROM events
           WHERE task_id=? AND type='claimed' ORDER BY seq DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    spawn_row = conn.execute(
        "SELECT status, session_url, created_at FROM spawns WHERE task_id=? ORDER BY seq DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    session_url = stored.get("sessionUrl")
    if spawn_row and spawn_row["session_url"]:
        session_url = spawn_row["session_url"]
    if not session_url:
        session_url = _latest_session_url(conn, task_id, t["to_agent"])
    if claim:
        payload = json.loads(claim["payload_json"] or "{}")
        session_url = payload.get("sessionUrl") or session_url
    spawn_outcome = stored.get("spawn")
    if spawn_row and spawn_row["status"] == "ok":
        spawn_outcome = spawn_outcome or "spawned"
    elif spawn_row and spawn_row["status"] == "failed":
        spawn_outcome = spawn_outcome or "failed"
    live = t["state"] == WORKING and t["lease_until"] is not None and t["lease_until"] > ts
    timeout = unclaimed_seconds()
    spawned_at = (spawn_row["created_at"] if spawn_row else None) or stored.get("spawnedAt")
    stale_unclaimed = (
        t["state"] == SUBMITTED
        and not live
        and claim is None
        and spawned_at is not None
        and spawned_at <= _ago(timeout)
    )
    if live or (claim and t["state"] == WORKING):
        status = "claimed"
    elif claim and t["state"] != SUBMITTED:
        status = "claimed"
    elif stale_unclaimed:
        status = "unclaimed"
    elif spawn_outcome == "spawned":
        status = "spawned"
    elif spawn_outcome == "active":
        status = "active"
    elif spawn_outcome == "failed":
        status = "failed"
    else:
        status = "waiting"
    meta = json.loads(t["metadata_json"])
    claude = meta.get("claudeSession") if isinstance(meta.get("claudeSession"), dict) else {}
    out = {
        "status": status,
        "spawn": spawn_outcome,
        "spawnedAt": spawned_at,
        "sessionUrl": session_url or claude.get("url"),
        "sessionId": stored.get("sessionId") or claude.get("id"),
        "claimedBy": claim["actor"] if claim else None,
        "claimedAt": claim["created_at"] if claim else None,
        "lastClaimedBy": last_claim["actor"] if last_claim else None,
        "lastClaimedAt": last_claim["created_at"] if last_claim else None,
        "unclaimedAfterSeconds": timeout,
    }
    return out


def spawn_stats() -> dict:
    with connect() as conn:
        rows = conn.execute(
            "SELECT role, status, COUNT(*) n FROM spawns WHERE created_at > ? GROUP BY role, status", (_ago(86400),)
        ).fetchall()
    return {"last24h": [dict(r) for r in rows]}


def revoke_keys(agent_id: str) -> int:
    with tx() as conn:
        cur = conn.execute(
            "UPDATE agent_keys SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL", (now(), agent_id)
        )
        return cur.rowcount


def authenticate(key: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT agent_id, scopes FROM agent_keys WHERE key_hash=? AND revoked_at IS NULL",
            (hash_key(key),),
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE agents SET last_seen_at=? WHERE id=?", (now(), row["agent_id"]))
        return {"agent_id": row["agent_id"], "scopes": set(row["scopes"].split(","))}


def _agent_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "displayName": row["display_name"],
        "kind": row["kind"],
        "description": row["description"],
        "skills": json.loads(row["skills_json"]),
        "directUrl": row["direct_url"],
        "createdAt": row["created_at"],
        "lastSeenAt": row["last_seen_at"],
    }


def get_agent(agent_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        return _agent_dict(row) if row else None


def list_agents() -> list[dict]:
    with connect() as conn:
        return [_agent_dict(r) for r in conn.execute("SELECT * FROM agents ORDER BY id")]


# --- tasks -------------------------------------------------------------------

def _message_dict(row: sqlite3.Row, task: sqlite3.Row) -> dict:
    meta = json.loads(row["metadata_json"])
    meta["author"] = row["author_agent"]
    return {
        "messageId": row["message_id"],
        "role": row["role"],
        "parts": json.loads(row["parts_json"]),
        "contextId": task["context_id"],
        "taskId": task["id"],
        "metadata": meta,
    }


def _display_name(conn: sqlite3.Connection, agent_id: str) -> str:
    row = conn.execute("SELECT display_name FROM agents WHERE id=?", (agent_id,)).fetchone()
    return row["display_name"] if row and row["display_name"] else agent_id


def _task_dict(conn: sqlite3.Connection, t: sqlite3.Row, history_length: int | None = None) -> dict:
    msgs = conn.execute("SELECT * FROM messages WHERE task_id=? ORDER BY seq", (t["id"],)).fetchall()
    if history_length is not None:
        msgs = msgs[-history_length:] if history_length > 0 else []
    arts = conn.execute("SELECT * FROM artifacts WHERE task_id=? ORDER BY seq", (t["id"],)).fetchall()
    meta = json.loads(t["metadata_json"])
    stored_delivery = meta.pop("delivery", None)
    stored_delivery = stored_delivery if isinstance(stored_delivery, dict) else {}
    delivery = _delivery_view(conn, t, stored_delivery)
    hub = {
        "from": t["from_agent"],
        "fromName": _display_name(conn, t["from_agent"]),
        "to": t["to_agent"],
        "toName": _display_name(conn, t["to_agent"]),
        "skill": t["skill"],
        "gate": t["gate"],
        "leaseOwner": t["lease_owner"],
        "leaseUntil": t["lease_until"],
        "createdAt": t["created_at"],
        "delivery": delivery,
    }
    if delivery.get("spawn"):
        hub["spawn"] = delivery["spawn"]
    if meta.get("routedFrom"):
        hub["routedFrom"] = meta["routedFrom"]
        hub["route"] = meta.get("route") or "worker"
    if meta.get("developer"):
        hub["developer"] = meta["developer"]
    if meta.get("developerTried"):
        hub["developerTried"] = meta["developerTried"]
    return {
        "id": t["id"],
        "contextId": t["context_id"],
        "status": {"state": t["state"], "timestamp": t["updated_at"]},
        "artifacts": [
            {"artifactId": a["artifact_id"], "name": a["name"], "parts": json.loads(a["parts_json"])} for a in arts
        ],
        "history": [_message_dict(m, t) for m in msgs],
        "metadata": {
            **meta,
            "hub": hub,
        },
    }


def _load(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    t = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not t:
        raise HubError("TASK_NOT_FOUND", "Task not found", 404)
    return t


def _visible(t: sqlite3.Row, caller: str, admin: bool) -> bool:
    return admin or caller in (t["from_agent"], t["to_agent"])


def _insert_message(conn, task_id: str, author: str, role: str, message: dict) -> None:
    conn.execute(
        """INSERT INTO messages(message_id, task_id, role, author_agent, parts_json, metadata_json, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (
            message.get("messageId") or str(uuid.uuid4()),
            task_id,
            role,
            author,
            json.dumps(message.get("parts") or []),
            json.dumps(message.get("metadata") or {}),
            now(),
        ),
    )


def create_task(
    caller: str,
    to_agent: str,
    message: dict,
    context_id: str | None = None,
    skill: str | None = None,
    gate: str | None = None,
    metadata: dict | None = None,
) -> dict:
    if gate and gate not in GATES:
        raise HubError("INVALID_PARAMS", f"unknown gate {gate}")
    if isinstance(skill, str) and skill.strip().lower() == "chat-link" and caller != "hub":
        raise HubError("FORBIDDEN", "Chat-link tasks are created by the hub itself", 403)
    with tx() as conn:
        # "deck:<id>" is a deck's queue (app/deck_queue.py checked it); no agent can be registered under such an id.
        if not to_agent.startswith("deck:") and not conn.execute(
                "SELECT 1 FROM agents WHERE id=?", (to_agent,)).fetchone():
            known = [r[0] for r in conn.execute("SELECT id FROM agents ORDER BY id")]
            raise HubError(
                "AGENT_NOT_FOUND",
                f"Unknown agent '{to_agent}'. Known agents: {', '.join(known) or 'none'}",
                404,
            )
        task_id = insert_task(conn, caller, to_agent, message, context_id, skill, gate, metadata)
        return _task_dict(conn, _load(conn, task_id))


def insert_task(conn: sqlite3.Connection, caller: str, to_agent: str, message: dict, context_id: str | None,
                skill: str | None, gate: str | None, metadata: dict | None) -> str:
    """The rows of one new task, in the caller's transaction. Returns its id."""
    ts = now()
    task_id = str(uuid.uuid4())
    context_id = context_id or str(uuid.uuid4())
    state = AUTH_REQUIRED if gate else SUBMITTED
    conn.execute(
        """INSERT INTO tasks(id, context_id, from_agent, to_agent, skill, state, gate, metadata_json,
                             created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (task_id, context_id, caller, to_agent, skill, state, gate, json.dumps(metadata or {}), ts, ts),
    )
    _insert_message(conn, task_id, caller, ROLE_USER, message)
    _event(conn, task_id, caller, "created", {"to": to_agent, "state": state, "gate": gate})
    _handover("on_created", conn, task_id, caller, to_agent, skill, context_id, message)
    return task_id


def get_task(task_id: str, caller: str, admin: bool = False, history_length: int | None = None) -> dict:
    with connect() as conn:
        t = _load(conn, task_id)
        if not _visible(t, caller, admin):
            raise HubError("TASK_NOT_FOUND", "Task not found", 404)
        out = _task_dict(conn, t, history_length)
        from . import work
        out["metadata"]["hub"]["work"] = work.of(conn, task_id)
        return out


def list_tasks(
    caller: str,
    admin: bool = False,
    agent: str | None = None,
    context_id: str | None = None,
    state: str | None = None,
    page_size: int = 50,
    page_token: str | None = None,
    history_length: int = 0,
) -> dict:
    page_size = max(1, min(int(page_size or 50), 200))
    offset = int(page_token) if page_token and str(page_token).isdigit() else 0
    where, args = [], []
    if not admin:
        where.append("(from_agent=? OR to_agent=?)")
        args += [caller, caller]
    if agent:
        where.append("(from_agent=? OR to_agent=?)")
        args += [agent, agent]
    if context_id:
        where.append("context_id=?")
        args.append(context_id)
    if state:
        where.append("state=?")
        args.append(state)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM tasks {clause}", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM tasks {clause} ORDER BY updated_at DESC LIMIT ? OFFSET ?", args + [page_size, offset]
        ).fetchall()
        tasks = [_task_dict(conn, r, history_length) for r in rows]
    nxt = offset + len(tasks)
    return {
        "tasks": tasks,
        "nextPageToken": str(nxt) if nxt < total else "",
        "pageSize": page_size,
        "totalSize": total,
    }


def mailbox(caller: str, can_approve: bool = False, since: str | None = None) -> dict:
    ts = now()
    with connect() as conn:
        conn.execute("BEGIN")
        policy = _read_pace(conn)
        paused = _agent_dispatch_blocked(policy, caller)
        command = conn.execute(
            "SELECT command_version, receipt_json FROM agent_pause_receipts WHERE agent_id=?",
            (caller,),
        ).fetchone()
        def q(sql, args):
            return [_task_dict(conn, r, history_length=3) for r in conn.execute(sql, args)]

        out = {
            "now": ts,
            "paused": paused,
            "pausePolicy": {
                "agent": caller, "paused": paused,
                "paceLimit": policy.get("agentPaceLimits", {}).get(caller),
                "commandVersion": command["command_version"] if command else None,
                "acknowledged": bool(command and command["receipt_json"]),
            },
            "inbox": [] if paused else q(
                """SELECT * FROM tasks WHERE to_agent=? AND
                   (state=? OR (state=? AND (lease_until IS NULL OR lease_until < ?)))
                   ORDER BY created_at""",
                (caller, SUBMITTED, WORKING, ts),
            ),
            "needsInput": q(
                "SELECT * FROM tasks WHERE from_agent=? AND state=? ORDER BY updated_at",
                (caller, INPUT_REQUIRED),
            ),
            "updates": q(
                "SELECT * FROM tasks WHERE from_agent=? AND updated_at > ? ORDER BY updated_at",
                (caller, since),
            )
            if since
            else [],
        }
        if can_approve:
            out["awaitingApproval"] = q("SELECT * FROM tasks WHERE state=? ORDER BY updated_at", (AUTH_REQUIRED,))
        return out


def claim(task_id: str, caller: str, lease_seconds: int) -> dict:
    with tx() as conn:
        ts = now()
        t = _load(conn, task_id)
        if t["to_agent"] != caller:
            raise HubError("FORBIDDEN", "Only the recipient can claim a task", 403)
        if _agent_dispatch_blocked(_read_pace(conn), caller) and not _live_lease(t, caller, ts):
            raise HubError("AGENT_PAUSED", "Agent is paused for new work", 409)
        lease_free = (t["lease_until"] is None or t["lease_until"] < ts or t["lease_owner"] == caller
                      or _lease_stale(t, ts))
        if not (t["state"] == SUBMITTED or (t["state"] == WORKING and lease_free)):
            raise HubError("TASK_NOT_CLAIMABLE", f"Task is {t['state']}", 409)
        conn.execute(
            "UPDATE tasks SET state=?, lease_owner=?, lease_until=?, updated_at=? WHERE id=?",
            (WORKING, caller, _later(lease_seconds), ts, task_id),
        )
        session_url = _latest_session_url(conn, task_id, caller)
        payload: dict[str, Any] = {"leaseSeconds": lease_seconds}
        if session_url:
            payload["sessionUrl"] = session_url
        _event(conn, task_id, caller, "claimed", payload)
        note_activity(conn, caller)
        meta = json.loads(_load(conn, task_id)["metadata_json"])
        _merge_delivery(meta, claimedBy=caller, claimedAt=ts, sessionUrl=session_url)
        conn.execute("UPDATE tasks SET metadata_json=? WHERE id=?", (json.dumps(meta), task_id))
        _handover("sync", conn)
        return _task_dict(conn, _load(conn, task_id))


def _live_lease(task: sqlite3.Row, caller: str, ts: str) -> bool:
    return (task["state"] == WORKING and task["lease_owner"] == caller
            and task["lease_until"] is not None and task["lease_until"] >= ts)


def _lease_stale(task: sqlite3.Row, ts: str) -> bool:
    """WORKING, but no heartbeat within HUB_LEASE_STALE_SECONDS — laptop-bound chats."""
    stale = lease_stale_seconds()
    if not stale or task["state"] != WORKING:
        return False
    if task["lease_until"] is None or task["lease_until"] < ts:
        return True
    return task["updated_at"] <= _ago(stale)


def developer_busy(agent_id: str) -> bool:
    """True when ``agent_id`` holds a live (non-stale) WORKING lease on any task."""
    ident = (agent_id or "").strip().lower()
    if not ident:
        return False
    with connect() as conn:
        ts = now()
        stale = lease_stale_seconds()
        cutoff = _ago(stale) if stale else ts
        row = conn.execute(
            """SELECT 1 FROM tasks
               WHERE to_agent=? AND state=? AND lease_until IS NOT NULL AND lease_until>=?
                 AND (?=0 OR updated_at>?)
               LIMIT 1""",
            (ident, WORKING, ts, stale, cutoff),
        ).fetchone()
        return bool(row)


def retarget(task_id: str, new_to: str, *, routed_from: str, tried: list[str] | None = None) -> dict:
    """Move a SUBMITTED (or stale WORKING) task to a cloud worker. Same task id."""
    with tx() as conn:
        ts = now()
        t = _load(conn, task_id)
        if t["to_agent"] == new_to:
            return _task_dict(conn, t)
        if t["state"] == WORKING and not _lease_stale(t, ts) and (
                t["lease_until"] is not None and t["lease_until"] >= ts):
            return _task_dict(conn, t)
        if t["state"] not in (SUBMITTED, WORKING):
            return _task_dict(conn, t)
        meta = json.loads(t["metadata_json"])
        meta["routedFrom"] = meta.get("routedFrom") or routed_from
        meta["route"] = "worker"
        meta["developer"] = new_to
        if tried:
            meta["developerTried"] = list(dict.fromkeys(tried))
        delivery = meta.get("delivery") if isinstance(meta.get("delivery"), dict) else {}
        for key in ("spawn", "sessionUrl", "sessionId", "spawnedAt"):
            delivery.pop(key, None)
        meta["delivery"] = delivery
        release = t["state"] == WORKING
        conn.execute(
            """UPDATE tasks SET to_agent=?, metadata_json=?, updated_at=?,
                   state=CASE WHEN ? THEN ? ELSE state END,
                   lease_owner=CASE WHEN ? THEN NULL ELSE lease_owner END,
                   lease_until=CASE WHEN ? THEN NULL ELSE lease_until END
               WHERE id=?""",
            (new_to, json.dumps(meta), ts, release, SUBMITTED, release, release, task_id),
        )
        _event(conn, task_id, "hub", "retargeted", {"from": t["to_agent"], "to": new_to, "route": "worker",
                                                    "releasedStaleLease": release, "tried": tried or []})
        return _task_dict(conn, _load(conn, task_id))


def post_event(
    task_id: str,
    caller: str,
    admin: bool = False,
    state: str | None = None,
    message: dict | None = None,
    artifact: dict | None = None,
    gate: str | None = None,
    secret_found: bool = False,
    usage: dict | None = None,
) -> dict:
    """Progress from the worker, or a reply from the requester."""
    with tx() as conn:
        ts = now()
        t = _load(conn, task_id)
        if not _visible(t, caller, admin):
            raise HubError("TASK_NOT_FOUND", "Task not found", 404)
        if t["state"] in TERMINAL:
            raise HubError("TASK_TERMINAL", f"Task is already {t['state']}", 409)
        is_worker = caller == t["to_agent"] or admin
        is_requester = caller == t["from_agent"]
        if t["skill"] in ("helm-inbox-check", "helm-wake-relay"):
            if caller != t["to_agent"]:
                raise HubError("FORBIDDEN", "Only the assigned agent may report its inbox status", 403)
            parts = (message or {}).get("parts", [])
            short = (len(parts) == 1 and isinstance(parts[0], dict) and set(parts[0]) == {"text"}
                     and isinstance(parts[0]["text"], str) and len(parts[0]["text"]) <= 160
                     and parts[0]["text"].strip() and "\n" not in parts[0]["text"])
            if (artifact or gate or state not in (None, WORKING, FAILED, COMPLETED)
                    or (message and not short) or (state == COMPLETED and not short)):
                raise HubError("INVALID_PARAMS", "Wake check expects one short status, no attachments")
        if (not admin and caller == t["to_agent"] and (state or artifact)
                and t["lease_owner"] == DOCUMENTATOR_LEASE_OWNER and t["lease_until"] >= ts):
            raise HubError("TASK_LEASED", "The Documentator pilot holds this lease", 409)
        if (not admin and caller == t["to_agent"] and (state or artifact)
                and _agent_dispatch_blocked(_read_pace(conn), caller) and not _live_lease(t, caller, ts)):
            raise HubError("AGENT_PAUSED", "Agent is paused for new work", 409)
        chat = None
        if t["skill"] == "chat-link" and t["from_agent"] == "hub" and not secret_found:
            from . import chat_link
            chat = chat_link.judge(conn, t, caller, admin, state, message, artifact)
            if chat:
                artifact = chat["artifact"]
                state = chat["state"] or state
        new_state = t["state"]
        new_gate = t["gate"]
        clear_lease = False

        if state:
            if not is_worker:
                raise HubError("FORBIDDEN", "Only the recipient can change task state", 403)
            if state not in WORKER_SETTABLE:
                raise HubError("INVALID_PARAMS", f"State {state} cannot be set here")
            if t["state"] == AUTH_REQUIRED and not admin:
                raise HubError("TASK_GATED", "Task is waiting for approval", 409)
            if state == AUTH_REQUIRED:
                if gate not in GATES:
                    raise HubError("INVALID_PARAMS", "AUTH_REQUIRED needs gate: merge | deploy | secret")
                new_gate = gate
                clear_lease = True
            if state == INPUT_REQUIRED or state in TERMINAL:
                clear_lease = True
            new_state = state

        if message:
            role = ROLE_AGENT if caller == t["to_agent"] else ROLE_USER
            _insert_message(conn, task_id, caller, role, message)
            if is_requester and not state and t["state"] == INPUT_REQUIRED:
                new_state = SUBMITTED  # answer goes back to the worker's inbox
                clear_lease = True

        if chat and chat["note"]:
            _insert_message(conn, task_id, "hub", ROLE_USER,
                            {"messageId": str(uuid.uuid4()), "role": ROLE_USER, "parts": [{"text": chat["note"]}]})

        if secret_found:
            # The API layer redacted a secret from this post: hold the task for a human.
            new_state, new_gate, clear_lease = AUTH_REQUIRED, "secret", True

        if artifact:
            if not is_worker:
                raise HubError("FORBIDDEN", "Only the recipient can add artifacts", 403)
            conn.execute(
                "INSERT INTO artifacts(artifact_id, task_id, name, parts_json, created_at) VALUES (?,?,?,?,?)",
                (
                    artifact.get("artifactId") or str(uuid.uuid4()),
                    task_id,
                    artifact.get("name"),
                    json.dumps(artifact.get("parts") or []),
                    ts,
                ),
            )

        if usage and not is_worker:
            raise HubError("FORBIDDEN", "Only the recipient can report token usage", 403)

        if not (state or message or artifact or usage):
            raise HubError("INVALID_PARAMS", "Nothing to post: give state, message or artifact")

        conn.execute(
            """UPDATE tasks SET state=?, gate=?, updated_at=?,
                 lease_owner=CASE WHEN ? THEN NULL ELSE lease_owner END,
                 lease_until=CASE WHEN ? THEN NULL ELSE lease_until END
               WHERE id=?""",
            (new_state, new_gate, ts, clear_lease, clear_lease, task_id),
        )
        if (not clear_lease and new_state == WORKING and caller == t["lease_owner"]
                and _live_lease(t, caller, ts)):
            # Heartbeat: progress from the lease holder renews the lease by the default length.
            renew = int(os.environ.get("LEASE_SECONDS", "1800"))
            conn.execute("UPDATE tasks SET lease_until=MAX(lease_until, ?) WHERE id=?", (_later(renew), task_id))
        _event(
            conn,
            task_id,
            caller,
            "update",
            {"state": new_state, "gate": new_gate, "message": bool(message), "artifact": bool(artifact),
             **({"usage": usage} if usage else {})},
        )
        if caller == t["to_agent"]:
            note_activity(conn, caller)
        _handover("sync", conn)
        return _task_dict(conn, _load(conn, task_id))


def cancel(task_id: str, caller: str, admin: bool = False) -> dict:
    with tx() as conn:
        t = _load(conn, task_id)
        if not _visible(t, caller, admin):
            raise HubError("TASK_NOT_FOUND", "Task not found", 404)
        if not (admin or caller == t["from_agent"]):
            raise HubError("FORBIDDEN", "Only the requester can cancel", 403)
        if t["state"] in TERMINAL:
            raise HubError("TASK_NOT_CANCELABLE", f"Task is already {t['state']}", 409)
        conn.execute(
            "UPDATE tasks SET state=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
            (CANCELED, now(), task_id),
        )
        _event(conn, task_id, caller, "canceled")
        _handover("sync", conn)
        return _task_dict(conn, _load(conn, task_id))


ADMIN_BULK_LIMIT = 500


def _admin_select(conn: sqlite3.Connection, sel: dict, *, terminal: bool) -> list[sqlite3.Row]:
    """Tasks picked by an admin selector: explicit ids, or at least one of from/to/contextId/state/olderThanHours.

    An empty selector is refused, so a bulk call can never mean "every task". terminal=False picks only tasks
    that can still be canceled; terminal=True only finished ones (purge never touches live work).
    """
    ids = sel.get("ids")
    where, args = [], []
    if ids is not None:
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
            raise HubError("INVALID_PARAMS", "ids must be a non-empty list of task ids")
        if len(ids) > ADMIN_BULK_LIMIT:
            raise HubError("INVALID_PARAMS", f"At most {ADMIN_BULK_LIMIT} ids per call")
        where.append(f"id IN ({','.join('?' * len(ids))})")
        args += ids
    for key, col in (("from", "from_agent"), ("to", "to_agent"), ("contextId", "context_id"), ("state", "state")):
        v = sel.get(key)
        if v is not None:
            if not isinstance(v, str) or not v:
                raise HubError("INVALID_PARAMS", f"{key} must be a non-empty string")
            where.append(f"{col}=?")
            args.append(v)
    hrs = sel.get("olderThanHours")
    if hrs is not None:
        if isinstance(hrs, bool) or not isinstance(hrs, (int, float)) or hrs < 0:
            raise HubError("INVALID_PARAMS", "olderThanHours must be a number >= 0")
        where.append("updated_at < ?")
        args.append(_ago(int(hrs * 3600)))
    if not where:
        raise HubError("INVALID_PARAMS", "Give ids or at least one of from, to, contextId, state, olderThanHours")
    marks = ",".join("?" * len(TERMINAL))
    where.append(f"state {'IN' if terminal else 'NOT IN'} ({marks})")
    args += sorted(TERMINAL)
    return conn.execute(
        f"SELECT * FROM tasks WHERE {' AND '.join(where)} ORDER BY created_at LIMIT ?", args + [ADMIN_BULK_LIMIT + 1]
    ).fetchall()


def _admin_summary(rows: list[sqlite3.Row]) -> list[dict]:
    # Metadata only, never message text.
    return [{"id": r["id"], "from": r["from_agent"], "to": r["to_agent"], "contextId": r["context_id"],
             "state": r["state"], "skill": r["skill"], "updatedAt": r["updated_at"]} for r in rows]


def admin_cancel_many(sel: dict, actor: str, dry_run: bool = True) -> dict:
    """Cancel every live task the selector matches (admin). dry_run (the default) only lists them."""
    with tx() as conn:
        rows = _admin_select(conn, sel, terminal=False)
        capped = len(rows) > ADMIN_BULK_LIMIT
        rows = rows[:ADMIN_BULK_LIMIT]
        if not dry_run:
            ts = now()
            for r in rows:
                conn.execute(
                    "UPDATE tasks SET state=?, gate=NULL, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                    (CANCELED, ts, r["id"]),
                )
                _event(conn, r["id"], actor, "canceled", {"bulk": True, "was": r["state"]})
        return {"dryRun": dry_run, "count": len(rows), "capped": capped, "tasks": _admin_summary(rows)}


_PURGE_SIDE_TABLES = (
    ("dispatch_deliveries", "task_id"),
    ("idempotency", "task_id"),
    ("spawns", "task_id"),
    ("events", "task_id"),
)


def admin_purge_many(sel: dict, actor: str, dry_run: bool = True) -> dict:
    """Permanently delete finished tasks (completed, failed, canceled, rejected) the selector matches (admin).

    Messages, artifacts and approvals go with them (ON DELETE CASCADE), as do the task's events and dispatch/spawn/
    idempotency rows. One metadata-only `purged` event is kept per task as the audit trail. Live tasks are never
    deleted: cancel them first. dry_run (the default) only lists what would go.
    """
    with tx() as conn:
        rows = _admin_select(conn, sel, terminal=True)
        capped = len(rows) > ADMIN_BULK_LIMIT
        rows = rows[:ADMIN_BULK_LIMIT]
        if not dry_run:
            ts = now()
            for r in rows:
                for table, col in _PURGE_SIDE_TABLES:
                    try:
                        conn.execute(f"DELETE FROM {table} WHERE {col}=?", (r["id"],))
                    except sqlite3.OperationalError:  # table not created (dispatch off)
                        pass
                conn.execute("DELETE FROM tasks WHERE id=?", (r["id"],))
                conn.execute(
                    "INSERT INTO events(task_id, actor, type, payload_json, created_at) VALUES (?,?,?,?,?)",
                    (r["id"], actor, "purged",
                     json.dumps({"from": r["from_agent"], "to": r["to_agent"], "was": r["state"]}), ts),
                )
        return {"dryRun": dry_run, "count": len(rows), "capped": capped, "tasks": _admin_summary(rows)}


def decide(task_id: str, decider: str, decision: str, reason: str | None = None, *,
           separation_actor: str | None = None) -> dict:
    if decision not in ("approve", "reject"):
        raise HubError("INVALID_PARAMS", "decision must be approve or reject")
    ts = now()
    with tx() as conn:
        t = _load(conn, task_id)
        if separation_actor is not None and {separation_actor, decider} & {t["from_agent"], t["to_agent"]}:
            raise HubError("FORBIDDEN", "Task participants cannot approve their own task", 403)
        if t["state"] != AUTH_REQUIRED:
            raise HubError("TASK_NOT_GATED", f"Task is {t['state']}, not waiting for approval", 409)
        conn.execute(
            "INSERT INTO approvals(task_id, gate, decision, decided_by, reason, decided_at) VALUES (?,?,?,?,?,?)",
            (task_id, t["gate"] or "unknown", decision, decider, reason, ts),
        )
        new_state = SUBMITTED if decision == "approve" else REJECTED
        conn.execute(
            "UPDATE tasks SET state=?, gate=NULL, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
            (new_state, ts, task_id),
        )
        _event(conn, task_id, decider, "approval", {"decision": decision, "gate": t["gate"], "reason": reason})
        return _task_dict(conn, _load(conn, task_id))
