"""Handover opt-ins: the mate covers (HUB_DECK_MATE_COVER), the charge returns late (HUB_CHARGE_RETURN_MINUTES)."""

import json

import pytest

from test_handover import ADMIN, H, audit, c, env, ho, pause, resume, sync, tasks  # noqa: F401  (fixtures)


def set_mate(c, deck, agent):  # noqa: F811
    r = c.patch(f"/admin/decks/{deck}", json={"mate": agent}, headers=H(ADMIN))
    assert r.status_code == 200, r.text


@pytest.fixture()
def mates(c, env):  # noqa: F811
    env.setenv("HUB_RANKS_ENABLED", "true")
    set_mate(c, "commsbridge", "dobbiedot")
    set_mate(c, "shipcontrols", "grokhf")
    return env


# --- mate cover -------------------------------------------------------------------------------

def test_mate_does_not_cover_unless_switched_on(c, mates):  # noqa: F811
    mates.setenv("HUB_STANDINS", "")
    pause("grokkapitan")
    assert ho()["inCharge"] is None


def test_mate_covers_after_the_configured_stand_ins(c, mates):  # noqa: F811
    mates.setenv("HUB_DECK_MATE_COVER", "true")
    pause("grokkapitan")
    assert ho()["inCharge"] == "gptagent"                       # HUB_STANDINS wins
    pause("gptagent")
    assert ho()["inCharge"] == "grokdocs"
    pause("grokdocs")
    assert ho()["inCharge"] == "dobbiedot"
    assert tasks("dispatch-escalation") == []
    pause("dobbiedot")
    assert ho()["inCharge"] is None


def test_mate_covers_an_economical_deck_without_stand_ins(c, mates):  # noqa: F811
    mates.setenv("HUB_DECK_MATE_COVER", "true")
    mates.setenv("HUB_STANDINS", "")
    pause("grokcontrolapps")
    sync(181)
    assert ho("shipcontrols")["inCharge"] == "grokhf" and tasks("handover") == []


def test_mate_cover_needs_ranks_on(c, mates):  # noqa: F811
    mates.setenv("HUB_DECK_MATE_COVER", "true")
    mates.setenv("HUB_STANDINS", "")
    mates.delenv("HUB_RANKS_ENABLED")
    pause("grokkapitan")
    assert ho()["inCharge"] is None


def order(c, env):  # noqa: F811
    env.setenv("HUB_ORDER_RECEIPT", "on")
    r = c.post("/admin/pace", json={"pace": "slow"}, headers=H(ADMIN))
    assert r.status_code == 200, r.text


def seen(agent, minutes):
    from datetime import datetime, timedelta, timezone

    from app import store
    at = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with store.tx() as conn:
        conn.execute("UPDATE agents SET last_seen_at=? WHERE id=?", (at, agent))


def test_mate_is_last_in_the_order_receipt_chain(c, mates):  # noqa: F811
    mates.setenv("HUB_DECK_MATE_COVER", "true")
    order(c, mates)
    seen("dobbiedot", 1)
    sync(6)
    assert (ho()["inCharge"], ho()["reason"]) == ("dobbiedot", "did not confirm the order")


# --- the late return --------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,minutes", [(None, 120), ("", 0), ("x", 0), ("-5", 0), ("60", 60), ("9999", 1440)])
def test_setting(monkeypatch, raw, minutes):
    from app import handover
    monkeypatch.delenv("HUB_CHARGE_RETURN_MINUTES", raising=False)
    if raw is not None:
        monkeypatch.setenv("HUB_CHARGE_RETURN_MINUTES", raw)
    assert handover.return_minutes() == minutes


def record(deck="commsbridge"):
    from app import handover, store
    with store.connect() as conn:
        return handover._load(conn)["decks"].get(deck, {})


def test_explicit_zero_returns_at_once_and_keeps_no_clock(c):  # noqa: F811
    pause("grokkapitan")
    sync()
    assert "originFreeSince" not in record()
    resume("grokkapitan")
    assert ho()["inCharge"] == "grokkapitan"


def test_unset_waits_two_hours_before_return(c, env):  # noqa: F811
    env.delenv("HUB_CHARGE_RETURN_MINUTES", raising=False)
    pause("grokkapitan")
    resume("grokkapitan")
    assert ho()["inCharge"] == "gptagent"
    sync(119)
    assert ho()["inCharge"] == "gptagent"
    sync(120)
    assert ho()["inCharge"] == "grokkapitan"


def test_charge_returns_only_after_a_quiet_period_and_flapping_moves_nothing(c, env):  # noqa: F811
    env.setenv("HUB_CHARGE_RETURN_MINUTES", "60")
    pause("grokkapitan")
    for _ in range(5):
        resume("grokkapitan")
        sync(30)
        assert ho()["inCharge"] == "gptagent"
        pause("grokkapitan")
        assert "originFreeSince" not in record()                # a new pause resets the clock
    assert len(tasks("handover")) == 1 and audit().count("handover.auto") == 1
    resume("grokkapitan")
    started = record()["originFreeSince"]
    sync(59), sync(59)
    assert ho()["inCharge"] == "gptagent" and record()["originFreeSince"] == started
    sync(61)
    assert (ho()["inCharge"], ho()["kind"]) == ("grokkapitan", "leader") and "originFreeSince" not in record()
    sync(62), sync(200)
    assert len(tasks("handover")) == 2 and audit().count("handover.return") == 1


def test_the_clock_survives_a_restart_and_the_tick_evaluates_it(c, env):  # noqa: F811
    from datetime import datetime, timedelta, timezone

    from starlette.testclient import TestClient

    from app import dispatch
    from app.main import app
    for k, v in {"HUB_CHARGE_RETURN_MINUTES": "60", "HUB_DISPATCH_ENABLED": "true", "HUB_DISPATCH_LOOP": "false",
                 "HUB_DISPATCH_DRY_RUN": "false", "HUB_DISPATCH_WAKE_TARGETS": "*=none"}.items():
        env.setenv(k, v)
    pause("grokkapitan")
    resume("grokkapitan")
    started = record()["originFreeSince"]
    with TestClient(app):
        assert record()["originFreeSince"] == started
        dispatch.tick(datetime.now(timezone.utc) + timedelta(minutes=59))
        assert ho()["inCharge"] == "gptagent"
        dispatch.tick(datetime.now(timezone.utc) + timedelta(minutes=61))
        assert ho()["inCharge"] == "grokkapitan"


def test_stand_in_paused_while_waiting(c, env):  # noqa: F811
    env.setenv("HUB_CHARGE_RETURN_MINUTES", "60")
    pause("grokkapitan")
    resume("grokkapitan")
    started = record()["originFreeSince"]
    pause("gptagent")
    assert ho()["inCharge"] == "grokdocs" and record()["originFreeSince"] == started   # next one, same clock
    pause("grokdocs")                                          # nobody left: the original does not wait
    assert ho()["inCharge"] == "grokkapitan" and tasks("dispatch-escalation") == []


def test_a_vacant_deck_takes_its_original_back_at_once(c, env):  # noqa: F811
    env.setenv("HUB_CHARGE_RETURN_MINUTES", "60")
    env.setenv("HUB_STANDINS", "")
    pause("grokkapitan")
    assert ho()["inCharge"] is None
    resume("grokkapitan")
    assert ho()["inCharge"] == "grokkapitan"


def test_planned_handover_still_wins_and_a_damaged_clock_restarts(c, env):  # noqa: F811
    from app import handover, store
    env.setenv("HUB_CHARGE_RETURN_MINUTES", "60")
    pause("grokkapitan")
    resume("grokkapitan")
    with store.tx() as conn:
        st = handover._load(conn)
        st["decks"]["commsbridge"]["originFreeSince"] = "yesterday"
        conn.execute("UPDATE settings SET value_json=? WHERE key='deck_handover'", (json.dumps(st),))
    sync()
    assert handover._is_ts(record()["originFreeSince"]) and ho()["inCharge"] == "gptagent"
    t = store.create_task("gptagent", "grokdocs", {"parts": [{"text": "n"}]}, context_id="deck-commsbridge",
                          skill="handover")
    store.claim(t["id"], "grokdocs", 60)
    sync(200)
    assert (ho()["inCharge"], ho()["kind"]) == ("grokdocs", "planned")


def test_after_a_missing_receipt_both_the_receipt_and_the_period_are_needed(c, env):  # noqa: F811
    env.setenv("HUB_CHARGE_RETURN_MINUTES", "60")
    order(c, env)
    seen("grokdocs", 1)
    sync(6)
    assert ho()["inCharge"] == "grokdocs"                       # moved for silence; the clock starts at minute 6
    sync(120)
    assert ho()["inCharge"] == "grokdocs"                       # long enough, but still no receipt
    seen("grokkapitan", 121)
    sync(122)
    assert ho()["inCharge"] == "grokkapitan"


def test_a_quick_receipt_waits_for_the_period(c, env):  # noqa: F811
    env.setenv("HUB_CHARGE_RETURN_MINUTES", "60")
    order(c, env)
    seen("grokdocs", 1)
    sync(6)
    seen("grokkapitan", 7)
    sync(64)
    assert ho()["inCharge"] == "grokdocs"
    sync(67)
    assert ho()["inCharge"] == "grokkapitan"
