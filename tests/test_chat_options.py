"""Five optional ways to open an agent's chat (web, desktop, android, iphone, other) and the version-2 ask."""
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"
AH = {"Authorization": f"Bearer {ADMIN}"}
UUID = "123e4567-e89b-12d3-a456-426614174000"
APP = f"grokbot://app/v1/agent?id={UUID}"
DONE = "TASK_STATE_COMPLETED"


def H(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    monkeypatch.setenv("HUB_CHAT_LINK_TASKS", "on")
    return monkeypatch


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        yield client


def register(c, agent_id):
    r = c.post("/admin/agents", json={"id": agent_id, "displayName": agent_id}, headers=AH)
    assert r.status_code == 200, r.text
    return r.json()["key"]


def tasks_of(agent):
    from app import store
    with store.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM tasks WHERE to_agent=? AND skill='chat-link' ORDER BY created_at, rowid", (agent,))]


def prof(c, agent):
    return c.get(f"/admin/boarding/{agent}", headers=AH).json()


def setp(c, agent, **fields):
    return c.post(f"/admin/boarding/{agent}/profile", json=fields, headers=AH)


def reply(c, key, task, url=None, text=None, state=DONE, message=None):
    parts = ([{"url": url}] if url else []) + ([{"text": text}] if text is not None else [])
    body = {"state": state}
    if parts:
        body["artifact"] = {"name": "chat", "parts": parts}
    if message:
        body["message"] = {"role": "ROLE_AGENT", "parts": [{"text": message}]}
    return c.post(f"/tasks/{task}/events", json=body, headers=H(key))


def state_of(r):
    assert r.status_code == 200, r.text
    return r.json()["status"]["state"]


# --- 1. validation by the admin ------------------------------------------------------------------

def test_admin_sets_all_five_and_they_show_beside_chat_url(c):
    register(c, "freshbot")
    r = setp(c, "freshbot", chatUrl="https://claude.ai/chat/1", chatDesktop=f"GrokBot://APP/v1/agent?id={UUID.upper()}",
             chatAndroid="https://example.org/a", chatIphone=APP, chatOther="Aplikace Grok, záložka Agents")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["chatDesktop"] == APP  # scheme, host and uuid normalised
    assert out["chatAndroid"] == "https://example.org/a" and out["chatOther"] == "Aplikace Grok, záložka Agents"
    rep = prof(c, "freshbot")
    for f in ("chatUrl", "chatDesktop", "chatAndroid", "chatIphone", "chatOther"):
        assert rep[f] == out[f]
    pause = c.get("/admin/agents/pause", headers=AH).json()["agents"]
    row = next(a for a in pause if a["agent"] == "freshbot")
    assert row["chatDesktop"] == APP and row["chatOther"] == "Aplikace Grok, záložka Agents"


def test_null_and_empty_clear_and_unsent_fields_stay(c):
    register(c, "freshbot")
    setp(c, "freshbot", chatUrl="https://claude.ai/chat/1", chatDesktop=APP, chatOther="x")
    setp(c, "freshbot", chatDesktop=None, chatOther="")
    out = setp(c, "freshbot", chatAndroid="https://example.org/a").json()
    assert out["chatUrl"] == "https://claude.ai/chat/1" and out["chatDesktop"] is None and out["chatOther"] is None
    rep = prof(c, "freshbot")
    assert rep["chatIphone"] is None and rep["chatAndroid"] == "https://example.org/a"


@pytest.mark.parametrize("bad", [
    f"{APP}&x=1", f"{APP}#f", f" {APP}", f"{APP} ", f"{APP}\n", f"xgrokbot://app/v1/agent?id={UUID}",
    "grokbot://app/v1/agent?id=not-a-uuid", f"grokbot://evil/v1/agent?id={UUID}",
    f"grokbot://app/v1/agent/?id={UUID}", f"grokbot://app/v1/agent?id={UUID}&id={UUID}",
    f"grokbot://user@app/v1/agent?id={UUID}", f"grokbot://app:1/v1/agent?id={UUID}",
    f"grokbot://app/v1/Agent?id={UUID}", f"grokbot:app/v1/agent?id={UUID}",
    "javascript:alert(1)", "data:text/html,x", "intent://x#Intent;end", "file:///etc/passwd", "foo://bar",
    "http://claude.ai/x", "mailto:a@b.c", "//claude.ai/x", "https://u:p@x.example/c", "https://x.example/c?token=1",
    123, ["https://x.example"], True,
])
@pytest.mark.parametrize("field", ["chatDesktop", "chatAndroid", "chatIphone"])
def test_admin_refuses_other_schemes_and_variants(c, field, bad):
    register(c, "freshbot")
    r = setp(c, "freshbot", **{field: bad})
    assert r.status_code == 400 and field in r.text, (bad, r.text)
    assert prof(c, "freshbot")[field] is None


def test_the_web_field_takes_https_only_and_names_itself(c):
    register(c, "freshbot")
    for bad in (APP, "javascript:alert(1)", "http://claude.ai/x", 5):
        r = setp(c, "freshbot", chatUrl=bad)
        assert r.status_code == 400 and "chatUrl" in r.text
    assert setp(c, "freshbot", chatUrl="https://claude.ai/chat/1").status_code == 200


@pytest.mark.parametrize("bad", [
    "see https://claude.ai/x", "http://x", "claude.ai/chat", "go to www.claude.ai", "javascript:alert(1)",
    "data:text/plain,hi", "open grok.com now", "a" * 201, "two\nlines", "tab\there", "bell\x07", "zero​width",
    "token: abcdefgh12345", "api_key=abcdefghijk", "sk-" + "a" * 30, "ghp_" + "a" * 36, "mailto:x@y.cz", 12,
    "line sep",
])
def test_other_is_never_a_link_or_a_secret(c, bad):
    register(c, "freshbot")
    r = setp(c, "freshbot", chatOther=bad)
    assert r.status_code == 400 and "chatOther" in r.text, (bad, r.text)
    assert prof(c, "freshbot")["chatOther"] is None


def test_other_accepts_plain_text_up_to_200(c):
    register(c, "freshbot")
    for ok in ("Aplikace Grok, záložka Agents", "a" * 200, "Nastavení: Agents (v. 2.1), Marek"):
        assert setp(c, "freshbot", chatOther=ok).status_code == 200, ok


def test_unknown_profile_field_is_refused(c):
    register(c, "freshbot")
    r = setp(c, "freshbot", chatMac="https://claude.ai/x")
    assert r.status_code == 400 and "chatMac" in r.text


# --- 2. the agent's answer through a2a_update ------------------------------------------------------

def test_web_in_artifact_url_and_the_rest_as_json(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    js = json.dumps({"desktop": APP, "android": "https://claude.ai/android/1", "iphone": APP,
                     "other": "Aplikace, záložka Agents"})
    r = reply(c, key, t["id"], "https://claude.ai/chat/web", js)
    assert state_of(r) == DONE
    rep = prof(c, "freshbot")
    assert (rep["chatUrl"], rep["chatDesktop"], rep["chatAndroid"], rep["chatIphone"], rep["chatOther"]) == (
        "https://claude.ai/chat/web", APP, "https://claude.ai/android/1", APP, "Aplikace, záložka Agents")
    assert rep["chatLinkStatus"] == "done"
    from app import store
    with store.connect() as conn:
        assert conn.execute("SELECT updated_by FROM agent_profile WHERE agent_id='freshbot'").fetchone()[0] == "freshbot"


def test_json_in_a_fence_and_web_only_in_json(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    text = 'Tady to je:\n```json\n{"web": "https://claude.ai/chat/j", "desktop": null, "other": ""}\n```'
    assert reply(c, key, t["id"], text=text).json()["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"  # prose around
    fenced = '```json\n{"web": "https://claude.ai/chat/j", "desktop": null, "other": ""}\n```'
    assert state_of(reply(c, key, t["id"], text=fenced)) == DONE
    rep = prof(c, "freshbot")
    assert rep["chatUrl"] == "https://claude.ai/chat/j" and rep["chatDesktop"] is None and rep["chatOther"] is None


def test_web_in_both_places_must_agree(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    js = json.dumps({"web": "https://claude.ai/chat/other"})
    r = reply(c, key, t["id"], "https://claude.ai/chat/one", js)
    assert state_of(r) == "TASK_STATE_INPUT_REQUIRED" and prof(c, "freshbot")["chatUrl"] is None
    same = json.dumps({"web": "https://claude.ai/chat/one"})
    assert state_of(reply(c, key, t["id"], "https://claude.ai/chat/one", same)) == DONE


def test_all_or_nothing_and_every_bad_field_is_named(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    js = json.dumps({"desktop": APP, "android": "http://claude.ai/x", "iphone": "javascript:alert(1)",
                     "other": "see https://claude.ai", "mac": "https://claude.ai/m", "web": 5})
    r = reply(c, key, t["id"], "https://claude.ai/chat/ok", js)
    assert state_of(r) == "TASK_STATE_INPUT_REQUIRED"
    note = c.get(f"/tasks/{t['id']}", headers=AH).json()["history"][-1]["parts"][0]["text"]
    for name in ("android", "iphone", "other", "mac", "web"):
        assert name + ":" in note, (name, note)
    assert "desktop:" not in note and "Nic nebylo uloženo" in note
    rep = prof(c, "freshbot")
    assert all(rep[f] is None for f in ("chatUrl", "chatDesktop", "chatAndroid", "chatIphone", "chatOther"))


def test_unknown_keys_and_two_json_objects_are_refused(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    assert state_of(reply(c, key, t["id"], text='{"web2":"https://claude.ai/x"}')) == "TASK_STATE_INPUT_REQUIRED"
    r = c.post(f"/tasks/{t['id']}/events", headers=H(key), json={"state": DONE, "artifact": {"parts": [
        {"text": '{"desktop":"%s"}' % APP}, {"text": '{"iphone":"%s"}' % APP}]}})
    assert state_of(r) == "TASK_STATE_INPUT_REQUIRED" and prof(c, "freshbot")["chatDesktop"] is None


def test_free_text_is_a_note_and_no_chat_still_works(c):
    k1, k2, k3 = register(c, "botone"), register(c, "bottwo"), register(c, "botthree")
    (t1,), (t2,), (t3,) = tasks_of("botone"), tasks_of("bottwo"), tasks_of("botthree")
    assert state_of(reply(c, k1, t1["id"], "https://claude.ai/chat/n", "Můj chat, díky")) == DONE
    assert prof(c, "botone")["chatUrl"] == "https://claude.ai/chat/n"
    assert state_of(reply(c, k2, t2["id"], message="NO CHAT: jen API")) == DONE
    assert prof(c, "bottwo")["chatLinkStatus"] == "noChat"
    assert state_of(reply(c, k3, t3["id"], text="NO CHAT")) == DONE
    assert prof(c, "botthree")["chatLinkStatus"] == "noChat"


def test_no_chat_together_with_fields_or_nothing_at_all_is_refused(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    assert state_of(reply(c, key, t["id"], "https://claude.ai/chat/a", "NO CHAT")) == "TASK_STATE_INPUT_REQUIRED"
    assert state_of(reply(c, key, t["id"], text="hotovo")) == "TASK_STATE_INPUT_REQUIRED"


def test_agent_links_need_the_host_list_but_app_links_do_not(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    assert state_of(reply(c, key, t["id"], text=json.dumps({"desktop": "https://evil.com/x"}))) \
        == "TASK_STATE_INPUT_REQUIRED"
    assert state_of(reply(c, key, t["id"], text=json.dumps({"desktop": APP, "android": APP}))) == DONE
    rep = prof(c, "freshbot")
    assert rep["chatDesktop"] == APP and rep["chatUrl"] is None and rep["chatLinkStatus"] == "done"


def test_the_web_field_cannot_be_an_app_link_from_an_agent(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    assert state_of(reply(c, key, t["id"], text=json.dumps({"web": APP}))) == "TASK_STATE_INPUT_REQUIRED"


# --- 3. ownership per field ----------------------------------------------------------------------

def test_an_agent_never_overwrites_or_clears_what_the_admin_set(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    setp(c, "freshbot", chatUrl="https://claude.ai/chat/admin", chatOther="od admina")
    js = json.dumps({"desktop": APP, "other": "od agenta"})
    assert state_of(reply(c, key, t["id"], "https://claude.ai/chat/agent", js)) == DONE
    rep = prof(c, "freshbot")
    assert rep["chatUrl"] == "https://claude.ai/chat/admin" and rep["chatOther"] == "od admina"
    assert rep["chatDesktop"] == APP
    note = c.get(f"/tasks/{t['id']}", headers=AH).json()["history"][-1]["parts"][0]["text"]
    assert "chatUrl" in note and "chatOther" in note and "chatDesktop" not in note


def test_the_agent_changes_or_clears_only_its_own_through_a_new_task(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    reply(c, key, t["id"], "https://claude.ai/chat/a", json.dumps({"desktop": APP, "other": "mine"}))
    setp(c, "freshbot", chatAndroid="https://example.org/admin-android")
    new = c.post("/admin/boarding/freshbot/chat-link", headers=AH).json()
    assert new["created"] is True
    js = json.dumps({"iphone": APP, "android": "https://claude.ai/android/agent"})
    assert state_of(reply(c, key, new["task"], "https://claude.ai/chat/b", js)) == DONE
    rep = prof(c, "freshbot")
    assert rep["chatUrl"] == "https://claude.ai/chat/b"           # own value replaced
    assert rep["chatDesktop"] is None and rep["chatOther"] is None  # own values left out = cleared
    assert rep["chatIphone"] == APP
    assert rep["chatAndroid"] == "https://example.org/admin-android"  # the admin's stays


def test_a_value_the_admin_sets_later_is_his_even_if_equal(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    reply(c, key, t["id"], "https://claude.ai/chat/a")
    setp(c, "freshbot", chatUrl="https://claude.ai/chat/a")
    new = c.post("/admin/boarding/freshbot/chat-link", headers=AH).json()
    assert state_of(reply(c, key, new["task"], "https://claude.ai/chat/z")) == DONE
    assert prof(c, "freshbot")["chatUrl"] == "https://claude.ai/chat/a"


def test_only_the_recipient_stores_anything(c):
    key = register(c, "freshbot")
    other = register(c, "otherbot")
    (t,) = tasks_of("freshbot")
    assert reply(c, other, t["id"], text=json.dumps({"desktop": APP})).status_code == 404
    assert state_of(reply(c, ADMIN, t["id"], text=json.dumps({"desktop": APP}))) == DONE  # admin: nothing stored
    assert prof(c, "freshbot")["chatDesktop"] is None and key


# --- 4. agents asked with the old text get one new task -------------------------------------------

def _make_old(env_c, agent, answer=None, link=None):
    """Turn the agent's ask row into what version 1 left behind."""
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE chat_link_asks SET version=1, fields=NULL, answer=?, link=? WHERE agent_id=?",
                     (answer, link, agent))


def test_old_asks_are_replaced_once_and_never_again(c):
    from app import chat_link, dispatch, store
    for a in ("openbot", "nobot", "webbot", "officer"):
        register(c, a)
    (open_old,), (no_old,), (web_old,), (off_old,) = (tasks_of(a) for a in ("openbot", "nobot", "webbot", "officer"))
    # version 1 state: one open, one NO CHAT, one web link by the agent, one web link by the admin
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET state=? WHERE id IN (?,?,?)", (DONE, no_old["id"], web_old["id"], off_old["id"]))
    _make_old(c, "openbot")
    _make_old(c, "nobot", answer="none")
    _make_old(c, "webbot", answer="link", link="https://claude.ai/chat/w")
    _make_old(c, "officer", answer=None)
    from app import agent_profile
    with store.tx() as conn:
        agent_profile.set_chat_url_in(conn, "webbot", "https://claude.ai/chat/w", "webbot")
    setp(c, "officer", chatUrl="https://claude.ai/chat/officer")
    made = chat_link.sweep()
    assert len(made) == 4
    for a in ("openbot", "nobot", "webbot", "officer"):
        assert len(tasks_of(a)) == 2, a
    old = c.get(f"/tasks/{open_old['id']}", headers=AH).json()
    assert old["status"]["state"] == "TASK_STATE_CANCELED"
    assert "Nahrazeno" in old["history"][-1]["parts"][0]["text"]
    new = tasks_of("openbot")[1]
    assert new["state"] == "TASK_STATE_SUBMITTED" and new["from_agent"] == "hub"
    # never again by itself: sweeps, ticks and a restart add nothing
    assert chat_link.sweep() == []
    dispatch.tick()
    from app.main import app
    with TestClient(app):
        pass
    assert all(len(tasks_of(a)) == 2 for a in ("openbot", "nobot", "webbot", "officer"))
    # nothing is woken for them
    assert dispatch.due()["agents"] == []
    # the web link the agent stored in version 1 is still its own, the officer's is still his
    assert prof(c, "officer")["chatUrl"] == "https://claude.ai/chat/officer"
    key = None
    assert prof(c, "nobot")["chatLinkStatus"] == "waiting" and key is None


def test_the_replacement_is_atomic_when_a_restart_hits_in_the_middle(c, env):
    from app import chat_link, store
    for a in ("abot", "bbot"):
        register(c, a)
    _make_old(c, "abot")
    _make_old(c, "bbot")
    real = chat_link._create
    calls = []

    def boom(conn, agent, by):
        calls.append(agent)
        if len(calls) == 2:
            raise RuntimeError("killed")
        return real(conn, agent, by)

    env.setattr(chat_link, "_create", boom)
    with pytest.raises(RuntimeError):
        chat_link.sweep()
    assert len(tasks_of("abot")) == 1 and len(tasks_of("bbot")) == 1
    with store.connect() as conn:
        assert conn.execute("SELECT state FROM tasks WHERE id=?", (tasks_of("abot")[0]["id"],)).fetchone()[0] \
            == "TASK_STATE_SUBMITTED"
        assert [r[0] for r in conn.execute("SELECT version FROM chat_link_asks WHERE agent_id IN ('abot','bbot') ORDER BY agent_id")] == [1, 1]
    env.setattr(chat_link, "_create", real)
    assert len(chat_link.sweep()) == 2
    assert chat_link.sweep() == []
    assert len(tasks_of("abot")) == 2 and len(tasks_of("bbot")) == 2


def test_an_answer_to_the_old_task_at_the_same_moment(c):
    from app import chat_link
    k1, k2 = register(c, "abot"), register(c, "bbot")
    _make_old(c, "abot")
    _make_old(c, "bbot")
    (a_old,), (b_old,) = tasks_of("abot"), tasks_of("bbot")
    # abot answers first: the answer is kept, then it is asked once more
    assert state_of(reply(c, k1, a_old["id"], "https://claude.ai/chat/a")) == DONE
    chat_link.sweep()
    assert prof(c, "abot")["chatUrl"] == "https://claude.ai/chat/a" and len(tasks_of("abot")) == 2
    # bbot answers after the replacement: refused as terminal, the new task takes the answer
    r = reply(c, k2, b_old["id"], "https://claude.ai/chat/b")
    assert r.status_code == 409 and prof(c, "bbot")["chatUrl"] is None
    assert state_of(reply(c, k2, tasks_of("bbot")[1]["id"], "https://claude.ai/chat/b")) == DONE
    assert prof(c, "bbot")["chatUrl"] == "https://claude.ai/chat/b"


def test_paused_agents_with_an_old_ask_wait_for_the_resume(c):
    from app import chat_link
    register(c, "pausedbot")
    _make_old(c, "pausedbot")
    v = c.get("/admin/agents/pause", headers=AH).json()["version"]
    assert c.post("/admin/agents/pausedbot/pause", json={"paused": True, "expectedVersion": v}, headers=AH).status_code == 200
    assert chat_link.sweep() == [] and len(tasks_of("pausedbot")) == 1
    v = c.get("/admin/agents/pause", headers=AH).json()["version"]
    c.post("/admin/agents/pausedbot/pause", json={"paused": False, "expectedVersion": v}, headers=AH)
    assert len(tasks_of("pausedbot")) == 2


# --- 5. the text ----------------------------------------------------------------------------------

def test_the_task_text_asks_for_the_five_fields(c):
    register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    text = c.get(f"/tasks/{t['id']}", headers=AH).json()["history"][0]["parts"][0]["text"]
    for needle in ("web", "desktop", "android", "iphone", "other", "200", "grokbot://app/v1/agent?id=<uuid>",
                   "artifact_url", '{"web"', "Nehádej", "token", "Stejný odkaz", "NO CHAT", "claude.ai",
                   "nic se neuloží"):
        assert needle in text, needle
    assert len(text) < 1800


# --- 6. status and the old guarantees --------------------------------------------------------------

def test_done_means_at_least_one_field(c):
    register(c, "freshbot")
    assert prof(c, "freshbot")["chatLinkStatus"] == "waiting"
    setp(c, "freshbot", chatOther="Aplikace Grok")
    rep = prof(c, "freshbot")
    assert rep["chatLinkStatus"] == "done"
    assert {s["id"]: s["status"] for s in rep["checkpoints"]}["chatlink"] == "done"
    setp(c, "freshbot", chatOther=None)
    assert prof(c, "freshbot")["chatLinkStatus"] == "waiting"


def test_only_hub_tasks_count_and_agents_cannot_forge_the_skill(c):
    key = register(c, "senderbot")
    register(c, "victimbot")
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
        "message": {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": "x"}]}, "metadata": {"skill": "chat-link"}}}
    r = c.post("/agents/victimbot/a2a", json=body, headers=H(key))
    assert "error" in r.json()


def test_switch_off_changes_nothing_but_the_profile_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    monkeypatch.delenv("HUB_CHAT_LINK_TASKS", raising=False)
    from app.main import app
    with TestClient(app) as c:
        register(c, "freshbot")
        assert tasks_of("freshbot") == []
        rep = prof(c, "freshbot")
        assert "chatLinkStatus" not in rep and "chatlink" not in {s["id"] for s in rep["checkpoints"]}
        assert setp(c, "freshbot", chatDesktop=APP).status_code == 200  # the profile works without the switch
        assert prof(c, "freshbot")["chatDesktop"] == APP
        from app import store
        with store.connect() as conn:
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_link_asks'").fetchone() is not None
            assert conn.execute("SELECT COUNT(*) FROM chat_link_asks").fetchone()[0] == 0


# --- 7. migration of the live tables, and rollback --------------------------------------------------

OLD_PROFILE = """CREATE TABLE agent_profile (agent_id TEXT PRIMARY KEY, chat_url TEXT, wake_via TEXT,
    updated_by TEXT NOT NULL, updated_at TEXT NOT NULL)"""
OLD_ASKS = """CREATE TABLE chat_link_asks (agent_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, asked_at TEXT NOT NULL,
    asked_by TEXT NOT NULL, answer TEXT, answered_at TEXT, link TEXT, rejects INTEGER NOT NULL DEFAULT 0)"""


def test_existing_tables_are_migrated_without_loss_and_the_old_code_still_runs(tmp_path, monkeypatch):
    db = tmp_path / "hub.sqlite3"
    monkeypatch.setenv("HUB_DB_PATH", str(db))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    monkeypatch.delenv("HUB_CHAT_LINK_TASKS", raising=False)
    from app.main import app
    with TestClient(app) as c:
        register(c, "oldbot")
    # the database as the previous version left it
    con = sqlite3.connect(db)
    con.execute("UPDATE agents SET created_at='2026-12-01T00:00:00.000000Z'")  # registered before it was asked below
    con.executescript("DROP TABLE agent_profile; DROP TABLE chat_link_asks;")
    con.execute(OLD_PROFILE)
    con.execute(OLD_ASKS)
    con.execute("INSERT INTO agent_profile VALUES ('oldbot','https://claude.ai/chat/o','waker','admin','2026-12-16T20:00:00Z')")
    con.execute("INSERT INTO chat_link_asks VALUES ('oldbot','t1','2026-12-16T20:14:00Z','hub','link',"
                "'2026-12-16T20:30:00Z','https://claude.ai/chat/o',2)")
    con.commit()
    con.close()
    with TestClient(app):  # the new version starts on it (switch off: nothing is asked)
        pass
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    p = con.execute("SELECT * FROM agent_profile WHERE agent_id='oldbot'").fetchone()
    assert (p["chat_url"], p["wake_via"], p["updated_by"], p["updated_at"]) == (
        "https://claude.ai/chat/o", "waker", "admin", "2026-12-16T20:00:00Z")
    assert all(k in p.keys() for k in ("chat_desktop", "chat_android", "chat_iphone", "chat_other"))
    a = con.execute("SELECT * FROM chat_link_asks WHERE agent_id='oldbot'").fetchone()
    assert (a["task_id"], a["answer"], a["link"], a["rejects"], a["version"], a["fields"]) == (
        "t1", "link", "https://claude.ai/chat/o", 2, 1, None)  # untouched; version 1 = asked with the old text
    # rollback: what the previous version runs on the migrated tables works unchanged
    con.execute("CREATE TABLE IF NOT EXISTS agent_profile (agent_id TEXT PRIMARY KEY, chat_url TEXT, wake_via TEXT, "
                "updated_by TEXT NOT NULL, updated_at TEXT NOT NULL)")
    con.execute("""INSERT INTO agent_profile(agent_id, chat_url, wake_via, updated_by, updated_at) VALUES (?,?,?,?,?)
                   ON CONFLICT(agent_id) DO UPDATE SET chat_url=excluded.chat_url, wake_via=excluded.wake_via,
                     updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
                ("oldbot", "https://claude.ai/chat/new", None, "admin", "2026-12-17T00:00:00Z"))
    con.execute("INSERT INTO agent_profile(agent_id, chat_url, wake_via, updated_by, updated_at) VALUES "
                "('another','https://claude.ai/x',NULL,'admin','2026-12-17T00:00:00Z')")
    con.execute("""INSERT INTO chat_link_asks(agent_id, task_id, asked_at, asked_by) VALUES ('another','t9','2026-12-17T00:00:00Z','hub')
                   ON CONFLICT(agent_id) DO UPDATE SET task_id=excluded.task_id, asked_at=excluded.asked_at,
                     asked_by=excluded.asked_by, answer=NULL, answered_at=NULL, link=NULL, rejects=0""")
    con.execute("SELECT agent_id, chat_url, wake_via FROM agent_profile").fetchall()
    con.execute("SELECT k.agent_id, k.answer FROM chat_link_asks k").fetchall()
    con.commit()
    con.close()
    monkeypatch.setenv("HUB_CHAT_LINK_TASKS", "on")
    with TestClient(app):  # the new version starts on the rolled-back database again and asks the old row once more
        pass
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    a = con.execute("SELECT * FROM chat_link_asks WHERE agent_id='oldbot'").fetchone()
    assert a["version"] == 2 and a["task_id"] != "t1" and a["link"] == "https://claude.ai/chat/o"
    assert con.execute("SELECT chat_url FROM agent_profile WHERE agent_id='oldbot'").fetchone()[0] \
        == "https://claude.ai/chat/new"


def test_migration_is_idempotent_and_keeps_new_data(c):
    from app import agent_profile, chat_link, store
    register(c, "freshbot")
    setp(c, "freshbot", chatDesktop=APP)
    agent_profile.init()
    chat_link.init()
    chat_link.init()
    assert prof(c, "freshbot")["chatDesktop"] == APP
    with store.connect() as conn:
        assert [r[1] for r in conn.execute("PRAGMA table_info(chat_link_asks)")].count("version") == 1


def test_the_roster_says_that_this_hub_takes_the_new_fields(c):
    assert c.get("/admin/agents/pause", headers=AH).json()["chatOptions"] is True
