"""Covering an outage: stand-ins for individually paused agents, and the escalation target.

Both are off by default. With neither variable set nothing in this module changes behaviour.

    HUB_ESCALATE_TO=grokkapitan,claude-hook
        Ordered agent ids. The dispatcher's escalation summary goes to the first one that is registered and not
        paused. Unset: grokkapitan only (as before). Nobody qualifies: grokkapitan anyway, and
        GET /admin/dispatch/status says so.

    HUB_STANDINS=grokdocs=claude-dev,curcoderalpha; grokcontent=claude-dev
        When, and only when, the addressed agent is individually paused (pausedAgents), a task for it that is still
        waiting is handed to the first stand-in that is registered and not paused. One owner at any time: the task
        is re-addressed (same task id), never copied.

What moves: SUBMITTED, no gate, no live lease, and the addressed agent has not answered yet. What never moves:
claimed or WORKING tasks, INPUT_REQUIRED, AUTH_REQUIRED (gated), finished tasks, tasks that were already moved once
(no chains: a stand-in's own stand-ins are not followed), and anything for `grokragloader` or with skill
`rag-write` (RAGloader is the only RAG writer). The move is one write transaction that rechecks all of this.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from . import fleet_acl, routing, store

NEVER_ADDRESSED = frozenset({"grokragloader", "admin"})  # tasks for these are never moved (single RAG writer)
NEVER_SKILLS = frozenset({"rag-write"})
DEFAULT_ESCALATE_TO = "grokkapitan"
EVENT = "standin"
SWEEP_LIMIT = 200  # tasks moved per pass; the next tick takes the rest


def _clean(value: str) -> str:
    return value.strip().lower()


def parse_standins(raw: str | None) -> tuple[dict[str, list[str]], list[dict]]:
    """HUB_STANDINS -> ({agent: [stand-ins in order]}, [{entry, reason}] for everything that was left out)."""
    out: dict[str, list[str]] = {}
    ignored: list[dict] = []

    def skip(entry: str, reason: str) -> None:
        ignored.append({"entry": entry.strip()[:80], "reason": reason})

    for entry in (raw or "").replace("\n", ";").split(";"):
        if not entry.strip():
            continue
        agent, sep, rest = entry.partition("=")
        agent = _clean(agent)
        if not sep or not routing._AGENT_ID.match(agent):
            skip(entry, "not of the form agent=standin1,standin2")
            continue
        if agent in NEVER_ADDRESSED:
            skip(entry, f"{agent} is never covered (single RAG writer rule)" if agent != "admin"
                 else "admin is never covered")
            continue
        if agent in out:
            skip(entry, f"duplicate entry for {agent}")
            continue
        chosen: list[str] = []
        for part in rest.replace(" ", ",").split(","):
            ident = _clean(part)
            if not ident:
                continue
            if not routing._AGENT_ID.match(ident) or ident == "admin":
                skip(f"{agent}={ident}", "not a valid stand-in id")
            elif ident == agent:
                skip(f"{agent}={ident}", "self-reference ignored")
            elif ident in chosen:
                skip(f"{agent}={ident}", "duplicate stand-in")
            else:
                chosen.append(ident)
        if chosen:
            out[agent] = chosen
        else:
            skip(entry, "no valid stand-in")
    return out, ignored


def config() -> tuple[dict[str, list[str]], list[dict]]:
    return parse_standins(os.environ.get("HUB_STANDINS"))


def configured() -> bool:
    return bool((os.environ.get("HUB_STANDINS") or "").strip())


def _paused(policy: dict) -> set[str]:
    return set(policy["levers"]["pausedAgents"])


def _registered(conn: sqlite3.Connection, agent_id: str) -> bool:
    return conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone() is not None


def _first_available(conn: sqlite3.Connection, policy: dict, candidates: list[str], exclude: str = "") -> str | None:
    """First candidate that is registered and not paused (pausedAgents or a stop/standby pace limit)."""
    for ident in candidates:
        if ident != exclude and _registered(conn, ident) and not store._agent_dispatch_blocked(policy, ident):
            return ident
    return None


# --- escalation target ---------------------------------------------------------

def escalation_target(conn: sqlite3.Connection, policy: dict | None = None) -> dict:
    """Where the dispatcher's escalation goes now, and why. Unset HUB_ESCALATE_TO means grokkapitan, as before."""
    raw = os.environ.get("HUB_ESCALATE_TO") or ""
    listed: list[str] = []
    for part in raw.replace(" ", ",").replace(";", ",").split(","):
        ident = _clean(part)
        if ident and routing._AGENT_ID.match(ident) and ident not in listed:
            listed.append(ident)
    if not listed:
        return {"target": DEFAULT_ESCALATE_TO, "configured": [], "fallback": False}
    policy = policy or store._read_pace(conn)
    chosen = _first_available(conn, policy, listed)
    if chosen:
        return {"target": chosen, "configured": listed, "fallback": False}
    return {"target": DEFAULT_ESCALATE_TO, "configured": listed, "fallback": True,
            "reason": "no listed agent is registered and not paused; using the default"}


# --- moving waiting tasks ------------------------------------------------------------

def _movable(conn: sqlite3.Connection, t: sqlite3.Row, ts: str) -> bool:
    """The state rules, evaluated on a row read inside the write transaction."""
    if t["state"] != store.SUBMITTED or t["gate"] is not None:
        return False
    if t["lease_until"] is not None and t["lease_until"] >= ts:
        return False
    if t["lease_owner"] is not None and t["lease_until"] is None:
        return False
    if t["skill"] == "chat-link" and t["from_agent"] == "hub":
        return False  # a stand-in would answer with his own link
    if t["to_agent"] in NEVER_ADDRESSED or (t["skill"] or "").strip().lower() in NEVER_SKILLS:
        return False
    try:
        meta = json.loads(t["metadata_json"] or "{}")
    except ValueError:
        return False
    if isinstance(meta, dict) and meta.get("standin"):
        return False  # moved once already: no chains, and no way back
    last = conn.execute("SELECT role FROM messages WHERE task_id=? ORDER BY seq DESC LIMIT 1", (t["id"],)).fetchone()
    return not (last and last["role"] == store.ROLE_AGENT)  # the agent already answered: it is theirs


def _may_receive(conn: sqlite3.Connection, sender: str, candidates: list[str]) -> list[str]:
    """Stand-ins the original sender may send to itself. Covering must not widen the fleet access policy.

    Only ``enforce`` restricts, like ``fleet_acl.guard``. The Hub's own tasks (``hub``) have no sender to check."""
    if fleet_acl.mode() != "enforce" or sender == "hub":
        return candidates
    principal = "service:hub-legacy-admin" if sender == "admin" else f"bot:{sender}"
    try:
        return [c for c in candidates
                if fleet_acl._decision(conn, principal, "a2a.send", "resource", f"agent:{c}")[0]]
    except sqlite3.Error:
        return []  # fail closed: the task waits for its own agent


def _move_one(conn: sqlite3.Connection, t: sqlite3.Row, mapping: dict[str, list[str]], policy: dict,
              ts: str) -> str | None:
    agent = t["to_agent"]
    if agent not in mapping or agent not in _paused(policy) or not _movable(conn, t, ts):
        return None
    target = _first_available(conn, policy, _may_receive(conn, t["from_agent"], mapping[agent]), exclude=agent)
    if not target:
        return None
    meta = json.loads(t["metadata_json"] or "{}")
    original = meta.get("routedFrom") or agent
    meta["standin"] = {"for": agent, "originalTarget": original, "to": target, "at": ts}
    delivery = meta.get("delivery") if isinstance(meta.get("delivery"), dict) else {}
    for key in ("spawn", "sessionUrl", "sessionId", "spawnedAt"):
        delivery.pop(key, None)
    if delivery:
        meta["delivery"] = delivery
    # The guard repeats the state rules, so a claim that slipped in between can never be overwritten.
    cur = conn.execute(
        """UPDATE tasks SET to_agent=?, metadata_json=?, updated_at=?
            WHERE id=? AND to_agent=? AND state=? AND gate IS NULL
              AND (lease_until < ? OR (lease_owner IS NULL AND lease_until IS NULL))""",
        (target, json.dumps(meta), ts, t["id"], agent, store.SUBMITTED, ts),
    )
    if cur.rowcount != 1:
        return None
    try:  # a fair start: attempts, backoff and dead-letter state belonged to the paused agent
        conn.execute("DELETE FROM dispatch_deliveries WHERE task_id=?", (t["id"],))
    except sqlite3.OperationalError:  # pragma: no cover - dispatch.init() has not created the table
        pass
    store._event(conn, t["id"], "hub", EVENT, {"from": agent, "to": target, "originalTarget": original,
                                               "reason": "agent paused"})
    return target


def cover(task_id: str) -> dict | None:
    """Right after a task is created: hand it to a stand-in if its agent is paused. The task dict, or None."""
    mapping, _ = config()
    if not mapping:
        return None
    with store.tx() as conn:
        t = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not t or not _move_one(conn, t, mapping, store._read_pace(conn), store.now()):
            return None
        return store._task_dict(conn, store._load(conn, task_id))


def sweep(dry_run: bool = False) -> list[dict]:
    """Hand every waiting task of a paused, covered agent to its stand-in. Returns [{task, from, to}]."""
    mapping, _ = config()
    if not mapping:
        return []
    moved: list[dict] = []
    with store.tx() as conn:
        policy = store._read_pace(conn)
        ts = store.now()
        covered = sorted(a for a in _paused(policy) if a in mapping)
        if not covered:
            return []
        marks = ",".join("?" * len(covered))
        rows = conn.execute(
            f"""SELECT * FROM tasks WHERE to_agent IN ({marks}) AND state=? AND gate IS NULL
                ORDER BY created_at LIMIT ?""",
            (*covered, store.SUBMITTED, SWEEP_LIMIT),
        ).fetchall()
        for t in rows:
            if dry_run:
                target = _first_available(conn, policy, _may_receive(conn, t["from_agent"], mapping[t["to_agent"]]),
                                          exclude=t["to_agent"])
                if target and _movable(conn, t, ts):
                    moved.append({"task": t["id"], "from": t["to_agent"], "to": target})
                continue
            agent = t["to_agent"]
            target = _move_one(conn, t, mapping, policy, ts)
            if target:
                moved.append({"task": t["id"], "from": agent, "to": target})
    return moved


# --- status ----------------------------------------------------------------------------

def status(conn: sqlite3.Connection, now: datetime | None = None) -> dict:
    """For GET /admin/dispatch/status. Ids and counts only."""
    now = now or datetime.now(timezone.utc)
    policy = store._read_pace(conn)
    mapping, ignored = config()
    paused = _paused(policy)
    since = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    moved = conn.execute("SELECT COUNT(*) FROM events WHERE type=? AND created_at>?", (EVENT, since)).fetchone()[0]
    return {
        "escalation": escalation_target(conn, policy),
        "standins": {
            "map": mapping,
            "active": {a: _first_available(conn, policy, s, exclude=a) for a, s in sorted(mapping.items())
                       if a in paused},
            "ignored": ignored,
            "movedLast24h": moved,
        },
    }
