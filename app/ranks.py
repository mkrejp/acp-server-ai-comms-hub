"""Ranks and traits: each agent's standing aboard, and what its model can do.

Off by default, behind ``HUB_RANKS_ENABLED=true`` (and ``HUB_DECKS_ENABLED=true``). A rank gives **no permission**:
the merge, deploy and secret gates, the fleet ACL, the pace, individual pauses, claims and the RAGloader sole-writer
rule are exactly as before. Nothing in the Hub reads a rank to decide what an agent may do.

* The admin key writes anything. A personalist (``HUB_PERSONALIST``, comma list) rates OTHER agents: petty, seaman and
  entry ranks and traits directly; a commissioned, warrant or marine rank, or any change to an agent who holds one,
  is stored as the one pending proposal that the admin decides.
* A write changes only the fields it names. A write that sets a rank needs a mind level at or above the rank's
  ``minMind``. A later trait write may drop mind below it: the view then shows ``below-minimum``, nobody is demoted.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from typing import Any

from . import decks, store
from .store import HubError

PERSONALIST_CLASSES = frozenset({"petty", "seaman", "entry"})  # what a personalist may write directly
MAX_MODEL, MAX_PURPOSE, MAX_NOTE, MAX_ITEMS = 80, 240, 240, 12
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,31}\Z")
FIELDS = ("rank", "acting", "mind", "model", "purpose", "skills", "features", "limits", "reason")

# (class, [(id, label, minMind)]), highest first.
_LADDER = (
    ("commissioned", (("captain", "Captain", 4), ("first-lieutenant", "First Lieutenant", 4),
                      ("second-lieutenant", "Second Lieutenant", 3))),
    ("warrant", (("master", "Sailing Master", 3), ("surgeon", "Surgeon", 3), ("purser", "Purser", 3),
                 ("chaplain", "Chaplain", 3), ("schoolmaster", "Schoolmaster", 3),
                 ("chief-engineer", "Chief Engineer", 3), ("carpenter", "Carpenter", 3),
                 ("boatswain", "Boatswain", 3), ("gunner", "Gunner", 3), ("sailmaker", "Sailmaker", 3),
                 ("personalist", "Personalist", 3), ("pilot", "Pilot", 3))),
    ("marine", (("captain-of-marines", "Captain of Marines", 3),)),
    ("petty", (("quartermaster", "Quartermaster", 2), ("coxswain", "Coxswain", 2),
               ("masters-mate", "Master's Mate", 2), ("surgeons-mate", "Surgeon's Mate", 2),
               ("carpenters-mate", "Carpenter's Mate", 2), ("engineers-mate", "Engineer's Mate", 2),
               ("gunners-mate", "Gunner's Mate", 2), ("boatswains-mate", "Boatswain's Mate", 2),
               ("clerk", "Clerk", 2))),
    ("seaman", (("able-seaman", "Able Seaman", 2), ("ordinary-seaman", "Ordinary Seaman", 1))),
    ("entry", (("midshipman", "Midshipman", 3), ("landsman", "Landsman", 1))),
)
CATALOGUE = [{"id": i, "label": label, "class": cls, "minMind": mind, "order": n} for n, (cls, i, label, mind) in
             enumerate(((cls, *r) for cls, rows in _LADDER for r in rows), 1)]
RANKS = {r["id"]: r for r in CATALOGUE}

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_service (
    agent_id      TEXT PRIMARY KEY,
    rank          TEXT,
    acting        INTEGER NOT NULL DEFAULT 0,
    mind          INTEGER,
    model         TEXT NOT NULL DEFAULT '',
    purpose       TEXT NOT NULL DEFAULT '',
    skills_json   TEXT NOT NULL DEFAULT '[]',
    features_json TEXT NOT NULL DEFAULT '[]',
    limits        TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    rated_by      TEXT,
    rated_at      TEXT,
    pending_json  TEXT
);
"""


def enabled() -> bool:
    return decks.enabled() and os.environ.get("HUB_RANKS_ENABLED", "").strip().lower() == "true"


def require_enabled() -> None:
    if not enabled():
        raise HubError("NOT_FOUND", "Ranks are not enabled on this hub", 404)


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def personalists() -> set[str]:
    raw = os.environ.get("HUB_PERSONALIST", "")
    return {a.strip().lower() for a in raw.split(",") if a.strip()} - {"admin", decks.SYSTEM_SENDER}


# --- validation ------------------------------------------------------------------

def _line(value: Any, label: str, limit: int) -> str:
    text = decks._no_secret(decks._text(value, label, limit), label)
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in text):
        raise HubError("INVALID_PARAMS", f"{label} contains control characters")
    return text


def _slug(value: Any, label: str) -> str:
    if not isinstance(value, str) or not SLUG.match(value):
        raise HubError("INVALID_PARAMS", f"{label} must be 1-32 characters of a-z, 0-9 and -")
    return decks._no_secret(value, label)


def _items(value: Any, label: str) -> list:
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise HubError("INVALID_PARAMS", f"{label} must be a list of at most {MAX_ITEMS}")
    return value


def _unique(names: list[str], label: str) -> None:
    if len(set(names)) != len(names):
        raise HubError("INVALID_PARAMS", f"{label} contains a duplicate")


def _skills(value: Any) -> list[dict]:
    out = []
    for item in _items(value, "skills"):
        if not isinstance(item, dict) or "name" not in item or set(item) - {"name", "proven"}:
            raise HubError("INVALID_PARAMS", "each skill is {name, proven}")
        if not isinstance(item.get("proven", False), bool):
            raise HubError("INVALID_PARAMS", "proven must be true or false")
        out.append({"name": _slug(item["name"], "skill name"), "proven": item.get("proven", False)})
    _unique([s["name"] for s in out], "skills")
    return out


def check(data: Any) -> dict:
    """The named fields in their stored form. Unknown fields, bad values and credentials are refused."""
    if not isinstance(data, dict) or not data or set(data) - set(FIELDS):
        raise HubError("INVALID_PARAMS", "Provide any of: " + ", ".join(FIELDS))
    out: dict[str, Any] = {}
    if "rank" in data:
        if data["rank"] is not None and (not isinstance(data["rank"], str) or data["rank"] not in RANKS):
            raise HubError("INVALID_PARAMS", "Unknown rank")
        out["rank"] = data["rank"]
    if "acting" in data:
        if not isinstance(data["acting"], bool):
            raise HubError("INVALID_PARAMS", "acting must be true or false")
        out["acting"] = data["acting"]
    if "mind" in data:
        if data["mind"] is not None and (type(data["mind"]) is not int or not 1 <= data["mind"] <= 4):
            raise HubError("INVALID_PARAMS", "mind must be 1, 2, 3, 4 or null")
        out["mind"] = data["mind"]
    for field, limit in (("model", MAX_MODEL), ("purpose", MAX_PURPOSE), ("limits", MAX_NOTE), ("reason", MAX_NOTE)):
        if field in data:
            out[field] = _line(data[field], field, limit)
    if "skills" in data:
        out["skills"] = _skills(data["skills"])
    if "features" in data:
        out["features"] = [_slug(f, "feature") for f in _items(data["features"], "features")]
        _unique(out["features"], "features")
    return out


# --- records ---------------------------------------------------------------------

def _record(row) -> dict:
    if row is None:
        return {"rank": None, "acting": False, "mind": None, "model": "", "purpose": "", "skills": [], "features": [],
                "limits": "", "reason": "", "ratedBy": None, "ratedAt": None, "pending": None}
    return {"rank": row["rank"], "acting": bool(row["acting"]), "mind": row["mind"], "model": row["model"],
            "purpose": row["purpose"], "skills": json.loads(row["skills_json"]),
            "features": json.loads(row["features_json"]), "limits": row["limits"], "reason": row["reason"],
            "ratedBy": row["rated_by"], "ratedAt": row["rated_at"],
            "pending": json.loads(row["pending_json"]) if row["pending_json"] else None}


def _load(conn, agent: str) -> dict:
    return _record(conn.execute("SELECT * FROM agent_service WHERE agent_id=?", (agent,)).fetchone())


def _save(conn, agent: str, rec: dict) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO agent_service(agent_id,rank,acting,mind,model,purpose,skills_json,features_json,limits,"
        "reason,rated_by,rated_at,pending_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (agent, rec["rank"], int(rec["acting"]), rec["mind"], rec["model"], rec["purpose"], json.dumps(rec["skills"]),
         json.dumps(rec["features"]), rec["limits"], rec["reason"], rec["ratedBy"], rec["ratedAt"],
         json.dumps(rec["pending"]) if rec["pending"] else None))


def _view(rec: dict, *, admin: bool) -> dict | None:
    rank = RANKS.get(rec["rank"] or "")
    empty = not rank and rec["mind"] is None and not any(
        rec[k] for k in ("model", "purpose", "skills", "features", "limits"))
    if empty and not (admin and rec["pending"]):
        return None
    low = rank is not None and (rec["mind"] is None or rec["mind"] < rank["minMind"])
    out = {
        "rank": rank["id"] if rank else None, "rankLabel": rank["label"] if rank else None,
        "rankClass": rank["class"] if rank else None, "order": rank["order"] if rank else None,
        **{k: rec[k] for k in ("acting", "mind", "model", "purpose", "skills", "features", "limits", "ratedBy",
                               "ratedAt")},
        "flags": ["below-minimum"] if low else [],
    }
    if admin:
        out["reason"] = rec["reason"]
        out["pending"] = rec["pending"]
    return out


def views(conn, *, admin: bool = False) -> dict[str, dict | None]:
    """Service views by agent id; an agent that is missing here has no record (null)."""
    return {r["agent_id"]: _view(_record(r), admin=admin) for r in conn.execute("SELECT * FROM agent_service")}


def overview(*, admin: bool = False) -> dict:
    """The catalogue and the muster list: every registered agent with its service view."""
    with store.connect() as conn:
        service = views(conn, admin=admin)
        muster = [{"agent": a, "displayName": name, "service": service.get(a)}
                  for a, name in sorted(decks._names(conn).items())]
        return {"version": decks._version(conn), "grantsPermission": False, "ranks": CATALOGUE, "muster": muster}


# --- writes ----------------------------------------------------------------------

def _merge(cur: dict, patch: dict) -> dict:
    """The record after the patch, or an error when the result breaks a rule."""
    new = {**cur, **patch}
    rank = RANKS.get(new["rank"] or "")
    if not rank:
        if patch.get("acting"):
            raise HubError("INVALID_PARAMS", "acting needs a rank")
        new["acting"] = False
        return new
    if new["mind"] is None:
        raise HubError("INVALID_PARAMS", "A rank needs a mind level (1-4)")
    if "rank" in patch and new["mind"] < rank["minMind"]:
        raise HubError("INVALID_PARAMS", f"{rank['label']} needs a mind level of at least {rank['minMind']}")
    return new


def _complete(cur: dict, patch: dict) -> dict:
    """Spell out what a new rank resets: acting, and the reason that belonged to the old rating."""
    if "rank" not in patch:
        return patch
    changed = patch["rank"] != cur["rank"]
    return {**({"acting": False, "reason": ""} if changed else {}), **patch}


def _summary(patch: dict) -> str:
    """For the audit: rank, acting and mind with their values, other fields by name only."""
    out = [f"{k}={patch[k]}" for k in ("rank", "acting", "mind") if k in patch]
    return " ".join(out + [k for k in FIELDS[3:] if k in patch])


def _require_agent(conn, agent: str) -> None:
    if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent,)).fetchone():
        raise HubError("AGENT_NOT_FOUND", f"Agent '{agent}' is not registered", 404)


def _class(rank: str | None) -> str | None:
    return RANKS[rank]["class"] if rank in RANKS else None


def _apply(conn, agent: str, cur: dict, patch: dict, actor: str, action: str, detail: str = "") -> dict:
    new = {**_merge(cur, patch), "ratedBy": actor, "ratedAt": store.now()}
    _save(conn, agent, new)
    decks._audit(conn, actor, action, None, agent, detail + _summary(patch))
    decks._bump(conn)
    return new


def set_service(agent: Any, data: Any, actor: str) -> dict:
    """The admin's write. A pending proposal stays pending until it is decided or replaced."""
    agent, patch = decks._agent_id(agent), check(data)
    with store.tx() as conn:
        _require_agent(conn, agent)
        cur = _load(conn, agent)
        new = _apply(conn, agent, cur, _complete(cur, patch), actor, "rank.set")
        return {"agent": agent, "version": decks._version(conn), "service": _view(new, admin=True)}


def rate(agent: Any, data: Any, caller: str, actor: str, *, selves: frozenset | set = frozenset()) -> dict:
    """A personalist's write: applied for the lower ranks, stored as a proposal for the senior ones."""
    if caller not in personalists():
        raise HubError("FORBIDDEN", "Only the personalist may rate agents", 403)
    agent = decks._agent_id(agent)
    if agent == caller or agent in selves:
        raise HubError("FORBIDDEN", "A personalist cannot rate itself", 403)
    patch = check(data)
    with store.tx() as conn:
        _require_agent(conn, agent)
        cur = _load(conn, agent)
        patch = _complete(cur, patch)
        classes = {_class(cur["rank"]), _class(patch.get("rank"))} - {None}
        if classes <= PERSONALIST_CLASSES:
            new = _apply(conn, agent, cur, patch, actor, "rank.set")
            return {"agent": agent, "status": "applied", "version": decks._version(conn),
                    "service": _view(new, admin=False)}
        _merge(cur, patch)  # refuse now what could never be approved
        ts = store.now()
        _save(conn, agent, {**cur, "pending": {**patch, "proposedBy": actor, "proposedAt": ts}})
        decks._audit(conn, actor, "rank.propose", None, agent, _summary(patch))
        return {"agent": agent, "status": "pending", "proposedAt": ts, "version": decks._bump(conn),
                "service": _view(cur, admin=False)}


def decide(agent: Any, data: Any, actor: str) -> dict:
    """The admin approves or rejects exactly the proposal it saw (``proposedAt``)."""
    agent = decks._agent_id(agent)
    if (not isinstance(data, dict) or set(data) != {"approve", "proposedAt"} or not isinstance(data["approve"], bool)
            or not isinstance(data["proposedAt"], str)):
        raise HubError("INVALID_PARAMS", "Send approve (true or false) and proposedAt")
    with store.tx() as conn:
        _require_agent(conn, agent)
        cur = _load(conn, agent)
        pending = cur["pending"]
        if not pending or pending["proposedAt"] != data["proposedAt"]:
            raise HubError("CONFLICT", "That proposal is no longer the pending one; reload and decide again", 409)
        cur = {**cur, "pending": None}
        patch = {k: v for k, v in pending.items() if k in FIELDS}
        by = f"proposed by {pending['proposedBy']}: "
        if data["approve"]:
            cur = _apply(conn, agent, cur, patch, actor, "rank.approve", by)
        else:
            _save(conn, agent, cur)
            decks._audit(conn, actor, "rank.reject", None, agent, by + _summary(patch))
            decks._bump(conn)
        return {"agent": agent, "approved": data["approve"], "version": decks._version(conn),
                "service": _view(cur, admin=True)}
