"""STOP (Marek, 18 Dec 2026): 5 runs per hour, 10 per day, only for his own tasks and the officer in charge."""

import pytest
from test_order_receipt import H, T, c, env, msg, order  # noqa: F401  (fixtures)

URL = "https://api.anthropic.com/v1/claude_code/routines/trig_0123456789abcdefghijklm%s/fire"
ROLES = ("claude-a", "claude-b")


@pytest.fixture()
def fired(env, monkeypatch):  # noqa: F811
    from app import spawner
    for k, v in {"HUB_KNOWN_AGENTS": "grokkapitan:grok, cursorofficer:grok, claude-a:claude, claude-b:claude",
                 "HUB_STANDINS": "grokkapitan=claude-a", "HUB_SPAWN_ENABLED": "true",
                 "HUB_SPAWN_ROUTES": ";".join(f"{r}={URL % r[-1]}" for r in ROLES),
                 "HUB_SPAWN_TOKEN_CLAUDE_A": "x" * 40, "HUB_SPAWN_TOKEN_CLAUDE_B": "x" * 40,
                 "HUB_SPAWN_OFFICERS": "grokkapitan", "HUB_HOLD_WAKES_PER_DAY": "100",
                 "HUB_SPAWN_MAX_PER_HOUR": "50", "HUB_SPAWN_MAX_PER_DAY": "200"}.items():
        monkeypatch.setenv(k, v)
    out = []
    monkeypatch.setattr(spawner, "_post_fire", lambda url, token, text: out.append(text) or {
        "claude_code_session_url": "https://claude.ai/code/s", "claude_code_session_id": "s"})
    return out


def send(sender, to, skill=None):
    """A task straight in the store; returns the spawn outcome."""
    from app import spawner, store
    task = store.create_task(sender, to, msg(), skill=skill)
    return spawner.maybe_spawn(task)[1]


def test_at_stop_only_mareks_tasks_start_a_run(fired, c):  # noqa: F811
    order(c, "stop")
    assert send("grokkapitan", "claude-b") == "disabled" and fired == []
    assert send("hub", "claude-b", "speed-order") == "disabled"          # not the officer in charge
    assert send("hub", "claude-b", "handover") == "disabled"
    assert send("admin", "claude-b", "helm-message") == "disabled"       # Helm messages have their own switch
    assert send("admin", "claude-b") == "spawned" and len(fired) == 1


def test_at_stop_the_officer_in_charge_gets_only_his_orders(fired, c, monkeypatch):  # noqa: F811
    from app import handover
    monkeypatch.setattr(handover, "officers_in_charge", lambda conn: {"claude-a"})
    order(c, "stop")
    assert send("grokkapitan", "claude-a") == "disabled"
    assert send("hub", "claude-a", "other") == "disabled"
    assert send("hub", "claude-a", "speed-order") == "spawned" and len(fired) == 1


def test_at_stop_a_claude_stand_in_can_take_the_charge(fired, c):  # noqa: F811
    from app import dispatch, store
    order(c, "stop")
    assert dispatch.hold_wakeable(store.get_pace(), "claude-a") is True
    c.post("/admin/pace", json={"pace": "half", "levers": {"spawn": False}}, headers=H())
    assert dispatch.hold_wakeable(store.get_pace(), "claude-a") is False


def test_an_unreadable_deck_record_starts_nothing(fired, c, monkeypatch):  # noqa: F811
    from app import handover
    monkeypatch.setattr(handover, "officers_in_charge", lambda conn: 1 / 0)
    order(c, "stop")
    assert send("hub", "claude-a", "speed-order") == "disabled" and fired == []


def test_stop_allows_five_runs_an_hour(fired, c):  # noqa: F811
    from app import store
    order(c, "stop")
    with store.tx() as conn:
        for i in range(5):
            conn.execute("INSERT INTO spawns(role, task_id, requested_by, status, created_at, updated_at) VALUES "
                         "('x', ?, 'admin', 'ok', ?, ?)", (str(i), store.now(), store.now()))
    assert send("admin", "claude-b") == "budget" and fired == []


def test_spawning_switched_off_by_hand_starts_nothing(fired, c):  # noqa: F811
    c.post("/admin/pace", json={"pace": "half", "levers": {"spawn": False}}, headers=H())
    assert send("admin", "claude-b") == "disabled"
    order(c, "stop")
    fired_env = pytest.MonkeyPatch()
    fired_env.setenv("HUB_SPAWN_ENABLED", "false")
    try:
        assert send("admin", "claude-b") == "disabled" and fired == []
    finally:
        fired_env.undo()


def test_other_speeds_keep_their_sender_rules(fired, c):  # noqa: F811
    order(c, "half")
    assert send("admin", "claude-b") == "sender_not_allowed"
    assert send("grokkapitan", "claude-b") == "spawned"


def test_the_dispatcher_wakes_for_mareks_task_at_stop(fired, c):  # noqa: F811
    from app import dispatch, store
    order(c, "stop")
    store.create_task("admin", "claude-b", msg())
    store.create_task("grokkapitan", "claude-a", msg())
    dispatch.tick(T(1))
    assert len(fired) == 1 and "role=claude-b" in fired[0]
