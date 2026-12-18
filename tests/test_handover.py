"""Deck handover (HUB_DECK_HANDOVER): who is in charge, planned and automatic changes."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"
AGENTS = ("grokkapitan:grok, gptagent:grok, grokdocs:grok, dobbiedot:grok, fleetclaude:claude, "
          "grokcontrolapps:grok, grokrailway:grok, grokhf:grok")


def H(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k, v in {"HUB_DB_PATH": str(tmp_path / "hub.sqlite3"), "HUB_ADMIN_KEY": ADMIN, "HUB_KNOWN_AGENTS": AGENTS,
                 "HUB_DECKS_ENABLED": "true", "HUB_DECK_HANDOVER": "true", "PUBLIC_BASE_URL": "https://hub.example",
                 "HUB_STANDINS": "grokkapitan=gptagent,grokdocs; grokcontrolapps=grokrailway",
                 "HUB_CHARGE_RETURN_MINUTES": "0"}.items():
        monkeypatch.setenv(k, v)
    for k in ("HUB_DECK_HANDOVER_SWIFT", "HUB_DECK_HANDOVER_SLOW_MINUTES"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        yield client


def msg(text="note"):
    return {"parts": [{"text": text}]}


def offer(sender, to, deck="commsbridge", text="Stav: ok. Rozpracováno: x.", skill="handover", context=None):
    from app import store
    return store.create_task(sender, to, msg(text), context_id=context or f"deck-{deck}", skill=skill)


def ho(deck="commsbridge"):
    from app import decks
    return next(d for d in decks.roster()["decks"] if d["id"] == deck)["handover"]


def pause(agent, by="marek"):
    from app import store
    return store.set_agent_pause(agent, True, store.get_pace()["version"] if store.get_pace() else 0, by)


def resume(agent):
    from app import store
    return store.set_agent_pause(agent, False, store.get_pace()["version"], "marek")


def tasks(skill=None):
    from app import store
    with store.connect() as conn:
        q = "SELECT * FROM tasks" + (" WHERE skill=?" if skill else "")
        return [dict(r) for r in conn.execute(q, (skill,) if skill else ())]


def audit(prefix="handover."):
    from app import store
    with store.connect() as conn:
        return [r["action"] for r in conn.execute("SELECT action FROM deck_audit WHERE action LIKE ? ORDER BY id",
                                                  (prefix + "%",))]


def sync(minutes=0):
    from app import handover, store
    with store.tx() as conn:
        return handover.sync(conn, datetime.now(timezone.utc) + timedelta(minutes=minutes))


# --- off, defaults, exposure -------------------------------------------------------------------

def test_off_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "h.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_KNOWN_AGENTS", AGENTS)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    monkeypatch.delenv("HUB_DECK_HANDOVER", raising=False)
    from app.main import app
    with TestClient(app) as c:
        from app import decks
        assert all("handover" not in d for d in decks.roster()["decks"])
        t = offer("grokkapitan", "grokdocs")
        assert "handover" not in t["metadata"]
        pause("grokkapitan")
        assert all("handover" not in d for d in c.get("/admin/decks", headers=H(ADMIN)).json()["decks"])


def test_leader_is_in_charge_without_a_record_and_the_json_is_complete(c):
    h = ho()
    assert set(h) == {"inCharge", "inChargeName", "since", "kind", "from", "note", "taskId", "offeredTo",
                      "offeredAt", "history"}
    assert h["inCharge"] == "grokkapitan" and h["kind"] == "leader" and h["history"] == [] and h["offeredTo"] is None
    admin = c.get("/admin/decks", headers=H(ADMIN)).json()["decks"]
    assert next(d for d in admin if d["id"] == "commsbridge")["handover"] == h
    assert {"leader", "members", "openTaskCount", "thread"} <= set(admin[0])                # existing fields kept
    key = c.post("/admin/agents", json={"id": "newagent", "displayName": "New", "deck": "commsbridge"},
                 headers=H(ADMIN)).json()["key"]
    mine = c.get("/agents/me/deck", headers=H(key)).json()
    assert mine["deck"]["handover"] == h and mine["deck"]["leader"] == "grokkapitan"
    listed = c.get("/decks", headers=H(key)).json()["decks"]
    assert next(d for d in listed if d["id"] == "commsbridge")["handover"] == h


# --- planned handover ------------------------------------------------------------------------------

def test_planned_handover_moves_only_when_the_recipient_claims(c):
    from app import decks, store
    t = offer("grokkapitan", "grokdocs")
    assert t["metadata"]["handover"] == {"counted": True, "deck": "commsbridge"}
    h = ho()
    assert h["inCharge"] == "grokkapitan" and h["offeredTo"] == "grokdocs" and h["offeredAt"]
    store.claim(t["id"], "grokdocs", 600)
    h = ho()
    assert (h["inCharge"], h["kind"], h["from"], h["taskId"]) == ("grokdocs", "planned", "grokkapitan", t["id"])
    assert decks.mine("grokdocs")["deck"]["handover"]["note"].startswith("Stav: ok") and h["offeredTo"] is None
    assert [e["kind"] for e in h["history"]] == ["planned"] and "note" not in h["history"][0]
    assert audit() == ["handover.offer", "handover.accept"]
    sync(), sync()
    assert audit() == ["handover.offer", "handover.accept"]                                  # idempotent


def test_completing_the_task_also_moves_the_charge(c):
    from app import store
    t = offer("admin", "dobbiedot")                                                         # an admin may offer
    store.post_event(t["id"], "dobbiedot", state=store.COMPLETED)
    assert ho()["inCharge"] == "dobbiedot"


def test_offers_that_do_not_count_say_why(c):
    from app import store
    cases = {
        "stranger sender": offer("dobbiedot", "grokdocs"),
        "non-member recipient": offer("grokkapitan", "grokrailway"),
        "already in charge": offer("grokdocs", "grokkapitan"),
        "bad context": offer("grokkapitan", "grokdocs", context="somewhere"),
        "unknown deck": offer("grokkapitan", "grokdocs", deck="nope"),
    }
    pause("gptagent")
    cases["paused recipient"] = offer("grokkapitan", "gptagent")
    for why, t in cases.items():
        meta = t["metadata"]["handover"]
        assert meta["counted"] is False and meta["reason"], why
    assert ho()["offeredTo"] is None and ho()["inCharge"] == "grokkapitan"
    store.claim(cases["stranger sender"]["id"], "grokdocs", 60)
    assert ho()["inCharge"] == "grokkapitan"                                                 # an ordinary task


def test_being_in_charge_gives_no_permission_and_the_new_holder_can_offer(c):
    from app import store
    t = offer("grokkapitan", "grokdocs")
    store.claim(t["id"], "grokdocs", 60)
    again = offer("grokdocs", "dobbiedot")                                                   # the holder offers on
    assert again["metadata"]["handover"]["counted"] is True
    other = store.create_task("grokkapitan", "dobbiedot", msg("x"), skill="code")
    with pytest.raises(store.HubError):
        store.claim(other["id"], "grokdocs", 60)                                             # claims are unchanged


@pytest.mark.parametrize("ending", ["reject", "cancel", "fail", "dead"])
def test_offer_ends_on_reject_cancel_fail_or_dead_letter(c, ending):
    from app import store
    t = offer("grokkapitan", "grokdocs")
    assert ho()["offeredTo"] == "grokdocs"
    if ending == "reject":
        store.post_event(t["id"], "grokdocs", state=store.REJECTED)
    elif ending == "cancel":
        store.cancel(t["id"], "grokkapitan")
    elif ending == "fail":
        store.post_event(t["id"], "grokdocs", state=store.FAILED)
    else:
        with store.tx() as conn:
            conn.execute("INSERT INTO dispatch_deliveries(task_id, agent_id, attempts, phase, updated_at) "
                         "VALUES (?,?,4,'dead_letter','x')", (t["id"], "grokdocs"))
        sync()
    assert ho()["offeredTo"] is None and ho()["inCharge"] == "grokkapitan"
    assert "handover.offer_ended" in audit()


def test_a_newer_offer_replaces_an_older_one(c):
    from app import store
    old = offer("grokkapitan", "grokdocs")
    new = offer("grokkapitan", "dobbiedot")
    assert ho()["offeredTo"] == "dobbiedot"
    store.claim(old["id"], "grokdocs", 60)
    assert ho()["inCharge"] == "grokkapitan"                                                 # the old one no longer counts
    store.claim(new["id"], "dobbiedot", 60)
    assert ho()["inCharge"] == "dobbiedot"


def test_note_is_redacted_and_capped(c):
    t = offer("grokkapitan", "grokdocs", text="key sk-ant-oat01-abcdefghijklmnopqrstuvwxyz0123456789 " + "x" * 900)
    from app import store
    store.claim(t["id"], "grokdocs", 60)
    note = ho()["note"]
    assert len(note) <= 500 and "sk-ant-oat01-abcdefghijklmnopqrstuvwxyz0123456789" not in note


# --- unplanned: swift deck -----------------------------------------------------------------------------

def test_swift_deck_moves_at_once_with_one_task_and_returns_with_one(c):
    from app import store
    work = store.create_task("grokdocs", "grokkapitan", msg("SECRET BODY of the work"), skill="code")
    pause("grokkapitan")
    h = ho()
    assert (h["inCharge"], h["kind"], h["from"]) == ("gptagent", "automatic", "grokkapitan")
    sent = tasks("handover")
    assert len(sent) == 1 and sent[0]["to_agent"] == "gptagent" and sent[0]["from_agent"] == "hub"
    assert sent[0]["context_id"] == "deck-commsbridge"
    with store.connect() as conn:
        text = conn.execute("SELECT parts_json FROM messages WHERE task_id=?", (sent[0]["id"],)).fetchone()[0]
    assert work["id"] in text and "from grokdocs" in text and "SECRET BODY" not in text
    sync(), sync(30)
    assert len(tasks("handover")) == 1 and audit().count("handover.auto") == 1                # no duplicates on ticks
    resume("grokkapitan")
    h = ho()
    assert (h["inCharge"], h["kind"]) == ("grokkapitan", "leader") and len(tasks("handover")) == 2
    sync()
    assert len(tasks("handover")) == 2


def test_autopause_actor_moves_the_charge_the_same_way(c):
    pause("grokkapitan", by="autopause")
    assert ho()["inCharge"] == "gptagent"


def test_first_standin_paused_uses_the_next(c):
    pause("gptagent")
    pause("grokkapitan")
    assert ho()["inCharge"] == "grokdocs"


def test_nobody_available_shows_nobody_and_escalates_once(c):
    pause("gptagent")
    pause("grokdocs")
    before = len(tasks("dispatch-escalation"))
    pause("grokkapitan")
    h = ho()
    assert h["inCharge"] is None and h["kind"] == "automatic"
    assert len(tasks("dispatch-escalation")) == before + 1
    sync(), sync(300)
    assert len(tasks("dispatch-escalation")) == before + 1
    resume("grokkapitan")
    assert ho()["inCharge"] == "grokkapitan"


def test_return_only_if_no_planned_handover_happened_meanwhile(c):
    from app import store
    pause("grokkapitan")
    t = offer("admin", "grokdocs")
    store.claim(t["id"], "grokdocs", 60)
    assert ho()["kind"] == "planned"
    resume("grokkapitan")
    assert ho()["inCharge"] == "grokdocs"


# --- economical decks ---------------------------------------------------------------------------------------

def test_economical_deck_waits_then_moves_silently(c):
    from app import dispatch
    baseline = len(tasks())
    pause("grokcontrolapps")
    assert ho("shipcontrols")["inCharge"] == "grokcontrolapps"                                # not yet
    sync(179)
    assert ho("shipcontrols")["inCharge"] == "grokcontrolapps"
    sync(181)
    h = ho("shipcontrols")
    assert (h["inCharge"], h["kind"]) == ("grokrailway", "automatic")
    assert len(tasks()) == baseline and audit().count("handover.auto") == 1                   # no task, no escalation
    resume("grokcontrolapps")
    assert ho("shipcontrols")["inCharge"] == "grokcontrolapps" and len(tasks()) == baseline  # silent return
    from app import store
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM dispatch_wakes").fetchone()[0] == 0


def test_economical_deck_without_standin_shows_nobody_and_never_escalates(c, env):
    env.setenv("HUB_STANDINS", "grokkapitan=gptagent")
    baseline = len(tasks())
    pause("grokcontrolapps")
    sync(200)
    assert ho("shipcontrols")["inCharge"] is None and len(tasks()) == baseline


def test_the_tick_evaluates_the_delay(c, env):
    from app import dispatch
    env.setenv("HUB_DISPATCH_ENABLED", "true")
    env.setenv("HUB_DISPATCH_DRY_RUN", "false")
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", "*=none")
    pause("grokcontrolapps")
    dispatch.tick(datetime.now(timezone.utc) + timedelta(minutes=181))
    assert ho("shipcontrols")["inCharge"] == "grokrailway"
    assert tasks("handover") == []


def test_swift_list_is_configurable(c, env):
    env.setenv("HUB_DECK_HANDOVER_SWIFT", "shipcontrols")
    pause("grokcontrolapps")
    assert ho("shipcontrols")["inCharge"] == "grokrailway" and len(tasks("handover")) == 1
    pause("grokkapitan")
    assert ho()["inCharge"] == "grokkapitan"                                                  # commsbridge is now economical


def test_slow_minutes_setting(c, env):
    env.setenv("HUB_DECK_HANDOVER_SLOW_MINUTES", "10")
    pause("grokcontrolapps")
    sync(11)
    assert ho("shipcontrols")["inCharge"] == "grokrailway"


# --- robustness ----------------------------------------------------------------------------------------------------

def test_errors_never_break_the_cause(c, env, monkeypatch):
    from app import handover, store
    monkeypatch.setattr(handover, "sync", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(handover, "on_created", lambda *a, **k: 1 / 0)
    t = offer("grokkapitan", "grokdocs")
    assert store.claim(t["id"], "grokdocs", 60)["id"] == t["id"]
    pause("grokkapitan")
    resume("grokkapitan")


def test_removed_member_deleted_deck_and_changed_leader(c):
    from app import decks, store
    t = offer("grokkapitan", "grokdocs")
    store.claim(t["id"], "grokdocs", 60)
    decks.remove("commsbridge", "grokdocs", "admin")
    sync()
    h = ho()
    assert (h["inCharge"], h["kind"]) == ("grokkapitan", "leader")
    decks.update_deck("commsbridge", {"leader": "dobbiedot"}, "admin")
    assert ho()["inCharge"] == "dobbiedot"                                                   # follows the leader
    n = offer("dobbiedot", "gptagent")
    store.claim(n["id"], "gptagent", 60)
    assert ho()["inCharge"] == "gptagent"
    decks.delete_deck("shipcontrols", "admin")
    sync()
    with store.connect() as conn:
        from app import handover
        assert "shipcontrols" not in handover._load(conn)["decks"]


# --- found in review ------------------------------------------------------------------------------

def test_a_stand_in_from_another_deck_keeps_the_charge_without_repeated_tasks(c, env):
    env.setenv("HUB_STANDINS", "grokkapitan=grokrailway")      # a ShipControls member covers CommsBridge
    pause("grokkapitan")
    assert ho()["inCharge"] == "grokrailway" and ho()["kind"] == "automatic"
    for minute in range(5):
        sync(minute)
    assert ho()["inCharge"] == "grokrailway" and len(tasks("handover")) == 1
    resume("grokkapitan")
    assert ho()["inCharge"] == "grokkapitan"


def test_a_deck_without_anyone_in_charge_tries_again(c):
    pause("gptagent")
    pause("grokdocs")
    pause("grokkapitan")
    assert ho()["inCharge"] is None
    sync(1)
    assert len(tasks("dispatch-escalation")) == 1 and tasks("handover") == []
    resume("grokdocs")                                          # the second stand-in is back first
    assert ho()["inCharge"] == "grokdocs" and len(tasks("handover")) == 1
    resume("grokkapitan")
    assert ho()["inCharge"] == "grokkapitan"


def test_when_the_stand_in_is_paused_too_the_next_one_of_the_original_takes_over(c):
    pause("grokkapitan")
    assert ho()["inCharge"] == "gptagent"
    pause("gptagent")                                           # gptagent has no stand-ins of its own
    assert ho()["inCharge"] == "grokdocs" and ho()["from"] == "gptagent"
    resume("grokkapitan")
    assert ho()["inCharge"] == "grokkapitan" and ho()["kind"] == "leader"


def admin_ho(c, deck="commsbridge"):
    return next(d for d in c.get("/admin/decks", headers=H(ADMIN)).json()["decks"] if d["id"] == deck).get("handover")


def test_the_note_is_for_its_own_deck_and_helm_only(c):
    from app import decks, store
    t = offer("grokkapitan", "grokdocs", text="Stav: klid")
    store.claim(t["id"], "grokdocs", 60)
    assert ho()["inCharge"] == "grokdocs" and ho()["note"] == ""          # the roster every agent may read
    assert decks.mine("gptagent")["deck"]["handover"]["note"] == "Stav: klid"
    assert admin_ho(c)["note"] == "Stav: klid"


@pytest.mark.parametrize("secret", ["Authorization: Bearer abcDEF123456789012345", "bearer abcDEF123456789012345",
                                    "token=abcDEF123456789012345"])
def test_header_like_secrets_never_reach_the_note(secret):
    from app import handover
    assert "abcDEF" not in handover._note(f"Stav: ok {secret} konec")
    assert handover._note("Token process is ready, basic checks done") == "Token process is ready, basic checks done"


@pytest.mark.parametrize("row", ['{"decks": 5}', '{"decks": {"commsbridge": 5}}', '{"decks": {"commsbridge": {"offer": 5}}}',
                                 '{"decks": {"commsbridge": {"kind": "planned", "holder": 7, "history": 3}}}',
                                 '{"decks": {"commsbridge": {"kind": []}}, "paused": {"grokkapitan": 1}}', '[1]', 'null', 'x'])
def test_a_damaged_record_breaks_nothing(c, row):
    from app import decks, handover, store
    with store.tx() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?)",
                     (handover.KEY, row, store.now(), "t"))
    assert len(decks.roster()["decks"]) == 10 and decks.mine("grokkapitan")["deck"]["id"] == "commsbridge"
    assert c.get("/admin/decks", headers=H(ADMIN)).status_code == 200
    pause("grokkapitan")
    assert ho()["inCharge"] == "gptagent"                                  # and it repairs itself


def test_only_the_recipient_accepts_by_completing(c):
    from app import store
    t = offer("grokkapitan", "grokdocs")
    store.post_event(t["id"], "admin", state=store.COMPLETED, admin=True)
    assert ho()["inCharge"] == "grokkapitan" and ho()["offeredTo"] is None
    t = offer("grokkapitan", "grokdocs")
    store.post_event(t["id"], "grokdocs", state=store.COMPLETED)
    assert ho()["inCharge"] == "grokdocs"


def test_credit_outage_and_wednesday_reset(c, env):
    """All Groks paused one after another by auto-pause, then all resumed: one task each way, charge back with the leader."""
    env.setenv("HUB_STANDINS", "grokkapitan=grokdocs,fleetclaude; grokcontrolapps=fleetclaude")
    groks = ("grokkapitan", "grokdocs", "grokcontrolapps", "grokrailway", "grokhf")
    for agent in groks:
        pause(agent, by="autopause")
    for minute in range(0, 400, 10):
        sync(minute)
    assert ho()["inCharge"] == "fleetclaude" and ho("shipcontrols")["inCharge"] == "fleetclaude"
    before = len(tasks("handover"))
    assert before == 2                                                     # grokdocs for a moment, then fleetclaude
    for agent in groks:
        resume(agent)
    for minute in range(0, 60, 2):
        sync(minute)
    assert ho()["inCharge"] == "grokkapitan" and ho("shipcontrols")["inCharge"] == "grokcontrolapps"
    assert len(tasks("handover")) == before + 1
    assert {t["context_id"] for t in tasks("handover")} == {"deck-commsbridge"}
