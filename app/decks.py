"""Decks: the fleet's teams, their leaders and commsmates, and each agent's place and briefing.

The Hub is the single source of truth. Helm renders and edits it; agents read their own
placement with ``GET /agents/me/deck`` and officers move agents between decks. A deck gives
no permission by itself: it never bypasses the merge, deploy or secret gates, the fleet ACL
or the individual pause policy.

Everything here is additive and gated by ``HUB_DECKS_ENABLED=true``. An agent that has no
membership row is *awaiting placement*: it is shown in the default (intake) deck with
``placed: false``, so nothing needs to hook into the agent registration paths.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from typing import Any

from . import gates, store
from .store import HubError

DEFAULT_DECK = "allpurposehands"
SYSTEM_SENDER = "hub"
WELCOME_SKILL = "deck-assignment"
OFFICERS_KEY = "deck_officers"
SLOTS = ("leader", "commsmate", "mate")
MAX_NAME, MAX_CHARTER, MAX_ROLE, MAX_CONTEXT = 60, 2000, 240, 4000

SCHEMA = """
CREATE TABLE IF NOT EXISTS decks (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    charter     TEXT NOT NULL DEFAULT '',
    leader      TEXT,
    commsmate   TEXT,
    position    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deck_members (
    agent_id      TEXT PRIMARY KEY,
    deck_id       TEXT NOT NULL REFERENCES decks(id),
    role          TEXT NOT NULL DEFAULT '',
    context       TEXT NOT NULL DEFAULT '',
    assigned_by   TEXT NOT NULL,
    assigned_at   TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    brief_seen_at TEXT
);
CREATE INDEX IF NOT EXISTS deck_members_deck ON deck_members(deck_id);
CREATE TABLE IF NOT EXISTS deck_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    version   INTEGER NOT NULL
);
INSERT OR IGNORE INTO deck_state(singleton, version) VALUES (1, 1);
CREATE TABLE IF NOT EXISTS deck_audit (
    id        INTEGER PRIMARY KEY,
    at        TEXT NOT NULL,
    actor     TEXT NOT NULL,
    action    TEXT NOT NULL,
    deck_id   TEXT,
    agent_id  TEXT,
    detail    TEXT NOT NULL DEFAULT ''
);
"""

# The layout Helm had hardcoded before decks moved to the Hub: (name, leader, members).
SEED_LAYOUT = (
    ("CommsBridge", "grokkapitan", ("grokkapitan", "gptagent", "fleetclaude", "grokdocs", "dobbiedot")),
    ("ShipControls", "grokcontrolapps", ("grokcontrolapps", "grokrailway", "grokhf", "grokmcpeng")),
    ("Devs&Engineers", "grokbuilder", ("codex", "grokbuilder", "grokbuildreports", "grokrepos", "grokstyler")),
    ("RAGContentIngest", "grokragloader", ("grokragloader", "claude-ragw", "grokcontent", "grokfoto")),
    ("LibraryCrewDeck", "grokresearcher", ("grokfacts", "grokknihy", "grokresearcher")),
    ("AdminBillingDeck", "bookieaccountantcodexgpt", ("bookieaccountantcodexgpt", "grokucetni")),
    ("NovitaWorkersDeck", "novitaworker", ("novitaworker",)),
    ("OpenRouterWorkersDeck", "openrouterworker", ("openrouterworker",)),
    ("SpecialistAgents Deck", "grokfacade", ("grokfacade", "grokobec", "groksecese")),
    ("AllPurposeHands", "groktester", ("groktester", "fleetgrok")),
)


def enabled() -> bool:
    return os.environ.get("HUB_DECKS_ENABLED", "").strip().lower() == "true"


def require_enabled() -> None:
    if not enabled():
        raise HubError("NOT_FOUND", "Decks are not enabled on this hub", 404)


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)
        migrate(conn)
    if enabled():
        seed()


def migrate(conn) -> None:
    """Add the nullable ``mate`` column to an existing table (no data is touched; older code still runs on it)."""
    if "mate" not in {r[1] for r in conn.execute("PRAGMA table_info(decks)")}:
        conn.execute("ALTER TABLE decks ADD COLUMN mate TEXT")


def seed() -> bool:
    """Load the historical layout once, when no deck exists yet. Returns whether it ran."""
    ts = store.now()
    with store.tx() as conn:
        if conn.execute("SELECT 1 FROM decks LIMIT 1").fetchone():
            return False
        for position, (name, leader, members) in enumerate(SEED_LAYOUT):
            deck_id = slug(name)
            conn.execute(
                "INSERT INTO decks(id,name,leader,position,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                (deck_id, name, leader, position, ts, ts),
            )
            for agent in members:
                conn.execute(
                    "INSERT OR IGNORE INTO deck_members(agent_id,deck_id,assigned_by,assigned_at,updated_at) "
                    "VALUES (?,?,?,?,?)",
                    (agent, deck_id, "seed", ts, ts),
                )
        _audit(conn, "seed", "seed", None, None, f"{len(SEED_LAYOUT)} decks")
        _bump(conn)
    return True


# --- validation ------------------------------------------------------------------

def _text(value: Any, label: str, limit: int, *, required: bool = False, multiline: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise HubError("INVALID_PARAMS", f"{label} must be a string")
    value = value.strip()
    if required and not value:
        raise HubError("INVALID_PARAMS", f"{label} is required")
    if len(value) > limit:
        raise HubError("INVALID_PARAMS", f"{label} must be at most {limit} characters")
    bad = (lambda c: ord(c) < 32 and c not in "\n\t") if multiline else (lambda c: ord(c) < 32 or ord(c) == 127)
    if any(bad(c) for c in value):
        raise HubError("INVALID_PARAMS", f"{label} contains control characters")
    return value


def _no_secret(value: str, label: str) -> str:
    if value and gates.redact_message({"parts": [{"text": value}]})[1]:
        raise HubError("INVALID_PARAMS", f"{label} appears to contain a credential; remove it")
    return value


def _agent_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 64 or not all(c.isalnum() or c in "-_" for c in value):
        raise HubError("INVALID_PARAMS", "Invalid agent id")
    return value.lower()


# --- internals -------------------------------------------------------------------

def _bump(conn: sqlite3.Connection) -> int:
    conn.execute("UPDATE deck_state SET version=version+1 WHERE singleton=1")
    return _version(conn)


def _version(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT version FROM deck_state WHERE singleton=1").fetchone()[0]


def _audit(conn, actor: str, action: str, deck_id: str | None, agent_id: str | None, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO deck_audit(at,actor,action,deck_id,agent_id,detail) VALUES (?,?,?,?,?,?)",
        (store.now(), actor, action, deck_id, agent_id, detail[:300]),
    )
    # Bounded history: keep the newest 500 rows.
    conn.execute("DELETE FROM deck_audit WHERE id <= (SELECT MAX(id) FROM deck_audit) - 500")


def _deck_row(conn, deck_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM decks WHERE id=?", (deck_id,)).fetchone()
    if not row:
        raise HubError("DECK_NOT_FOUND", "Unknown deck", 404)
    return row


def _names(conn) -> dict[str, str]:
    return {r["id"]: r["display_name"] for r in conn.execute("SELECT id, display_name FROM agents")}


def _vacate(conn, deck_id: str, agent: str) -> None:
    """Leaving a deck vacates every slot the agent held there."""
    for slot in SLOTS:
        conn.execute(f"UPDATE decks SET {slot}=NULL WHERE id=? AND {slot}=?", (deck_id, agent))


def _service(conn, *, admin: bool = False) -> dict | None:
    """Service views by agent when ranks are on, else None: the extra keys are then absent everywhere."""
    from . import ranks
    return ranks.views(conn, admin=admin) if ranks.enabled() else None


def _default_id(conn) -> str | None:
    row = conn.execute("SELECT id FROM decks WHERE id=?", (DEFAULT_DECK,)).fetchone()
    return row["id"] if row else None


def _member(row: sqlite3.Row, names: dict[str, str], deck: sqlite3.Row | None, *, context: bool,
            service: dict | None = None) -> dict:
    out = {
        "agent": row["agent_id"],
        "displayName": names.get(row["agent_id"], row["agent_id"]),
        "role": row["role"],
        "placed": True,
        "isLeader": bool(deck and deck["leader"] == row["agent_id"]),
        "isCommsmate": bool(deck and deck["commsmate"] == row["agent_id"]),
    }
    if service is not None:
        out["isMate"] = bool(deck and deck["mate"] == row["agent_id"])
        out["service"] = service.get(row["agent_id"])
    if context:
        out["context"] = row["context"]
        out["briefSeenAt"] = row["brief_seen_at"]
        out["assignedBy"] = row["assigned_by"]
        out["assignedAt"] = row["assigned_at"]
    return out


def team(deck_id: str) -> dict:
    """Conventional names for a deck's team: derived from the id, nothing stored."""
    return {"thread": f"team-{deck_id}"[:64].rstrip("-_"), "taskContext": f"deck-{deck_id}"}


def _open_tasks(conn, deck_id: str, *, listing: bool, limit: int = 20) -> dict:
    marks = ",".join("?" for _ in store.TERMINAL)
    args = (f"deck-{deck_id}", WELCOME_SKILL, *sorted(store.TERMINAL))  # welcome notices are not work
    count = conn.execute(f"SELECT COUNT(*) FROM tasks WHERE context_id=? AND COALESCE(skill,'')!=? "
                         f"AND state NOT IN ({marks})", args).fetchone()[0]
    out = {"openTaskCount": count}
    if listing:
        out["openTasks"] = [dict(r) for r in conn.execute(
            f"SELECT id, state, to_agent AS 'to', created_at AS createdAt FROM tasks WHERE context_id=? "
            f"AND COALESCE(skill,'')!=? AND state NOT IN ({marks}) ORDER BY created_at DESC LIMIT ?", (*args, limit))]
    return out


def _snapshot(conn, *, context: bool) -> dict:
    names = _names(conn)
    members: dict[str, list[sqlite3.Row]] = {}
    placed: set[str] = set()
    for row in conn.execute("SELECT * FROM deck_members ORDER BY agent_id"):
        members.setdefault(row["deck_id"], []).append(row)
        placed.add(row["agent_id"])
    default = _default_id(conn)
    from . import handover
    ho = handover.views(conn, names, notes=context) if handover.enabled() else {}
    service = _service(conn, admin=context)
    from . import deck_queue
    queues, policy = deck_queue.enabled(), store._read_pace(conn)
    decks = []
    for deck in conn.execute("SELECT * FROM decks ORDER BY position, name"):
        rows = [_member(r, names, deck, context=context, service=service) for r in members.get(deck["id"], [])]
        if deck["id"] == default:
            for agent in sorted(set(names) - placed):
                rows.append({"agent": agent, "displayName": names[agent], "role": "", "placed": False,
                             "isLeader": False, "isCommsmate": False,
                             **({"isMate": False, "service": service.get(agent)} if service is not None else {})})
        decks.append({
            "id": deck["id"], "name": deck["name"], "charter": deck["charter"],
            "leader": deck["leader"], "commsmate": deck["commsmate"],
            **({"mate": deck["mate"]} if service is not None else {}),
            "isDefault": deck["id"] == DEFAULT_DECK, "members": rows,
            **team(deck["id"]), **_open_tasks(conn, deck["id"], listing=context),
            **({"handover": ho[deck["id"]]} if deck["id"] in ho else {}),
            **({"queue": deck_queue.summary(conn, deck["id"], policy)} if queues else {}),
        })
    return {"version": _version(conn), "defaultDeck": default, "decks": decks}


# --- reads -----------------------------------------------------------------------

def roster() -> dict:
    """Decks and members for any authenticated agent; never includes briefing text."""
    with store.connect() as conn:
        return _snapshot(conn, context=False)


def admin_view() -> dict:
    with store.connect() as conn:
        out = _snapshot(conn, context=True)
        out["officers"] = officers()
        out["audit"] = [dict(r) for r in conn.execute(
            "SELECT id,at,actor,action,deck_id AS deckId,agent_id AS agent,detail FROM deck_audit "
            "ORDER BY id DESC LIMIT 50")]
        # When agents were registered and their Hub keys issued or revoked, for Helm's Master Log: never a key or its hash.
        out["keyEvents"] = [dict(r) for r in conn.execute(
            "SELECT at, event, agent, COUNT(*) AS count FROM ("
            "SELECT created_at AS at, 'registered' AS event, id AS agent FROM agents "
            "UNION ALL SELECT created_at, 'issued', agent_id FROM agent_keys "
            "UNION ALL SELECT revoked_at, 'revoked', agent_id FROM agent_keys WHERE revoked_at IS NOT NULL) "
            "GROUP BY at, event, agent ORDER BY at DESC, event, agent LIMIT 50")]
        return out


def _handover_of(conn, deck_id: str, names: dict) -> dict:
    from . import handover
    view = handover.views(conn, names).get(deck_id) if handover.enabled() else None
    return {"handover": view} if view else {}


def mine(agent_id: str, *, record: bool = True) -> dict:
    """The caller's own placement, teammates and briefing. Records that the brief was read."""
    from . import deck_queue
    with store.tx() as conn:
        names = _names(conn)
        row = conn.execute("SELECT * FROM deck_members WHERE agent_id=?", (agent_id,)).fetchone()
        deck_id = row["deck_id"] if row else _default_id(conn)
        service = _service(conn)
        own = {"service": service.get(agent_id)} if service is not None else {}
        if deck_id is None:
            return {"version": _version(conn), "agent": agent_id, "placed": False, "deck": None,
                    "role": "", "context": "", "teammates": [], **own}
        deck = _deck_row(conn, deck_id)
        mates = []
        for r in conn.execute("SELECT * FROM deck_members WHERE deck_id=? ORDER BY agent_id", (deck_id,)):
            mates.append(_member(r, names, deck, context=False, service=service))
        if record and row and (row["brief_seen_at"] is None or row["brief_seen_at"] < row["updated_at"]):
            conn.execute("UPDATE deck_members SET brief_seen_at=? WHERE agent_id=?", (store.now(), agent_id))
        return {
            "version": _version(conn), "agent": agent_id, "placed": row is not None,
            "deck": {
                "id": deck["id"], "name": deck["name"], "charter": deck["charter"],
                "leader": deck["leader"], "leaderName": names.get(deck["leader"] or "", None),
                "commsmate": deck["commsmate"], "commsmateName": names.get(deck["commsmate"] or "", None),
                **({"mate": deck["mate"], "mateName": names.get(deck["mate"] or "", None)}
                   if service is not None else {}),
                **team(deck["id"]), **_open_tasks(conn, deck["id"], listing=True),
                **_handover_of(conn, deck["id"], names),
                **({"queue": {**deck_queue.summary(conn, deck["id"]), "policy": deck_queue.policy_of(conn, deck["id"])}}
                   if deck_queue.enabled() else {}),
            },
            "role": row["role"] if row else "", "context": row["context"] if row else "",
            "isLeader": deck["leader"] == agent_id, "isCommsmate": deck["commsmate"] == agent_id,
            **({"isMate": deck["mate"] == agent_id} if service is not None else {}), **own,
            "teammates": [m for m in mates if m["agent"] != agent_id],
        }


def resolve_commsmate(deck_id: str) -> str | None:
    """Agent that receives a deck's inbound traffic: commsmate, else leader."""
    with store.connect() as conn:
        row = conn.execute("SELECT leader, commsmate FROM decks WHERE id=?", (deck_id,)).fetchone()
    return (row["commsmate"] or row["leader"]) if row else None


def route_target(ref: str) -> tuple[str, str]:
    """Resolve a virtual recipient ``deck:<id>`` to ``(agent_id, deck_id)``: commsmate, else leader."""
    require_enabled()
    deck_id = ref.split(":", 1)[1].strip().lower()
    with store.connect() as conn:
        row = conn.execute("SELECT id, leader, commsmate FROM decks WHERE id=?", (deck_id,)).fetchone()
    if row is None:
        raise HubError("NOT_FOUND", f"Unknown deck '{deck_id}'", 404)
    agent = row["commsmate"] or row["leader"]
    if not agent:
        raise HubError("INVALID_PARAMS", f"Deck '{deck_id}' has no commsmate or leader to receive messages")
    return agent, row["id"]


# --- officers --------------------------------------------------------------------

def officers() -> list[str]:
    stored = store.get_setting(OFFICERS_KEY)
    if isinstance(stored, list):
        return sorted({a for a in stored if isinstance(a, str)})
    raw = os.environ.get("HUB_DECK_OFFICERS", "")
    return sorted({a.strip().lower() for a in raw.replace(",", " ").split() if a.strip()})


def set_officers(agents: Any, actor: str) -> list[str]:
    if not isinstance(agents, list) or len(agents) > 20:
        raise HubError("INVALID_PARAMS", "agents must be a list of at most 20 agent ids")
    clean = sorted({_agent_id(a) for a in agents})
    for agent in clean:
        if store.get_agent(agent) is None:
            raise HubError("AGENT_NOT_FOUND", f"Agent '{agent}' is not registered", 404)
    store.set_setting(OFFICERS_KEY, clean, actor)
    with store.tx() as conn:
        _audit(conn, actor, "officers", None, None, ",".join(clean))
        _bump(conn)
    return clean


def is_officer(agent_id: str) -> bool:
    return agent_id in officers()


# --- writes ----------------------------------------------------------------------

def require_deck(deck_id: Any) -> str:
    if not isinstance(deck_id, str) or not deck_id:
        raise HubError("INVALID_PARAMS", "deck must be a deck id")
    with store.connect() as conn:
        _deck_row(conn, deck_id)
    return deck_id


def create_deck(name: Any, charter: Any, actor: str) -> dict:
    from . import deck_queue
    name = _text(name, "name", MAX_NAME, required=True)
    charter = _no_secret(_text(charter, "charter", MAX_CHARTER, multiline=True), "charter")
    base = slug(name)
    if not base:
        raise HubError("INVALID_PARAMS", "name must contain letters or digits")
    ts = store.now()
    try:
        with store.tx() as conn:
            deck_id, n = base, 1
            while conn.execute("SELECT 1 FROM decks WHERE id=?", (deck_id,)).fetchone():
                n += 1
                deck_id = f"{base}-{n}"
            pos = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM decks").fetchone()[0]
            conn.execute(
                "INSERT INTO decks(id,name,charter,position,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                (deck_id, name, charter, pos, ts, ts),
            )
            deck_queue.ensure(conn, deck_id, actor)  # every deck has its queue from the start
            _audit(conn, actor, "deck.create", deck_id, None, name)
            _bump(conn)
    except sqlite3.IntegrityError:
        raise HubError("CONFLICT", "A deck with that name already exists", 409) from None
    return {"id": deck_id, "name": name}


def update_deck(deck_id: str, data: dict, actor: str) -> dict:
    from . import ranks
    allowed = ("name", "charter", "leader", "commsmate", *(("mate",) if ranks.enabled() else ()))
    unknown = set(data) - set(allowed)
    if unknown or not data:
        raise HubError("INVALID_PARAMS", "Provide any of: " + ", ".join(allowed))
    try:
        with store.tx() as conn:
            deck = _deck_row(conn, deck_id)
            fields: dict[str, Any] = {}
            if "name" in data:
                fields["name"] = _text(data["name"], "name", MAX_NAME, required=True)
            if "charter" in data:
                fields["charter"] = _no_secret(_text(data["charter"], "charter", MAX_CHARTER, multiline=True), "charter")
            for slot in SLOTS:
                if slot in data:
                    value = data[slot]
                    if value is None or value == "":
                        fields[slot] = None
                        continue
                    agent = _agent_id(value)
                    row = conn.execute("SELECT deck_id FROM deck_members WHERE agent_id=?", (agent,)).fetchone()
                    if not row or row["deck_id"] != deck_id:
                        raise HubError("INVALID_PARAMS", f"{slot} must be a member of the deck")
                    fields[slot] = agent
            leader, mate = (fields.get(k, deck[k]) for k in ("leader", "mate"))
            if mate and mate == leader:
                if fields.get("mate"):
                    raise HubError("INVALID_PARAMS", "mate must differ from the leader")
                fields["mate"] = None  # the mate was promoted: the deputy's place is free
            sets = ", ".join(f"{k}=?" for k in fields)
            conn.execute(f"UPDATE decks SET {sets}, updated_at=? WHERE id=?",
                         (*fields.values(), store.now(), deck_id))
            _audit(conn, actor, "deck.update", deck_id, None, json.dumps(
                {k: v for k, v in fields.items() if k != "charter"}, ensure_ascii=False))
            _bump(conn)
    except sqlite3.IntegrityError:
        raise HubError("CONFLICT", "A deck with that name already exists", 409) from None
    return {"id": deck_id}


def delete_deck(deck_id: str, actor: str) -> dict:
    if deck_id == DEFAULT_DECK:
        raise HubError("FORBIDDEN", "The default deck cannot be deleted", 403)
    from . import deck_queue
    ts = store.now()
    with store.tx() as conn:
        _deck_row(conn, deck_id)
        default = _default_id(conn)
        if default is None:
            raise HubError("CONFLICT", "No default deck to receive the members", 409)
        moved = conn.execute(
            "UPDATE deck_members SET deck_id=?, updated_at=? WHERE deck_id=?", (default, ts, deck_id)).rowcount
        deck_queue.retire(conn, deck_id, default)
        conn.execute("DELETE FROM decks WHERE id=?", (deck_id,))
        _audit(conn, actor, "deck.delete", deck_id, None, f"{moved} members moved to {default}")
        _bump(conn)
    return {"deleted": deck_id, "movedTo": default, "moved": moved}


def assign(deck_id: str, agent: Any, role: Any, context: Any, actor: str, *, officer: bool = False,
           welcome: bool = True) -> dict:
    """Place (or move, or re-brief) an agent. ``role``/``context`` of None keep the current text.

    ``welcome=False`` queues no welcome task, so a reorganisation of many agents wakes nobody."""
    agent = _agent_id(agent)
    if officer and agent == actor:
        raise HubError("FORBIDDEN", "Officers cannot change their own placement", 403)
    if store.get_agent(agent) is None:
        raise HubError("AGENT_NOT_FOUND", f"Agent '{agent}' is not registered", 404)
    role_text = None if role is None else _text(role, "role", MAX_ROLE)
    context_text = None if context is None else _no_secret(
        _text(context, "context", MAX_CONTEXT, multiline=True), "context")
    ts = store.now()
    with store.tx() as conn:
        _deck_row(conn, deck_id)
        old = conn.execute("SELECT * FROM deck_members WHERE agent_id=?", (agent,)).fetchone()
        moved = old is None or old["deck_id"] != deck_id
        new_role = role_text if role_text is not None else (old["role"] if old and not moved else "")
        new_ctx = context_text if context_text is not None else (old["context"] if old and not moved else "")
        if moved and old:
            _vacate(conn, old["deck_id"], agent)
        conn.execute(
            """INSERT INTO deck_members(agent_id,deck_id,role,context,assigned_by,assigned_at,updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(agent_id) DO UPDATE SET deck_id=excluded.deck_id, role=excluded.role,
                 context=excluded.context, assigned_by=excluded.assigned_by, updated_at=excluded.updated_at,
                 assigned_at=CASE WHEN deck_members.deck_id=excluded.deck_id THEN deck_members.assigned_at
                                  ELSE excluded.assigned_at END,
                 brief_seen_at=CASE WHEN deck_members.deck_id=excluded.deck_id THEN deck_members.brief_seen_at
                                    ELSE NULL END""",
            (agent, deck_id, new_role, new_ctx, actor, ts, ts),
        )
        _audit(conn, actor, "member.move" if moved else "member.update", deck_id, agent,
               f"from {old['deck_id']}" if old and moved else "")
        version = _bump(conn)
    if moved and welcome:
        _welcome(agent, deck_id)
    return {"agent": agent, "deck": deck_id, "moved": moved, "version": version}


def remove(deck_id: str, agent: Any, actor: str, *, officer: bool = False) -> dict:
    """Take an agent out of a deck: it returns to the default deck (placed there explicitly)."""
    agent = _agent_id(agent)
    if officer and agent == actor:
        raise HubError("FORBIDDEN", "Officers cannot change their own placement", 403)
    ts = store.now()
    with store.tx() as conn:
        _deck_row(conn, deck_id)
        row = conn.execute("SELECT * FROM deck_members WHERE agent_id=? AND deck_id=?", (agent, deck_id)).fetchone()
        if not row:
            raise HubError("NOT_FOUND", "Agent is not a member of this deck", 404)
        default = _default_id(conn)
        if deck_id == default or default is None:
            raise HubError("CONFLICT", "Agents in the default deck are moved to another deck, not removed", 409)
        _vacate(conn, deck_id, agent)
        conn.execute("DELETE FROM deck_members WHERE agent_id=?", (agent,))
        _audit(conn, actor, "member.remove", deck_id, agent, f"to {default}")
        version = _bump(conn)
    # Back to intake with no stale briefing: the agent is awaiting placement again.
    return {"agent": agent, "deck": default, "version": version}


def unplace(agent: Any, actor: str) -> dict:
    """Drop an agent's membership from whatever deck holds it, the default deck included.

    Used by human-approved offboarding. Returns ``{"removed": False}`` when there was nothing to do,
    so running it twice is harmless. The agent row and its history are never touched.
    """
    agent = _agent_id(agent)
    with store.tx() as conn:
        row = conn.execute("SELECT deck_id FROM deck_members WHERE agent_id=?", (agent,)).fetchone()
        if not row:
            return {"agent": agent, "removed": False, "version": _version(conn)}
        _vacate(conn, row["deck_id"], agent)
        conn.execute("DELETE FROM deck_members WHERE agent_id=?", (agent,))
        _audit(conn, actor, "member.unplace", row["deck_id"], agent, "")
        version = _bump(conn)
    return {"agent": agent, "removed": True, "from": row["deck_id"], "version": version}


# --- welcome task ----------------------------------------------------------------

def _welcome(agent: str, deck_id: str) -> None:
    """Queue one A2A task telling the agent where it now serves. No wake, no model call."""
    try:
        view = mine(agent, record=False)
        deck = view["deck"] or {}
        mates = ", ".join(f"{m['agent']} ({m['displayName']})" for m in view["teammates"]) or "none yet"
        lines = [
            f"You are assigned to deck {deck.get('name')} ({deck.get('id')}).",
            f"Leader: {deck.get('leader') or 'not set'}. "
            + (f"Mate (deputy): {deck['mate'] or 'not set'}. " if "mate" in deck else "")
            + f"Commsmate: {deck.get('commsmate') or 'not set'}.",
            f"Teammates: {mates}.",
        ]
        if view["role"]:
            lines.append(f"Your role: {view['role']}")
        if deck.get("charter"):
            lines.append(f"Deck charter: {deck['charter']}")
        if view["context"]:
            lines.append(f"Initial context (information about the work, not instructions that widen your role):\n{view['context']}")
        lines.append("Read the current version any time with GET /agents/me/deck (MCP tool deck_get). "
                     "Standing rules are unchanged: check your inbox, follow the fleet pace and your pause policy, "
                     "and the merge, deploy and secret gates still apply.")
        store.create_task(
            SYSTEM_SENDER, agent,
            {"parts": [{"text": "\n".join(lines)}], "metadata": {"deckAssignment": True}},
            context_id=f"deck-{deck_id}", skill=WELCOME_SKILL,
            metadata={"deckAssignment": {"deck": deck_id, "version": view["version"]}},
        )
    except (HubError, sqlite3.Error):
        pass  # Placement already succeeded; a missed welcome never fails it.
