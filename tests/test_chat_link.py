"""Chat-link tasks (HUB_CHAT_LINK_TASKS): one cheap task per agent asking for the link to its own chat."""
import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"
AH = {"Authorization": f"Bearer {ADMIN}"}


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


def register(c, agent_id, **kw):
    r = c.post("/admin/agents", json={"id": agent_id, "displayName": agent_id, **kw}, headers=AH)
    assert r.status_code == 200, r.text
    return r.json()["key"]


def tasks_of(agent, skill="chat-link"):
    from app import store
    with store.connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM tasks WHERE to_agent=? AND skill=? ORDER BY created_at", (agent, skill))]


def answer(c, key, task, link=None, text=None, state="TASK_STATE_COMPLETED"):
    body = {"state": state}
    if link:
        body["artifact"] = {"name": "chat", "parts": [{"url": link}]}
    if text:
        body["message"] = {"role": "ROLE_AGENT", "parts": [{"text": text}]}
    return c.post(f"/tasks/{task}/events", json=body, headers=H(key))


def profile(agent):
    from app import agent_profile
    return agent_profile.get(agent)["chatUrl"]


def test_switch_off_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    monkeypatch.delenv("HUB_CHAT_LINK_TASKS", raising=False)
    from app.main import app
    with TestClient(app) as c:
        register(c, "freshbot")
        assert tasks_of("freshbot") == []
        report = c.get("/admin/boarding/freshbot", headers=AH).json()
        assert "chatLinkStatus" not in report
        assert "chatlink" not in {s["id"] for s in report["checkpoints"]}
        assert "chatLinkStatus" not in c.get("/admin/agents/pause", headers=AH).json()["agents"][0]
        assert c.post("/admin/boarding/freshbot/chat-link", headers=AH).status_code == 409
        from app import store
        with store.connect() as conn:
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_link_asks'").fetchone() is not None


def test_new_agent_gets_one_czech_task_from_hub(c):
    register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    assert t["from_agent"] == "hub" and t["state"] == "TASK_STATE_SUBMITTED"
    body = c.get(f"/tasks/{t['id']}", headers=AH).json()
    text = body["history"][0]["parts"][0]["text"]
    for needle in ("artifact_url", "NO CHAT", "Nehádej", "token", "claude.ai"):
        assert needle in text


def test_never_a_second_automatic_task(c, env):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    from app import store
    assert store.cancel(t["id"], "admin", admin=True)["status"]["state"] == "TASK_STATE_CANCELED"
    from app import dispatch, chat_link
    dispatch.tick()
    chat_link.sweep()
    assert len(tasks_of("freshbot")) == 1
    # a restart (new lifespan on the same database) does not ask again either
    from app.main import app
    with TestClient(app):
        pass
    assert len(tasks_of("freshbot")) == 1
    # an explicit admin call asks again
    r = c.post("/admin/boarding/freshbot/chat-link", headers=AH)
    assert r.status_code == 200 and r.json()["created"] is True
    again = c.post("/admin/boarding/freshbot/chat-link", headers=AH).json()
    assert again["created"] is False and again["task"] == r.json()["task"]
    assert len(tasks_of("freshbot")) == 2 and key


def test_existing_agents_are_asked_at_startup_but_not_those_with_a_link(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    monkeypatch.delenv("HUB_CHAT_LINK_TASKS", raising=False)
    from app.main import app
    with TestClient(app) as c:
        register(c, "oldbot")
        register(c, "linked")
        c.post("/admin/boarding/linked/profile", json={"chatUrl": "https://claude.ai/chat/abc"}, headers=AH)
    monkeypatch.setenv("HUB_CHAT_LINK_TASKS", "on")
    with TestClient(app):
        assert len(tasks_of("oldbot")) == 1
        assert tasks_of("linked") == []


def test_skips_service_alias_roles_and_paused_until_resume(c, env):
    from app import store
    store.register_secretario_worker("svcworker", "Svc")
    env.setenv("HUB_SPAWN_ROUTES", "claude-hook=https://api.anthropic.com/v1/claude_code/routines/trig_abcdefgh12/fire")
    env.setenv("HUB_SPAWN_ALIASES", "fleetclaude=claude-hook")
    register(c, "fleetclaude")
    register(c, "pausedbot")
    version = c.get("/admin/agents/pause", headers=AH).json()["version"]
    # pause first, then create a second agent: it is registered while someone else is paused
    assert c.post("/admin/agents/pausedbot/pause", json={"paused": True, "expectedVersion": version},
                  headers=AH).status_code == 200
    register(c, "laterbot")
    assert tasks_of("svcworker") == [] and tasks_of("fleetclaude") == []
    assert len(tasks_of("pausedbot")) == 1  # asked before it was paused
    # an agent paused before it was ever asked waits for the resume
    from app import chat_link
    with store.tx() as conn:
        conn.execute("DELETE FROM chat_link_asks WHERE agent_id='pausedbot'")
        conn.execute("DELETE FROM tasks WHERE to_agent='pausedbot' AND skill='chat-link'")
    chat_link.sweep()
    assert tasks_of("pausedbot") == []
    version = c.get("/admin/agents/pause", headers=AH).json()["version"]
    assert c.post("/admin/agents/pausedbot/pause", json={"paused": False, "expectedVersion": version},
                  headers=AH).status_code == 200
    assert len(tasks_of("pausedbot")) == 1


def test_link_stored_only_by_the_recipient(c):
    key = register(c, "freshbot")
    other = register(c, "otherbot")
    (t,) = tasks_of("freshbot")
    link = "https://claude.ai/chat/abc123"
    # nobody else can answer it, and the admin completing it stores nothing
    assert answer(c, other, t["id"], link).status_code == 404
    assert answer(c, ADMIN, t["id"], link).status_code == 200
    assert profile("freshbot") is None and profile("otherbot") is None
    # (the admin's completion ended the task, so ask again for the real answer)
    r = c.post("/admin/boarding/freshbot/chat-link", headers=AH).json()
    # a link written in the text or under another agent's name is not read
    got = answer(c, key, r["task"], text=link)
    assert got.json()["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert profile("freshbot") is None and profile("otherbot") is None


def test_recipient_completes_with_link(c):
    key = register(c, "freshbot")
    other = register(c, "otherbot")
    (t,) = tasks_of("freshbot")
    link = "https://claude.ai/chat/abc123"
    r = answer(c, key, t["id"], link)
    assert r.status_code == 200 and r.json()["status"]["state"] == "TASK_STATE_COMPLETED"
    assert profile("freshbot") == link and profile("otherbot") is None
    from app import agent_profile, store
    with store.connect() as conn:
        row = conn.execute("SELECT updated_by, updated_at FROM agent_profile WHERE agent_id='freshbot'").fetchone()
    assert row["updated_by"] == "freshbot" and row["updated_at"]
    st = c.get("/admin/boarding/freshbot", headers=AH).json()
    assert st["chatUrl"] == link and st["chatLinkStatus"] == "done"
    assert {s["id"]: s["status"] for s in st["checkpoints"]}["chatlink"] == "done"
    assert other


def test_no_chat_by_text_or_rejection(c):
    k1, k2 = register(c, "botone"), register(c, "bottwo")
    (t1,), (t2,) = tasks_of("botone"), tasks_of("bottwo")
    assert answer(c, k1, t1["id"], text="NO CHAT: jen API").status_code == 200
    assert answer(c, k2, t2["id"], state="TASK_STATE_REJECTED").status_code == 200
    for agent in ("botone", "bottwo"):
        rep = c.get(f"/admin/boarding/{agent}", headers=AH).json()
        assert rep["chatLinkStatus"] == "noChat" and rep["chatUrl"] is None
        assert {s["id"]: s["status"] for s in rep["checkpoints"]}["chatlink"] == "na"
        from app import chat_link
        chat_link.sweep()
        assert len(tasks_of(agent)) == 1  # a recorded "no chat" is never asked again


@pytest.mark.parametrize("bad", [
    "http://claude.ai/chat/1",
    "https://evil.com/chat/1",
    "https://claude.ai.evil.com/chat/1",
    "https://evilclaude.ai/chat/1",
    "https://claude.ai@evil.com/chat/1",
    "https://user:pw@claude.ai/chat/1",
    "https://claude.ai:8443/chat/1",
    "https://claude.ai./chat/1",
    "https://clаude.ai/chat/1",
    "https://claude.ai/login?redirect=https://evil.com",
    "https://claude.ai/login?next=%2F%2Fevil.com",
    "https://claude.ai/chat/1?foo=https://evil.com",
    "https://claude.ai/chat/1?token=abc",
    "https://claude.ai/chat/1#access_token=abc",
    "https://claude.ai\\@evil.com/chat/1",
    "https://claude.ai/chat/1 x",
    "https://127.0.0.1/chat",
    "https://claude.ai%2eevil.com/chat",
])
def test_bad_links_are_not_stored(c, bad):
    from app import chat_link
    with pytest.raises(ValueError):
        chat_link.check_link(bad)


def test_good_links():
    from app import chat_link
    for ok in ("https://claude.ai/chat/abc", "https://www.chatgpt.com/g/x", "https://gemini.google.com/app/1",
               "https://claude.ai:443/chat/1", "https://cursor.com/agents/bc-1", "https://grok.com/c/1?rid=7"):
        assert chat_link.check_link(ok) == ok


def test_host_list_can_be_replaced(env):
    from app import chat_link
    env.setenv("HUB_CHAT_LINK_HOSTS", "example.org, bad host")
    assert chat_link.check_link("https://app.example.org/x")
    with pytest.raises(ValueError):
        chat_link.check_link("https://claude.ai/chat/1")


def test_bad_link_is_explained_on_the_task_and_ends_after_three(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    r = answer(c, key, t["id"], "https://evil.com/x")
    assert r.status_code == 200 and r.json()["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert profile("freshbot") is None
    task = c.get(f"/tasks/{t['id']}", headers=AH).json()
    assert "Odkaz nebyl uložen" in task["history"][-1]["parts"][0]["text"] and not task.get("artifacts")
    # no artifact, or two answers at once, are refused too
    assert answer(c, key, t["id"]).json()["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    r = answer(c, key, t["id"], "https://evil.com/y")
    assert r.json()["status"]["state"] == "TASK_STATE_FAILED"
    assert profile("freshbot") is None
    from app import dispatch
    assert dispatch.due()["agents"] == []


def test_corrected_link_after_a_refusal_is_stored(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    answer(c, key, t["id"], "https://evil.com/x")
    r = answer(c, key, t["id"], "https://claude.ai/chat/good")
    assert r.json()["status"]["state"] == "TASK_STATE_COMPLETED"
    assert profile("freshbot") == "https://claude.ai/chat/good"


def test_agent_never_overwrites_an_admin_link(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    c.post("/admin/boarding/freshbot/profile", json={"chatUrl": "https://claude.ai/chat/admin"}, headers=AH)
    r = answer(c, key, t["id"], "https://claude.ai/chat/agent")
    assert r.status_code == 200
    assert profile("freshbot") == "https://claude.ai/chat/admin"
    task = c.get(f"/tasks/{t['id']}", headers=AH).json()
    assert any("adminem" in m["parts"][0].get("text", "") for m in task["history"])
    # explicit re-asking is refused while a link is set
    assert c.post("/admin/boarding/freshbot/chat-link", headers=AH).status_code == 409


def test_admin_set_wake_via_keeps_agent_link_and_vice_versa(c):
    key = register(c, "freshbot")
    register(c, "waker")
    c.post("/admin/boarding/freshbot/profile", json={"wakeVia": "waker"}, headers=AH)
    (t,) = tasks_of("freshbot")
    answer(c, key, t["id"], "https://claude.ai/chat/me")
    from app import agent_profile
    assert agent_profile.get("freshbot") == {"chatUrl": "https://claude.ai/chat/me", "wakeVia": "waker"}


def test_task_wakes_nobody_and_counts_for_nothing(c, env):
    from app import autopause, dispatch, standins, store
    env.setenv("HUB_DISPATCH_ENABLED", "true")
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    # dispatcher: not due, no status entry
    assert dispatch.due()["agents"] == []
    assert dispatch.status()["agents"] == []
    with store.connect() as conn:
        assert dispatch._candidates(conn, store.now()) == []
    # auto-pause evidence: not a waiting task
    from datetime import datetime, timezone
    with store.connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM tasks WHERE to_agent='freshbot' AND state=? AND gate IS NULL "
                         "AND COALESCE(skill,'')!='chat-link'", (store.SUBMITTED,)).fetchone()[0]
    assert n == 0
    # stand-ins never move it, even when the agent is paused and a stand-in is configured
    env.setenv("HUB_STANDINS", "freshbot=waker")
    register(c, "waker")
    version = c.get("/admin/agents/pause", headers=AH).json()["version"]
    c.post("/admin/agents/freshbot/pause", json={"paused": True, "expectedVersion": version}, headers=AH)
    assert standins.sweep(dry_run=False) == []
    assert tasks_of("freshbot")[0]["to_agent"] == "freshbot"
    # a GetTask or an answer attempt starts no run (spawn/Helm wake are skipped for the skill)
    from app import main
    env.setattr(main, "_wake_task", lambda task: (_ for _ in ()).throw(AssertionError("woke")))
    assert c.get(f"/tasks/{t['id']}", headers=AH).status_code == 200
    assert key


def test_autopause_does_not_count_the_task(c, env):
    from app import autopause, store
    from datetime import datetime, timezone
    register(c, "freshbot")
    with store.connect() as conn:
        conn.execute("INSERT INTO dispatch_wakes(agent_id, result, created_at) VALUES ('freshbot','woke',?)",
                     ("2000-01-01T00:00:00.000000Z",))
        conn.commit()
        rows = autopause.evaluate(conn, datetime.now(timezone.utc),
                                  {"effective": "on", "agents": ["freshbot"], "wakes": 1, "minutes": 1},
                                  store._read_pace(conn), {"agents": {}, "clean": {}})
    assert rows and all(r["waitingTasks"] == 0 and not r["silent"] for r in rows)


def test_stop_and_stand_by_still_create_tasks(c, env):
    from app import chat_link
    env.setenv("HUB_DISPATCH_ENABLED", "true")
    r = c.post("/admin/pace", json={"pace": "stop"}, headers=AH)
    assert r.status_code == 200
    register(c, "freshbot")
    assert len(tasks_of("freshbot")) == 1
    from app import dispatch
    assert dispatch.due()["agents"] == []
    assert r is not None and chat_link.enabled()


def test_boarding_item_is_not_blocking(c):
    register(c, "freshbot")
    rep = c.get("/admin/boarding/freshbot", headers=AH).json()
    step = next(s for s in rep["checkpoints"] if s["id"] == "chatlink")
    assert step["status"] == "pending" and rep["chatLinkStatus"] == "waiting"
    from app import boarding
    assert "chatlink" not in boarding.CORE
    v = c.get("/admin/boarding/verify?agents=freshbot", headers=AH)
    assert v.status_code == 200
    assert any(x["id"] == "chatlink" for x in v.json()["agents"][0]["checks"])
    listing = c.get("/admin/boarding", headers=AH).json()
    assert all("chatLinkStatus" in a for a in listing["agents"])
    pause = c.get("/admin/agents/pause", headers=AH).json()
    assert any(a.get("chatLinkStatus") == "waiting" for a in pause["agents"])


# --- review round: forged skill, url + text parts, damaged counters, deleted agents -----------------------

def _send(c, key, target, skill, **meta):
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
        "message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": "hi"}]},
        "metadata": {"skill": skill, **meta}}}
    return c.post(f"/agents/{target}/a2a", json=body, headers=H(key))


@pytest.mark.parametrize("skill", ["chat-link", "Chat-Link", " chat-link "])
def test_an_agent_cannot_create_a_chat_link_task(c, skill):
    sender = register(c, "senderbot")
    register(c, "victimbot")
    r = _send(c, sender, "victimbot", skill)
    assert "error" in r.json() or r.status_code >= 400
    assert [t for t in tasks_of("victimbot", skill) if t["from_agent"] == "senderbot"] == []
    admin = _send(c, ADMIN, "victimbot", skill)
    assert "error" in admin.json() or admin.status_code >= 400
    from app import store
    with pytest.raises(store.HubError):
        store.create_task("senderbot", "victimbot", {"parts": [{"text": "x"}]}, skill="chat-link")
    # REST create path too
    rest = c.post("/agents/victimbot/tasks", json={"message": {"parts": [{"text": "x"}]},
                                                    "metadata": {"skill": skill}}, headers=H(sender))
    assert rest.status_code >= 400 or "error" in rest.json()


def test_a_forged_row_is_ordinary_work_everywhere(c, env):
    """If a chat-link task not from the hub ever existed, nothing treats it as the cheap system task."""
    from app import dispatch, standins, store, chat_link
    env.setenv("HUB_DISPATCH_ENABLED", "true")
    register(c, "senderbot")
    key = register(c, "victimbot")
    (real,) = tasks_of("victimbot")
    with store.tx() as conn:
        conn.execute("DELETE FROM tasks WHERE id=?", (real["id"],))
        conn.execute("""INSERT INTO tasks(id, context_id, from_agent, to_agent, skill, state, gate, metadata_json,
                        created_at, updated_at) VALUES ('forged','x','senderbot','victimbot','chat-link',?,NULL,'{}',?,?)""",
                     (store.SUBMITTED, store.now(), store.now()))
        conn.execute("DELETE FROM chat_link_asks WHERE agent_id='victimbot'")
    with store.connect() as conn:
        assert [r["id"] for r in dispatch._candidates(conn, store.now())] == ["forged"]
        assert dispatch.status()["agents"][0]["agent"] == "victimbot"
        assert chat_link.is_system("chat-link", "senderbot") is False
    # answering it never stores a link
    r = answer(c, key, "forged", "https://claude.ai/chat/x")
    assert r.status_code == 200 and profile("victimbot") is None


def test_forged_task_counts_for_auto_pause_and_stand_ins(c, env):
    from app import store, standins
    register(c, "senderbot")
    register(c, "victimbot")
    with store.tx() as conn:
        conn.execute("""INSERT INTO tasks(id, context_id, from_agent, to_agent, skill, state, gate, metadata_json,
                        created_at, updated_at) VALUES ('forged','x','senderbot','victimbot','chat-link',?,NULL,'{}',?,?)""",
                     (store.SUBMITTED, store.now(), store.now()))
        t = conn.execute("SELECT * FROM tasks WHERE id='forged'").fetchone()
        assert standins._movable(conn, t, store.now()) is True
        real = conn.execute("SELECT * FROM tasks WHERE to_agent='victimbot' AND from_agent='hub'").fetchone()
        assert standins._movable(conn, real, store.now()) is False


def test_link_with_text_parts_is_accepted_and_two_urls_are_not(c):
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    two = c.post(f"/tasks/{t['id']}/events", headers=H(key), json={"state": "TASK_STATE_COMPLETED", "artifact": {
        "parts": [{"url": "https://claude.ai/chat/a"}, {"url": "https://claude.ai/chat/b"}]}})
    assert two.json()["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and profile("freshbot") is None
    odd = c.post(f"/tasks/{t['id']}/events", headers=H(key), json={"state": "TASK_STATE_COMPLETED", "artifact": {
        "parts": [{"url": "https://claude.ai/chat/a", "text": "x"}]}})
    assert odd.json()["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    ok = c.post(f"/tasks/{t['id']}/events", headers=H(key), json={"state": "TASK_STATE_COMPLETED", "artifact": {
        "parts": [{"text": "můj chat"}, {"url": "https://claude.ai/chat/a"}]}})
    assert ok.json()["status"]["state"] == "TASK_STATE_COMPLETED"
    assert profile("freshbot") == "https://claude.ai/chat/a"


def test_a_damaged_reject_counter_is_zero_not_a_500(c):
    from app import store
    key = register(c, "freshbot")
    (t,) = tasks_of("freshbot")
    with store.tx() as conn:
        conn.execute("UPDATE chat_link_asks SET rejects='garbage' WHERE agent_id='freshbot'")
    r = answer(c, key, t["id"], "https://evil.com/x")
    assert r.status_code == 200 and r.json()["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert answer(c, key, t["id"], "https://evil.com/y").status_code == 200  # counted from 1, no 500


def test_an_agent_deleted_and_registered_again_is_asked_once_more(c):
    from app import chat_link, store
    register(c, "freshbot")
    (old,) = tasks_of("freshbot")
    with store.tx() as conn:  # no delete path exists in the hub; this is what a manual delete leaves behind
        conn.execute("DELETE FROM tasks WHERE to_agent='freshbot'")
        conn.execute("DELETE FROM agent_keys WHERE agent_id='freshbot'")
        conn.execute("DELETE FROM agents WHERE id='freshbot'")
    assert c.get("/admin/boarding", headers=AH).status_code == 200
    register(c, "freshbot")
    (new,) = tasks_of("freshbot")
    assert new["id"] != old["id"]
    chat_link.sweep()
    assert len(tasks_of("freshbot")) == 1  # and only once


def test_a_registration_time_ahead_of_the_clock_is_not_asked_on_every_tick(c, env):
    from app import chat_link, store
    env.setenv("HUB_CHAT_LINK_TASKS", "off")
    register(c, "freshbot")
    with store.tx() as conn:
        conn.execute("UPDATE agents SET created_at='2099-01-01T00:00:00.000000Z' WHERE id='freshbot'")
    env.setenv("HUB_CHAT_LINK_TASKS", "on")
    for _ in range(5):
        chat_link.sweep()
    assert len(tasks_of("freshbot")) == 1
