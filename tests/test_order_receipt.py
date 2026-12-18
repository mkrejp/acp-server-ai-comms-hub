"""Speed order receipts (HUB_ORDER_RECEIPT): the person in charge must receive the order; one wake after an order."""

from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"
AGENTS = ("grokkapitan:grok, gptagent:grok, grokdocs:grok, dobbiedot:grok, fleetclaude:claude, cursorofficer:grok, "
          "grokcontrolapps:grok, grokrailway:grok")


def H():
    return {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k, v in {"HUB_DB_PATH": str(tmp_path / "hub.sqlite3"), "HUB_ADMIN_KEY": ADMIN, "HUB_KNOWN_AGENTS": AGENTS,
                 "HUB_DECKS_ENABLED": "true", "HUB_DECK_HANDOVER": "true", "HUB_ORDER_RECEIPT": "on",
                 "HUB_STANDINS": "grokkapitan=gptagent,cursorofficer", "PUBLIC_BASE_URL": "https://hub.example",
                 "HUB_DISPATCH_ENABLED": "true", "HUB_DISPATCH_LOOP": "false", "HUB_DISPATCH_DRY_RUN": "false",
                 "HUB_DISPATCH_WAKE_TARGETS": "claude-*=spawner; fleetclaude=spawner; *=gateway",
                 "HUB_CHARGE_RETURN_MINUTES": "0"}.items():
        monkeypatch.setenv(k, v)
    for k in ("HUB_ORDER_RECEIPT_MINUTES", "HUB_ORDER_WAKE_GRACE_MINUTES", "HUB_DECK_HANDOVER_SWIFT",
              "HUB_DECK_HANDOVER_SLOW_MINUTES", "HUB_ESCALATE_TO"):
        monkeypatch.delenv(k, raising=False)
    from app import card_wake, dispatch
    monkeypatch.setattr(card_wake, "gateway_hooked", lambda: frozenset({"CURSOROFFICER", "GROKKAPITAN", "GROKDOCS"}))
    calls = []
    monkeypatch.setattr(dispatch, "wake_via_gateway", lambda agent, tasks, attempt: calls.append(agent) or "woke")
    monkeypatch.wake_calls = calls
    return monkeypatch


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        yield client


def ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def T(minutes=0):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def order(c, level="slow"):
    r = c.post("/admin/pace", json={"pace": level}, headers=H())
    assert r.status_code == 200, r.text
    return r.json()["version"]


def seen(agent, minutes):
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE agents SET last_seen_at=? WHERE id=?", (ts(T(minutes)), agent))


def ack(agent, version):
    from app import store
    store.record_pace_seen(agent, version)


def sync(minutes=0):
    from app import handover, store
    with store.tx() as conn:
        handover.sync(conn, T(minutes))


def ho(deck="commsbridge"):
    from app import decks
    return next(d for d in decks.roster()["decks"] if d["id"] == deck)["handover"]


def tasks(skill):
    from app import store
    with store.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE skill=?", (skill,))]


def pause(agent, by="marek"):
    from app import store
    return store.set_agent_pause(agent, True, (store.get_pace() or {"version": 0})["version"], by)


def resume(agent):
    from app import store
    return store.set_agent_pause(agent, False, store.get_pace()["version"], "marek")


def msg(t="x"):
    return {"parts": [{"text": t}]}


# --- what an order is and what a receipt is ------------------------------------------------------

def test_only_a_persons_level_write_is_an_order_and_the_version_is_its_own(c):
    from app import orders, store
    v1 = order(c, "slow")
    pause("grokdocs", by="autopause")
    resume("grokdocs")
    c.post("/admin/pace", json={"levers": {"maxHour": 3}}, headers=H())        # a lever patch, not an order
    with store.connect() as conn:
        o = orders.latest(conn)
    assert (o["version"], o["level"]) == (v1, "slow") and store.get_pace()["version"] > v1
    v2 = order(c, "slow")                                                       # the same level again is an order
    with store.connect() as conn:
        assert orders.latest(conn)["version"] == v2 > v1
    pause("grokdocs")
    order(c, "standby")
    with store.connect() as conn:
        assert orders.latest(conn)["level"] == "standby"                        # not "custom" while someone is paused


def test_receipt_by_applied_version_compares_with_the_orders_own_version(c):
    from app import orders, store
    v = order(c)
    pause("grokdocs")
    resume("grokdocs")                                                          # raises the pace version past v
    with store.connect() as conn:
        o = orders.latest(conn)
        assert orders.receipt(conn, "grokkapitan", o) is None
    ack("grokkapitan", v)
    with store.connect() as conn:
        assert orders.receipt(conn, "grokkapitan", o)
        ack("gptagent", v - 1) if v > 0 else None
    with store.connect() as conn:
        assert orders.receipt(conn, "gptagent", o) is None


def test_receipt_by_last_seen_only_if_later_than_the_order(c):
    from app import orders, store
    seen("grokkapitan", -10)
    order(c)
    with store.connect() as conn:
        o = orders.latest(conn)
        assert orders.receipt(conn, "grokkapitan", o) is None
    seen("grokkapitan", 1)
    with store.connect() as conn:
        assert orders.receipt(conn, "grokkapitan", o)


def test_off_by_default_changes_nothing(c, env):
    from app import orders, store
    env.delenv("HUB_ORDER_RECEIPT")
    order(c)
    with store.connect() as conn:
        assert orders.latest(conn) is None
    sync(10)
    assert ho()["inCharge"] == "grokkapitan" and "order" not in ho()
    from app import dispatch
    assert "order" not in dispatch.status()


# --- the charge follows the receipt ------------------------------------------------------------------

def test_silent_holder_loses_the_charge_after_five_minutes_to_the_first_stand_in_with_a_receipt(c):
    v = order(c)
    seen("cursorofficer", 1)                                  # gptagent (first in the chain) has not confirmed
    sync(4)
    assert ho()["inCharge"] == "grokkapitan"                  # not yet
    sync(6)
    h = ho()
    assert (h["inCharge"], h["kind"], h["from"], h["reason"]) == (
        "cursorofficer", "automatic", "grokkapitan", "did not confirm the order")
    assert h["order"]["version"] == v and h["order"]["inChargeConfirmed"] is True
    assert len(tasks("handover")) == 1
    from app import store
    assert store.get_pace()["levers"]["pausedAgents"] == []   # nobody is paused for it
    sync(7), sync(30)
    assert len(tasks("handover")) == 1                         # idempotent


def test_confirming_holder_keeps_the_charge(c):
    v = order(c)
    ack("grokkapitan", v)
    seen("cursorofficer", 1)
    sync(10)
    h = ho()
    assert h["inCharge"] == "grokkapitan" and h["order"]["inChargeConfirmed"] is True and tasks("handover") == []


def test_return_when_the_original_is_seen_and_no_flip_flop_within_one_order(c):
    order(c)
    seen("cursorofficer", 1)
    sync(6)
    assert ho()["inCharge"] == "cursorofficer"
    sync(8)
    assert ho()["inCharge"] == "cursorofficer"                 # still silent: stays, not returned just for being unpaused
    seen("grokkapitan", 9)
    sync(10)
    h = ho()
    assert (h["inCharge"], h["kind"]) == ("grokkapitan", "leader") and len(tasks("handover")) == 2
    sync(30)
    assert ho()["inCharge"] == "grokkapitan"                    # same order: never moved again
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE agents SET last_seen_at='2000-01-01T00:00:00.000000Z' WHERE id='grokkapitan'")
    sync(40)
    assert ho()["inCharge"] == "grokkapitan"


def test_a_paused_holder_follows_the_normal_pause_rules(c):
    order(c)
    pause("grokkapitan")
    h = ho()
    assert h["inCharge"] == "gptagent" and "reason" not in h  # the pause logic moved it, not the order logic
    sync(30)
    assert ho()["inCharge"] == "gptagent"


def test_nobody_with_a_receipt_repeats_once_then_escalates_once(c):
    order(c)
    sync(6)
    assert ho()["inCharge"] == "grokkapitan"
    repeats = tasks("speed-order")
    assert sorted(t["to_agent"] for t in repeats) == ["cursorofficer", "gptagent", "grokkapitan"]
    before = len(tasks("dispatch-escalation"))
    sync(7), sync(10)
    assert len(tasks("speed-order")) == 3 and len(tasks("dispatch-escalation")) == before
    sync(12)
    sync(20), sync(40)
    assert len(tasks("dispatch-escalation")) == before + 1 and len(tasks("speed-order")) == 3
    assert ho()["inCharge"] == "grokkapitan"
    order_state = __import__("app.dispatch", fromlist=["x"]).status()["order"]
    assert order_state["swiftDecks"]["commsbridge"]["escalatedAt"]


def test_stop_and_standby_move_the_record_and_create_the_one_handover_task(c):
    order(c, "standby")
    seen("cursorofficer", 1)
    sync(6)
    h = ho()
    assert h["inCharge"] == "cursorofficer" and h["reason"] == "did not confirm the order"
    assert [t["to_agent"] for t in tasks("handover")] == ["cursorofficer"] and tasks("speed-order") == []


def test_economical_decks_and_the_other_swift_rules_are_untouched(c):
    order(c)
    sync(10)
    assert ho("shipcontrols")["inCharge"] == "grokcontrolapps" and "reason" not in ho("shipcontrols")


def test_vacant_deck_and_damaged_records_do_not_break_the_sync(c):
    from app import handover, store
    order(c)
    with store.tx() as conn:
        conn.execute("UPDATE decks SET leader=NULL WHERE id='commsbridge'")
    sync(10)
    assert ho()["inCharge"] is None
    with store.tx() as conn:
        conn.execute("UPDATE settings SET value_json='{\"decks\": {\"commsbridge\": \"junk\"}, \"order\": 5}' "
                     "WHERE key='deck_handover'")
        conn.execute("UPDATE settings SET value_json='{\"version\": \"x\"}' WHERE key='pace_order'")
    sync(11)
    assert ho()["kind"] == "leader"


def test_planned_offer_still_works_with_orders(c):
    from app import store
    order(c)
    t = store.create_task("grokkapitan", "grokdocs", msg("Stav: ok"), context_id="deck-commsbridge", skill="handover")
    store.claim(t["id"], "grokdocs", 60)
    assert ho()["inCharge"] == "grokdocs" and ho()["kind"] == "planned"
    sync(10)
    assert ho()["inCharge"] == "grokdocs"                                        # grokdocs unseen: but the order moved?
    

# --- one wake instead of two ------------------------------------------------------------------------------

def make_tasks(agent, n=3):
    from app import store
    return [store.create_task("grokdocs", agent, msg(f"t{i}"), skill="code")["id"] for i in range(n)]


def test_hooked_agent_is_not_woken_again_in_the_grace_period_when_it_was_active(c, env):
    from app import dispatch
    make_tasks("cursorofficer")
    order(c)
    seen("cursorofficer", 0.5)
    for m in (1, 2, 4):
        dispatch.tick(T(m))
    assert env.wake_calls == []
    from app import store
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM dispatch_deliveries WHERE last_detail LIKE 'woken by the fleet_speed%'"
                            ).fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE state LIKE '%DEAD%'").fetchone()[0] == 0


def test_inactive_hooked_agent_is_woken_once_after_the_grace_period(c, env):
    from app import dispatch
    make_tasks("grokdocs")
    order(c)
    assert dispatch.tick(T(1))["agents"] == [] and dispatch.tick(T(4))["agents"] == [] and env.wake_calls == []
    out = dispatch.tick(T(6))
    assert env.wake_calls.count("grokdocs") == 1


def test_other_ways_of_waking_keep_todays_timing_and_nothing_is_delayed_without_an_order(c, env):
    from app import dispatch
    make_tasks("dobbiedot")                                                       # no webhook on the gateway
    order(c)
    dispatch.tick(T(1))
    assert env.wake_calls == ["dobbiedot"]
    env.wake_calls.clear()
    make_tasks("grokdocs")
    from app import store
    with store.tx() as conn:
        conn.execute("DELETE FROM settings WHERE key='pace_order'")
    dispatch.tick(T(30))
    assert "grokdocs" in env.wake_calls


def test_grace_is_off_when_the_switch_is_off(c, env):
    from app import dispatch
    env.delenv("HUB_ORDER_RECEIPT")
    make_tasks("grokdocs")
    order(c)
    dispatch.tick(T(1))
    assert env.wake_calls == ["grokdocs"]


# --- the 16 December replay ----------------------------------------------------------------------------------

def test_replay_of_16_december(c, env):
    """Kapitan resumed, STAND BY then order SLOW; cursorofficer active with 18 revived tasks; Kapitan has no credits."""
    from app import dispatch, store
    order(c, "standby")
    ids = make_tasks("cursorofficer", 18)
    dispatch.tick(T(0.2))                                                         # on hold: nobody woken but owners
    assert env.wake_calls == []
    v = order(c, "slow")                                                           # 17:55:52 (and the fleet_speed webhook)
    seen("cursorofficer", 0.3)                                                    # woken by that webhook, working
    for m in (1, 2, 3, 4, 4.9):
        dispatch.tick(T(m))
    assert env.wake_calls == []                                                   # the hub adds no second wake
    assert ho()["inCharge"] == "grokkapitan"
    dispatch.tick(T(5.5))
    h = ho()
    assert (h["inCharge"], h["reason"]) == ("cursorofficer", "did not confirm the order")
    assert [t["to_agent"] for t in tasks("handover")] == ["cursorofficer"]
    assert store.get_pace()["levers"]["pausedAgents"] == []
    seen("grokkapitan", 12)                                                        # Kapitan is seen again
    dispatch.tick(T(13))
    assert ho()["inCharge"] == "grokkapitan" and ho()["kind"] == "leader"
    for i in ids:                                                                   # no task lost or dead-lettered
        t = store.get_task(i, "admin", True)
        assert t["status"]["state"] == store.SUBMITTED
    assert dispatch.status()["order"]["latest"]["version"] == v


# --- a full receipt period from the moment of taking charge ---------------------------------------------------

def wake_row(agent, minutes):
    from app import store
    with store.tx() as conn:
        conn.execute("INSERT INTO dispatch_wakes(agent_id, result, created_at) VALUES (?,'woke',?)", (agent, ts(T(minutes))))


def test_resumed_holder_who_confirms_within_the_period_keeps_the_charge(c):
    order(c)
    pause("grokkapitan")                                       # gptagent takes over (pause rules), then confirms
    seen("gptagent", 1)
    resume("grokkapitan")                                      # the charge returns to Kapitan, who has no receipt yet
    assert ho()["inCharge"] == "grokkapitan" and len(tasks("handover")) == 2
    sync(6)                                                    # the order is old, but his own period has just begun
    assert ho()["inCharge"] == "grokkapitan" and len(tasks("handover")) == 2
    seen("grokkapitan", 7)
    sync(60)
    assert ho()["inCharge"] == "grokkapitan" and len(tasks("handover")) == 2 and ho()["order"]["inChargeConfirmed"]


def test_resumed_holder_who_stays_silent_loses_the_charge_once_after_a_full_period(c):
    order(c)
    pause("grokkapitan")
    seen("gptagent", 1)
    resume("grokkapitan")
    sync(6)
    assert ho()["inCharge"] == "grokkapitan"
    sync(40)                                                   # window (30 at SLOW) plus the receipt period have passed
    assert (ho()["inCharge"], ho()["reason"]) == ("gptagent", "did not confirm the order")
    sync(50), sync(90)
    assert len(tasks("handover")) == 3 and ho()["inCharge"] == "gptagent"      # pause, return, one order move


def test_the_period_may_not_run_out_before_the_holder_was_woken_but_is_bounded(c):
    order(c)
    pause("grokkapitan")
    seen("gptagent", 1)
    resume("grokkapitan")
    wake_row("grokkapitan", 10)                                # the handover task was woken at +10 min
    sync(12)
    assert ho()["inCharge"] == "grokkapitan"
    sync(16)
    assert ho()["inCharge"] == "gptagent"
    # and without any wake the wait is capped by the coalescing window, not infinite: see the +40 case above


def test_planned_handover_to_an_agent_not_active_since_the_order_gets_a_period(c):
    from app import store
    order(c)
    t = store.create_task("grokkapitan", "grokdocs", msg("Stav: ok"), context_id="deck-commsbridge", skill="handover")
    store.claim(t["id"], "grokdocs", 60)
    assert ho()["inCharge"] == "grokdocs"
    sync(6)
    assert ho()["inCharge"] == "grokdocs" and tasks("speed-order") == []


def test_a_paused_holder_move_and_the_order_check_never_make_two_moves_in_one_sync(c):
    order(c)
    seen("cursorofficer", 1)
    pause("grokkapitan")                                       # step 3: gptagent takes over
    assert ho()["inCharge"] == "gptagent"
    sync(6)
    assert ho()["inCharge"] == "gptagent" and len(tasks("handover")) == 1
    sync(40)
    assert ho()["inCharge"] == "cursorofficer" and len(tasks("handover")) == 2     # exactly one more, later
    sync(41)
    assert len(tasks("handover")) == 2


# --- the officer in charge keeps a minimal watch at STOP and STAND BY ---------------------------------------------

def hub_task(to, skill, text="please confirm"):
    from app import dispatch, store
    with store.tx() as conn:
        return dispatch.post_escalation(conn, text, {}, store.now(), to=to, skill=skill, context="deck-commsbridge")


@pytest.mark.parametrize("level", ["stop", "standby"])
def test_only_hub_handover_and_speed_order_tasks_wake_the_officer_on_hold(c, env, level):
    from app import dispatch, store
    order(c, level)
    handover_task = hub_task("grokkapitan", "handover")
    hub_task("grokkapitan", "speed-order")
    hub_task("grokkapitan", "status")                                              # another hub task: stays held
    store.create_task("grokdocs", "grokkapitan", msg("x"), skill="handover")        # forged purpose by an agent: held
    store.create_task("fleetclaude", "grokkapitan", msg("x"), skill="speed-order")
    store.create_task("grokdocs", "grokkapitan", msg("x"), skill="code")
    store.create_task("grokdocs", "gptagent", msg("x"), skill="code")
    hub_task("gptagent", "handover")                                               # not in charge: held
    out = dispatch.tick(T(7))                                                      # after the grace period
    assert env.wake_calls == ["grokkapitan"]
    woken = {t for e in out["agents"] for t in e["tasks"]}
    from app import store
    with store.connect() as conn:
        rows = [conn.execute("SELECT from_agent, to_agent, skill FROM tasks WHERE id=?", (t,)).fetchone() for t in woken]
    assert handover_task in woken and len(woken) == 3         # the third is the repeat the hub created itself
    assert all((r["from_agent"], r["to_agent"]) == ("hub", "grokkapitan") and r["skill"] in ("handover", "speed-order")
               for r in rows)
    store.create_task("admin", "gptagent", msg("x"), skill="code")                   # Marek's own tasks still wake
    dispatch.tick(T(47))
    assert "gptagent" in env.wake_calls


def test_hold_wakes_are_capped_per_day_for_the_fleet(c, env):
    from app import dispatch
    env.setenv("HUB_HOLD_WAKES_PER_DAY", "2")
    order(c, "stop")
    for m in (7, 47, 87, 127):
        hub_task("grokkapitan", "speed-order")
        dispatch.tick(T(m))
    assert len(env.wake_calls) == 2


def test_a_paused_officer_is_never_woken_and_the_charge_goes_on(c, env):
    from app import dispatch
    order(c, "standby")
    pause("grokkapitan")                                                           # Marek's explicit full stop
    assert ho()["inCharge"] == "gptagent"
    dispatch.tick(T(7))
    assert env.wake_calls == ["gptagent"] and "grokkapitan" not in env.wake_calls


def test_without_the_switch_nothing_changes_at_stop(c, env):
    from app import dispatch
    env.delenv("HUB_ORDER_RECEIPT")
    order(c, "stop")
    hub_task("grokkapitan", "handover")
    dispatch.tick(T(7))
    assert env.wake_calls == []


def test_nobody_confirmed_at_stop_tries_one_agent_at_a_time_then_escalates_once(c, env):
    from app import dispatch
    order(c, "stop")
    sync(6)
    assert [t["to_agent"] for t in tasks("speed-order")] == ["grokkapitan"] and ho()["inCharge"] == "grokkapitan"
    sync(8)
    assert len(tasks("speed-order")) == 1 and tasks("handover") == []
    sync(12)
    assert ho()["inCharge"] == "gptagent" and [t["to_agent"] for t in tasks("handover")] == ["gptagent"]
    sync(18)
    assert ho()["inCharge"] == "cursorofficer" and len(tasks("handover")) == 2
    before = len(tasks("dispatch-escalation"))
    sync(24), sync(40), sync(60)
    assert ho()["inCharge"] == "cursorofficer" and len(tasks("dispatch-escalation")) == before + 1
    assert len(tasks("speed-order")) == 1 and len(tasks("handover")) == 2
    env.wake_calls.clear()
    dispatch.tick(T(300))                                                          # the escalation itself wakes nobody
    from app import store
    with store.connect() as conn:
        esc = conn.execute("SELECT id FROM tasks WHERE skill='dispatch-escalation'").fetchall()
        woken = {r[0] for r in conn.execute("SELECT task_id FROM dispatch_deliveries WHERE attempts>0")}
    assert not ({r["id"] for r in esc} & woken)


def test_a_claude_role_whose_spawner_is_blocked_at_stop_is_skipped_in_the_chain(c, env):
    env.setenv("HUB_STANDINS", "grokkapitan=fleetclaude,cursorofficer")
    from app import pace
    env.setitem(pace.PRESETS["stop"], "maxHour", 0)
    order(c, "stop")
    seen("fleetclaude", 1), seen("cursorofficer", 1)
    sync(6)
    assert ho()["inCharge"] == "cursorofficer"                                     # fleetclaude: no run may start at all
    order(c, "standby")                                                            # at STAND BY the levers allow runs
    seen("fleetclaude", 20), seen("cursorofficer", 20)
    from app import store
    with store.tx() as conn:
        from app import handover
        st = handover._load(conn)
        st["decks"].pop("commsbridge", None)
        handover._save(conn, st)
    sync(30)
    assert ho()["inCharge"] == "fleetclaude"


# --- damaged order record, deadline for someone already in charge, grace only for older tasks ---------------------

@pytest.mark.parametrize("bad", [
    {"version": 3, "level": "slow", "at": "garbage", "by": "admin"},
    {"version": 3, "level": "slow", "at": "2026-12-16", "by": "admin"},
    {"version": 3, "level": "slow", "at": "2026-12-16T10:00:00Z", "by": "admin"},
    {"version": True, "level": "slow", "at": "2026-12-16T10:00:00.000000Z", "by": "admin"},
    {"version": 3, "level": "warp", "at": "2026-12-16T10:00:00.000000Z", "by": "admin"},
    {"version": 3, "level": 5, "at": "2026-12-16T10:00:00.000000Z", "by": "admin"},
])
def test_a_damaged_order_row_is_ignored_and_dispatch_still_works(c, env, bad):
    import json
    from app import dispatch, orders, store
    make_tasks("grokdocs")
    with store.tx() as conn:
        conn.execute("INSERT INTO settings(key, value_json, updated_at) VALUES ('pace_order', ?, ?)",
                     (json.dumps(bad), store.now()))
        assert orders.latest(conn) is None
    dispatch.tick(T(1))
    assert env.wake_calls == ["grokdocs"]
    sync(10)
    assert dispatch.status()["order"] == {"enabled": True, "latest": None}


def test_an_error_in_the_order_logic_costs_only_the_order_logic_and_is_logged_once(c, env, monkeypatch, caplog):
    import logging
    from app import dispatch, orders
    dispatch._order_error_logged = False
    make_tasks("grokdocs")
    order(c)
    monkeypatch.setattr(orders, "receipt", lambda *a, **k: 1 / 0)
    with caplog.at_level(logging.ERROR, logger="acp-hub"):
        dispatch.tick(T(1))
        dispatch.tick(T(30))
    assert "grokdocs" in env.wake_calls
    assert sum("orders.failed" in r.getMessage() for r in caplog.records) == 1


def test_someone_already_in_charge_when_the_order_is_rung_counts_from_the_order_alone(c):
    pause("grokkapitan")                                       # gptagent takes the charge before the order
    assert ho()["inCharge"] == "gptagent"
    order(c, "slow")
    seen("cursorofficer", 2)
    sync(4)
    assert ho()["inCharge"] == "gptagent"
    sync(6)                                                    # about five minutes after the order, not 30 more
    h = ho()
    assert h["inCharge"] == "cursorofficer" and h["reason"] == "did not confirm the order"


def test_grace_covers_only_tasks_that_existed_when_the_order_was_rung(c, env):
    from app import dispatch, store
    old = make_tasks("cursorofficer", 1)[0]
    order(c)
    seen("cursorofficer", 0.5)
    new = hub_task("cursorofficer", "handover")                # created after the order: the webhook did not announce it
    dispatch.tick(T(2))
    assert env.wake_calls == ["cursorofficer"]
    with store.connect() as conn:
        rows = {r["task_id"]: r["last_detail"] for r in conn.execute("SELECT task_id, last_detail FROM dispatch_deliveries")}
    assert rows[old] == "woken by the fleet_speed order"       # announced by the webhook: no second wake
    assert rows[new] != "woken by the fleet_speed order"       # not announced: dispatched as on main
