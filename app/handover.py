"""Deck handover: one agent is in charge of each deck, and the charge moves in an orderly way.

Behind ``HUB_DECK_HANDOVER=true`` (and ``HUB_DECKS_ENABLED=true``); off, nothing here runs and nothing changes.
Being in charge gives **no permission**: the merge, deploy and secret gates, the fleet ACL, the pace, individual
pauses, claims and the RAGloader sole-writer rule are exactly as before. It is information for the crew and Helm.

* Without a record the agent in charge is the deck leader.
* Planned: an ordinary A2A task with skill ``handover`` and ``context_id`` ``deck-<id>`` sent by the agent in charge,
  the leader or an admin to a member of the same deck that is not paused. The charge moves only when the recipient
  claims or completes it. Reject, cancel, fail and dead-letter end the offer; a newer offer replaces an older one.
* Unplanned: when the agent in charge is paused, the charge goes to the first available agent in its HUB_STANDINS
  list. Swift decks (``HUB_DECK_HANDOVER_SWIFT``, default ``commsbridge``) move at once and send one handover task
  (and an escalation when nobody is available). Every other deck is economical: it moves only after the pause has
  lasted ``HUB_DECK_HANDOVER_SLOW_MINUTES`` (default 180), silently: no task, no wake, no escalation.
  After a resume the charge returns to the original agent, but only if it moved automatically and no planned
  handover happened meanwhile.
* ``HUB_DECK_MATE_COVER=true`` (needs ``HUB_RANKS_ENABLED``, which shows and sets mates): the deck's mate comes after
  the HUB_STANDINS list, for a pause and for a missing order receipt alike.
* ``HUB_CHARGE_RETURN_MINUTES`` (default 120: two hours; invalid is 0; at most 1440): while a stand-in holds the
  charge, it goes back only when the original agent has been un-paused for that long without a break. The clock
  (``originFreeSince`` in the record) starts at the move or the resume, whichever is later, and a new pause resets it.
  After a move for a missing receipt the receipt is still needed as well. A deck without an available holder does not
  wait: nobody in charge is worse than one more change.

Everything runs inside the transaction of its cause (task create, claim, update, cancel, pause change) or the dispatch
tick, through ``sync``, which is idempotent. A failure here never breaks the cause (a savepoint is rolled back).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from . import decks, gates, orders, pace, standins, store

SKILL = "handover"
KEY = "deck_handover"
MAX_NOTE = 500
HISTORY = 5
OPEN_STATES = (store.SUBMITTED, store.WORKING, store.INPUT_REQUIRED, store.AUTH_REQUIRED)


def enabled() -> bool:
    return decks.enabled() and os.environ.get("HUB_DECK_HANDOVER", "").strip().lower() == "true"


def swift_decks() -> set[str]:
    raw = os.environ.get("HUB_DECK_HANDOVER_SWIFT")
    raw = "commsbridge" if raw is None else raw
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


def slow_minutes() -> int:
    try:
        return max(0, int(os.environ.get("HUB_DECK_HANDOVER_SLOW_MINUTES", "180")))
    except ValueError:
        return 180


def mate_cover() -> bool:
    from . import ranks
    return ranks.enabled() and os.environ.get("HUB_DECK_MATE_COVER", "").strip().lower() == "true"


DEFAULT_RETURN_MINUTES = 120  # double the 60-minute quiet period used in the charge tests


def return_minutes() -> int:
    """Minutes the original agent must stay un-paused before an automatic charge returns.

    Unset → 120. Empty or non-integer → 0 (return at once, same as an explicit ``0``).
    """
    raw = os.environ.get("HUB_CHARGE_RETURN_MINUTES")
    if raw is None:
        return DEFAULT_RETURN_MINUTES
    try:
        return min(1440, max(0, int(raw)))
    except ValueError:
        return 0


def _chain(mapping: dict[str, list[str]], deck, *agents: str | None) -> list[str]:
    """Who may take over from ``agents``: their HUB_STANDINS lists in order, then the deck's mate if that is on."""
    out = [c for a in agents for c in mapping.get(a, [])]
    return out + [deck["mate"]] if deck["mate"] and mate_cover() else out


def _track_free(rec: dict, paused: set[str], ts: str) -> None:
    """Keep the return clock: running while the original agent is un-paused and someone else holds the charge."""
    origin = rec.get("origin") if rec.get("kind") == "automatic" else None
    if not return_minutes() or not origin or origin == rec.get("holder") or origin in paused:
        rec.pop("originFreeSince", None)
    elif not _is_ts(rec.get("originFreeSince")):
        rec["originFreeSince"] = ts


def _clock(rec: dict) -> dict:
    """The running return clock, carried over when the charge passes from one stand-in to the next."""
    return {"originFreeSince": rec["originFreeSince"]} if rec.get("originFreeSince") else {}


def _note(text: str) -> str:
    text, _ = gates._redact_str(" ".join((text or "").split()))
    text = re.sub(r"(?i)\b(bearer|basic|token|authorization)(\s*[:=]\s*|\s+)(?=\S{12,})\S+(\s+(?=\S*\d)\S{16,})?", r"\1 [redacted]", text)
    return text[:MAX_NOTE]


def _load(conn) -> dict:
    row = conn.execute("SELECT value_json FROM settings WHERE key=?", (KEY,)).fetchone()
    try:
        st = json.loads(row["value_json"]) if row else {}
    except ValueError:
        st = {}
    return _clean(st)


def _clean(st) -> dict:
    """Drop anything malformed: a damaged row must never break a deck view, a pause or a claim."""
    st = st if isinstance(st, dict) else {}
    raw_decks, raw_paused = st.get("decks"), st.get("paused")
    out = {"decks": {}, "paused": {a: t for a, t in raw_paused.items() if _is_ts(t)} if isinstance(raw_paused, dict) else {}}
    for did, rec in (raw_decks.items() if isinstance(raw_decks, dict) else ()):
        if not isinstance(rec, dict) or rec.get("kind", "leader") not in ("leader", "planned", "automatic"):
            continue
        rec = {k: v for k, v in rec.items() if k in ("offer", "history") or v is None or isinstance(v, str)}
        via = raw_decks[did].get("viaOrder")
        if isinstance(via, dict) and isinstance(via.get("version"), int) and isinstance(via.get("at"), str):
            rec["viaOrder"] = {"version": via["version"], "at": via["at"]}
        if rec.get("kind") == "planned" and not rec.get("holder"):
            continue  # nobody to be in charge: start again from the leader
        offer = rec.get("offer")
        if not (isinstance(offer, dict) and all(isinstance(offer.get(k), str) for k in ("to", "at", "task", "note"))):
            rec.pop("offer", None)
        history = rec.get("history")
        rec["history"] = [h for h in history if isinstance(h, dict)][-HISTORY:] if isinstance(history, list) else []
        out["decks"][did] = rec
    raw_order = st.get("order")
    if isinstance(raw_order, dict) and isinstance(raw_order.get("version"), int) and isinstance(raw_order.get("decks"), dict):
        out["order"] = {"version": raw_order["version"], "decks": {
            d: {k: v for k, v in od.items() if isinstance(v, (str, bool))
                or (isinstance(v, list) and all(isinstance(x, str) for x in v))}
            for d, od in raw_order["decks"].items() if isinstance(od, dict)}}
    return out


def _is_ts(value) -> bool:
    try:
        _parse(value)
    except (TypeError, ValueError):
        return False
    return True


def _save(conn, st: dict) -> None:
    ts = store.now()
    conn.execute(
        "INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at, "
        "updated_by=excluded.updated_by", (KEY, json.dumps(st, sort_keys=True), ts, "handover"))


def _holder(rec: dict | None, deck) -> str | None:
    if not rec or rec.get("kind", "leader") == "leader":
        return deck["leader"]
    return rec.get("holder")


def _hist(rec: dict, kind: str, frm: str | None, to: str | None, ts: str) -> None:
    rec["history"] = (rec.get("history", []) + [{"at": ts, "kind": kind, "from": frm, "to": to}])[-HISTORY:]


def view(rec: dict | None, deck, names: dict[str, str], order: dict | None = None, conn=None) -> dict:
    rec = rec if isinstance(rec, dict) else {}
    holder = _holder(rec, deck)
    offer = rec.get("offer") if isinstance(rec.get("offer"), dict) else {}
    out = {
        "inCharge": holder, "inChargeName": names.get(holder or "", holder),
        "since": rec.get("since") or deck["updated_at"], "kind": rec.get("kind", "leader"),
        "from": rec.get("from"), "note": rec.get("note", ""), "taskId": rec.get("taskId"),
        "offeredTo": offer.get("to"), "offeredAt": offer.get("at"), "history": rec.get("history", []),
    }
    if rec.get("reason"):
        out["reason"] = rec["reason"]
    if order and conn is not None:
        out["order"] = orders.summary(conn, order, holder)
    return out


def officers_in_charge(conn) -> set[str]:
    """Agents in charge of a swift deck, or being offered the charge of one (the only ones a hold may wake)."""
    out: set[str] = set()
    st = _load(conn)
    for did in swift_decks():
        deck = conn.execute("SELECT * FROM decks WHERE id=?", (did,)).fetchone()
        if not deck:
            continue
        rec = st["decks"].get(did)
        holder = _holder(rec, deck)
        if holder:
            out.add(holder)
        offer = (rec or {}).get("offer")
        if isinstance(offer, dict) and isinstance(offer.get("to"), str):
            out.add(offer["to"])
    return out


def views(conn, names: dict[str, str], *, notes: bool = True) -> dict[str, dict]:
    """Every deck's handover. ``notes=False`` for the roster that any agent may read: a note is for its own deck."""
    try:
        st = _load(conn)
        order = orders.latest(conn) if orders.enabled() else None
        out = {d["id"]: view(st["decks"].get(d["id"]), d, names, order, conn) for d in conn.execute("SELECT * FROM decks")}
    except Exception:  # the deck pages must not depend on this
        return {}
    if not notes:
        for item in out.values():
            item["note"] = ""
    return out


# --- system tasks -----------------------------------------------------------------------------

def _open_tasks_text(conn, agent: str) -> str:
    marks = ",".join("?" * len(OPEN_STATES))
    rows = conn.execute(f"SELECT id, from_agent FROM tasks WHERE to_agent=? AND state IN ({marks}) AND NOT (COALESCE(skill,'')='chat-link' AND from_agent='hub') "
                        f"ORDER BY created_at LIMIT 20", (agent, *OPEN_STATES)).fetchall()
    return "; ".join(f"{r['id']} (from {r['from_agent']})" for r in rows) or "none"


def _system_task(conn, to: str, deck_id: str, text: str, kind: str, ts: str) -> None:
    from . import dispatch
    dispatch.post_escalation(conn, text, {"handover": {"system": True, "deck": deck_id, "kind": kind}}, ts,
                             to=to, skill=SKILL, context=f"deck-{deck_id}", sender="hub")


# --- the one idempotent evaluation -----------------------------------------------------------------

def sync(conn, now: datetime | None = None) -> bool:
    """Bring every deck's record in line with offers, pauses, members and leaders. True when something changed."""
    now = now or datetime.now(timezone.utc)
    ts = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    st = _load(conn)
    before = json.dumps(st, sort_keys=True)
    policy = store._read_pace(conn)
    paused = set(policy["levers"]["pausedAgents"])
    st["paused"] = {a: st["paused"].get(a, ts) for a in paused}      # when we first saw each pause
    mapping, _ = standins.config()
    swift = swift_decks()
    all_decks = {d["id"]: d for d in conn.execute("SELECT * FROM decks")}
    for did in [d for d in st["decks"] if d not in all_decks]:        # a deleted deck
        del st["decks"][did]
    audits: list[tuple[str, str, str | None, str]] = []
    order = orders.latest(conn) if orders.enabled() else None
    order_on = order is not None
    quiet = pace.base_name(policy) in ("stop", "standby")      # STOP / STAND BY: records move, no work task, no wake
    if not isinstance(st.get("order"), dict) or (order and st["order"].get("version") != order["version"]):
        st["order"] = {"version": order["version"], "decks": {}} if order else {}
    if not isinstance(st["order"].get("decks", {}), dict):
        st["order"]["decks"] = {}
    for did, deck in all_decks.items():
        rec = st["decks"].get(did)
        rec = rec if isinstance(rec, dict) and rec else {"kind": "leader", "history": []}
        if not isinstance(rec.get("history"), list):
            rec["history"] = []
        members = {r[0] for r in conn.execute("SELECT agent_id FROM deck_members WHERE deck_id=?", (did,))}
        # 1. the offer
        offer = rec.get("offer")
        if offer:
            t = conn.execute("SELECT state, to_agent, lease_owner FROM tasks WHERE id=?", (offer["task"],)).fetchone()
            dead = conn.execute("SELECT 1 FROM dispatch_deliveries WHERE task_id=? AND phase='dead_letter'",
                                (offer["task"],)).fetchone() if t else None
            gone = (not t or t["state"] in (store.REJECTED, store.CANCELED, store.FAILED) or dead
                    or offer["to"] not in members)
            # Only the recipient can accept: an admin or the sender closing the task ends the offer instead.
            mine = t and conn.execute(
                "SELECT 1 FROM events WHERE task_id=? AND actor=? AND (type='claimed' OR (type='update' AND "
                "json_extract(payload_json, '$.state')=?)) LIMIT 1",
                (offer["task"], offer["to"], store.COMPLETED)).fetchone()
            took = t and not gone and offer["to"] not in paused and mine and (
                t["state"] == store.COMPLETED or (t["state"] == store.WORKING and t["lease_owner"] == offer["to"]))
            gone = gone or (t and t["state"] == store.COMPLETED and not mine)
            if took:
                old = _holder(rec, deck)
                rec = {"kind": "planned", "holder": offer["to"], "since": ts, "from": old, "note": offer["note"],
                       "taskId": offer["task"], "origin": None, "history": rec.get("history", [])}
                _hist(rec, "planned", old, offer["to"], ts)
                audits.append(("handover.accept", did, offer["to"], f"from {old} task {offer['task'][:8]}"))
            elif gone:
                rec.pop("offer", None)
                audits.append(("handover.offer_ended", did, offer["to"], f"task {offer['task'][:8]}"))
        # 2. a holder that left the deck: back to the leader
        holder = _holder(rec, deck)
        # An automatic stand-in may come from another deck (HUB_STANDINS decides), so only its registration counts.
        outside = holder not in members and not (rec.get("kind") == "automatic" and holder
                                                 and standins._registered(conn, holder))
        if rec.get("kind") != "leader" and holder and outside:
            _hist(rec, "leader", holder, deck["leader"], ts)
            rec = {"kind": "leader", "since": ts, "from": holder, "note": "", "taskId": None,
                   "history": rec["history"], **({"offer": rec["offer"]} if rec.get("offer") else {})}
            audits.append(("handover.reset", did, deck["leader"], f"{holder} left the deck"))
            holder = deck["leader"]
        origin_now = rec.get("origin") if rec.get("kind") == "automatic" else None
        _track_free(rec, paused, ts)

        def stand_in() -> str | None:
            return next((c for c in _chain(mapping, deck, holder, origin_now)
                         if c != holder and standins._registered(conn, c)
                         and not store._agent_dispatch_blocked(policy, c)), None)

        via = rec.get("viaOrder") if isinstance(rec.get("viaOrder"), dict) else None
        may_return = bool(origin_now and origin_now != holder and origin_now not in paused and origin_now in members
                          and (not via or orders.receipt(conn, origin_now, via))   # moved for silence: wait for it
                          and standins._registered(conn, origin_now))
        if return_minutes():
            may_return = may_return and (
                now - _parse(rec["originFreeSince"]) >= timedelta(minutes=return_minutes())
                or holder is None or (holder in paused and stand_in() is None))
        home = bool(return_minutes()) and may_return    # with a delay, a return that is due goes before another stand-in
        # 3. the holder is paused: move (swift at once with a task, economical after a delay and silently)
        vacant = holder is None and origin_now in paused          # nobody was available: keep looking
        if not home and ((holder and holder in paused) or vacant):
            waited = now - _parse(st["paused"][holder or origin_now])
            is_swift = did in swift
            if is_swift or waited >= timedelta(minutes=slow_minutes()):
                target = stand_in()
                if vacant and not target:
                    st["decks"][did] = rec                        # still nobody: already shown and reported once
                    continue
                left = holder or origin_now                       # whose note and open tasks the new agent gets
                origin = origin_now or holder
                note = rec.get("note", "")
                rec = {"kind": "automatic", "holder": target, "since": ts, "from": left, "note": note,
                       "taskId": rec.get("taskId"), "origin": origin, "history": rec.get("history", []),
                       **_clock(rec), **({"offer": rec["offer"]} if rec.get("offer") else {})}
                _hist(rec, "automatic", holder, target, ts)
                audits.append(("handover.auto", did, target, f"from {left}, paused" if target
                               else f"from {left}: nobody available"))
                if is_swift:
                    if target:
                        _system_task(conn, target, did, (
                            f"Handover (automatic) for deck {did}: {left} was paused and you are now in charge.\n"
                            f"Last note: {note or 'none'}\nOpen tasks of {left} (ids and senders only): "
                            f"{_open_tasks_text(conn, left)}\nBeing in charge gives no extra permission."),
                            "automatic", ts)
                    else:
                        from . import dispatch
                        dispatch.post_escalation(
                            conn, f"Deck {did}: {left} was paused and nobody is available to be in charge "
                                  f"(see HUB_STANDINS). The deck shows nobody in charge.",
                            {"handover": {"deck": did, "kind": "nobody"}}, ts)
        # 4. the original agent is back: the charge returns, only after an automatic change
        elif may_return:
            origin = origin_now
            frm = holder
            note = rec.get("note", "")
            back_to_leader = origin == deck["leader"]
            rec = {"kind": "leader" if back_to_leader else "automatic", "since": ts, "from": frm, "note": note,
                   "taskId": rec.get("taskId"), "history": rec.get("history", []),
                   **({} if back_to_leader else {"holder": origin, "origin": None}),
                   **({"offer": rec["offer"]} if rec.get("offer") else {})}
            _hist(rec, "automatic", frm, origin, ts)
            audits.append(("handover.return", did, origin, f"from {frm}"))
            if did in swift and not (via and quiet):
                _system_task(conn, origin, did, (
                    f"Handover (automatic) for deck {did}: you are back in charge. "
                    f"Last note: {note or 'none'}"), "return", ts)
        if order_on and did in swift:
            try:
                rec = _order_check(conn, st, did, deck, rec, order, members, paused, mapping, now, ts, quiet, audits)
            except Exception:  # a damaged order record must not stop the rest
                pass
        _track_free(rec, paused, ts)
        st["decks"][did] = rec
    for did in [d for d, r in st["decks"].items() if r == {"kind": "leader", "history": []}]:
        del st["decks"][did]
    if json.dumps(st, sort_keys=True) == before:
        return False
    _save(conn, st)
    for action, did, agent, detail in audits:
        decks._audit(conn, "hub", action, did, agent, detail)
    if audits:
        decks._bump(conn)
    return True


def _order_check(conn, st, did, deck, rec, order, members, paused, mapping, now, ts, quiet, audits) -> dict:
    """Swift deck: the one in charge did not confirm the latest order in time. Never pauses anyone."""
    holder = _holder(rec, deck)
    od = st["order"].setdefault("decks", {}).setdefault(did, {})
    if not holder or holder in paused or orders.receipt(conn, holder, order):
        return rec
    deadline = timedelta(minutes=orders.receipt_minutes())
    # A full receipt period counts from the latest of: the order, the start of this charge, and the first wake sent to
    # the holder since then (its task may wait in the dispatcher's coalescing window). That wait is capped by the window.
    start = _parse(order["at"])
    try:
        took = _parse(rec["since"]) if isinstance(rec.get("since"), str) else None
    except ValueError:
        took = None
    if took and took > start:       # the charge started after the order: the order itself did not reach him as his own
        start = took
        from . import dispatch
        window = timedelta(minutes=dispatch.WINDOW.get(pace.base_name(store._read_pace(conn)), 30))
        woke = conn.execute("SELECT MIN(created_at) FROM dispatch_wakes WHERE agent_id=? AND created_at>=?",
                            (holder, start.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))).fetchone()[0]
        start = min(max(start, _parse(woke)) if woke else start + window, start + window)
    if (now < start + deadline or od.get("moved")) and not (quiet and od.get("seq")):  # not yet; or moved once
        return rec
    origin = rec.get("origin") if rec.get("kind") == "automatic" and rec.get("origin") else holder
    policy = store._read_pace(conn)
    from . import dispatch
    ok = (lambda c: standins._registered(conn, c) and not store._agent_dispatch_blocked(policy, c)
          and (not quiet or dispatch.hold_wakeable(policy, c)))   # at STOP / STAND BY a blocked Claude role is skipped
    via = {"version": order["version"], "at": order["at"]}

    def give(target: str, why: str) -> dict:
        note = rec.get("note", "")
        new = {"kind": "automatic", "holder": target, "since": ts, "from": holder, "note": note,
               "taskId": rec.get("taskId"), "origin": origin, "reason": "did not confirm the order",
               "viaOrder": via, "history": rec.get("history", []), **_clock(rec), **({"offer": rec["offer"]} if rec.get("offer") else {})}
        _hist(new, "automatic", holder, target, ts)
        audits.append(("handover.order_move", did, target, f"from {holder}: {why} v{order['version']}"))
        _system_task(conn, target, did, (   # also at STOP / STAND BY: the one agent taking charge may be woken for it
            f"Handover (automatic) for deck {did}: {holder} did not confirm the speed order {order['level'].upper()} "
            f"and you are now in charge.\nLast note: {note or 'none'}\nOpen tasks of {holder} (ids and senders "
            f"only): {_open_tasks_text(conn, holder)}\nBeing in charge gives no extra permission."), "automatic", ts)
        return new

    def repeat_to(who: str) -> None:
        dispatch.post_escalation(conn, (
            f"Speed order {order['level'].upper()} (pace v{order['version']}): please read GET /pace and "
            f"confirm with fleet_speed_ack. Deck {did} needs someone in charge who has received it."),
            {"order": {"version": order["version"], "deck": did}}, ts, to=who, skill="speed-order",
            context="speed-order")

    def escalate() -> None:
        od["escalated"] = ts
        if not any(v.get("escalated") for k, v in st["order"]["decks"].items() if k != did):  # one per order
            dispatch.post_escalation(conn, (
                f"Speed order {order['level'].upper()} (pace v{order['version']}): the agent in charge of deck {did} "
                f"({holder}) has not confirmed it and nobody in its stand-in chain has either."),
                {"order": {"version": order["version"], "deck": did}}, ts)
        audits.append(("handover.order_escalated", did, holder, f"v{order['version']}"))

    if quiet and od.get("seq"):   # STOP / STAND BY: one agent at a time, one receipt period each, then one escalation
        if now < _parse(od["tryAt"]) + deadline or od.get("escalated"):
            return rec
        nxt = next((c for c in _chain(mapping, deck, origin) if c not in od["tried"] and c != holder and ok(c)), None)
        if nxt:
            od["tried"] = [*od["tried"], nxt]
            od["tryAt"] = ts
            return give(nxt, "no receipt, next in the chain")
        escalate()
        return rec
    if od.get("moved"):
        return rec
    if now < start + deadline:
        return rec
    target = next((c for c in _chain(mapping, deck, origin) if c != holder and ok(c) and orders.receipt(conn, c, order)), None)
    if target:
        od["moved"] = ts
        return give(target, "did not confirm the order")
    if not od.get("repeat"):
        od["repeat"] = ts
        if quiet:
            od.update(seq=True, tryAt=ts, tried=[holder])
            if dispatch.hold_wakeable(policy, holder):
                repeat_to(holder)
        else:
            for who in dict.fromkeys([holder, *_chain(mapping, deck, origin)]):
                if ok(who):
                    repeat_to(who)
        audits.append(("handover.order_repeat", did, holder, f"v{order['version']}"))
    elif not od.get("escalated") and now >= _parse(od["repeat"]) + deadline:
        escalate()
    return rec


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


# --- planned handover: the task is created ------------------------------------------------------------

def on_created(conn, task_id: str, caller: str, to: str, skill: str | None, context_id: str, message: dict) -> None:
    """A task with skill 'handover' counts as an offer only when the rules hold; the metadata says why not."""
    if (skill or "") != SKILL or caller == "hub":
        return
    reason, did = None, None
    m = re.fullmatch(r"deck-(.+)", context_id or "")
    deck = conn.execute("SELECT * FROM decks WHERE id=?", (m.group(1),)).fetchone() if m else None
    if not deck:
        reason = "context_id must be deck-<id> of an existing deck"
    else:
        did = deck["id"]
        sync(conn)
        st = _load(conn)
        rec = st["decks"].get(did)
        holder = _holder(rec, deck)
        policy = store._read_pace(conn)
        member = conn.execute("SELECT 1 FROM deck_members WHERE agent_id=? AND deck_id=?", (to, did)).fetchone()
        if caller not in (holder, deck["leader"], "admin"):
            reason = "the sender is not in charge of the deck, its leader or an admin"
        elif not member:
            reason = "the recipient is not a member of the deck"
        elif to == holder:
            reason = "the recipient is already in charge"
        elif store._agent_dispatch_blocked(policy, to):
            reason = "the recipient is paused"
    meta = json.loads(conn.execute("SELECT metadata_json FROM tasks WHERE id=?", (task_id,)).fetchone()[0])
    meta["handover"] = {"counted": reason is None, "deck": did, **({"reason": reason} if reason else {})}
    conn.execute("UPDATE tasks SET metadata_json=? WHERE id=?", (json.dumps(meta), task_id))
    if reason:
        return
    from . import routing
    ts = store.now()
    rec = st["decks"].get(did) or {"kind": "leader", "history": []}
    rec["offer"] = {"to": to, "at": ts, "task": task_id, "from": caller, "note": _note(routing.message_text(message))}
    st["decks"][did] = rec
    _save(conn, st)
    decks._audit(conn, caller, "handover.offer", did, to, f"task {task_id[:8]}")
    decks._bump(conn)


def guard(fn_name: str, conn, *args) -> None:
    """Run a hook inside the caller's transaction. An error rolls back to a savepoint and never reaches the caller."""
    try:
        if not enabled():
            return
        conn.execute("SAVEPOINT handover")
        try:
            getattr(sys.modules[__name__], fn_name)(conn, *args)
            conn.execute("RELEASE handover")
        except Exception:
            conn.execute("ROLLBACK TO handover")
            conn.execute("RELEASE handover")
    except Exception:  # pragma: no cover
        pass


import sys  # noqa: E402  (used by guard)
