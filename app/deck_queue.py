"""Deck queues: orders sent to a deck wait in its queue and the deck's own rules hand them out.

Off unless ``HUB_DECK_QUEUES=true`` (and ``HUB_DECKS_ENABLED=true``). A queued order is an ordinary A2A task whose
recipient is the deck itself (``deck:<id>``). The *feeder* (``feed``, run on every dispatcher tick and right after a
new order) readdresses it to one agent; from then on the dispatcher, the wake limits, pauses, stand-ins, claims,
gates and the board mirror work on it exactly as on a task sent to that agent directly. There is always one owner.

Every deck has a queue from the moment it exists. How it is worked is the deck's policy (``DEFAULTS``, ``clean``):

    mode          duty    the agent on duty gets the orders: in charge, else commsmate, leader, mate, then ``workers``
                  spread  orders are dealt out to ``workers`` (or every member who can be woken), least busy first
                  lead    one notice to the agent on duty; he deals the orders out, or members take them
                  hold    nothing leaves the queue
    workers       members who may get orders
    routes        {skill: member} for orders of one kind
    wake          auto    the agent is woken the usual way; inbox: no wake, he finds the order at his next check
    maxPerAgent, maxInProgress   orders in hand at one time, per agent and for the deck
    minPace       lowest fleet speed at which the queue runs
    startAt, startAfterMinutes   start when this many orders wait, or the oldest waited this long
    hours         "22:00-06:00", Prague time; empty = any time
    returnMinutes an order nobody took goes back to the queue, to someone else; after MAX_TRIES it is *stuck*
    stallMinutes  when the deck watch tells the officer in charge of ``HUB_DECK_WATCH`` (default commsbridge)
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import decks, gates, links, pace, store, work
from .store import HubError

PREFIX = "deck:"
MODES = ("duty", "spread", "lead", "hold")
PACES = ("stop", "standby", "dev_slow", "slow", "half", "full")
DEFAULTS: dict[str, Any] = {
    "mode": "duty", "workers": [], "routes": {}, "wake": "auto", "maxPerAgent": 3, "maxInProgress": 6,
    "minPace": "dev_slow", "startAt": 1, "startAfterMinutes": 0, "hours": "", "returnMinutes": 60, "stallMinutes": 120,
}
RANGES = {"maxPerAgent": (1, 20), "maxInProgress": (1, 100), "startAt": (1, 200), "startAfterMinutes": (0, 10080),
          "returnMinutes": (10, 1440), "stallMinutes": (30, 10080)}
# Content work rests at DEV SLOW (docs/connect-an-agent.md), so these decks start one step higher.
CONTENT_DECKS = {"ragcontentingest", "librarycrewdeck"}
MAX_TRIES, MAX_QUEUED, MAX_BULK = 3, 1000, 200
MAX_ITEM, MAX_TITLE, MAX_INTRO = 4000, 120, 4000
NOTICE_SKILL, REPORT_SKILL, WATCH_SKILL = "deck-queue", "batch-report", "deck-stalled"
WATCH_KEY, WATCH_REPEAT_HOURS = "deck_watch", 6
RAG_WRITE, RAG_WRITER = "rag-write", "grokragloader"
TZ = ZoneInfo("Europe/Prague")
HOURS_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
BUSY = (store.SUBMITTED, store.WORKING)


def enabled() -> bool:
    return decks.enabled() and os.environ.get("HUB_DECK_QUEUES", "").strip().lower() == "true"


def require_enabled() -> None:
    if not enabled():
        raise HubError("NOT_FOUND", "Deck queues are not enabled on this hub", 404)


def ref(deck_id: str) -> str:
    return PREFIX + deck_id


def is_ref(agent: Any) -> bool:
    return isinstance(agent, str) and agent.startswith(PREFIX)


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _ago(now: datetime, minutes: float) -> str:
    return _ts(now - timedelta(minutes=minutes))


# --- policy ------------------------------------------------------------------------

def default_policy(deck_id: str) -> dict:
    return {**json.loads(json.dumps(DEFAULTS)), **({"minPace": "slow"} if deck_id in CONTENT_DECKS else {})}


def ensure(conn: sqlite3.Connection, deck_id: str, actor: str = "hub") -> None:
    """Called in the transaction that creates a deck, and for decks that are older than the queues."""
    conn.execute("INSERT OR IGNORE INTO deck_queues(deck_id, policy_json, updated_at, updated_by) VALUES (?,?,?,?)",
                 (deck_id, json.dumps(default_policy(deck_id)), store.now(), actor))


def init() -> None:
    if not decks.enabled():
        return
    with store.tx() as conn:
        for r in conn.execute("SELECT id FROM decks").fetchall():
            ensure(conn, r["id"])


def _row(conn, deck_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM deck_queues WHERE deck_id=?", (deck_id,)).fetchone()


def policy_of(conn, deck_id: str) -> dict:
    row = _row(conn, deck_id)
    try:
        saved = json.loads(row["policy_json"]) if row else {}
    except ValueError:
        saved = {}
    return {**default_policy(deck_id), **{k: v for k, v in saved.items() if k in DEFAULTS}}


def clean(conn, deck_id: str, data: Any, members: set[str] | None = None) -> dict:
    """The requested changes, checked. Only known fields, only members of this deck."""
    if not isinstance(data, dict) or not data or set(data) - set(DEFAULTS):
        raise HubError("INVALID_PARAMS", "Provide any of: " + ", ".join(DEFAULTS))
    members = set(_members(conn, deck_id)) if members is None else members
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key in RANGES:
            low, high = RANGES[key]
            if type(value) is not int or not low <= value <= high:
                raise HubError("INVALID_PARAMS", f"{key} must be a whole number from {low} to {high}")
        elif key in ("mode", "wake", "minPace"):
            choices = {"mode": MODES, "wake": ("auto", "inbox"), "minPace": PACES[2:]}[key]
            if value not in choices:
                raise HubError("INVALID_PARAMS", f"{key} must be one of: " + ", ".join(choices))
        elif key == "hours":
            value = value or ""
            if not isinstance(value, str) or (value and not HOURS_RE.match(value)):
                raise HubError("INVALID_PARAMS", 'hours must look like "22:00-06:00", or be empty')
        elif key == "workers":
            if not isinstance(value, list) or len(value) > 50:
                raise HubError("INVALID_PARAMS", "workers must be a list of agent ids")
            value = list(dict.fromkeys(decks._agent_id(v) for v in value))
        else:  # routes
            if not isinstance(value, dict) or len(value) > 30 or any(
                    not isinstance(k, str) or not 0 < len(k) <= 64 for k in value):
                raise HubError("INVALID_PARAMS", "routes must map a skill to an agent id")
            value = {k.strip().lower(): decks._agent_id(v) for k, v in value.items()}
        named = value if key == "workers" else value.values() if key == "routes" else ()
        strangers = sorted(set(named) - members)
        if strangers:
            raise HubError("INVALID_PARAMS", f"{key}: not a member of this deck: " + ", ".join(strangers))
        out[key] = value
    return out


def set_policy(deck_id: str, data: Any, actor: str) -> dict:
    write_policy(deck_id, data, actor)
    feed()
    return view(deck_id)


def write_policy(deck_id: str, data: Any, actor: str) -> None:
    require_enabled()
    with store.tx() as conn:
        decks._deck_row(conn, deck_id)
        ensure(conn, deck_id)
        changes = clean(conn, deck_id, data)
        conn.execute("UPDATE deck_queues SET policy_json=?, updated_at=?, updated_by=?, running=0 WHERE deck_id=?",
                     (json.dumps({**policy_of(conn, deck_id), **changes}), store.now(), actor, deck_id))
        decks._audit(conn, actor, "queue.policy", deck_id, None, json.dumps(changes, ensure_ascii=False))
        decks._bump(conn)


# --- who may do what ----------------------------------------------------------------

def holder(conn, deck_id: str) -> str | None:
    """The agent in charge of the deck (handover record), else its leader."""
    from . import handover
    deck = conn.execute("SELECT * FROM decks WHERE id=?", (deck_id,)).fetchone()
    if not deck:
        return None
    if handover.enabled():
        return handover._holder(handover._load(conn)["decks"].get(deck_id), deck)
    return deck["leader"]


def watch_deck() -> str:
    return (os.environ.get("HUB_DECK_WATCH") or "commsbridge").strip().lower()


def role_of(conn, who: str, deck_id: str) -> str | None:
    """'officer' may run every deck's queue, 'lead' his own deck's, 'member' may see and take, None nothing.

    Officers: the admin, the deck officers, and whoever is in charge of the watch deck right now."""
    if who == "admin" or who in decks.officers() or who == holder(conn, watch_deck()):
        return "officer"
    deck = conn.execute("SELECT * FROM decks WHERE id=?", (deck_id,)).fetchone()
    if deck and who in (deck["leader"], deck["mate"], deck["commsmate"], holder(conn, deck_id)):
        return "lead"
    row = conn.execute("SELECT deck_id FROM deck_members WHERE agent_id=?", (who,)).fetchone()
    return "member" if row and row["deck_id"] == deck_id else None


def require_role(who: str, deck_id: str, *roles: str) -> str:
    require_enabled()
    with store.connect() as conn:
        decks._deck_row(conn, deck_id)
        role = role_of(conn, who, deck_id)
    if role not in roles:
        raise HubError("FORBIDDEN", "Only " + {"officer": "the officer in charge", "lead": "the deck's lead",
                                               "member": "members of the deck"}[roles[-1]] + " may do this", 403)
    return role


def vouched(task: dict) -> bool:
    """A Claude or Cursor run may start for this order although the sender is not on the role's own list: Marek sent
    it to the deck, and the deck's rules (or its lead) chose the agent. Orders from agents keep their sender rules."""
    if not enabled():
        return False
    try:
        with store.connect() as conn:
            r = conn.execute("SELECT t.from_agent, t.to_agent, i.fed_to FROM deck_queue_items i "
                             "JOIN tasks t ON t.id=i.task_id WHERE i.task_id=?", (task.get("id"),)).fetchone()
    except sqlite3.Error:
        return False
    return bool(r and r["from_agent"] in ("admin", "helm") and r["fed_to"] and r["fed_to"] == r["to_agent"])


# --- putting orders in ---------------------------------------------------------------

def target(agent_ref: str) -> str:
    """``deck:<id>`` checked and normalised; the recipient of a queued task."""
    deck_id = agent_ref.split(":", 1)[1].strip().lower()
    with store.connect() as conn:
        if not conn.execute("SELECT 1 FROM decks WHERE id=?", (deck_id,)).fetchone():
            raise HubError("NOT_FOUND", f"Unknown deck '{deck_id}'", 404)
        if _count_waiting(conn, deck_id) >= MAX_QUEUED:
            raise HubError("QUEUE_FULL", f"The queue of '{deck_id}' is full ({MAX_QUEUED})", 409)
    return ref(deck_id)


def _count_waiting(conn, deck_id: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM tasks WHERE to_agent=? AND state=?",
                        (ref(deck_id), store.SUBMITTED)).fetchone()[0]


def may_bulk(conn, who: str, deck_id: str) -> bool:
    from . import spawner
    return role_of(conn, who, deck_id) in ("officer", "lead") or who in spawner.officers()


def bulk(deck_id: str, who: str, data: Any) -> dict:
    """One batch of orders, all or nothing. The same ``key`` from the same sender returns the first batch."""
    require_enabled()
    if not isinstance(data, dict):
        raise HubError("INVALID_PARAMS", "Provide title and items")
    title = decks._no_secret(decks._text(data.get("title"), "title", MAX_TITLE, required=True), "title")
    intro = decks._no_secret(decks._text(data.get("intro"), "intro", MAX_INTRO, multiline=True), "intro")
    skill = decks._text(data.get("skill"), "skill", 64) or None
    key = decks._text(data.get("key"), "key", 128) or None
    urgent = data.get("urgent", False)
    items = data.get("items")
    if type(urgent) is not bool:
        raise HubError("INVALID_PARAMS", "urgent must be true or false")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_BULK:
        raise HubError("INVALID_PARAMS", f"items must be a list of 1 to {MAX_BULK} texts")
    if skill in (NOTICE_SKILL, REPORT_SKILL, WATCH_SKILL, "handover", "speed-order", "helm-message", "chat-link") or \
            gates.detect_gate(skill, data):
        raise HubError("INVALID_PARAMS", "This kind of order cannot be sent as a batch")
    shared, kit, orders = links.clean(data.get("files")), links.toolkit(data.get("toolkit")), []
    for n, item in enumerate(items, 1):  # a text, or {"text", "files", "toolkit"}: orders and links only, never data
        item = {"text": item} if isinstance(item, str) else item
        if not isinstance(item, dict) or set(item) - {"text", "files", "toolkit"}:
            raise HubError("INVALID_PARAMS", f"item {n} must be a text, or text with files and toolkit")
        text = decks._text(item.get("text"), f"item {n}", MAX_ITEM, required=True, multiline=True)
        orders.append((decks._no_secret(text, f"item {n}"), *links.extras(
            [*shared, *links.clean(item.get("files"))], links.toolkit(item["toolkit"]) if item.get("toolkit") else kit)))
    with store.tx() as conn:
        decks._deck_row(conn, deck_id)
        if not may_bulk(conn, who, deck_id):
            raise HubError("FORBIDDEN", "Only officers and the deck's lead may send a batch", 403)
        if key:
            old = conn.execute("SELECT id, deck_id FROM deck_batches WHERE from_agent=? AND key=?", (who, key)).fetchone()
            if old:
                return {**_batch(conn, old["id"]), "repeated": True}
        if _count_waiting(conn, deck_id) + len(orders) > MAX_QUEUED:
            raise HubError("QUEUE_FULL", f"The queue would pass {MAX_QUEUED} orders", 409)
        ts = store.now()
        batch = uuid.uuid4().hex[:12]
        context = f"batch-{batch}"
        conn.execute("INSERT INTO deck_batches(id, deck_id, title, from_agent, key, total, created_at) VALUES (?,?,?,?,?,?,?)",
                     (batch, deck_id, title, who, key, len(orders), ts))
        for n, (text, extra, brought) in enumerate(orders, 1):
            body = f"{title} ({n}/{len(orders)})\n\n" + (f"{intro}\n\n" if intro else "") + text
            task_id = store.insert_task(
                conn, who, ref(deck_id), {"parts": [{"text": body}, *extra]}, context, skill, None,
                {"deckBatch": {"id": batch, "n": n, "of": len(orders), "deck": deck_id}, **brought})
            _item(conn, task_id, deck_id, ts, batch=batch, priority=1 if urgent else 0)
        decks._audit(conn, who, "queue.batch", deck_id, None, f"{len(orders)}x {title}")
    feed(only=deck_id)
    with store.connect() as conn:
        return _batch(conn, batch)


def _item(conn, task_id: str, deck_id: str, ts: str, *, batch: str | None = None, priority: int = 0) -> None:
    conn.execute("INSERT OR IGNORE INTO deck_queue_items(task_id, deck_id, batch_id, priority, queued_at) "
                 "VALUES (?,?,?,?,?)", (task_id, deck_id, batch, priority, ts))


def _batch(conn, batch_id: str) -> dict:
    b = conn.execute("SELECT * FROM deck_batches WHERE id=?", (batch_id,)).fetchone()
    if not b:
        raise HubError("NOT_FOUND", "Unknown batch", 404)
    n = {"waiting": 0, "inProgress": 0, "needsAnswer": 0, "done": 0, "failed": 0, "canceled": 0}
    for r in conn.execute("SELECT t.state, t.to_agent, COUNT(*) AS c FROM deck_queue_items i JOIN tasks t ON t.id=i.task_id "
                          "WHERE i.batch_id=? GROUP BY t.state, t.to_agent", (batch_id,)):
        state = r["state"]
        kind = ("waiting" if is_ref(r["to_agent"]) and state == store.SUBMITTED else "done" if state == store.COMPLETED
                else "canceled" if state == store.CANCELED else "failed" if state in store.TERMINAL
                else "needsAnswer" if state in (store.INPUT_REQUIRED, store.AUTH_REQUIRED) else "inProgress")
        n[kind] += r["c"]
    return {"id": b["id"], "deck": b["deck_id"], "title": b["title"], "from": b["from_agent"], "total": b["total"],
            "context": f"batch-{b['id']}", "createdAt": b["created_at"], "finishedAt": b["finished_at"], **n}


def batch_view(batch_id: str, who: str) -> dict:
    require_enabled()
    with store.connect() as conn:
        out = _batch(conn, batch_id)
        out["work"] = work.total(conn, [r["task_id"] for r in conn.execute(
            "SELECT task_id FROM deck_queue_items WHERE batch_id=?", (batch_id,))])
        if who != out["from"] and role_of(conn, who, out["deck"]) is None:
            raise HubError("NOT_FOUND", "Unknown batch", 404)
    return out


def cancel_batch(batch_id: str, who: str) -> dict:
    """Cancel what still waits in the queue. Orders already in somebody's hands are left to him."""
    require_enabled()
    with store.tx() as conn:
        b = _batch(conn, batch_id)
        if who != b["from"] and role_of(conn, who, b["deck"]) not in ("officer", "lead"):
            raise HubError("FORBIDDEN", "Only the sender, the deck's lead or an officer may cancel a batch", 403)
        ts = store.now()
        rows = conn.execute("SELECT t.id FROM deck_queue_items i JOIN tasks t ON t.id=i.task_id "
                            "WHERE i.batch_id=? AND t.state=? AND t.to_agent LIKE 'deck:%'",
                            (batch_id, store.SUBMITTED)).fetchall()
        for r in rows:
            conn.execute("UPDATE tasks SET state=?, updated_at=? WHERE id=?", (store.CANCELED, ts, r["id"]))
            store._event(conn, r["id"], who, "canceled")
        return {**_batch(conn, batch_id), "canceledNow": len(rows)}


# --- handing orders out -------------------------------------------------------------------

def _wakeable(conn, policy: dict, agent: str | None) -> bool:
    """Registered, not paused, not a service, and somebody the hub can wake."""
    from . import dispatch
    if not agent:
        return False
    row = conn.execute("SELECT kind FROM agents WHERE id=?", (agent,)).fetchone()
    return bool(row and row["kind"] != "service" and not store._agent_dispatch_blocked(policy, agent)
                and dispatch.kind_of(agent) != "none")


def _failing(conn) -> set[str]:
    """Agents whose last wakes failed (asleep or broken): used only when nobody else is left."""
    from . import dispatch
    health = dispatch._get_json(conn, dispatch.HEALTH_KEY, {})
    return {a for a, h in health.items() if isinstance(h, dict) and h.get("state") == "failing"}


def duty_chain(conn, deck_id: str, p: dict) -> list[str]:
    deck = conn.execute("SELECT * FROM decks WHERE id=?", (deck_id,)).fetchone()
    chain = [holder(conn, deck_id), deck["commsmate"], deck["leader"], deck["mate"], *p["workers"]]
    return list(dict.fromkeys(a for a in chain if a))


def _members(conn, deck_id: str) -> list[str]:
    return [r["agent_id"] for r in conn.execute(
        "SELECT agent_id FROM deck_members WHERE deck_id=? ORDER BY agent_id", (deck_id,))]


def _in_hand(conn, deck_id: str) -> dict[str, int]:
    marks = ",".join("?" * len(BUSY))
    return {r["to_agent"]: r["c"] for r in conn.execute(
        f"SELECT t.to_agent, COUNT(*) AS c FROM deck_queue_items i JOIN tasks t ON t.id=i.task_id WHERE i.deck_id=? "
        f"AND t.state IN ({marks}) AND t.to_agent NOT LIKE 'deck:%' GROUP BY t.to_agent", (deck_id, *BUSY))}


def _waiting(conn, deck_id: str, *, stuck: bool = False) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT t.id, t.skill, t.from_agent, t.created_at, i.batch_id, i.priority, i.tried, i.queued_at, i.stuck "
        "FROM tasks t JOIN deck_queue_items i ON i.task_id=t.id WHERE t.to_agent=? AND t.state=? AND t.gate IS NULL "
        "AND i.stuck=? ORDER BY i.priority DESC, t.created_at, t.rowid", (ref(deck_id), store.SUBMITTED, int(stuck))).fetchall()


def in_hours(hours: str, now: datetime) -> bool:
    m = HOURS_RE.match(hours or "")
    if not m:
        return True
    local = now.astimezone(TZ)
    at, start, end = local.hour * 60 + local.minute, int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
    return start <= at < end if start < end else (at >= start or at < end) if start > end else True


def _closed(policy: dict, p: dict, now: datetime) -> str | None:
    """Why the queue rests now by its own rules, or None. These rests are never reported as a stall."""
    if p["mode"] == "hold":
        return "on hold"
    speed = pace.base_name(policy)
    if speed == "custom":
        levers = policy.get("levers") or {}
        if levers.get("spawn") is False or 0 in (levers.get("maxHour"), levers.get("maxDay")):
            return "runs are switched off"
    elif PACES.index(speed) < PACES.index(p["minPace"]):
        return f"waits for speed {p['minPace'].replace('_', ' ').upper()}"
    return None if in_hours(p["hours"], now) else f"open {p['hours']}"


def _give(conn, task_id: str, deck_id: str, agent: str, ts: str, wake: str, by: str = "hub") -> bool:
    """Readdress a queued order to one agent. The guard makes a second hand-out of the same order impossible."""
    t = store._load(conn, task_id)
    meta = json.loads(t["metadata_json"] or "{}")
    meta["deckQueue"] = {"deck": deck_id, "to": agent, "at": ts}
    meta.pop("delivery", None)
    meta.pop("standin", None)  # a stand-in move belonged to an earlier owner
    cur = conn.execute("UPDATE tasks SET to_agent=?, metadata_json=?, updated_at=? WHERE id=? AND to_agent=? AND state=? "
                       "AND gate IS NULL", (agent, json.dumps(meta), ts, task_id, t["to_agent"], store.SUBMITTED))
    if cur.rowcount != 1:
        return False
    conn.execute("UPDATE deck_queue_items SET deck_id=?, fed_to=?, fed_at=?, stuck=0, wake=? WHERE task_id=?",
                 (deck_id, agent, ts, wake, task_id))
    _forget_delivery(conn, task_id)
    store._event(conn, task_id, by, "deck.fed", {"deck": deck_id, "to": agent})
    return True


def _forget_delivery(conn, task_id: str) -> None:
    try:
        conn.execute("DELETE FROM dispatch_deliveries WHERE task_id=?", (task_id,))
    except sqlite3.OperationalError:  # pragma: no cover - dispatch.init() has not run
        pass


def _take_back(conn, deck_id: str, p: dict, now: datetime) -> int:
    """Orders handed out but never taken return to the queue, so that somebody else gets them."""
    n = 0
    for r in conn.execute(
            "SELECT i.*, t.to_agent FROM deck_queue_items i JOIN tasks t ON t.id=i.task_id WHERE i.deck_id=? AND t.state=? "
            "AND t.gate IS NULL AND t.to_agent NOT LIKE 'deck:%' AND i.fed_at<? AND "
            "(SELECT role FROM messages m WHERE m.task_id=t.id ORDER BY seq DESC LIMIT 1)!=?",
            (deck_id, store.SUBMITTED, _ago(now, p["returnMinutes"]), store.ROLE_AGENT)).fetchall():
        tried = [*json.loads(r["tried"]), r["to_agent"]]
        ts = _ts(now)
        conn.execute("UPDATE tasks SET to_agent=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                     (ref(deck_id), ts, r["task_id"]))
        conn.execute("UPDATE deck_queue_items SET tried=?, stuck=?, fed_to=NULL, fed_at=NULL, queued_at=? WHERE task_id=?",
                     (json.dumps(tried), int(len(tried) >= MAX_TRIES), ts, r["task_id"]))
        _forget_delivery(conn, r["task_id"])
        store._event(conn, r["task_id"], "hub", "deck.returned", {"deck": deck_id, "from": r["to_agent"]})
        n += 1
    return n


def _pick(conn, policy: dict, p: dict, deck_id: str, order: sqlite3.Row, hand: dict[str, int], failing: set[str]) -> str | None:
    skill = (order["skill"] or "").strip().lower()
    tried = set(json.loads(order["tried"]))
    if skill == RAG_WRITE:  # one writer, always
        names = [RAG_WRITER] if RAG_WRITER in _members(conn, deck_id) else []
        tried = set()
    elif skill in p["routes"]:
        names = [p["routes"][skill]]
        tried = set()
    elif p["mode"] == "spread":
        names = p["workers"] or _members(conn, deck_id)
    else:
        names = duty_chain(conn, deck_id, p)
    names = [a for a in names if _wakeable(conn, policy, a)]
    for pool in ([a for a in names if a not in failing and a not in tried], [a for a in names if a not in tried], names):
        if pool:
            break
    else:
        return None
    if p["mode"] == "spread" and len(pool) > 1:
        pool = sorted(pool, key=lambda a: (hand.get(a, 0), names.index(a)))
    best = pool[0]
    return best if hand.get(best, 0) < p["maxPerAgent"] else None


def _feed_deck(conn, deck_id: str, policy: dict, now: datetime, failing: set[str]) -> list[dict]:
    p = policy_of(conn, deck_id)
    ts = _ts(now)
    for r in conn.execute("SELECT id FROM tasks t WHERE to_agent=? AND NOT EXISTS (SELECT 1 FROM deck_queue_items i "
                          "WHERE i.task_id=t.id)", (ref(deck_id),)).fetchall():
        _item(conn, r["id"], deck_id, ts)
    _take_back(conn, deck_id, p, now)
    waiting = _waiting(conn, deck_id)
    row = _row(conn, deck_id)
    running = bool(row and row["running"])
    if not waiting:
        if running:
            conn.execute("UPDATE deck_queues SET running=0 WHERE deck_id=?", (deck_id,))
        return []
    if _closed(policy, p, now):
        return []
    if not running:
        oldest = min(w["queued_at"] for w in waiting)
        due = len(waiting) >= p["startAt"] or (p["startAfterMinutes"] and oldest <= _ago(now, p["startAfterMinutes"])) \
            or any(w["priority"] for w in waiting)
        if not due:
            return []
        conn.execute("UPDATE deck_queues SET running=1 WHERE deck_id=?", (deck_id,))  # until the queue is empty
        if p["mode"] == "lead":
            _notice(conn, deck_id, p, policy, len(waiting), ts, failing)
    if p["mode"] == "lead":
        return []
    hand, out = _in_hand(conn, deck_id), []
    room = p["maxInProgress"] - sum(hand.values())
    for order in waiting:
        if room <= 0:
            break
        agent = _pick(conn, policy, p, deck_id, order, hand, failing)
        if agent and _give(conn, order["id"], deck_id, agent, ts, p["wake"]):
            hand[agent] = hand.get(agent, 0) + 1
            room -= 1
            out.append({"task": order["id"], "deck": deck_id, "to": agent})
    return out


def _notice(conn, deck_id: str, p: dict, policy: dict, count: int, ts: str, failing: set[str]) -> None:
    """Mode lead: one task for the whole heap, so one wake however many orders wait."""
    chain = [a for a in duty_chain(conn, deck_id, p) if _wakeable(conn, policy, a)]
    to = next((a for a in chain if a not in failing), chain[0] if chain else None)
    if not to:
        return
    _hub_task(conn, to, NOTICE_SKILL, f"deck-{deck_id}", ts,
              f"Fronta paluby {deck_id}: čeká {count} úloh. Rozděl je nebo si vezmi své.\n"
              f"Přehled: deck_queue. Vzít si další: deck_take. Přidělit členovi paluby: deck_dispatch.\n"
              f"Platí tempo flotily, pauzy a brány merge, deploy a secret.", {"deckNotice": {"deck": deck_id}})


def _hub_task(conn, to: str, skill: str, context: str, ts: str, text: str, meta: dict) -> str:
    from . import dispatch
    return dispatch.post_escalation(conn, text, meta, ts, to=to, skill=skill, context=context, sender="hub")


def feed(now: datetime | None = None, *, only: str | None = None) -> list[dict]:
    """One pass over the queues: take back, hand out, close finished batches. Cheap when nothing waits."""
    if not enabled():
        return []
    now = now or datetime.now(timezone.utc)
    out: list[dict] = []
    with store.tx() as conn:
        policy, failing = store._read_pace(conn), _failing(conn)
        for r in conn.execute("SELECT id FROM decks ORDER BY position").fetchall():
            if only in (None, r["id"]):
                out += _feed_deck(conn, r["id"], policy, now, failing)
        _finish_batches(conn, _ts(now))
    return out


def _finish_batches(conn, ts: str) -> None:
    marks = ",".join("?" * len(store.TERMINAL))
    for b in conn.execute(
            f"SELECT * FROM deck_batches b WHERE finished_at IS NULL AND NOT EXISTS (SELECT 1 FROM deck_queue_items i "
            f"JOIN tasks t ON t.id=i.task_id WHERE i.batch_id=b.id AND t.state NOT IN ({marks}))",
            tuple(store.TERMINAL)).fetchall():
        conn.execute("UPDATE deck_batches SET finished_at=? WHERE id=?", (ts, b["id"]))
        n = _batch(conn, b["id"])
        cost = work.total(conn, [r["task_id"] for r in conn.execute(
            "SELECT task_id FROM deck_queue_items WHERE batch_id=?", (b["id"],))])
        if b["from_agent"] not in ("admin", "helm", "hub"):  # Marek sees it in Helm
            _hub_task(conn, b["from_agent"], REPORT_SKILL, n["context"], ts,
                      f"Dávka „{b['title']}“ na palubě {b['deck_id']} je hotová: {n['done']} z {n['total']} splněno, "
                      f"{n['failed']} neúspěšných, {n['canceled']} zrušených. "
                      f"Čas práce {round(cost['seconds'] / 60)} min, tokeny {cost['inputTokens']} dovnitř a "
                      f"{cost['outputTokens']} ven (nahlásilo {cost['tasksWithTokens']} úloh).", {"deckBatchReport": {"id": b["id"]}})


# --- taking and dealing out by hand -------------------------------------------------------------

def take(deck_id: str, who: str, count: Any, lease: int) -> list[dict]:
    """A member takes the next orders himself, already claimed. Works in every mode but hold."""
    require_role(who, deck_id, "officer", "lead", "member")
    if type(count) is not int or not 1 <= count <= 10:
        raise HubError("INVALID_PARAMS", "count must be 1 to 10")
    now = datetime.now(timezone.utc)
    with store.tx() as conn:
        policy, p = store._read_pace(conn), policy_of(conn, deck_id)
        if who not in _members(conn, deck_id):
            raise HubError("FORBIDDEN", "Only members of the deck may take its orders", 403)
        if store._agent_dispatch_blocked(policy, who):
            raise HubError("AGENT_PAUSED", "Agent is paused for new work", 409)
        closed = _closed(policy, p, now)
        if closed:
            raise HubError("QUEUE_CLOSED", f"The queue rests: {closed}", 409)
        hand = _in_hand(conn, deck_id)
        room = min(count, p["maxPerAgent"] - hand.get(who, 0), p["maxInProgress"] - sum(hand.values()))
        mine = [w for w in _waiting(conn, deck_id) if _fits(p, w["skill"], who)][:max(0, room)]
        ids = [w["id"] for w in mine if _give(conn, w["id"], deck_id, who, _ts(now), "inbox", who)]
    return [store.claim(i, who, lease) for i in ids]


def _fits(p: dict, skill: str | None, agent: str) -> bool:
    skill = (skill or "").strip().lower()
    return agent == RAG_WRITER if skill == RAG_WRITE else p["routes"].get(skill, agent) == agent


def dispatch_orders(deck_id: str, who: str, data: Any) -> dict:
    """Give waiting, stuck or untaken orders to an agent, or move them to another deck's queue.

    The deck's lead: to members of his deck, while its queue is open. An officer: to any agent or deck, also on a resting
    queue, but not below the deck's lowest speed: only Marek can start work then. Never touches a claimed order."""
    role = require_role(who, deck_id, "officer", "lead")
    data = data if isinstance(data, dict) else {}
    ids, agent, to_deck = data.get("tasks"), data.get("agent"), data.get("deck")
    if set(data) - {"tasks", "agent", "deck"} or bool(agent) == bool(to_deck) or not isinstance(ids, list) \
            or not 1 <= len(ids) <= MAX_BULK or any(not isinstance(i, str) for i in ids):
        raise HubError("INVALID_PARAMS", f"Provide tasks (1 to {MAX_BULK} ids) and either agent or deck")
    ts, moved, skipped = store.now(), [], []
    with store.tx() as conn:
        policy, p = store._read_pace(conn), policy_of(conn, deck_id)
        if agent:
            agent = decks._agent_id(agent)
            if role == "lead" and agent not in _members(conn, deck_id):
                raise HubError("FORBIDDEN", "The agent must be a member of your deck", 403)
            if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent,)).fetchone():
                raise HubError("AGENT_NOT_FOUND", f"Agent '{agent}' is not registered", 404)
            if store._agent_dispatch_blocked(policy, agent):
                raise HubError("AGENT_PAUSED", "That agent is paused", 409)
            rules = p if role == "lead" else {**p, "mode": "duty", "hours": ""}
            closed = None if who == "admin" else _closed(policy, rules, datetime.now(timezone.utc))
            if closed:
                raise HubError("QUEUE_CLOSED", f"The queue rests: {closed}", 409)
        else:
            if role != "officer":
                raise HubError("FORBIDDEN", "Only the officer in charge may move orders to another deck", 403)
            to_deck = decks._deck_row(conn, str(to_deck))["id"]
        for i in dict.fromkeys(ids):
            t = conn.execute("SELECT t.*, q.deck_id AS q FROM tasks t JOIN deck_queue_items q ON q.task_id=t.id WHERE t.id=?",
                             (i,)).fetchone()
            ok = t is not None and t["q"] == deck_id and t["state"] == store.SUBMITTED and t["gate"] is None
            if ok and (t["skill"] or "").strip().lower() == RAG_WRITE and agent and agent != RAG_WRITER:
                ok = False  # RAGloader is the only writer
            if ok and agent:
                ok = _give(conn, i, deck_id, agent, ts, p["wake"], who)
            elif ok:
                conn.execute("UPDATE tasks SET to_agent=?, updated_at=? WHERE id=?", (ref(to_deck), ts, i))
                conn.execute("UPDATE deck_queue_items SET deck_id=?, fed_to=NULL, fed_at=NULL, stuck=0, tried='[]', "
                             "queued_at=? WHERE task_id=?", (to_deck, ts, i))
                _forget_delivery(conn, i)
                store._event(conn, i, who, "deck.moved", {"from": deck_id, "to": to_deck})
            (moved if ok else skipped).append(i)
        decks._audit(conn, who, "queue.dispatch", deck_id, agent, f"{len(moved)} to {agent or 'deck ' + str(to_deck)}")
    feed()
    return {"moved": moved, "skipped": skipped, "to": agent or ref(to_deck)}


def retire(conn, deck_id: str, default: str) -> None:
    """A deleted deck's open orders go to the default deck's queue (same transaction)."""
    ts = store.now()
    conn.execute("UPDATE tasks SET to_agent=?, updated_at=? WHERE to_agent=?", (ref(default), ts, ref(deck_id)))
    for table in ("deck_queue_items", "deck_batches"):
        conn.execute(f"UPDATE {table} SET deck_id=? WHERE deck_id=?", (default, deck_id))
    conn.execute("DELETE FROM deck_queues WHERE deck_id=?", (deck_id,))


# --- the deck watch -------------------------------------------------------------------------------

def stalls(conn, now: datetime) -> list[dict]:
    """Decks where work does not move although their own rules say it should."""
    policy, out = store._read_pace(conn), []
    for d in conn.execute("SELECT id, name FROM decks ORDER BY position").fetchall():
        p = policy_of(conn, d["id"])
        if _closed(policy, p, now):
            continue
        limit = _ago(now, p["stallMinutes"])
        running = bool((_row(conn, d["id"]) or {"running": 0})["running"])
        waiting = _waiting(conn, d["id"])
        hand = _in_hand(conn, d["id"])
        late = [w for w in waiting if w["queued_at"] < limit] if running else []
        stuck = _waiting(conn, d["id"], stuck=True)
        silent = conn.execute(
            "SELECT t.id, t.to_agent FROM deck_queue_items i JOIN tasks t ON t.id=i.task_id WHERE i.deck_id=? AND t.state=? "
            "AND t.updated_at<?", (d["id"], store.WORKING, limit)).fetchall()
        moving = conn.execute(
            "SELECT 1 FROM deck_queue_items i JOIN tasks t ON t.id=i.task_id WHERE i.deck_id=? AND t.updated_at>=? AND "
            "t.state!=? LIMIT 1", (d["id"], limit, store.SUBMITTED)).fetchone()
        why = []
        if late and not moving:  # a long queue that is being worked off is not a stall
            why.append(f"{len(late)} čeká déle než {p['stallMinutes']} min" + ("" if hand else ", nikdo je nemá v ruce"))
        if stuck:
            why.append(f"{len(stuck)} nikdo nepřevzal ani po {MAX_TRIES} pokusech")
        if silent:
            why.append(f"{len(silent)} rozdělaných bez zprávy (" + ", ".join(sorted({s['to_agent'] for s in silent})) + ")")
        if why:
            out.append({"deck": d["id"], "name": d["name"], "inCharge": holder(conn, d["id"]), "mode": p["mode"], "why": why,
                        "tasks": [x["id"] for x in [*stuck, *late, *silent]][:20]})
    return out


def watch(now: datetime | None = None) -> dict | None:
    """Tell the officer in charge about stalled decks: one task for all, again only when it changes or after hours."""
    if not enabled():
        return None
    from . import dispatch, standins
    now = now or datetime.now(timezone.utc)
    with store.tx() as conn:
        found = stalls(conn, now)
        seen = dispatch._get_json(conn, WATCH_KEY, {})
        sign = {s["deck"]: [w.split(" ", 1)[-1] for w in s["why"]] for s in found}
        if not found:
            if seen:
                dispatch._put_json(conn, WATCH_KEY, {}, _ts(now))
            return None
        fresh = [d for d in sign if sign[d] != (seen.get("decks") or {}).get(d)]
        if not fresh and seen.get("at", "") > _ago(now, WATCH_REPEAT_HOURS * 60):
            return None
        policy = store._read_pace(conn)
        officer = holder(conn, watch_deck())
        if not _wakeable(conn, policy, officer) or officer in _failing(conn):
            officer = standins.escalation_target(conn, policy)["target"]
        lines = [f"- {s['deck']} (velí {s['inCharge'] or 'nikdo'}, režim {s['mode']}): {'; '.join(s['why'])}. "
                 f"Úlohy: {', '.join(i[:8] for i in s['tasks'][:5])}" for s in found]
        _hub_task(conn, officer, WATCH_SKILL, f"deck-{watch_deck()}"[:64], _ts(now),
                  "Dohled nad palubami: práce stojí.\n" + "\n".join(lines) +
                  "\n\nCo můžeš udělat: deck_queue (přehled), deck_dispatch (přidělit jinému agentovi nebo přesunout na jinou "
                  "palubu), deck_queue_set (změnit způsob práce paluby). Když nic nepomůže, napiš Markovi.",
                  {"deckWatch": {"decks": [s["deck"] for s in found]}})
        dispatch._put_json(conn, WATCH_KEY, {"at": _ts(now), "decks": sign}, _ts(now))
    return {"to": officer, "decks": [s["deck"] for s in found]}


# --- views ---------------------------------------------------------------------------------------

def summary(conn, deck_id: str, policy: dict | None = None, now: datetime | None = None) -> dict:
    """Numbers for every deck view; no texts."""
    now, policy = now or datetime.now(timezone.utc), policy or store._read_pace(conn)
    p = policy_of(conn, deck_id)
    waiting, stuck, hand = _waiting(conn, deck_id), _waiting(conn, deck_id, stuck=True), _in_hand(conn, deck_id)
    asks = conn.execute("SELECT COUNT(*) FROM deck_queue_items i JOIN tasks t ON t.id=i.task_id WHERE i.deck_id=? AND "
                        "t.state IN (?,?)", (deck_id, store.INPUT_REQUIRED, store.AUTH_REQUIRED)).fetchone()[0]
    return {"address": ref(deck_id), "mode": p["mode"], "waiting": len(waiting), "inProgress": sum(hand.values()),
            "needsAnswer": asks, "stuck": len(stuck), "oldestWaitingAt": min((w["queued_at"] for w in waiting), default=None),
            "resting": _closed(policy, p, now)}


def view(deck_id: str, *, texts: bool = True) -> dict:
    """One queue with its rules, who holds what, the next orders and the latest batches."""
    require_enabled()
    with store.connect() as conn:
        deck = decks._deck_row(conn, deck_id)
        policy = store._read_pace(conn)
        row = _row(conn, deck_id)
        p = policy_of(conn, deck_id)
        marks = ",".join("?" * len(store.TERMINAL))
        rows = conn.execute(
            f"SELECT t.id, t.skill, t.state, t.to_agent, t.from_agent, t.created_at, t.updated_at, i.batch_id, i.stuck, i.tried, "
            f"(SELECT parts_json FROM messages m WHERE m.task_id=t.id ORDER BY seq LIMIT 1) AS parts FROM deck_queue_items i "
            f"JOIN tasks t ON t.id=i.task_id WHERE i.deck_id=? AND t.state NOT IN ({marks}) "
            f"ORDER BY i.stuck DESC, i.priority DESC, t.created_at, t.rowid LIMIT 50", (deck_id, *store.TERMINAL)).fetchall()
        from . import dispatch
        return {
            "deck": deck_id, "name": deck["name"], **summary(conn, deck_id, policy), "policy": p,
            "policyBy": row["updated_by"] if row else None, "policyAt": row["updated_at"] if row else None,
            "onDuty": next((a for a in duty_chain(conn, deck_id, p) if _wakeable(conn, policy, a)), None),
            "inHand": _in_hand(conn, deck_id),
            "workLast24h": work.total(conn, [r["id"] for r in conn.execute(
                "SELECT t.id FROM deck_queue_items i JOIN tasks t ON t.id=i.task_id WHERE i.deck_id=? AND t.updated_at>? "
                "ORDER BY t.updated_at DESC LIMIT 300", (deck_id, _ago(datetime.now(timezone.utc), 1440)))]),
            "orders": [{"id": r["id"], "skill": r["skill"], "state": r["state"], "from": r["from_agent"],
                        "to": None if is_ref(r["to_agent"]) else r["to_agent"], "batch": r["batch_id"],
                        "stuck": bool(r["stuck"]), "tried": json.loads(r["tried"]), "createdAt": r["created_at"],
                        "updatedAt": r["updated_at"], **({"title": dispatch._one_line(r["parts"])} if texts else {})}
                       for r in rows],
            "batches": [_batch(conn, b["id"]) for b in conn.execute(
                "SELECT id FROM deck_batches WHERE deck_id=? ORDER BY created_at DESC LIMIT 10", (deck_id,)).fetchall()],
        }
