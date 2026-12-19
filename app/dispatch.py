"""Dispatch: reliable delivery and wake-up of task recipients (role webhook-tasks-consumer).

Runs inside acp-hub (decision D1). The hub is deployed always-on (Coolify), so a small asyncio loop
ticks every HUB_DISPATCH_TICK_SECONDS (default 120) and wakes recipients that have work waiting.
Delivery state is derived from the tasks table; this module only records wake attempts.

Configuration (nothing runs and /admin/dispatch/* answers 404 unless HUB_DISPATCH_ENABLED=true):

    HUB_DISPATCH_ENABLED=true
    HUB_DISPATCH_DRY_RUN=true             default: decide and log, wake nobody
    HUB_DISPATCH_TICK_SECONDS=120
    HUB_DISPATCH_FLEET_DAY_CAP=<n>        optional: lowers the per-pace cap (100 SLOW/DEV SLOW, 150 HALF, 200 FULL)
    HUB_DISPATCH_GATEWAY_WAKE_URL=https://.../internal/v1/wake   (gateway PR; until then Grok
    HUB_DISPATCH_GATEWAY_WAKE_TOKEN=<32+>                          agents count as no_route)

A task is due for a wake when it is SUBMITTED (no gate) or WORKING with an expired lease, its
recipient has not answered it yet (the last message is not from the recipient: that is "routed"),
the recipient is not paused, and the pace allows it (STOP and STAND BY: only Marek's own tasks).
Attempts back off 3/9/27 min; after 4 the task is dead-lettered and shows red in
/admin/dispatch/status for Helm. One wake per agent per coalescing window covers all its due tasks.
Claude roles (and fleetclaude through its alias, HookClaudius) are woken through the spawner; Cursor-kind
developers through the hub's Cursor API adapter (`HUB_CURSOR_API_KEY`); Grok agents through the gateway.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from . import autopause, orders, pace, spawner, standins, store

log = logging.getLogger("acp-hub")

SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_deliveries (
    task_id          TEXT PRIMARY KEY,
    agent_id         TEXT NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    phase            TEXT NOT NULL DEFAULT 'pending',
    last_attempt_at  TEXT,
    next_attempt_at  TEXT,
    last_result      TEXT,
    last_detail      TEXT,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dispatch_deliveries_agent ON dispatch_deliveries(agent_id, last_attempt_at);
CREATE TABLE IF NOT EXISTS dispatch_wakes (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id    TEXT NOT NULL,
    result      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dispatch_wakes_created ON dispatch_wakes(created_at);
CREATE INDEX IF NOT EXISTS events_actor ON events(actor, created_at);
CREATE TABLE IF NOT EXISTS idempotency (
    from_agent  TEXT NOT NULL,
    key         TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (from_agent, key)
);
"""

BACKOFF_MINUTES = (3, 9, 27)
MAX_ATTEMPTS = 4
# The spawner's run cap (maxHour/maxDay) refused the wake: nobody was tried, so it costs no attempt and the task
# waits for a free slot. last_detail keeps the state; the second value means Kapitán was already told once.
BUDGET = "budget"
BUDGET_TOLD = "budget (escalated)"
BUDGET_RETRY_MINUTES = 3
SEEN_KEY = "dispatch_seen"
HEALTH_KEY = "dispatch_health"
ESCALATION_KEY = "dispatch_escalated"
ESCALATE_TO = "grokkapitan"
ESCALATION_SKILL = "dispatch-escalation"
ESCALATION_EVERY = {"full": 60, "half": 60}  # minutes; every other pace: 180
RESULTS = {"woke", "failed", "no_route", "dry_run"}
# Coalescing window and claim deadline per pace, in minutes. STOP/STAND BY: only Marek's own tasks.
WINDOW = {"full": 5, "half": 15, "slow": 30, "dev_slow": 30, "standby": 30, "stop": 30}
HOLD_LEVELS = ("stop", "standby")
HOLD_KEY = "dispatch_hold"
CLAIM_DEADLINE = {"full": 30, "half": 30, "slow": 90, "dev_slow": 90, "standby": 90, "stop": 90}
OWNER_SENDERS = {"admin", "helm"}
HOLD_SKILLS = ("handover", "speed-order")   # the only hub tasks that may wake the officer in charge at STOP / STAND BY
HOLD_WAKES_KEY = "hold_wakes"
KICK_TIMEOUT = 3


def enabled() -> bool:
    return os.environ.get("HUB_DISPATCH_ENABLED", "").strip().lower() in {"1", "true", "yes"}


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


# D9 (Marek, 10 Dec 2026): gateway wakes per rolling 24 h for the whole fleet, by pace.
FLEET_DAY_CAP = {"stop": 100, "standby": 100, "slow": 100, "dev_slow": 150, "half": 150, "full": 200}


def _budget_left(now: datetime, pace_name: str) -> int:
    """Gateway wakes (single wakes, fallbacks and digests alike) still allowed in the rolling 24 h."""
    with store.connect() as conn:
        used = conn.execute(
            "SELECT COUNT(*) FROM dispatch_wakes WHERE result IN ('woke','failed') AND created_at>?",
            (_ts(now - timedelta(days=1)),),
        ).fetchone()[0]
    return max(0, _fleet_day_cap(pace_name) - used)


def _fleet_day_cap(pace_name: str = "half") -> int:
    """The pace's cap; HUB_DISPATCH_FLEET_DAY_CAP, when set, can only lower it."""
    cap = FLEET_DAY_CAP.get(pace_name, 100)
    try:
        override = os.environ.get("HUB_DISPATCH_FLEET_DAY_CAP")
        return max(0, min(cap, int(override))) if override else cap
    except ValueError:
        return cap


# Where each identity's wake goes (Marek, 10 Dec 2026, tasks be27f295 / 6354f037). Config only:
# giving one Grok bot its own webhook is one exact-id entry ("grokdocs=gateway", "grokklicnik=gateway"),
# no code change; otherwise grok* stays digest:grokkapitan.
# Without HUB_DISPATCH_WAKE_TARGETS nothing changes against before the digest work: Claude roles go through the
# spawner, everyone else through the gateway. The map Marek decided on is in docs/dispatch.md and is switched on
# by setting the env variable, not by deploying this code.
DEFAULT_WAKE_TARGETS = "claude-*=spawner; fleetclaude=spawner; curcoderalpha=cursor; *=gateway"
DIGEST_WINDOW = {"full": 30, "half": 30}  # minutes; every other pace: 180
DIGEST_MAX_ITEMS = 50
DIGEST_KEY = "dispatch_digest"


def wake_targets() -> list[tuple[str, str]]:
    """Parsed HUB_DISPATCH_WAKE_TARGETS ("pattern=target; ..."); bad entries are ignored."""
    raw = os.environ.get("HUB_DISPATCH_WAKE_TARGETS") or DEFAULT_WAKE_TARGETS
    out = []
    for entry in raw.replace("\n", ";").split(";"):
        pat, sep, target = entry.partition("=")
        pat, target = pat.strip().lower(), target.strip().lower()
        if not sep or not pat:
            continue
        if _valid_target(target):
            out.append((pat, target))
    return out


def _valid_target(target: str) -> bool:
    """'spawner', 'gateway', 'none', 'digest:<lead>', or 'spawner>gateway' / 'gateway>spawner' (target>fallback)."""
    if ">" in target:
        first, _, second = target.partition(">")
        return first.strip() in ("spawner", "gateway") and second.strip() in ("spawner", "gateway") \
            and first.strip() != second.strip()
    return target in ("spawner", "gateway", "cursor", "none") or (target.startswith("digest:") and len(target) > 7)


def _target_raw(agent_id: str) -> str:
    """The whole entry for the agent: exact id first, then the longest matching pattern, then '*'."""
    import fnmatch
    agent_id = agent_id.lower()
    best, best_len = "none", -1
    for pat, target in wake_targets():
        if pat == agent_id:
            return target
        if "*" in pat and fnmatch.fnmatchcase(agent_id, pat):
            weight = len(pat.replace("*", ""))
            if weight > best_len:
                best, best_len = target, weight
    return best


def target_of(agent_id: str) -> str:
    """The primary target: exact id first, then the longest matching pattern, then '*'; nothing matches = none."""
    return _target_raw(agent_id).split(">")[0].strip()


def fallback_of(agent_id: str) -> str | None:
    """The target to try when the primary one answers no_route or failed ('spawner>gateway'), else None."""
    raw = _target_raw(agent_id)
    return raw.split(">")[1].strip() if ">" in raw else None


def kind_of(agent_id: str) -> str:
    """The agent's wake target: 'spawner', 'cursor', 'gateway', 'digest:<lead>' or 'none'.

    Cursor identities (``kind=cursor``, ``HUB_CURSOR_AGENTS``, or a ``cursor*`` id
    that is not already a Grok/Claude/… kind) go through the Cursor adapter even
    when the wake-target map still says ``*=gateway``. Tests that seed
    ``cursorofficer:grok`` stay on the gateway.
    """
    from . import routing
    if routing.is_cursor_agent(agent_id):
        return "cursor"
    return target_of(agent_id)


# --- idempotency -------------------------------------------------------------

def find_idempotent(from_agent: str, key: str) -> str | None:
    with store.connect() as conn:
        row = conn.execute(
            "SELECT task_id FROM idempotency WHERE from_agent=? AND key=? AND created_at>?",
            (from_agent, key, store._ago(7 * 86400)),
        ).fetchone()
        return row["task_id"] if row else None


def remember_idempotent(from_agent: str, key: str, task_id: str) -> None:
    with store.tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO idempotency(from_agent, key, task_id, created_at) VALUES (?,?,?,?)",
            (from_agent, key, task_id, store.now()),
        )


# --- what is due ---------------------------------------------------------------

def _candidates(conn, ts: str) -> list:
    return conn.execute(
        """SELECT t.id, t.to_agent, t.from_agent, t.skill, t.state, t.lease_until,
                  COALESCE(i.fed_at, t.created_at) AS created_at,  -- time spent in a deck's queue does not count
                  (SELECT role FROM messages m WHERE m.task_id=t.id ORDER BY seq DESC LIMIT 1) AS last_role
             FROM tasks t LEFT JOIN deck_queue_items i ON i.task_id=t.id
            WHERE t.gate IS NULL
              AND t.to_agent NOT LIKE 'deck:%' AND COALESCE(i.wake,'')!='inbox'
              AND (t.state=? OR (t.state=? AND t.lease_until IS NOT NULL AND t.lease_until<?))
              AND t.to_agent NOT IN ('admin')
              AND NOT (COALESCE(t.skill,'')='chat-link' AND t.from_agent='hub')""",
        (store.SUBMITTED, store.WORKING, ts),
    ).fetchall()


def _reset_if_claimed_since(conn, row, d) -> object:
    """A claim after the last attempt means the agent got it: start a fresh delivery cycle."""
    if d is None or not d["last_attempt_at"]:
        return d
    claimed = conn.execute(
        "SELECT 1 FROM events WHERE task_id=? AND type='claimed' AND created_at>? LIMIT 1",
        (row["id"], d["last_attempt_at"]),
    ).fetchone()
    if claimed:
        conn.execute("DELETE FROM dispatch_deliveries WHERE task_id=?", (row["id"],))
        return None
    return d


def _track_hold(conn, on_hold: bool, policy: dict, ts: str) -> str | None:
    """Remember STOP and STAND BY, and give waiting tasks a fresh start when the fleet moves again.

    A task that waited because the captain said so must not be given up for it: its attempts start over, also when it
    was dead-lettered while the fleet was on hold. Tasks dead-lettered before the hold stay dead-lettered.
    Returns when the last hold ended."""
    st = _get_json(conn, HOLD_KEY, {})
    st = st if isinstance(st, dict) else {}
    since, released = (st.get(k) if isinstance(st.get(k), str) else None for k in ("since", "released"))
    if on_hold and not since:
        set_at = policy.get("setAt")
        _put_json(conn, HOLD_KEY, {"since": min(set_at, ts) if isinstance(set_at, str) else ts, "released": released}, ts)
    elif not on_hold and since:
        marks = ",".join("?" * len(OWNER_SENDERS))
        conn.execute(
            f"""DELETE FROM dispatch_deliveries WHERE (phase!='dead_letter' OR updated_at>=?) AND task_id IN
                (SELECT id FROM tasks WHERE state IN (?,?) AND from_agent NOT IN ({marks}))""",
            (since, store.SUBMITTED, store.WORKING, *OWNER_SENDERS))
        released = ts
        _put_json(conn, HOLD_KEY, {"since": None, "released": released}, ts)
    return released


ORDER_WAKE_DETAIL = "woken by the fleet_speed order"


def card_wake_key(agent: str) -> str:
    from . import card_wake
    return card_wake.env_key(agent)


_order_error_logged = False


def _order_error(e: Exception) -> None:
    global _order_error_logged
    if not _order_error_logged:
        _order_error_logged = True
        log.error(json.dumps({"message": f"orders.failed {type(e).__name__}: the order logic is skipped",
                              "event": "orders.failed"}))


def _order_grace(conn, order, grace_end, hooked, row, agent, d, now, ts, later) -> bool:
    """After an order the gateway's fleet_speed webhook already woke hooked agents: hold the dispatcher's first wake
    for tasks that existed when the order was rung (later ones were not announced by it). True = skip this task."""
    if not (now < grace_end and hooked is not None and kind_of(agent) == "gateway"
            and card_wake_key(agent) in hooked and _parse(order["at"]) <= now
            and row["created_at"] < order["at"] and (d is None or d["last_detail"] == ORDER_WAKE_DETAIL)):
        return False
    if d is not None or not orders.receipt(conn, agent, order):
        later(grace_end)
    elif not dry_run():  # active since the order: counts as woken, the claim deadline runs
        conn.execute(
            """INSERT INTO dispatch_deliveries(task_id, agent_id, attempts, phase, last_attempt_at,
                   next_attempt_at, last_result, last_detail, updated_at) VALUES (?,?,1,'pending',?,?,?,?,?)""",
            (row["id"], agent, ts, _ts(now + timedelta(minutes=BACKOFF_MINUTES[0])), "woke", ORDER_WAKE_DETAIL, ts))
    return True


def hold_wakeable(policy: dict, agent: str) -> bool:
    """May the officer be woken at STOP / STAND BY? A Claude role (spawner, Cursor) only when the pace levers allow
    runs; a gateway agent always (the gateway's wake endpoint is not blocked by the pace)."""
    kind = kind_of(agent)
    if kind in ("spawner", "cursor"):
        lv = policy["levers"]
        runs = lv.get("spawn") is not False or pace.base_name(policy) == "stop"     # STOP: only store.hold_exempt tasks
        return runs and lv.get("maxHour", 1) > 0 and lv.get("maxDay", 1) > 0
    return kind == "gateway"


def hold_wakes_cap() -> int:
    try:
        return max(0, int(os.environ.get("HUB_HOLD_WAKES_PER_DAY", "6")))
    except ValueError:
        return 6


def _hold_wakes(conn, now: datetime) -> list[str]:
    raw = _get_json(conn, HOLD_WAKES_KEY, [])
    cutoff = _ts(now - timedelta(days=1))
    return [t for t in raw if isinstance(t, str) and t > cutoff] if isinstance(raw, list) else []


def due(now: datetime | None = None, mark_seen: bool = True) -> dict:
    """Agents to wake now, each with its due task ids, plus when to ask again (nextDue)."""
    now = now or datetime.now(timezone.utc)
    ts = _ts(now)
    hooked = None
    if orders.enabled():  # who has a webhook on the gateway (cached, read before the transaction)
        from . import card_wake
        try:
            hooked = card_wake.gateway_hooked()
        except Exception:
            hooked = None
    with store.tx() as conn:
        policy = store._read_pace(conn)
        pace_name = pace.base_name(policy)
        order, grace_end = None, None
        try:
            order = orders.latest(conn) if orders.enabled() else None
            grace_end = _parse(order["at"]) + timedelta(minutes=orders.grace_minutes()) if order else None
        except Exception as e:  # the order logic must never cost a dispatch
            order = None
            _order_error(e)
        window = timedelta(minutes=WINDOW.get(pace_name, 15))
        deadline = timedelta(minutes=CLAIM_DEADLINE.get(pace_name, 30))
        owner_only = pace_name in HOLD_LEVELS
        released = _track_hold(conn, owner_only, policy, ts)
        officers: set[str] = set()
        if owner_only and orders.enabled():  # the officer in charge of a swift deck keeps a minimal watch
            from . import handover
            try:
                officers = handover.officers_in_charge(conn)
            except Exception as e:
                _order_error(e)
        officer_only: dict[str, bool] = {}
        wakes_day = conn.execute(
            "SELECT COUNT(*) FROM dispatch_wakes WHERE result IN ('woke','failed') AND created_at>?",
            (_ts(now - timedelta(days=1)),),
        ).fetchone()[0]
        budget_left = max(0, _fleet_day_cap(pace_name) - wakes_day)

        per_agent: dict[str, list[str]] = {}
        attempt_of: dict[str, int] = {}
        next_due: datetime | None = None
        dead: list[str] = []

        def later(t: datetime) -> None:
            nonlocal next_due
            if t > now and (next_due is None or t < next_due):
                next_due = t

        for lease_row in conn.execute(
            "SELECT lease_until FROM tasks WHERE state=? AND lease_until>=? AND gate IS NULL", (store.WORKING, ts)
        ):
            later(_parse(lease_row["lease_until"]) + timedelta(seconds=1))

        for row in _candidates(conn, ts):
            agent = row["to_agent"]
            if row["state"] == store.SUBMITTED and row["last_role"] == store.ROLE_AGENT:
                continue  # recipient already answered: routed, waiting on someone else
            if store._agent_dispatch_blocked(policy, agent):
                continue
            if owner_only and row["from_agent"] not in OWNER_SENDERS:
                # Only a task the hub itself created (the recorded sender, not text an agent can set) with the handover
                # or speed-order purpose, for the officer in charge or taking over, and only if he may be woken.
                if not (row["from_agent"] == "hub" and row["skill"] in HOLD_SKILLS and agent in officers
                        and hold_wakeable(policy, agent)):
                    continue
                officer_only.setdefault(agent, True)
            elif owner_only:
                officer_only[agent] = False
            d = conn.execute("SELECT * FROM dispatch_deliveries WHERE task_id=?", (row["id"],)).fetchone()
            d = _reset_if_claimed_since(conn, row, d)
            if d is not None and d["phase"] == "dead_letter":
                continue
            if kind_of(agent) == "none":
                # Nobody is woken for this identity. It must not rot silently: past the claim deadline the task is
                # dead-lettered, which marks the agent failing and reaches Kapitán's escalation. Not in dry run.
                created = _parse(max(row["created_at"], released or ""))  # time spent on hold does not count
                if not dry_run() and now - created > deadline:
                    conn.execute(
                        """INSERT INTO dispatch_deliveries(task_id, agent_id, attempts, phase, last_result, last_detail,
                               updated_at) VALUES (?,?,0,'dead_letter','no_route','target none',?)
                           ON CONFLICT(task_id) DO UPDATE SET phase='dead_letter', last_result='no_route',
                               last_detail='target none', updated_at=excluded.updated_at""",
                        (row["id"], agent, ts),
                    )
                    dead.append(row["id"])
                else:
                    later(created + deadline + timedelta(seconds=1))
                continue
            attempts = d["attempts"] if d else 0
            held_by_cap = d is not None and d["last_detail"] in (BUDGET, BUDGET_TOLD)
            too_old = (now - _parse(row["created_at"]) > deadline and attempts >= MAX_ATTEMPTS - 1
                       and not held_by_cap)
            if attempts >= MAX_ATTEMPTS or (too_old and d is not None and d["next_attempt_at"] and _parse(d["next_attempt_at"]) <= now):
                conn.execute(
                    "UPDATE dispatch_deliveries SET phase='dead_letter', updated_at=? WHERE task_id=?", (ts, row["id"])
                )
                dead.append(row["id"])
                continue
            if d is not None and d["next_attempt_at"] and _parse(d["next_attempt_at"]) > now:
                later(_parse(d["next_attempt_at"]))
                continue
            try:
                held = bool(grace_end) and _order_grace(conn, order, grace_end, hooked, row, agent, d, now, ts, later)
            except Exception as e:
                held = False
                _order_error(e)
            if held:
                continue
            per_agent.setdefault(agent, []).append(row["id"])
            attempt_of[agent] = max(attempt_of.get(agent, 0), attempts + 1)

        agents = []
        for agent, task_ids in sorted(per_agent.items()):
            last = conn.execute(
                "SELECT MAX(created_at) FROM dispatch_wakes WHERE agent_id=? AND result IN ('woke','failed')",
                (agent,),
            ).fetchone()[0]
            if last and _parse(last) + window > now:
                later(_parse(last) + window)
                continue
            agents.append({"agent": agent, "kind": kind_of(agent), "fallback": fallback_of(agent), "tasks": task_ids,
                           "attempt": attempt_of[agent], **({"hold": True} if officer_only.get(agent) else {})})
        held_hold = []
        if officer_only:  # hard cap for the wakes allowed while on hold, whole fleet, rolling 24 h
            left = max(0, hold_wakes_cap() - len(_hold_wakes(conn, now)))
            for e in [a for a in agents if a.get("hold")]:
                if left <= 0:
                    held_hold.append(e["agent"])
                    agents.remove(e)
                else:
                    left -= 1
            if held_hold:
                later(now + timedelta(hours=1))

        held_by_budget = []
        webhook = [a for a in agents if a["kind"] == "gateway"]
        if len(webhook) > budget_left:  # Claude runs have their own caps in the spawner
            held_by_budget = [a["agent"] for a in webhook[budget_left:]]
            agents = [a for a in agents if a["agent"] not in held_by_budget]
            later(now + timedelta(hours=1))

        if mark_seen:
            conn.execute(
                "INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at, "
                "updated_by=excluded.updated_by",
                (SEEN_KEY, json.dumps({"at": ts}), ts, "dispatcher"),
            )
    for task_id in dead:
        log.info(json.dumps({"message": f"dispatch.dead_lettered task={task_id}",
                             "event": "dispatch.dead_lettered", "task": task_id}))
    return {
        "now": ts,
        "pace": pace_name,
        "agents": agents,
        "deadLettered": dead,
        "heldByBudget": held_by_budget + held_hold,
        "nextDue": _ts(next_due) if next_due else None,
    }


# --- health and escalation (D3) ------------------------------------------------------

def _get_json(conn, key: str, default):
    row = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
    try:
        return json.loads(row["value_json"]) if row else default
    except ValueError:
        return default


def _put_json(conn, key: str, value, ts: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at, "
        "updated_by=excluded.updated_by",
        (key, json.dumps(value), ts, "dispatch"),
    )


def health_key(agent: str) -> str:
    """Health is kept per waking role: fleetclaude's wakes are HookClaudius (claude-hook)."""
    return spawner.aliases().get(agent, agent)


def _set_health(conn, agent: str, ok: bool, reason: str, task_ids: list[str], ts: str) -> bool:
    """Record ok/failing for the agent's waking role. Returns True when it just turned failing."""
    health = _get_json(conn, HEALTH_KEY, {})
    key = health_key(agent)
    prev = health.get(key, {}).get("state")
    if ok:
        health[key] = {"state": "ok", "since": ts if prev != "ok" else health[key].get("since", ts)}
    else:
        since = health.get(key, {}).get("since", ts) if prev == "failing" else ts
        health[key] = {"state": "failing", "since": since, "reason": reason[:120], "tasks": task_ids[:20]}
    _put_json(conn, HEALTH_KEY, health, ts)
    return not ok and prev != "failing"


def _escalate(conn, pace_name: str, items: list[dict], ts: str, now: datetime) -> str | None:
    """One summary task to the fleet lead, rate-limited by pace. Returns the task id or None."""
    if not items or dry_run():
        return None
    last = _get_json(conn, ESCALATION_KEY, {}).get("at")
    every = timedelta(minutes=ESCALATION_EVERY.get(pace_name, 180))
    if last and _parse(last) + every > now:
        return None
    lines = [f"- {i['agent']}: {i['why']} (úkoly: {', '.join(t[:8] for t in i['tasks'][:5])})" for i in items[:20]]
    text = ("Dispečer hubu: tyto úkoly se nepodařilo doručit. Stav je v Helmu (Dispatch). "
            "Prosím rozhodni nebo předej Markovi.\n" + "\n".join(lines))
    task_id = post_escalation(conn, text, {"dispatch": {"items": items[:20]}}, ts)
    if task_id:
        _put_json(conn, ESCALATION_KEY, {"at": ts, "task": task_id}, ts)
    return task_id


def post_escalation(conn, text: str, meta: dict, ts: str, *, to: str | None = None, skill: str = ESCALATION_SKILL,
                    context: str = "dispatch-escalation", sender: str = "hub") -> str | None:
    """One task to the first available escalation target (HUB_ESCALATE_TO, else grokkapitan), or to ``to``."""
    target = to or standins.escalation_target(conn)["target"]  # grokkapitan unless HUB_ESCALATE_TO says otherwise
    if not conn.execute("SELECT 1 FROM agents WHERE id=?", (target,)).fetchone():
        return None
    task_id = str(uuid.uuid4())
    conn.execute(
        """INSERT INTO tasks(id, context_id, from_agent, to_agent, skill, state, gate, metadata_json,
                             created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (task_id, context, sender, target, skill, store.SUBMITTED, None,
         json.dumps(meta), ts, ts),
    )
    store._insert_message(conn, task_id, sender, store.ROLE_USER,
                          {"messageId": str(uuid.uuid4()), "role": store.ROLE_USER, "parts": [{"text": text}]})
    store._event(conn, task_id, sender, "created", {"to": target, "state": store.SUBMITTED, "gate": None})
    return task_id


# --- reporting -------------------------------------------------------------------

def report(agent: str, task_ids: list[str], result: str, detail: str = "", now: datetime | None = None,
           record_wake: bool = True) -> dict:
    if result not in RESULTS:
        raise store.HubError("INVALID_PARAMS", "result must be one of " + ", ".join(sorted(RESULTS)))
    if not isinstance(task_ids, list) or not task_ids or len(task_ids) > 200:
        raise store.HubError("INVALID_PARAMS", "tasks must be a non-empty list (max 200)")
    now = now or datetime.now(timezone.utc)
    ts = _ts(now)
    detail = (detail or "")[:200]
    out = []
    with store.tx() as conn:
        for task_id in task_ids:
            row = conn.execute("SELECT to_agent FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row or row["to_agent"] != agent:
                continue
            d = conn.execute("SELECT * FROM dispatch_deliveries WHERE task_id=?", (task_id,)).fetchone()
            attempts = d["attempts"] if d else 0
            capped = result == "no_route" and detail == BUDGET
            if result != "dry_run" and not capped:
                attempts += 1
            step = BUDGET_RETRY_MINUTES if capped else BACKOFF_MINUTES[min(max(attempts, 1), len(BACKOFF_MINUTES)) - 1]
            noted = BUDGET_TOLD if capped and d is not None and d["last_detail"] == BUDGET_TOLD else detail
            phase = "dead_letter" if attempts >= MAX_ATTEMPTS else "pending"
            conn.execute(
                """INSERT INTO dispatch_deliveries(task_id, agent_id, attempts, phase, last_attempt_at,
                       next_attempt_at, last_result, last_detail, updated_at) VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(task_id) DO UPDATE SET attempts=excluded.attempts, phase=excluded.phase,
                       last_attempt_at=excluded.last_attempt_at, next_attempt_at=excluded.next_attempt_at,
                       last_result=excluded.last_result, last_detail=excluded.last_detail,
                       updated_at=excluded.updated_at""",
                (task_id, agent, attempts, phase, ts, _ts(now + timedelta(minutes=step)), result, noted, ts),
            )
            out.append({"task": task_id, "attempts": attempts, "phase": phase})
        if result != "dry_run" and record_wake:
            conn.execute(
                "INSERT INTO dispatch_wakes(agent_id, result, created_at) VALUES (?,?,?)", (agent, result, ts)
            )
        if result != "dry_run":
            if result == "woke":
                _set_health(conn, agent, True, "", task_ids, ts)
            elif result == "failed" or any(o["phase"] == "dead_letter" for o in out):
                _set_health(conn, agent, False, f"{result}: {detail}", task_ids, ts)
    log.info(json.dumps({"message": f"dispatch.report agent={agent} result={result} tasks={len(out)}",
                         "event": "dispatch.report", "agent": agent, "result": result, "tasks": len(out)}))
    return {"agent": agent, "result": result, "tasks": out}


def _overdue_at_cap(conn, pace_name: str, now: datetime) -> list[dict]:
    """Tasks the run cap has held past the claim deadline and nobody was told about yet, one item per agent."""
    if dry_run() or pace_name in HOLD_LEVELS:
        return []
    cutoff = _ts(now - timedelta(minutes=CLAIM_DEADLINE.get(pace_name, 30)))
    items: dict[str, dict] = {}
    for r in conn.execute(
        """SELECT d.task_id, t.to_agent FROM dispatch_deliveries d JOIN tasks t ON t.id=d.task_id
            WHERE d.phase='pending' AND d.last_detail=? AND t.state=? AND t.gate IS NULL AND t.created_at<?
            ORDER BY t.created_at""",
        (BUDGET, store.SUBMITTED, cutoff),
    ):
        item = items.setdefault(r["to_agent"], {
            "agent": r["to_agent"], "why": "čeká na volný limit spuštění, hub to zkouší dál", "tasks": []})
        item["tasks"].append(r["task_id"])
    return list(items.values())


# --- waking a Claude role --------------------------------------------------------

def wake_claude(agent: str, task_ids: list[str]) -> dict:
    """Start (or reuse) the agent's cloud run. Claude via spawner; Cursor via hub adapter."""
    kind = kind_of(agent)
    if kind not in ("spawner", "cursor"):
        return {"agent": agent, "outcome": "no_route"}
    from . import cursor_wake, routing
    for task_id in task_ids:
        try:
            with store.connect() as conn:
                task = store._task_dict(conn, store._load(conn, task_id))
        except store.HubError:
            continue
        h = (task.get("metadata") or {}).get("hub", {})
        if h.get("skill") == "chat-link" and h.get("from") == "hub":
            continue  # asking for a chat link never starts a run
        task = routing.apply_retarget(task)
        dest = (task.get("metadata") or {}).get("hub", {}).get("to")
        if dest != agent:
            continue
        if kind == "cursor" or routing.wake_kind(dest) == "cursor":
            _, outcome = cursor_wake.maybe_wake(task)
        else:
            _, outcome = spawner.maybe_spawn(task)
        if outcome in ("spawned", "active"):
            return {"agent": agent, "task": task_id, "outcome": outcome, "result": "woke"}
        if outcome in ("not_ready",):
            continue
        return {"agent": agent, "task": task_id, "outcome": outcome,
                "result": "failed" if outcome in ("failed", "error") else "no_route"}
    return {"agent": agent, "outcome": "not_ready", "result": "no_route"}


# --- status for Helm --------------------------------------------------------------

def status() -> dict:
    now = datetime.now(timezone.utc)
    ts = _ts(now)
    with store.connect() as conn:
        seen = conn.execute("SELECT value_json FROM settings WHERE key=?", (SEEN_KEY,)).fetchone()
        rows = conn.execute(
            """SELECT t.id, t.to_agent, t.state, t.created_at, t.lease_until, d.attempts, d.phase, d.last_result,
                      d.last_attempt_at, d.last_detail,
                      (SELECT role FROM messages m WHERE m.task_id=t.id ORDER BY seq DESC LIMIT 1) AS last_role
                 FROM tasks t LEFT JOIN dispatch_deliveries d ON d.task_id=t.id
                WHERE t.state IN (?,?) AND t.gate IS NULL AND NOT (COALESCE(t.skill,'')='chat-link' AND t.from_agent='hub')""",
            (store.SUBMITTED, store.WORKING),
        ).fetchall()
        wakes_day = conn.execute(
            "SELECT COUNT(*) FROM dispatch_wakes WHERE result IN ('woke','failed') AND created_at>?",
            (_ts(now - timedelta(days=1)),),
        ).fetchone()[0]
        pace_name = pace.base_name(store._read_pace(conn))
        health = _get_json(conn, HEALTH_KEY, {})
        pace_name = pace.base_name(store._read_pace(conn))
        escalated = _get_json(conn, ESCALATION_KEY, {})
        cover = standins.status(conn, now)
        order_status = _order_status(conn)
        autopause_status = autopause.status(conn, now)
    agents: dict[str, dict] = {}
    for r in rows:
        a = agents.setdefault(r["to_agent"], {"agent": r["to_agent"], "kind": kind_of(r["to_agent"]), "pending": 0,
                                               "routed": 0, "working": 0, "leaseExpired": 0, "deadLetter": [],
                                               "heldByCap": 0,
                                               "oldestPendingAt": None, "lastResult": None})
        if r["state"] == store.WORKING:
            if r["lease_until"] and r["lease_until"] < ts:
                a["leaseExpired"] += 1
            else:
                a["working"] += 1
            continue
        if r["phase"] == "dead_letter":
            a["deadLetter"].append(r["id"])
        elif r["last_role"] == store.ROLE_AGENT:
            a["routed"] += 1
        else:
            a["pending"] += 1
            if r["last_detail"] in (BUDGET, BUDGET_TOLD):
                a["heldByCap"] += 1
            if a["oldestPendingAt"] is None or r["created_at"] < a["oldestPendingAt"]:
                a["oldestPendingAt"] = r["created_at"]
        if r["last_result"]:
            a["lastResult"] = r["last_result"]
    return {
        "enabled": enabled(),
        "dispatcherSeenAt": json.loads(seen["value_json"]).get("at") if seen else None,
        "wakesToday": wakes_day,
        "fleetDayCap": _fleet_day_cap(pace_name),
        "agents": sorted(agents.values(), key=lambda a: (-len(a["deadLetter"]), -a["pending"], a["agent"])),
        "health": health,
        "alerts": [{"agent": k, **v} for k, v in sorted(health.items()) if v.get("state") == "failing"],
        "lastEscalation": escalated or None,
        **cover,
        **({"order": order_status} if order_status else {}),
        "autopause": autopause_status,
    }


def _order_status(conn) -> dict | None:
    """The latest speed order and who is in charge of each swift deck (additive; only with HUB_ORDER_RECEIPT=on)."""
    if not orders.enabled():
        return None
    order = orders.latest(conn)
    if not order:
        return {"enabled": True, "latest": None}
    from . import handover
    st = handover._load(conn)
    decks_out = {}
    for did in sorted(handover.swift_decks()):
        deck = conn.execute("SELECT * FROM decks WHERE id=?", (did,)).fetchone()
        if not deck:
            continue
        holder = handover._holder(st["decks"].get(did), deck)
        od = (st.get("order") or {}).get("decks", {}).get(did, {}) if isinstance(st.get("order"), dict) else {}
        decks_out[did] = {"inCharge": holder, **(orders.summary(conn, order, holder) or {}),
                          "movedAt": od.get("moved"), "repeatAt": od.get("repeat"), "escalatedAt": od.get("escalated")}
    return {"enabled": True, "latest": order, "receiptMinutes": orders.receipt_minutes(),
            "graceMinutes": orders.grace_minutes(), "swiftDecks": decks_out}


# --- the loop -------------------------------------------------------------------------

def dry_run() -> bool:
    return os.environ.get("HUB_DISPATCH_DRY_RUN", "true").strip().lower() not in {"0", "false", "no"}


def tick_seconds() -> int:
    try:
        return max(30, int(os.environ.get("HUB_DISPATCH_TICK_SECONDS", "120")))
    except ValueError:
        return 120


def _gateway_target() -> tuple[str, str] | None:
    url = (os.environ.get("HUB_DISPATCH_GATEWAY_WAKE_URL") or "").strip()
    token = (os.environ.get("HUB_DISPATCH_GATEWAY_WAKE_TOKEN") or "").strip()
    if not url.startswith("https://") or len(token) < 32:
        return None
    return url, token


def wake_via_gateway(agent: str, task_ids: list[str], attempt: int) -> str:
    """POST ids only to the gateway's wake endpoint; the gateway holds the agent's webhook secret."""
    target = _gateway_target()
    if not target:
        return "no_route"
    url, token = target
    body = json.dumps({"v": 2, "recipient": agent, "task_ids": task_ids, "attempt": attempt,
                       "wake_id": f"{agent}-{int(time.time())}"}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.build_opener(spawner._NoRedirect()).open(req, timeout=10) as resp:
            return "woke" if 200 <= resp.status < 300 else "failed"
    except urllib.error.HTTPError as e:
        return "no_route" if e.code == 404 else "failed"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return "failed"


# --- digest for a lead (Kapitán) ------------------------------------------------------

def _one_line(parts_json: str) -> str:
    from . import gates
    try:
        parts = json.loads(parts_json or "[]")
    except ValueError:
        parts = []
    text = " ".join(p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))
    text, _ = gates._redact_str(" ".join(text.split()))
    return text if len(text) <= 120 else text[:119] + "…"


def _digest_item(conn, task_id: str, urgent: bool = False) -> dict | None:
    r = conn.execute(
        "SELECT id, to_agent, from_agent, context_id, state, gate FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    if not r:
        return None
    m = conn.execute(
        "SELECT seq, parts_json FROM messages WHERE task_id=? ORDER BY seq DESC LIMIT 1", (task_id,)
    ).fetchone()
    state = r["state"].removeprefix("TASK_STATE_") + (f" ({r['gate']})" if r["gate"] else "")
    item = {"task_id": r["id"], "to": r["to_agent"], "from": r["from_agent"], "context_id": r["context_id"],
            "state": state, "text": _one_line(m["parts_json"]) if m else "", "_seq": m["seq"] if m else 0}
    if urgent:
        item["urgent"] = True
    return item


def _urgent_ids(conn, agents: list[str], since: str | None) -> list[str]:
    """Merge/deploy tasks to the lead's agents, waiting at the approval gate, new since the last digest."""
    if not agents:
        return []
    marks = ",".join("?" * len(agents))
    rows = conn.execute(
        f"""SELECT id FROM tasks WHERE to_agent IN ({marks}) AND state=? AND gate IN ('merge','deploy')
              AND updated_at>?""",
        (*agents, store.AUTH_REQUIRED, since or "0000"),
    ).fetchall()
    return [r["id"] for r in rows]


def _digest_agents(lead: str) -> list[str]:
    with store.connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM agents")]
    return [a for a in ids if kind_of(a) == f"digest:{lead}"]


def build_digest(lead: str, entries: list[dict], pace_name: str, now: datetime) -> dict:
    """Decide whether a digest for `lead` goes out now, and with what. Never sends."""
    ts = _ts(now)
    with store.connect() as conn:
        state = _get_json(conn, DIGEST_KEY, {}).get(lead, {})
        urgent = _urgent_ids(conn, _digest_agents(lead), state.get("at"))
        ids = [t for e in entries for t in e["tasks"]]
        items = [i for i in (_digest_item(conn, t) for t in ids) if i]
        items += [i for i in (_digest_item(conn, t, urgent=True) for t in urgent if t not in ids) if i]
    if not items:
        return {"send": False, "why": "empty"}
    basis = sorted((i["task_id"], i["state"], i["_seq"]) for i in items)
    fingerprint = hashlib.sha256(json.dumps(basis).encode()).hexdigest()
    window = timedelta(minutes=DIGEST_WINDOW.get(pace_name, 180))
    last_at = state.get("at")
    if fingerprint == state.get("fp"):
        return {"send": False, "why": "unchanged", "fingerprint": fingerprint}
    if last_at and _parse(last_at) + window > now and not urgent:
        return {"send": False, "why": "window", "fingerprint": fingerprint, "nextAt": _ts(_parse(last_at) + window)}
    for i in items:
        i.pop("_seq", None)
        i["task_id"] = i["task_id"]
    shown = sorted(items, key=lambda i: (not i.get("urgent"), i["to"], i["task_id"]))[:DIGEST_MAX_ITEMS]
    return {"send": True, "lead": lead, "items": shown, "total": len(items), "urgent": bool(urgent),
            "fingerprint": fingerprint, "idempotency_key": f"digest:{fingerprint[:32]}", "at": ts}


def _remember_digest(lead: str, digest: dict, ts: str) -> None:
    with store.tx() as conn:
        state = _get_json(conn, DIGEST_KEY, {})
        state[lead] = {"at": ts, "fp": digest["fingerprint"], "total": digest["total"]}
        _put_json(conn, DIGEST_KEY, state, ts)


def send_digest_via_gateway(digest: dict) -> str:
    """POST the digest to the gateway, which delivers it to the lead's own webhook."""
    target = _gateway_target()
    if not target:
        return "no_route"
    url, token = target
    body = json.dumps({"v": 2, "kind": "digest", "recipient": digest["lead"],
                       "task_ids": [i["task_id"] for i in digest["items"]], "items": digest["items"],
                       "total": digest["total"], "urgent": digest["urgent"],
                       "idempotency_key": digest["idempotency_key"],
                       "wake_id": digest["idempotency_key"]}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.build_opener(spawner._NoRedirect()).open(req, timeout=10) as resp:
            return "woke" if 200 <= resp.status < 300 else "failed"
    except urllib.error.HTTPError as e:
        return "no_route" if e.code == 404 else "failed"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return "failed"


_last_inventory: str | None = None


def _log_inventory(plan: dict) -> None:
    """Dry run only: one metadata line per due task (no message text), when the due set changes."""
    global _last_inventory
    ids = sorted(t for e in plan["agents"] for t in e["tasks"])
    key = ",".join(ids)
    if not ids or key == _last_inventory:
        return
    _last_inventory = key
    with store.connect() as conn:
        for task_id in ids:
            r = conn.execute(
                "SELECT id, to_agent, from_agent, context_id, state, skill, created_at FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            if not r:
                continue
            line = (f"dispatch.dry_task id={r['id'][:8]} to={r['to_agent']} from={r['from_agent']} "
                    f"ctx={(r['context_id'] or '')[:40]} state={r['state'].removeprefix('TASK_STATE_')} "
                    f"skill={r['skill'] or '-'} created={r['created_at'][:16]}")
            log.info(json.dumps({"message": line, "event": "dispatch.dry_task", "task": r["id"]}))


# The spawner skipped on purpose (switched off, paused, no token, run budget, sender not allowed, run already
# active or the task not ready): that is not a missing route, so the fallback target must not take over.
SPAWN_SKIPS = {"disabled", "paused", "no_token", "budget", "sender_not_allowed", "not_ready", "active"}


def _wake_target(target: str, agent: str, tasks: list[str], attempt: int) -> tuple[str, str]:
    if target in ("spawner", "cursor"):
        out = wake_claude(agent, tasks)
        return out.get("result", "no_route"), out.get("outcome", "")
    return wake_via_gateway(agent, tasks, attempt), "gateway"


def _digest_leads(entries_by_lead: dict[str, list[dict]]) -> list[str]:
    """Every lead that has a digest target, so urgent gated tasks are noticed even when nothing else is due."""
    leads = set(entries_by_lead)
    leads |= {t.split(":", 1)[1] for _, t in wake_targets() if t.startswith("digest:")}
    return sorted(leads)


def tick(now: datetime | None = None) -> dict:
    """One pass: ask what is due, wake each agent once, record the outcome."""
    try:  # credit reset day: resume what auto-pause paused (a missed moment is caught up here)
        autopause.catch_up(now)
    except Exception as e:
        log.error(json.dumps({"message": f"autopause.resume_failed {type(e).__name__}", "event": "autopause.resume_failed"}))
    try:  # stand-ins for paused agents: waiting tasks move before we look at what is due (not in dry run)
        covered = standins.sweep(dry_run=dry_run())
    except Exception as e:  # never let this stop the tick
        covered = []
        log.error(json.dumps({"message": f"dispatch.standins_failed {type(e).__name__}", "event": "dispatch.standins_failed"}))
    if covered:
        log.info(json.dumps({"message": f"dispatch.standins moved={len(covered)} dryRun={dry_run()}",
                             "event": "dispatch.standins", "tasks": covered, "dryRun": dry_run()}))
    try:  # deck handover: offers ended by dead-letter or an admin cancel, delayed automatic changes, returns
        from . import handover
        if handover.enabled():
            with store.tx() as conn:
                handover.sync(conn, now)
    except Exception as e:
        log.error(json.dumps({"message": f"handover.failed {type(e).__name__}", "event": "handover.failed"}))
    try:  # deck queues: hand waiting orders to the crew, so this very tick wakes them (not in dry run)
        from . import deck_queue
        if deck_queue.enabled() and not dry_run():
            fed = deck_queue.feed(now)
            stalled = deck_queue.watch(now)
            if fed or stalled:
                log.info(json.dumps({"message": f"deck.feed orders={len(fed)} stalled={','.join((stalled or {}).get('decks', [])) or '-'}",
                                     "event": "deck.feed", "orders": fed[:50], "stalled": stalled}))
    except Exception as e:
        log.error(json.dumps({"message": f"deck.feed_failed {type(e).__name__}", "event": "deck.feed_failed"}))
    store._chat_link()  # agents never asked (registered or resumed since the last pass); no-op unless switched on
    plan = due(now)
    if dry_run():
        _log_inventory(plan)
    done = []
    now_dt = now or datetime.now(timezone.utc)
    digests: dict[str, list[dict]] = {}
    for entry in plan["agents"]:
        if entry["kind"].startswith("digest:"):
            digests.setdefault(entry["kind"].split(":", 1)[1], []).append(entry)
    held_digests = []
    # Gateway wakes that due() already reserved budget for; digests and fallbacks may only use what is left over,
    # so one tick can never go past the fleet cap.
    reserved = sum(1 for e in plan["agents"] if e["kind"] == "gateway")
    for lead in _digest_leads(digests):
        entries = digests.get(lead, [])
        digest = build_digest(lead, entries, plan["pace"], now_dt)
        if not digest["send"]:
            continue
        if not dry_run() and _budget_left(now_dt, plan["pace"]) - reserved < 1:
            held_digests.append(lead)  # the fleet cap holds digests too; nothing is remembered, so it is retried
            continue
        if dry_run():
            result = "dry_run"
            log.info(json.dumps({"message": f"dispatch.digest lead={lead} items={digest['total']} "
                                            f"urgent={digest['urgent']} key={digest['idempotency_key']} dryRun=True",
                                 "event": "dispatch.digest", "lead": lead, "items": digest["total"]}))
        else:
            result = send_digest_via_gateway(digest)
            with store.tx() as conn:
                conn.execute("INSERT INTO dispatch_wakes(agent_id, result, created_at) VALUES (?,?,?)",
                             (lead, result, _ts(now_dt)))
        if result in ("woke", "dry_run"):
            _remember_digest(lead, digest, _ts(now_dt))
        for entry in entries:
            report(entry["agent"], entry["tasks"], result, f"digest:{lead}", now, record_wake=False)
            done.append({"agent": entry["agent"], "result": result, "tasks": len(entry["tasks"]), "via": lead})
    for entry in plan["agents"]:
        agent, tasks = entry["agent"], entry["tasks"]
        if entry["kind"].startswith("digest:"):
            continue
        if dry_run():
            result, detail = "dry_run", entry["kind"] + (f">{entry['fallback']}" if entry.get("fallback") else "")
        else:
            result, detail = _wake_target(entry["kind"], agent, tasks, entry["attempt"])
            if entry["kind"] == "gateway":
                reserved = max(0, reserved - 1)  # its wake is recorded now, so it no longer needs a reservation
            fb = entry.get("fallback")
            if result in ("no_route", "failed") and fb and detail not in SPAWN_SKIPS:
                if _budget_left(now_dt, plan["pace"]) - reserved < 1:
                    detail += f"; fallback {fb} held by the fleet cap"
                else:
                    res2, det2 = _wake_target(fb, agent, tasks, entry["attempt"])
                    detail += f"; fallback {fb}: {res2}"
                    if res2 == "woke" or res2 == "failed":
                        result = res2
        report(agent, tasks, result, detail, now)
        if entry.get("hold") and result in ("woke", "failed") and not dry_run():
            with store.tx() as conn:
                _put_json(conn, HOLD_WAKES_KEY, [*_hold_wakes(conn, now_dt), _ts(now_dt)], _ts(now_dt))
        done.append({"agent": agent, "result": result, "tasks": len(tasks)})
    auto = None
    try:  # silent agents are paused after this tick's wakes were recorded, before any dead-letter
        auto = autopause.run_tick(now)
    except Exception as e:
        log.error(json.dumps({"message": f"autopause.failed {type(e).__name__}", "event": "autopause.failed"}))
    failures = [{"agent": d["agent"], "why": "buzení selhalo", "tasks": next(
        e["tasks"] for e in plan["agents"] if e["agent"] == d["agent"])} for d in done if d["result"] == "failed"]
    escalation = None
    with store.connect() as conn:
        capped = _overdue_at_cap(conn, plan["pace"], now_dt)
    if plan["deadLettered"] or failures or capped:
        with store.tx() as conn:
            dead_items = []
            for task_id in plan["deadLettered"]:
                row = conn.execute("SELECT to_agent FROM tasks WHERE id=?", (task_id,)).fetchone()
                if row:
                    _set_health(conn, row["to_agent"], False, "dead_letter", [task_id], _ts(now_dt))
                    dead_items.append({"agent": row["to_agent"], "why": "nikdo nepřevzal (dead-letter)",
                                       "tasks": [task_id]})
            items = (failures + dead_items + capped)[:20]  # _escalate reports at most 20
            escalation = _escalate(conn, plan["pace"], items, _ts(now_dt), now_dt)
            if escalation:
                for task_id in [t for i in capped if i in items for t in i["tasks"]]:
                    conn.execute("UPDATE dispatch_deliveries SET last_detail=? WHERE task_id=? AND last_detail=?",
                                 (BUDGET_TOLD, task_id, BUDGET))
    if done or plan["deadLettered"]:
        summary = " ".join(f"{d['agent']}:{d['result']}x{d['tasks']}" for d in done) or "-"
        log.info(json.dumps({"message": f"dispatch.tick dryRun={dry_run()} pace={plan['pace']} "
                                        f"woken={summary} deadLettered={len(plan['deadLettered'])}",
                             "event": "dispatch.tick", "woken": done, "deadLettered": plan["deadLettered"],
                             "dryRun": dry_run(), "pace": plan["pace"]}))
    return {**plan, "results": done, "heldDigests": held_digests, "dryRun": dry_run(), "escalation": escalation,
            "standins": covered, "autopause": auto}


async def run_forever() -> None:  # pragma: no cover - exercised in deployment, tick() is tested
    import asyncio

    from starlette.concurrency import run_in_threadpool

    while True:
        try:
            await run_in_threadpool(tick)
        except Exception as e:  # keep the loop alive; log one line the hub format shows
            log.error(json.dumps({"message": f"dispatch.tick_failed {type(e).__name__}: {str(e)[:160]}",
                                  "event": "dispatch.tick_failed"}))
        await asyncio.sleep(tick_seconds())
