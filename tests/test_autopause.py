"""Auto-pause of unresponsive agents and the resume on the credit reset day (HUB_AUTOPAUSE)."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

GATEWAY = "gateway-key-0123456789-abcdefghijklmnop"
ADMIN = "admin-key-0123456789-abcdefghijklmnopqrstuv"
AH = {"Authorization": f"Bearer {ADMIN}"}
RESUME = "wed 18:30 Europe/Prague"
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)          # a Tuesday
RESET = datetime(2026, 12, 16, 17, 30, tzinfo=timezone.utc)       # Wednesday 18:30 Prague (CET)
AGENTS = "grokdocs,grokcontent,grokhelper,grokspare"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k, v in {
        "HUB_DB_PATH": str(tmp_path / "hub.sqlite3"), "HUB_GATEWAY_KEY": GATEWAY, "HUB_ADMIN_KEY": ADMIN,
        "HUB_KNOWN_AGENTS": "grokkapitan:grok, grokdocs:grok, grokcontent:grok, grokhelper:grok, grokspare:grok, "
                            "grokragloader:grok, claude-dev:claude",
        "HUB_DISPATCH_ENABLED": "true", "HUB_DISPATCH_LOOP": "false", "HUB_DISPATCH_DRY_RUN": "false",
        "HUB_DISPATCH_WAKE_TARGETS": "*=gateway",
        "HUB_AUTOPAUSE": "on", "HUB_AUTOPAUSE_AGENTS": AGENTS, "HUB_AUTOPAUSE_RESUME": RESUME,
    }.items():
        monkeypatch.setenv(k, v)
    for k in ("HUB_STANDINS", "HUB_ESCALATE_TO", "HUB_AUTOPAUSE_WAKES", "HUB_AUTOPAUSE_MINUTES",
              "HUB_AUTOPAUSE_GROUP_MIN"):
        monkeypatch.delenv(k, raising=False)
    import app.autopause as ap
    monkeypatch.setattr(ap, "_last_catchup", 0.0)
    return monkeypatch


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        from app import autopause, store
        with store.tx() as conn:                         # startup catch-up used the real clock: forget it, tests use NOW
            conn.execute("DELETE FROM settings WHERE key IN ('autopause','autopause_dry')")
        autopause.run_tick(NOW - timedelta(hours=4))     # switching on starts clean; the first tick sets that start
        yield client


def ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ago(minutes, base=NOW):
    return ts(base - timedelta(minutes=minutes))


def wake(agent, minutes_ago, result="woke", base=NOW):
    from app import store
    with store.tx() as conn:
        conn.execute("INSERT INTO dispatch_wakes(agent_id, result, created_at) VALUES (?,?,?)",
                     (agent, result, ago(minutes_ago, base)))


def work(agent, minutes_ago, type_="claimed", base=NOW):
    from app import store
    with store.tx() as conn:
        conn.execute("INSERT INTO events(task_id, actor, type, payload_json, created_at) VALUES ('x',?,?,'{}',?)",
                     (agent, type_, ago(minutes_ago, base)))


def send(c, who, to, text="do it", **meta):
    msg = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": text}]}
    if meta:
        msg["metadata"] = meta
    r = c.post(f"/agents/{to}/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                          "params": {"message": msg}},
               headers={"Authorization": f"Bearer {GATEWAY}", "X-Act-As": who})
    return r.json()["result"]["task"]


def silent(c, agent, wakes=(50, 20)):
    """A waiting task and unanswered wakes (minutes ago)."""
    t = send(c, "grokkapitan", agent)
    for m in wakes:
        wake(agent, m)
    return t


def paused():
    from app import store
    return set(store.get_pace()["levers"]["pausedAgents"]) if store.get_pace() else set()


def pause_by_hand(agent, by="marek"):
    from app import store
    version = store.get_pace()["version"] if store.get_pace() else 0
    return store.set_agent_pause(agent, True, version, by)


def unpause_by_hand(agent):
    from app import store
    return store.set_agent_pause(agent, False, store.get_pace()["version"], "marek")


def ledger(key=None):
    from app import autopause, store
    with store.connect() as conn:
        return autopause._load(conn, key or autopause.KEY)


def keep_alive(at, key=None):
    """Pretend the hub ticked a minute before `at`: tests jump over days, a real hub ticks every 2 minutes."""
    from app import autopause, store
    with store.tx() as conn:
        st = autopause._load(conn, key or autopause.KEY)
        st["lastTick"] = ts(at - timedelta(minutes=1))
        autopause._save(conn, st, key or autopause.KEY)


def status_at(at):
    from app import autopause, store
    with store.connect() as conn:
        return autopause.status(conn, at)


def esc_tasks():
    from app import store
    with store.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, to_agent, metadata_json FROM tasks WHERE skill='dispatch-escalation' ORDER BY created_at")]


# --- off by default, configuration ---------------------------------------------------

def test_off_has_no_effect(c, env):
    from app import autopause, dispatch
    env.delenv("HUB_AUTOPAUSE")
    silent(c, "grokdocs")
    assert autopause.run_tick(NOW) is None and autopause.catch_up(NOW) is None
    assert dispatch.tick(NOW)["autopause"] is None and paused() == set()
    st = c.get("/admin/dispatch/status", headers=AH).json()["autopause"]
    assert st["mode"] == "off" and st["paused"] == []


@pytest.mark.parametrize("raw", [None, "", "wed 18:30", "wed 18:30 Mars/Olympus", "funday 18:30 Europe/Prague",
                                 "wed 25:00 Europe/Prague", "2026-12-23T08:00:00", "2026-12-01T08:00:00+01:00",
                                 "sometime"])
def test_invalid_or_missing_resume_time_keeps_autopause_off(c, env, raw):
    from app import autopause
    if raw is None:
        env.delenv("HUB_AUTOPAUSE_RESUME")
    else:
        env.setenv("HUB_AUTOPAUSE_RESUME", raw)
    silent(c, "grokdocs")
    cfg = autopause.config(NOW)
    assert cfg["effective"] == "off" and cfg["why"]
    assert autopause.run_tick(NOW) is None and paused() == set()
    assert c.get("/admin/dispatch/status", headers=AH).json()["autopause"]["why"]


def test_iso_one_off_resume_is_accepted(env):
    from app import autopause
    env.setenv("HUB_AUTOPAUSE_RESUME", "2026-12-16T18:30:00+01:00")
    cfg = autopause.config(NOW)
    assert cfg["effective"] == "on" and cfg["next"] == RESET


def test_agent_list_refuses_wildcards_admin_and_claude_but_allows_ragloader():
    from app import autopause
    agents, ignored = autopause.parse_agents("grok*, admin, claude-dev, fleetclaude, grokragloader, grokdocs, grokdocs, B@d")
    assert agents == ["grokragloader", "grokdocs"]
    assert {i["entry"] for i in ignored} == {"grok*", "admin", "claude-dev", "fleetclaude", "grokdocs", "b@d"}


# --- detection -----------------------------------------------------------------------

def test_silent_agent_is_paused_like_a_manual_pause_with_record_and_one_escalation(c, env):
    from app import autopause, store
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper")
    t = silent(c, "grokdocs")
    out = autopause.run_tick(NOW)
    assert [p["agent"] for p in out["paused"]] == ["grokdocs"] and paused() == {"grokdocs"}
    assert store.get_pace()["setBy"] == "autopause"
    rec = ledger()["agents"]["grokdocs"]
    assert rec["reason"] == "unresponsive" and rec["evidence"]["wakes"] == 2 and rec["manual"] is False
    assert rec["version"] == store.get_pace()["version"] and rec["since"] == ts(NOW)
    with store.connect() as conn:  # the stand-in sweep ran (same path as a manual pause)
        assert conn.execute("SELECT to_agent FROM tasks WHERE id=?", (t["id"],)).fetchone()[0] == "grokhelper"
    esc = esc_tasks()
    assert len(esc) == 1 and esc[0]["to_agent"] == "grokkapitan"
    assert "Covered by: grokdocs -> grokhelper" in str(store.get_task(esc[0]["id"], "grokkapitan")["history"])
    assert autopause.run_tick(NOW + timedelta(minutes=2)) is None and len(esc_tasks()) == 1  # no second event
    st = status_at(NOW)                                       # the route uses the real clock; ask for the test clock
    assert st["mode"] == "on" and st["nextResumeAt"] == ts(RESET) and st["paused"][0]["agent"] == "grokdocs"
    assert c.get("/admin/dispatch/status", headers=AH).json()["autopause"]["paused"][0]["agent"] == "grokdocs"


def test_dry_mode_changes_nothing(c, env):
    from app import autopause, store
    env.setenv("HUB_AUTOPAUSE", "dry")
    autopause.run_tick(NOW - timedelta(hours=4))              # dry has its own books and its own clean start
    silent(c, "grokdocs")
    out = autopause.run_tick(NOW)
    assert [p["agent"] for p in out["wouldPause"]] == ["grokdocs"] and paused() == set()
    assert esc_tasks() == [] and ledger(autopause.KEY)["agents"] == {}
    st = c.get("/admin/dispatch/status", headers=AH).json()["autopause"]
    assert st["paused"][0]["agent"] == "grokdocs" and st["paused"][0]["simulated"] is True


def test_thresholds_and_what_counts_as_work(c, env):
    from app import autopause
    silent(c, "grokdocs", wakes=(50,))                      # one wake is not enough
    silent(c, "grokcontent", wakes=(20, 10))                # first wake only 20 min old
    silent(c, "grokhelper", wakes=(50, 20))
    work("grokhelper", 25, "update")                        # slow, but working: an update after the first wake
    silent(c, "grokspare", wakes=(50, 20, 5))
    wake("grokspare", 45, "failed")                         # failed wakes are delivery problems, not silence
    wake("grokspare", 30, "no_route")
    out = autopause.run_tick(NOW)
    assert [p["agent"] for p in out["paused"]] == ["grokspare"]


def test_only_failed_wakes_never_pause(c, env):
    from app import autopause
    t = send(c, "grokkapitan", "grokdocs")
    for m in (60, 45, 30):
        wake("grokdocs", m, "failed")
        wake("grokdocs", m, "no_route")
    assert autopause.run_tick(NOW) is None and paused() == set()


def test_inbox_read_alone_is_not_work_but_a_message_or_task_is(c, env):
    from app import autopause, store
    silent(c, "grokdocs")
    for _ in range(3):
        assert c.get("/mailbox", headers={"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "grokdocs"}).status_code == 200
    assert autopause.config(NOW)["effective"] == "on"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE actor='grokdocs'").fetchone()[0] == 0
    send(c, "grokdocs", "grokkapitan", "hello")             # a task created by the agent after the wakes
    with store.tx() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE actor='grokdocs'", (ago(10),))
    assert autopause.run_tick(NOW) is None and paused() == set()


def test_live_lease_and_recent_work_block_the_pause(c, env):
    from app import autopause, store
    silent(c, "grokdocs")
    busy = send(c, "grokkapitan", "grokdocs", "b")
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET state=?, lease_owner='grokdocs', lease_until=? WHERE id=?",
                     (store.WORKING, ts(NOW + timedelta(minutes=20)), busy["id"]))
    silent(c, "grokcontent", wakes=(50, 20))
    work("grokcontent", 55)                                  # worked within the hour, before the wakes
    assert autopause.run_tick(NOW) is None and paused() == set()


# --- group rule -------------------------------------------------------------------------

def test_group_rule_pauses_idle_agents_but_not_busy_or_recent_ones(c, env):
    from app import autopause, store
    silent(c, "grokdocs")
    silent(c, "grokcontent")
    work("grokhelper", 90)                                   # worked 90 min ago: not group-paused
    out = autopause.run_tick(NOW)
    assert paused() == {"grokdocs", "grokcontent", "grokspare"}
    assert {p["agent"]: p["reason"] for p in out["paused"]}["grokspare"] == "group"
    assert len(esc_tasks()) == 1                             # one event, one message


def test_group_rule_needs_two_and_can_be_switched_off(c, env):
    from app import autopause
    silent(c, "grokdocs")
    assert [p["agent"] for p in autopause.run_tick(NOW)["paused"]] == ["grokdocs"] and paused() == {"grokdocs"}
    env.setenv("HUB_AUTOPAUSE_GROUP_MIN", "0")
    silent(c, "grokcontent")
    autopause.run_tick(NOW + timedelta(minutes=60))
    assert paused() == {"grokdocs", "grokcontent"}


def test_group_rule_counts_agents_flagged_earlier_within_three_hours(c, env):
    from app import autopause
    silent(c, "grokdocs")
    autopause.run_tick(NOW)
    later = NOW + timedelta(hours=2)
    wake("grokcontent", 100, base=later)
    wake("grokcontent", 70, base=later)
    send(c, "grokkapitan", "grokcontent")
    autopause.run_tick(later)
    assert paused() == {"grokdocs", "grokcontent", "grokhelper", "grokspare"}


# --- resume --------------------------------------------------------------------------------

def test_reset_resumes_only_automatic_pauses_and_gives_a_grace_period(c, env):
    from app import autopause, store
    silent(c, "grokdocs")
    silent(c, "grokcontent")
    pause_by_hand("grokragloader")                           # a manual pause that was never ours
    autopause.run_tick(NOW)
    assert paused() >= {"grokdocs", "grokcontent", "grokragloader"}
    assert autopause.catch_up(RESET - timedelta(minutes=1)) is None      # 18:29 Prague: not yet
    assert "grokdocs" in paused()
    out = autopause.catch_up(RESET + timedelta(minutes=1))
    assert out["resumed"] == sorted(out["resumed"]) and {"grokdocs", "grokcontent"} <= set(out["resumed"])
    assert paused() == {"grokragloader"}
    assert ledger()["agents"] == {} and ledger()["lastReset"] == ts(RESET)
    msgs = [e for e in esc_tasks() if '"event": "resume"' in e["metadata_json"]]
    assert len(msgs) == 1
    # grace: wakes from before the reset never count, for any listed agent
    after = RESET + timedelta(hours=1)
    assert all(r["wakes"] == 0 for r in _rows(after))
    assert autopause.run_tick(after) is None and paused() == {"grokragloader"}
    assert autopause.catch_up(RESET + timedelta(minutes=5)) is None   # once per reset


def _rows(now):
    from app import autopause, store
    with store.connect() as conn:
        return autopause.evaluate(conn, now, autopause.config(now), store._read_pace(conn), autopause._load(conn))


def test_manual_pause_placed_over_an_automatic_one_is_never_resumed(c, env):
    from app import autopause
    silent(c, "grokdocs")
    autopause.run_tick(NOW)
    pause_by_hand("grokdocs")                                # already paused: a no-op write, still theirs
    assert ledger()["agents"]["grokdocs"]["manual"] is True
    autopause.catch_up(RESET + timedelta(minutes=1))
    assert "grokdocs" in paused()


def test_human_resume_and_repause_makes_the_pause_manual(c, env):
    from app import autopause
    silent(c, "grokdocs")
    autopause.run_tick(NOW)
    unpause_by_hand("grokdocs")
    assert "grokdocs" not in ledger()["agents"] and "grokdocs" in ledger()["clean"]
    pause_by_hand("grokdocs")
    autopause.catch_up(RESET + timedelta(minutes=1))
    assert "grokdocs" in paused()


def test_hub_sleeps_through_wednesday_and_catches_up_on_the_first_request(c, env):
    from app import autopause
    autopause.catch_up(NOW)                                  # startup before the pause records the last reset
    silent(c, "grokdocs")
    autopause.run_tick(NOW)                                  # Tuesday
    assert paused() == {"grokdocs"}
    thursday = RESET + timedelta(days=1, hours=3)
    out = autopause.catch_up(thursday)
    assert out["resumed"] == ["grokdocs"] and paused() == set()


def test_first_request_after_reset_resumes_through_the_http_paths(c, env, monkeypatch):
    from app import autopause
    silent(c, "grokdocs")
    autopause.run_tick(NOW)
    real = autopause.catch_up
    monkeypatch.setattr(autopause, "catch_up", lambda now=None, force=True: real(RESET + timedelta(minutes=5), True))
    r = c.get("/admin/dispatch/status", headers=AH)
    assert r.status_code == 200 and paused() == set()


def test_pause_after_the_reset_belongs_to_the_next_period(c, env):
    from app import autopause
    autopause.catch_up(NOW)
    after = RESET + timedelta(hours=2)
    autopause.catch_up(after)
    send(c, "grokkapitan", "grokdocs")
    later = after + timedelta(hours=2)                        # wakes before the grace start (the catch-up) never count
    wake("grokdocs", 50, base=later)
    wake("grokdocs", 20, base=later)
    keep_alive(later)
    autopause.run_tick(later)
    autopause.catch_up(later + timedelta(minutes=10))
    assert paused() == {"grokdocs"}                           # since > reset: not resumed until the next one
    assert ledger()["agents"]["grokdocs"]["period"] == ts(RESET + timedelta(days=7))


def test_summer_time_and_gaps():
    from app import autopause
    spec, _ = autopause.parse_resume(RESUME)
    winter = autopause.next_reset(spec, datetime(2026, 12, 15, tzinfo=timezone.utc))
    assert winter == datetime(2026, 12, 16, 17, 30, tzinfo=timezone.utc)                 # CET, +01:00
    before_dst = autopause.next_reset(spec, datetime(2027, 3, 24, 18, tzinfo=timezone.utc))
    assert before_dst == datetime(2027, 3, 31, 16, 30, tzinfo=timezone.utc)              # CEST, +02:00
    assert autopause.previous_reset(spec, datetime(2027, 3, 31, 16, 31, tzinfo=timezone.utc)) == before_dst
    assert autopause.next_reset(spec, before_dst) == datetime(2027, 4, 7, 16, 30, tzinfo=timezone.utc)
    autumn = autopause.next_reset(spec, datetime(2027, 10, 27, 17, tzinfo=timezone.utc))
    assert autumn == datetime(2027, 11, 3, 17, 30, tzinfo=timezone.utc)                  # back to CET
    gap, _ = autopause.parse_resume("sun 02:30 Europe/Prague")                            # 2027-03-28 02:30 does not exist
    t = autopause.next_reset(gap, datetime(2027, 3, 27, 12, tzinfo=timezone.utc))
    assert t.weekday() == 6 and t > datetime(2027, 3, 27, tzinfo=timezone.utc)
    assert autopause.next_reset(gap, t) - t in (timedelta(days=7), timedelta(days=7, hours=-1), timedelta(days=7, hours=1))


# --- repeated silence ----------------------------------------------------------------------

def test_silent_again_is_paused_again_at_most_twice_per_period(c, env):
    from app import autopause
    silent(c, "grokdocs")
    autopause.run_tick(NOW)
    unpause_by_hand("grokdocs")                               # clean start at "now" (real clock)
    from app import store
    with store.tx() as conn:                                  # put the clean start inside the test clock
        conn_state = autopause._load(conn)
        conn_state["clean"]["grokdocs"] = ago(100)
        autopause._save(conn, conn_state)
    wake("grokdocs", 50)
    wake("grokdocs", 20)
    autopause.run_tick(NOW + timedelta(minutes=1))
    assert "grokdocs" in paused()                              # pause number two
    unpause_by_hand("grokdocs")
    with store.tx() as conn:
        s = autopause._load(conn)
        s["clean"]["grokdocs"] = ago(100)
        autopause._save(conn, s)
    out = autopause.run_tick(NOW + timedelta(minutes=2))
    assert "grokdocs" not in paused() and out["capped"] == ["grokdocs"]    # left alone and reported
    assert status_at(NOW + timedelta(minutes=2))["capped"] == ["grokdocs"]


def test_dead_lettered_tasks_become_movable_again_once_paused(c, env):
    from app import autopause, store
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper")
    t = silent(c, "grokdocs")
    with store.tx() as conn:
        conn.execute("INSERT INTO dispatch_deliveries(task_id, agent_id, attempts, phase, updated_at) "
                     "VALUES (?,?,4,'dead_letter','x')", (t["id"], "grokdocs"))
    autopause.run_tick(NOW)
    with store.connect() as conn:
        assert conn.execute("SELECT to_agent FROM tasks WHERE id=?", (t["id"],)).fetchone()[0] == "grokhelper"
        assert conn.execute("SELECT COUNT(*) FROM dispatch_deliveries WHERE task_id=?", (t["id"],)).fetchone()[0] == 0


# --- races with a human ----------------------------------------------------------------------

def test_a_newer_human_decision_is_never_overwritten_on_pause(c, env, monkeypatch):
    from app import autopause, store
    silent(c, "grokdocs")
    real = store.set_agent_pause
    calls = []

    def racing(agent, paused_, version, by, within=None):
        if by == "autopause" and not calls:
            calls.append(1)
            real("grokcontent", True, version, "marek")       # a human changes the policy first
        return real(agent, paused_, version, by, within=within)

    monkeypatch.setattr(store, "set_agent_pause", racing)
    autopause.run_tick(NOW)
    assert paused() == {"grokdocs", "grokcontent"} and len(calls) == 1   # stale version: retried, both decisions kept
    assert ledger()["agents"].keys() == {"grokdocs"}


def test_human_pausing_the_same_agent_first_wins(c, env, monkeypatch):
    from app import autopause, store
    silent(c, "grokdocs")
    real = store.set_agent_pause
    calls = []

    def racing(agent, paused_, version, by, within=None):
        if by == "autopause" and not calls:
            calls.append(1)
            real(agent, True, version, "marek")
        return real(agent, paused_, version, by, within=within)

    monkeypatch.setattr(store, "set_agent_pause", racing)
    autopause.run_tick(NOW)
    assert paused() == {"grokdocs"} and ledger()["agents"] == {}   # nothing automatic: it is the human's pause
    autopause.catch_up(RESET + timedelta(minutes=1))
    assert paused() == {"grokdocs"}


def test_manual_pause_racing_the_resume_rolls_the_resume_back(c, env, monkeypatch):
    from app import autopause, store
    silent(c, "grokdocs")
    autopause.catch_up(NOW)
    autopause.run_tick(NOW)
    real = store.set_agent_pause
    calls = []

    def racing(agent, paused_, version, by, within=None):
        if by == "autopause" and paused_ is False and not calls:
            calls.append(1)
            real(agent, True, version, "marek")                # a human pause over the automatic one, no version bump
        return real(agent, paused_, version, by, within=within)

    monkeypatch.setattr(store, "set_agent_pause", racing)
    autopause.catch_up(RESET + timedelta(minutes=1))
    assert paused() == {"grokdocs"}


# --- the timing table -------------------------------------------------------------------------

def _simulate(c, env, pace_name, mode, skill=None):
    """Minutes (2-minute ticks) until grokdocs is auto-paused, or its task is dead-lettered."""
    from app import autopause, dispatch, pace, store
    env.setattr(dispatch, "wake_via_gateway", lambda agent, tasks, attempt: "woke")
    env.setenv("HUB_AUTOPAUSE", mode)
    store.set_pace(pace.validate({"pace": pace_name}, by="test"), "test")
    t = send(c, "grokkapitan", "grokdocs", **({"skill": skill} if skill else {}))
    base = datetime.now(timezone.utc)
    autopause.run_tick(base - timedelta(hours=4))
    for minute in range(0, 240, 2):
        out = dispatch.tick(base + timedelta(minutes=minute))
        if t["id"] in out["deadLettered"]:
            return "dead", minute
        if "grokdocs" in paused():
            return "paused", minute
    return None, None


@pytest.mark.parametrize("pace_name", ["slow", "dev_slow", "half", "full"])
def test_autopause_always_fires_before_the_dead_letter_rule(c, env, pace_name, capsys):
    env.setenv("HUB_AUTOPAUSE_RESUME", "wed 18:30 Europe/Prague")
    env.setenv("HUB_AUTOPAUSE_GROUP_MIN", "0")
    what, paused_at = _simulate(c, env, pace_name, "on", skill="code")
    assert what == "paused"
    from app import store
    with store.tx() as conn:  # same scenario without auto-pause
        conn.execute("DELETE FROM settings WHERE key IN ('fleet_pace','autopause')")
        conn.execute("DELETE FROM dispatch_wakes")
        conn.execute("DELETE FROM dispatch_deliveries")
        conn.execute("DELETE FROM tasks")
    what2, dead_at = _simulate(c, env, pace_name, "off", skill="code")
    print(f"TIMING {pace_name}: paused at {paused_at} min, dead-letter at {dead_at} min")
    assert what2 == "dead" and paused_at < dead_at


# --- the hook points do nothing when off ------------------------------------------------------

def test_manual_pause_and_resume_work_as_before_when_off(c, env):
    env.setenv("HUB_AUTOPAUSE", "off")
    pause_by_hand("grokdocs")
    unpause_by_hand("grokdocs")
    assert paused() == set()


# --- the fleet pace: waiting is obedience, not silence --------------------------------------------

def set_level(level):
    from app import pace, store
    store.set_pace(pace.validate({"pace": level}, by="test"), "test")


def set_clean(agent, at):
    from app import autopause, store
    with store.tx() as conn:
        st = autopause._load(conn, autopause.KEY)
        st["clean"][agent] = ts(at)
        autopause._save(conn, st, autopause.KEY)


@pytest.mark.parametrize("level", ["stop", "standby"])
def test_stop_and_standby_do_nothing_and_silence_counts_from_the_return(c, env, level):
    from app import autopause
    silent(c, "grokdocs")                                     # two wakes, then the order to wait
    set_level(level)
    assert "grokdocs" in ledger()["clean"]                    # the pace write itself starts the clean period
    assert autopause.run_tick(NOW) is None and paused() == set()
    env.setenv("HUB_AUTOPAUSE", "dry")
    autopause.run_tick(NOW - timedelta(hours=4))
    assert autopause.run_tick(NOW) is None and ledger(autopause.KEY_DRY)["agents"] == {}   # no dry plan either
    env.setenv("HUB_AUTOPAUSE", "on")
    set_level("half")
    for agent in AGENTS.split(","):
        set_clean(agent, NOW)                                 # the hold ended at NOW
    keep_alive(NOW + timedelta(minutes=10))
    assert autopause.run_tick(NOW + timedelta(minutes=10)) is None and paused() == set()   # old wakes: obedient
    later = NOW + timedelta(minutes=40)
    wake("grokdocs", 35, base=later)
    wake("grokdocs", 15, base=later)
    keep_alive(later)
    assert [p["agent"] for p in autopause.run_tick(later)["paused"]] == ["grokdocs"]


def test_an_agent_held_by_its_own_pace_limit_is_not_judged(c, env):
    from app import autopause, store
    env.setenv("HUB_AUTOPAUSE_GROUP_MIN", "0")
    silent(c, "grokdocs")
    silent(c, "grokcontent")
    store.set_agent_pace_limit("grokdocs", "standby", store.get_pace()["version"] if store.get_pace() else 0, "marek")
    clean = ledger()["clean"]                                 # the limit write restarted only grokdocs' clean period
    assert clean["grokdocs"] > clean["grokcontent"]
    out = autopause.run_tick(NOW)
    assert [p["agent"] for p in out["paused"]] == ["grokcontent"] and paused() == {"grokcontent"}
    assert c.get("/admin/dispatch/status", headers=AH).json()["autopause"]["held"] == ["grokdocs"]


def test_dev_slow_only_development_work_counts(c, env):
    from app import autopause, store
    set_level("dev_slow")
    for agent in AGENTS.split(","):
        set_clean(agent, NOW - timedelta(hours=4))
    content = send(c, "grokkapitan", "grokdocs", skill="ingest")      # meant to wait at DEV SLOW
    wake("grokdocs", 50)
    wake("grokdocs", 20)
    assert autopause.run_tick(NOW) is None and paused() == set()
    dev = send(c, "grokkapitan", "grokcontent", skill="code")
    late = send(c, "grokkapitan", "grokhelper", skill="code")
    spare = send(c, "grokkapitan", "grokspare", skill="code")
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (ago(60), dev["id"]))
        conn.execute("UPDATE tasks SET created_at=? WHERE id IN (?,?)", (ago(10), late["id"], spare["id"]))
    for agent in ("grokcontent", "grokhelper"):
        wake(agent, 50)
        wake(agent, 20)
    env.setenv("HUB_AUTOPAUSE_GROUP_MIN", "0")
    out = autopause.run_tick(NOW)                             # the wakes of grokhelper came before its code task
    assert [p["agent"] for p in out["paused"]] == ["grokcontent"] and "grokdocs" not in paused()


# --- dry mode keeps its own books --------------------------------------------------------------------

def test_dry_mode_logs_once_per_reset_applies_grace_and_never_touches_real_books(c, env, caplog):
    import logging
    from app import autopause
    env.setenv("HUB_AUTOPAUSE", "dry")
    autopause.run_tick(NOW - timedelta(hours=4))
    autopause.catch_up(NOW)
    silent(c, "grokdocs")
    autopause.run_tick(NOW)
    assert autopause.run_tick(NOW + timedelta(minutes=2)) is None            # planned once, not on every tick
    real_before = ledger(autopause.KEY)
    with caplog.at_level(logging.INFO, logger="acp-hub"):
        first = autopause.catch_up(RESET + timedelta(minutes=1))
        again = autopause.catch_up(RESET + timedelta(minutes=3))
    assert first["wouldResume"] == ["grokdocs"] and again is None
    assert sum("autopause.dry_resume" in r.getMessage() for r in caplog.records) == 1
    dry = ledger(autopause.KEY_DRY)
    assert dry["lastReset"] == ts(RESET) and dry["agents"] == {} and dry["clean"]["grokdocs"]
    assert ledger(autopause.KEY) == real_before and paused() == set()        # real books and policy untouched
    after = RESET + timedelta(hours=1)
    assert all(r["wakes"] == 0 for r in _rows(after))                         # grace: pre-reset silence never counts


def test_dry_group_rule_predicts_the_real_run(c, env):
    from app import autopause
    env.setenv("HUB_AUTOPAUSE", "dry")
    autopause.run_tick(NOW - timedelta(hours=4))
    silent(c, "grokdocs")
    autopause.run_tick(NOW)                                                    # first agent flagged, in dry books
    later = NOW + timedelta(hours=2)
    send(c, "grokkapitan", "grokcontent")
    wake("grokcontent", 100, base=later)
    wake("grokcontent", 70, base=later)
    keep_alive(later, autopause.KEY_DRY)
    out = autopause.run_tick(later)
    assert {p["agent"]: p["reason"] for p in out["wouldPause"]} == {
        "grokcontent": "unresponsive", "grokhelper": "group", "grokspare": "group"}
    assert paused() == set() and esc_tasks() == []


def test_switching_dry_to_on_needs_fresh_evidence(c, env):
    from app import autopause
    env.setenv("HUB_AUTOPAUSE", "dry")
    autopause.run_tick(NOW - timedelta(hours=4))
    silent(c, "grokdocs")
    assert autopause.run_tick(NOW)["wouldPause"]                               # silence seen in dry mode
    env.setenv("HUB_AUTOPAUSE", "on")
    assert autopause.run_tick(NOW + timedelta(minutes=1)) is None and paused() == set()
    later = NOW + timedelta(minutes=41)
    wake("grokdocs", 35, base=later)                                           # fresh wakes after the switch
    wake("grokdocs", 15, base=later)
    keep_alive(later)
    assert [p["agent"] for p in autopause.run_tick(later)["paused"]] == ["grokdocs"]


# --- stranded pauses: the reset must resume them whatever the setting says now ----------------------

def auto_paused(c, env, agent="grokdocs"):
    from app import autopause
    silent(c, agent)
    autopause.run_tick(NOW)
    assert agent in paused() and ledger()["agents"][agent]["period"] == ts(RESET)


@pytest.mark.parametrize("name,value", [
    ("HUB_AUTOPAUSE", "off"), ("HUB_AUTOPAUSE", "dry"), ("HUB_AUTOPAUSE", "onn"),
    ("HUB_AUTOPAUSE_RESUME", None), ("HUB_AUTOPAUSE_RESUME", "garbage"), ("HUB_AUTOPAUSE_RESUME", "wed 18:30 Mars/Olympus"),
    ("HUB_AUTOPAUSE_AGENTS", ""),
])
def test_stranded_pause_is_resumed_at_the_stored_moment(c, env, name, value):
    from app import autopause
    auto_paused(c, env)
    if value is None:
        env.delenv(name)
    else:
        env.setenv(name, value)
    st = c.get("/admin/dispatch/status", headers=AH).json()["autopause"]
    assert [p["agent"] for p in st["paused"] if not p["simulated"]] == ["grokdocs"]   # visible in every mode
    assert st["paused"][0]["resumeAt"] == ts(RESET)
    assert autopause.catch_up(RESET - timedelta(minutes=1)) is None and "grokdocs" in paused()   # not before
    out = autopause.catch_up(RESET + timedelta(minutes=1))
    assert out["resumed"] == ["grokdocs"] and paused() == set() and ledger()["agents"] == {}
    assert len([e for e in esc_tasks() if '"event": "resume"' in e["metadata_json"]]) == 1
    assert autopause.catch_up(RESET + timedelta(minutes=5)) is None


def test_off_without_records_costs_nothing_and_writes_nothing(c, env):
    from app import autopause, store
    env.setenv("HUB_AUTOPAUSE", "off")
    assert autopause.catch_up(RESET + timedelta(hours=1)) is None
    with store.tx() as conn:
        conn.execute("DELETE FROM settings WHERE key IN ('autopause','autopause_dry')")
    assert autopause.catch_up(RESET + timedelta(hours=2)) is None
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'autopause%'").fetchone()[0] == 0


def test_a_human_pause_placed_while_off_or_dry_is_never_undone(c, env):
    from app import autopause
    auto_paused(c, env)
    auto_paused(c, env, "grokcontent")
    env.setenv("HUB_AUTOPAUSE", "off")
    pause_by_hand("grokdocs")                                  # placed over the automatic one while off
    env.setenv("HUB_AUTOPAUSE", "dry")
    pause_by_hand("grokcontent")                               # and while dry
    assert ledger()["agents"]["grokdocs"]["manual"] and ledger()["agents"]["grokcontent"]["manual"]
    env.setenv("HUB_AUTOPAUSE", "on")
    autopause.catch_up(RESET + timedelta(minutes=1))
    assert paused() >= {"grokdocs", "grokcontent"}
    assert ledger()["agents"] == {}                            # forgotten, not resumed


def test_a_human_resume_while_off_drops_the_record(c, env):
    from app import autopause
    auto_paused(c, env)
    env.setenv("HUB_AUTOPAUSE", "off")
    unpause_by_hand("grokdocs")
    assert ledger()["agents"] == {}
    pause_by_hand("grokdocs")                                  # a new, human pause
    autopause.catch_up(RESET + timedelta(minutes=1))
    assert "grokdocs" in paused()


def test_a_changed_reset_time_may_resume_earlier_never_later(c, env):
    from app import autopause
    auto_paused(c, env)
    env.setenv("HUB_AUTOPAUSE_RESUME", "tue 15:00 Europe/Prague")          # Tuesday 14:00 UTC, before the stored Wednesday
    assert autopause.catch_up(NOW + timedelta(hours=1)) is None and "grokdocs" in paused()
    assert autopause.catch_up(NOW + timedelta(hours=3))["resumed"] == ["grokdocs"]
    env.setenv("HUB_AUTOPAUSE_RESUME", RESUME)
    autopause.run_tick(NOW - timedelta(hours=4))              # a changed setting starts a clean period
    set_clean("grokcontent", NOW - timedelta(hours=4))        # (the reset just processed gave a grace period at NOW+3h)
    auto_paused(c, env, "grokcontent")
    env.setenv("HUB_AUTOPAUSE_RESUME", "fri 23:00 Europe/Prague")          # moved later: the stored moment still holds
    assert autopause.catch_up(RESET + timedelta(minutes=1))["resumed"] == ["grokcontent"]


def test_human_resume_between_plan_and_pause_is_respected(c, env, monkeypatch):
    from app import autopause, store
    silent(c, "grokdocs")
    real = store.set_agent_pause
    calls = []

    def racing(agent, paused_, version, by, within=None):
        if by == "autopause" and not calls:
            calls.append(1)
            real(agent, True, version, "marek")                # paused and resumed by hand since the plan
            real(agent, False, store.get_pace()["version"], "marek")
        return real(agent, paused_, version, by, within=within)

    monkeypatch.setattr(store, "set_agent_pause", racing)
    out = autopause.run_tick(NOW)
    assert paused() == set() and out["paused"] == [] and ledger()["agents"] == {} and esc_tasks() == []


@pytest.mark.parametrize("mode", ["off", "dry", "on"])
@pytest.mark.parametrize("row", [
    '{"agents": 5}', '{"agents": []}', '{"agents": {"grokdocs": 5}}', '{"agents": {"grokdocs": {"since": 1}}}',
    '{"flags": {"grokdocs": 7}, "clean": {"grokdocs": null}, "periods": [1], "lastReset": 3, "lastTick": "x"}',
    '[1]', 'null', 'not json',
])
def test_a_damaged_ledger_never_breaks_pauses_ticks_or_status(c, env, mode, row):
    import app.autopause as ap
    from app import dispatch, store
    env.setenv("HUB_AUTOPAUSE", mode)
    with store.tx() as conn:
        for key in (ap.KEY, ap.KEY_DRY):
            conn.execute("INSERT OR REPLACE INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?)",
                         (key, row, store.now(), "test"))
    pause_by_hand("grokdocs")
    assert "grokdocs" in paused()
    ap.catch_up(NOW)
    ap.run_tick(NOW)
    dispatch.status()
    assert "grokdocs" in paused()   # the human pause stands


def test_a_record_without_a_valid_reset_moment_is_resumed_within_a_week(c, env):
    import json
    import app.autopause as ap
    from app import store
    silent(c, "grokdocs")
    ap.run_tick(NOW)
    assert "grokdocs" in paused()
    with store.tx() as conn:
        st = ap._load(conn, ap.KEY)
        st["agents"]["grokdocs"]["period"] = 12
        conn.execute("UPDATE settings SET value_json=? WHERE key=?", (json.dumps(st), ap.KEY))
    env.setenv("HUB_AUTOPAUSE", "off")
    env.delenv("HUB_AUTOPAUSE_RESUME")
    ap.catch_up(NOW + timedelta(days=6))
    assert "grokdocs" in paused()
    ap.catch_up(NOW + timedelta(days=7, minutes=1))
    assert "grokdocs" not in paused()


def test_roster_marks_only_automatic_pauses(c, env):
    import app.autopause as ap
    from app import store

    def flags():
        return {r["agent"]: r["autoPaused"] for r in store.agent_pause_snapshot()["agents"] if r["manuallyPaused"]}

    silent(c, "grokdocs")
    ap.run_tick(NOW)
    pause_by_hand("grokspare")
    assert flags() == {"grokdocs": True, "grokspare": False}
    with store.tx() as conn:
        ap.note_manual_pause(conn, "grokdocs")                 # a human pause over the automatic one
    assert flags() == {"grokdocs": False, "grokspare": False}
    with store.tx() as conn:
        conn.execute("UPDATE settings SET value_json='[1]' WHERE key=?", (ap.KEY,))
    assert flags() == {"grokdocs": False, "grokspare": False}  # damaged bookkeeping does not break the roster


# --- signs of life (17 Dec 2026: the captain was paused three minutes after confirming the order) ------------

def order(minutes_ago, level="half"):
    from app import orders, store
    with store.tx() as conn:
        conn.execute("INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,'admin') "
                     "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                     (orders.KEY, json.dumps({"level": level, "version": 1, "at": ago(minutes_ago), "by": "admin"}), ts(NOW)))


def seen(agent, minutes_ago):
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE agents SET last_seen_at=? WHERE id=?", (ago(minutes_ago), agent))


def test_wakes_from_before_the_latest_order_do_not_count(c, env):
    from app import autopause
    silent(c, "grokdocs", wakes=(700, 660))               # unanswered last evening, at DEV SLOW
    order(4)
    wake("grokdocs", 1)
    assert autopause.run_tick(NOW) is None and paused() == set()


def test_silence_after_the_order_still_pauses(c, env):
    from app import autopause
    order(60)
    silent(c, "grokdocs")                                 # wakes 50 and 20 minutes ago
    autopause.run_tick(NOW)
    assert paused() == {"grokdocs"}


@pytest.mark.parametrize("minutes,expected", [(5, set()), (45, {"grokdocs"})])
def test_an_agent_in_touch_with_the_hub_is_not_silent(c, env, minutes, expected):
    from app import autopause
    silent(c, "grokdocs")
    seen("grokdocs", minutes)
    autopause.run_tick(NOW)
    assert paused() == expected


def test_the_group_rule_spares_an_agent_in_touch(c, env):
    from app import autopause
    silent(c, "grokdocs")
    silent(c, "grokcontent")
    seen("grokfacts", 5)
    autopause.run_tick(NOW)
    assert {"grokdocs", "grokcontent"} <= paused() and "grokfacts" not in paused()
