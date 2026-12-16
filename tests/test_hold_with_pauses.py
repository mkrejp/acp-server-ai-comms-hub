"""STOP and STAND BY must hold while an agent is paused, and waiting tasks must get a fresh start afterwards."""
from datetime import datetime, timedelta, timezone

import pytest

from test_handover import ADMIN, H, c, env, pause, resume  # noqa: F401  (fixtures and helpers)


def speed(c, level):
    assert c.post("/admin/pace", headers=H(ADMIN), json={"pace": level}).status_code == 200


def task(to="gptagent", frm="fleetclaude"):
    from app import store
    store.ensure_agent(frm)
    return store.create_task(frm, to, {"role": "user", "parts": [{"text": "x"}]})["id"]


def at(minutes):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def woken(minutes):
    """One dispatcher pass: every agent that is due gets its wake recorded as delivered."""
    from app import dispatch
    plan = dispatch.due(now=at(minutes))
    for a in plan["agents"]:
        dispatch.report(a["agent"], a["tasks"], "woke", now=at(minutes))
    return {a["agent"]: sorted(a["tasks"]) for a in plan["agents"]}, plan


def phase(task_id):
    from app import store
    with store.connect() as conn:
        row = conn.execute("SELECT phase FROM dispatch_deliveries WHERE task_id=?", (task_id,)).fetchone()
    return row["phase"] if row else None


@pytest.mark.parametrize("level", ["stop", "standby"])
@pytest.mark.parametrize("someone_paused", [False, True])
def test_on_hold_only_the_captains_tasks_wake_anyone(c, level, someone_paused):
    task()
    own = task(frm="helm")
    if someone_paused:
        pause("grokdocs", by="autopause")
    speed(c, level)
    agents, plan = woken(1)
    assert agents == {"gptagent": [own]} and plan["pace"] == level


@pytest.mark.parametrize("level", ["stop", "standby", "dev_slow", "slow", "half", "full"])
def test_a_pause_does_not_change_the_speed_rules(c, level):
    from app import dispatch, pace, store
    speed(c, level)
    assert dispatch.due(now=at(0))["pace"] == level
    pause("grokdocs")
    assert store.get_pace()["pace"] == "custom"            # what /pace shows is unchanged
    assert dispatch.due(now=at(0))["pace"] == pace.base_name(store.get_pace()) == level


def test_the_night_of_15_december(c):
    """Kapitán paused, two wakes given, STAND BY for hours, then SLOW: nothing is given up, the officer is woken again."""
    speed(c, "slow")
    pause("grokkapitan", by="autopause")
    mine = {task() for _ in range(3)}
    waiting = woken(0)[0]["gptagent"]                      # with the handover task for the stand-in
    assert mine < set(waiting) and len(waiting) == 4
    speed(c, "standby")
    for minute in range(2, 14 * 60, 10):
        agents, plan = woken(minute)
        assert agents == {} and plan["deadLettered"] == []
    speed(c, "slow")
    agents, plan = woken(14 * 60)
    assert agents == {"gptagent": waiting} and plan["deadLettered"] == []
    assert woken(14 * 60 + 2)[0] == {}                      # one fresh start, not one per tick


def test_tasks_given_up_during_the_hold_come_back_and_older_ones_do_not(c):
    from app import dispatch, store

    def give_up(task_id, minutes):
        with store.tx() as conn:
            conn.execute("INSERT INTO dispatch_deliveries(task_id, agent_id, attempts, phase, updated_at) "
                         "VALUES (?, 'gptagent', 4, 'dead_letter', ?)", (task_id, dispatch._ts(at(minutes))))

    old, during = task(), task()
    give_up(old, -60)
    speed(c, "standby")
    woken(1)
    give_up(during, 30)
    speed(c, "slow")
    assert woken(60)[0] == {"gptagent": [during]} and phase(old) == "dead_letter"


def test_an_agent_nobody_can_wake_gets_the_full_deadline_after_the_hold(c, env):
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", "gptagent=none; *=gateway")
    env.setenv("HUB_DISPATCH_DRY_RUN", "false")
    t = task()
    speed(c, "standby")
    assert woken(600)[1]["deadLettered"] == []
    speed(c, "slow")
    assert woken(601)[1]["deadLettered"] == [] and woken(601 + 89)[1]["deadLettered"] == []
    assert woken(601 + 92)[1]["deadLettered"] == [t]


@pytest.mark.parametrize("row", ["[1]", "null", "x", '{"since": 5, "released": []}'])
def test_damaged_bookkeeping_is_ignored(c, row):
    from app import dispatch, store
    t = task()
    with store.tx() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?)",
                     (dispatch.HOLD_KEY, row, store.now(), "t"))
    assert woken(1)[0] == {"gptagent": [t]}
