"""Auto-pause of unresponsive Grok agents, and the resume on the credit reset day. Off by default.

The Grok agents share one credit quota. When it runs out, gateway wakes still answer 200 but nobody claims
anything, and the dispatcher dead-letters the task after 60 to 90 minutes. Pausing an agent (pausedAgents) is what
lets its stand-ins (HUB_STANDINS) take over, so this module pauses a silent agent early and resumes it on the reset day.

    HUB_AUTOPAUSE=off|dry|on        dry: compute and log everything, change nothing
    HUB_AUTOPAUSE_AGENTS=grokdocs,grokcontent      explicit ids; no wildcards, never admin or a Claude role
    HUB_AUTOPAUSE_WAKES=2           successful gateway wakes that went unanswered
    HUB_AUTOPAUSE_MINUTES=30        the first of them is at least this old
    HUB_AUTOPAUSE_GROUP_MIN=2       this many silent listed agents within 3 h pause every listed agent without work
                                    in that time (0 turns the group rule off)
    HUB_AUTOPAUSE_RESUME="wed 18:30 Europe/Prague"   weekday time IANA-zone, or an ISO datetime with offset (once)

Without a valid HUB_AUTOPAUSE_RESUME auto-pause does not switch on at all, so nobody can stay paused forever.
The pause goes through store.set_agent_pause (version check, history, audit, stand-in sweep) as actor "autopause".
The bookkeeping lives in one settings row ("autopause"), written in the same transaction as the pause itself.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import pace, routing, spawner, standins, store

log = logging.getLogger("acp-hub")

ACTOR = "autopause"
KEY = "autopause"
MODES = ("off", "dry", "on")
GROUP_WINDOW = timedelta(hours=3)
RECENT_WORK = timedelta(minutes=60)
MAX_PER_PERIOD = 2
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_last_catchup = 0.0


class _Skip(Exception):
    """Raised inside the pause transaction to roll it back: the automatic pause is no longer ours."""


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


# --- configuration ----------------------------------------------------------------

def parse_resume(raw: str | None) -> tuple[dict | None, str | None]:
    """'wed 18:30 Europe/Prague' (every week) or an ISO datetime with an offset (once). (spec, error)."""
    raw = (raw or "").strip()
    if not raw:
        return None, "HUB_AUTOPAUSE_RESUME is not set"
    m = re.fullmatch(r"([A-Za-z]{3,9})\s+(\d{1,2}):(\d{2})\s+(\S+)", raw)
    if m:
        day = m.group(1)[:3].lower()
        hh, mm = int(m.group(2)), int(m.group(3))
        if day not in _DAYS or m.group(1).lower() not in (day, *[n for n in (
                "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday") if n[:3] == day]):
            return None, f"unknown weekday '{m.group(1)}'"
        if hh > 23 or mm > 59:
            return None, "time must be HH:MM"
        try:
            zone = ZoneInfo(m.group(4))
        except Exception:
            return None, f"unknown time zone '{m.group(4)}'"
        return {"kind": "weekly", "weekday": _DAYS.index(day), "time": dtime(hh, mm), "zone": zone, "raw": raw}, None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None, "expected 'wed 18:30 Europe/Prague' or an ISO datetime with an offset"
    if at.tzinfo is None:
        return None, "an ISO datetime needs an offset (for example +01:00 or Z)"
    return {"kind": "once", "at": at.astimezone(timezone.utc), "raw": raw}, None


def _weekly_instants(spec: dict, now: datetime) -> list[datetime]:
    zone = spec["zone"]
    local = now.astimezone(zone).date()
    out = []
    for delta in range(-8, 9):
        day = local + timedelta(days=delta)
        if day.weekday() == spec["weekday"]:
            # Local wall clock to UTC; a time in the spring gap lands an hour later, an autumn repeat uses the first.
            out.append(datetime.combine(day, spec["time"], tzinfo=zone).astimezone(timezone.utc))
    return sorted(out)


def next_reset(spec: dict, now: datetime) -> datetime | None:
    if spec["kind"] == "once":
        return spec["at"] if spec["at"] > now else None
    return next((t for t in _weekly_instants(spec, now) if t > now), None)


def previous_reset(spec: dict, now: datetime) -> datetime | None:
    if spec["kind"] == "once":
        return spec["at"] if spec["at"] <= now else None
    return max((t for t in _weekly_instants(spec, now) if t <= now), default=None)


def parse_agents(raw: str | None) -> tuple[list[str], list[dict]]:
    agents: list[str] = []
    ignored: list[dict] = []
    aliases = set(spawner.aliases()) | {"fleetclaude"}
    for part in re.split(r"[,\s;]+", (raw or "").strip()):
        ident = part.strip().lower()
        if not ident:
            continue
        reason = None
        if any(ch in ident for ch in "*?[]"):
            reason = "wildcards are not allowed"
        elif ident == "admin":
            reason = "admin is never paused automatically"
        elif ident.startswith("claude-") or ident in aliases:
            reason = "Claude roles are never paused automatically"
        elif not routing._AGENT_ID.match(ident):
            reason = "not a valid agent id"
        elif ident in agents:
            reason = "duplicate"
        if reason:
            ignored.append({"entry": ident[:64], "reason": reason})
        else:
            agents.append(ident)
    return agents, ignored


def _int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.environ.get(name, "")))
    except ValueError:
        return default


def config(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    mode = (os.environ.get("HUB_AUTOPAUSE") or "off").strip().lower()
    why = None
    if mode not in MODES:
        mode, why = "off", "HUB_AUTOPAUSE must be off, dry or on"
    agents, ignored = parse_agents(os.environ.get("HUB_AUTOPAUSE_AGENTS"))
    spec, err = parse_resume(os.environ.get("HUB_AUTOPAUSE_RESUME"))
    nxt = next_reset(spec, now) if spec else None
    effective = mode
    if mode != "off":
        if err:
            effective, why = "off", f"auto-pause is off: {err}"
        elif nxt is None:
            effective, why = "off", "auto-pause is off: the resume time is in the past"
        elif not agents:
            effective, why = "off", "auto-pause is off: HUB_AUTOPAUSE_AGENTS lists no valid agent"
    return {"mode": mode, "effective": effective, "why": why, "agents": agents, "ignored": ignored, "spec": spec,
            "next": nxt, "wakes": _int("HUB_AUTOPAUSE_WAKES", 2, 1), "minutes": _int("HUB_AUTOPAUSE_MINUTES", 30, 1),
            "group_min": _int("HUB_AUTOPAUSE_GROUP_MIN", 2, 0)}


def _active() -> bool:
    return (os.environ.get("HUB_AUTOPAUSE") or "off").strip().lower() in ("dry", "on")


# --- the ledger (one settings row) -----------------------------------------------------

def _load(conn) -> dict:
    row = conn.execute("SELECT value_json FROM settings WHERE key=?", (KEY,)).fetchone()
    try:
        st = json.loads(row["value_json"]) if row else {}
    except ValueError:
        st = {}
    st = st if isinstance(st, dict) else {}
    for k in ("agents", "flags", "clean", "periods"):
        st.setdefault(k, {})
    st.setdefault("lastReset", None)
    return st


def _save(conn, st: dict) -> None:
    ts = store.now()
    conn.execute(
        "INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at, "
        "updated_by=excluded.updated_by", (KEY, json.dumps(st), ts, ACTOR))


def note_manual_pause(conn, agent: str) -> None:
    """A human pause (also placed over an automatic one): that pause is theirs and is never resumed here."""
    if not _active():
        return
    st = _load(conn)
    if agent in st["agents"] and not st["agents"][agent].get("manual"):
        st["agents"][agent]["manual"] = True
        _save(conn, st)


def on_pace_write(conn, removed: set[str], updated_by: str | None) -> None:
    """Someone other than auto-pause resumed agents: forget our record, and give them a clean start."""
    if not removed or updated_by == ACTOR or not _active():
        return
    st = _load(conn)
    ts = store.now()
    for agent in removed:
        st["agents"].pop(agent, None)
        st["flags"].pop(agent, None)
        st["clean"][agent] = ts
    _save(conn, st)


# --- evidence ----------------------------------------------------------------------------

def _last_work(conn, agent: str) -> str | None:
    """Latest claim, update, message or task created by the agent. Reading the inbox is not work."""
    a = conn.execute("SELECT MAX(created_at) FROM events WHERE actor=?", (agent,)).fetchone()[0]
    b = conn.execute("SELECT MAX(created_at) FROM messages WHERE author_agent=?", (agent,)).fetchone()[0]
    return max((x for x in (a, b) if x), default=None)


def evaluate(conn, now: datetime, cfg: dict, policy: dict, st: dict) -> list[dict]:
    """One row per listed, registered, not yet paused agent that has unanswered wakes."""
    ts = _ts(now)
    paused = set(policy["levers"]["pausedAgents"])
    rows = []
    for agent in cfg["agents"]:
        if agent in paused or not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent,)).fetchone():
            continue
        work = _last_work(conn, agent)
        since = max((x for x in (work, st["clean"].get(agent)) if x), default="")
        wakes = [r[0] for r in conn.execute(
            "SELECT created_at FROM dispatch_wakes WHERE agent_id=? AND result='woke' AND created_at>? "
            "ORDER BY created_at", (agent, since))]
        waiting = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE to_agent=? AND state=? AND gate IS NULL",
            (agent, store.SUBMITTED)).fetchone()[0]
        lease = conn.execute(
            "SELECT 1 FROM tasks WHERE lease_owner=? AND state=? AND lease_until>=? LIMIT 1",
            (agent, store.WORKING, ts)).fetchone() is not None
        recent = bool(work) and _parse(work) > now - RECENT_WORK
        first = _parse(wakes[0]) if wakes else None
        silent = bool(first) and len(wakes) >= cfg["wakes"] and now - first >= timedelta(minutes=cfg["minutes"])
        rows.append({
            "agent": agent, "wakes": len(wakes), "firstWakeAt": wakes[0] if wakes else None, "lastWorkAt": work,
            "waitingTasks": waiting, "liveLease": lease, "workedLastHour": recent,
            "silent": silent and waiting > 0 and not lease and not recent,
            "noWork3h": not since or _parse(since) < now - GROUP_WINDOW,
        })
    return [r for r in rows if r["wakes"] or r["noWork3h"]]


# --- pausing -------------------------------------------------------------------------------

def _pause(agent: str, reason: str, evidence: dict, period: str, now: datetime) -> dict | None:
    for _ in range(3):
        with store.connect() as conn:
            policy = store._read_pace(conn)
        if agent in policy["levers"]["pausedAgents"]:
            return None  # a human got there first: that pause is theirs

        def within(conn, doc):
            st = _load(conn)
            st["agents"][agent] = {"since": _ts(now), "version": doc["version"], "reason": reason,
                                   "evidence": evidence, "period": period, "manual": False}
            if reason == "unresponsive":
                st["flags"][agent] = _ts(now)
            counts = st["periods"].setdefault(period, {})
            counts[agent] = counts.get(agent, 0) + 1
            for old in sorted(st["periods"])[:-4]:
                st["periods"].pop(old)
            _save(conn, st)

        try:
            saved = store.set_agent_pause(agent, True, policy["version"], ACTOR, within=within)
        except store.HubError as e:
            if e.code == "STALE_POLICY":
                continue  # something changed meanwhile: look again, never overwrite a newer decision
            raise
        pace.audit(saved)
        return {"agent": agent, "reason": reason, "evidence": evidence, "version": saved["version"]}
    return None


def _notify(text: str, meta: dict) -> str | None:
    from . import dispatch
    with store.tx() as conn:
        return dispatch.post_escalation(conn, text, {"autopause": meta}, store.now())


def _covers(agents: list[str]) -> str:
    mapping, _ = standins.config()
    if not mapping:
        return "no stand-ins are configured"
    with store.connect() as conn:
        policy = store._read_pace(conn)
        parts = [f"{a} -> {standins._first_available(conn, policy, mapping[a], exclude=a) or 'nobody available'}"
                 for a in agents if a in mapping]
    return ", ".join(parts) or "none of them has a stand-in"


def _when(cfg: dict) -> str:
    nxt, spec = cfg["next"], cfg["spec"]
    local = nxt.astimezone(spec["zone"]) if spec and spec.get("zone") else nxt
    return f"{local:%a %Y-%m-%d %H:%M} {local.tzname()} ({_ts(nxt)})"


def run_tick(now: datetime | None = None) -> dict | None:
    """Detection, after the tick's wakes were recorded. Returns what was (or in dry mode would be) paused."""
    now = now or datetime.now(timezone.utc)
    cfg = config(now)
    if cfg["effective"] == "off":
        return None
    period = _ts(cfg["next"])
    with store.connect() as conn:
        policy = store._read_pace(conn)
        st = _load(conn)
        rows = evaluate(conn, now, cfg, policy, st)
    counts = st["periods"].get(period, {})
    plan: list[tuple[dict, str, dict]] = []
    capped: list[str] = []
    for r in rows:
        if r["silent"]:
            if counts.get(r["agent"], 0) >= MAX_PER_PERIOD:
                capped.append(r["agent"])
            else:
                plan.append((r, "unresponsive", {
                    "wakes": r["wakes"], "firstWakeAt": r["firstWakeAt"], "lastWorkAt": r["lastWorkAt"],
                    "waitingTasks": r["waitingTasks"], "minutesSinceFirstWake":
                        int((now - _parse(r["firstWakeAt"])).total_seconds() // 60)}))
    flagged = {a for a, t in st["flags"].items() if _parse(t) > now - GROUP_WINDOW and a in cfg["agents"]}
    flagged |= {r["agent"] for r, _, _ in plan} | set(capped)
    if cfg["group_min"] and len(flagged) >= cfg["group_min"]:
        taken = {r["agent"] for r, _, _ in plan}
        for r in rows:
            if r["agent"] in taken or not r["noWork3h"] or r["liveLease"] or r["workedLastHour"] \
                    or r["agent"] in flagged:
                continue
            if counts.get(r["agent"], 0) >= MAX_PER_PERIOD:
                capped.append(r["agent"])
                continue
            plan.append((r, "group", {"sharedQuota": sorted(flagged), "lastWorkAt": r["lastWorkAt"],
                                      "noWorkSince": _ts(now - GROUP_WINDOW)}))
    result = {"mode": cfg["mode"], "paused": [], "wouldPause": [], "capped": sorted(set(capped))}
    if not plan:
        return result if capped else None
    if cfg["effective"] == "dry":
        result["wouldPause"] = [{"agent": r["agent"], "reason": why, "evidence": ev} for r, why, ev in plan]
        log.info(json.dumps({"message": f"autopause.dry would_pause={[r['agent'] for r, _, _ in plan]}",
                             "event": "autopause.dry", "plan": result["wouldPause"]}))
        return result
    for r, why, ev in plan:
        done = _pause(r["agent"], why, ev, period, now)
        if done:
            result["paused"].append(done)
    if result["paused"]:
        names = [p["agent"] for p in result["paused"]]
        log.info(json.dumps({"message": f"autopause.paused agents={names}", "event": "autopause.paused",
                             "agents": result["paused"]}))
        try:
            standins.sweep()
        except Exception:  # pragma: no cover - same as the manual path: the pause itself stands
            pass
        lines = [f"- {p['agent']}: {p['reason']}, evidence {json.dumps(p['evidence'], sort_keys=True)}"
                 for p in result["paused"]]
        _notify("Auto-pause: these agents did not answer their wakes and were paused.\n" + "\n".join(lines)
                + f"\nCovered by: {_covers(names)}.\nResume: {_when(cfg)} (only agents still paused automatically).",
                {"event": "pause", "agents": names})
    if capped:
        log.info(json.dumps({"message": f"autopause.capped agents={sorted(set(capped))}", "event": "autopause.capped"}))
    return result


# --- resume --------------------------------------------------------------------------------

def _resume_one(agent: str, now: datetime) -> str:
    """'resumed', 'manual' (not ours any more) or 'retry'."""
    for _ in range(3):
        with store.connect() as conn:
            policy = store._read_pace(conn)
            st = _load(conn)
        rec = st["agents"].get(agent)
        if agent not in policy["levers"]["pausedAgents"] or not rec or rec.get("manual"):
            with store.tx() as conn:  # not ours (or already resumed by hand): forget the record
                st = _load(conn)
                if st["agents"].pop(agent, None) is not None:
                    _save(conn, st)
            return "manual"

        def within(conn, doc):
            st = _load(conn)
            cur = st["agents"].get(agent)
            if not cur or cur.get("manual"):
                raise _Skip()
            del st["agents"][agent]
            st["flags"].pop(agent, None)
            st["clean"][agent] = _ts(now)  # a clean start: earlier silence does not count
            _save(conn, st)

        try:
            saved = store.set_agent_pause(agent, False, policy["version"], ACTOR, within=within)
        except _Skip:
            continue
        except store.HubError as e:
            if e.code == "STALE_POLICY":
                continue
            raise
        pace.audit(saved)
        return "resumed"
    return "retry"


def catch_up(now: datetime | None = None, force: bool = True) -> dict | None:
    """Resume what is due. Called by the tick, at startup and on agent requests, so a missed moment is caught up."""
    global _last_catchup
    import time as _t
    if not _active():
        return None
    if not force and _t.monotonic() - _last_catchup < 20:
        return None
    _last_catchup = _t.monotonic()
    now = now or datetime.now(timezone.utc)
    cfg = config(now)
    spec = cfg["spec"]
    reset = previous_reset(spec, now) if spec else None
    if cfg["effective"] == "off" and not (spec and reset):
        return None
    if reset is None:
        return None
    reset_ts = _ts(reset)
    with store.tx() as conn:
        st = _load(conn)
        last = st["lastReset"]
        if last is None:
            st["lastReset"] = reset_ts  # first run: nothing earlier to catch up
            _save(conn, st)
            return None
        if reset_ts <= last:
            return None
        due = sorted(a for a, rec in st["agents"].items() if rec["since"] < reset_ts)
    if cfg["mode"] == "dry":
        log.info(json.dumps({"message": f"autopause.dry would_resume={due}", "event": "autopause.dry_resume",
                             "agents": due}))
        return {"mode": "dry", "wouldResume": due}
    outcome = {a: _resume_one(a, now) for a in due}
    if "retry" not in outcome.values():
        with store.tx() as conn:
            st = _load(conn)
            st["lastReset"] = reset_ts
            for agent in cfg["agents"]:  # grace: silence that began before the reset never counts
                st["clean"][agent] = _ts(now)
                st["flags"].pop(agent, None)
            _save(conn, st)
    resumed = sorted(a for a, o in outcome.items() if o == "resumed")
    if resumed:
        log.info(json.dumps({"message": f"autopause.resumed agents={resumed}", "event": "autopause.resumed"}))
        nxt = f"Next reset: {_when(cfg)}." if cfg["next"] else "No further reset is scheduled."
        _notify("Auto-pause: the credit reset moment has passed. Resumed (they had been paused automatically): "
                + ", ".join(resumed) + f". Agents paused by hand were not touched. {nxt}",
                {"event": "resume", "agents": resumed})
    return {"mode": cfg["mode"], "resumed": resumed, "outcome": outcome}


# --- status ----------------------------------------------------------------------------------

def status(conn, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    cfg = config(now)
    out = {"mode": cfg["mode"], "effective": cfg["effective"], "why": cfg["why"],
           "resume": cfg["spec"]["raw"] if cfg["spec"] else None,
           "nextResumeAt": _ts(cfg["next"]) if cfg["next"] else None,
           "agents": cfg["agents"], "ignored": cfg["ignored"],
           "limits": {"wakes": cfg["wakes"], "minutes": cfg["minutes"], "groupMin": cfg["group_min"],
                      "maxPausesPerPeriod": MAX_PER_PERIOD},
           "paused": [], "candidates": [], "capped": []}
    if cfg["mode"] == "off":
        return out
    st = _load(conn)
    out["paused"] = [{"agent": a, **{k: rec.get(k) for k in ("since", "reason", "evidence", "manual")}}
                     for a, rec in sorted(st["agents"].items())]
    if cfg["effective"] != "off":
        policy = store._read_pace(conn)
        counts = st["periods"].get(_ts(cfg["next"]), {})
        for r in evaluate(conn, now, cfg, policy, st):
            if r["wakes"]:
                out["candidates"].append({k: r[k] for k in (
                    "agent", "wakes", "firstWakeAt", "lastWorkAt", "waitingTasks", "liveLease", "workedLastHour",
                    "silent")})
        out["capped"] = sorted(a for a, n in counts.items() if n >= MAX_PER_PERIOD)
    return out
