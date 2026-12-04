"""Claude roles: delegation (fleetclaude acts for claude-*) and the spawner."""

import threading
import urllib.error

import pytest
from starlette.testclient import TestClient

GATEWAY = "gateway-key-0123456789-abcdefghijklmnop"
FIRE = "https://api.anthropic.com/v1/claude_code/routines/trig_01ABCDEFGHJKLMNOPQRSTUVW/fire"
TOKEN = "sk-ant-oat01-test-token-xxxxxxxxxxxxxxxx"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k, v in {
        "HUB_DB_PATH": str(tmp_path / "hub.sqlite3"),
        "HUB_GATEWAY_KEY": GATEWAY,
        "HUB_APPROVER_AGENTS": "marek",
        "HUB_KNOWN_AGENTS": "fleetclaude:claude, claude-ragw:claude, grokkapitan:grok, grokragloader:grok, grokhf:grok",
        "HUB_AGENT_NAMES": "claude-ragw=Claude RAG worker",
        "HUB_AGENT_DELEGATES": "fleetclaude=claude-*",
        "HUB_SPAWN_ENABLED": "true",
        "HUB_SPAWN_ROUTES": f"claude-ragw={FIRE}",
        "HUB_SPAWN_TOKEN_CLAUDE_RAGW": TOKEN,
        "HUB_SPAWN_AGENTS": "claude-ragw=grokkapitan,grokragloader",
        "HUB_SPAWN_MAX_PER_HOUR": "6",
        "HUB_SPAWN_MAX_PER_DAY": "30",
    }.items():
        monkeypatch.setenv(k, v)
    return monkeypatch


@pytest.fixture()
def fires(env):
    calls = []

    def fake(url, token, text):
        calls.append({"url": url, "token": token, "text": text})
        n = len(calls)
        return {"type": "routine_fire", "claude_code_session_id": f"session_{n:02d}",
                "claude_code_session_url": f"https://claude.ai/code/session_{n:02d}"}

    from app import spawner
    env.setattr(spawner, "_post_fire", fake)
    return calls


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        yield client


def G(who, role=None):
    h = {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": who}
    if role:
        h["X-Act-For"] = role
    return h


def send(c, who, to, text="do it", **meta):
    msg = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": text}]}
    if meta:
        msg["metadata"] = meta
    r = c.post(f"/agents/{to}/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": msg}}, headers=G(who))
    return r.json()["result"]["task"]


def test_delegation(c, fires):
    t = send(c, "grokhf", "claude-ragw")  # grokhf may not spawn: task just waits
    assert t["metadata"]["hub"]["spawn"] == "sender_not_allowed"
    # fleetclaude sees the role inbox only when acting for the role
    assert c.get("/mailbox", headers=G("fleetclaude")).json()["inbox"] == []
    box = c.get("/mailbox", headers=G("fleetclaude", "claude-ragw")).json()["inbox"]
    assert [x["id"] for x in box] == [t["id"]]
    r = c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude", "claude-ragw"))
    assert r.json()["metadata"]["hub"]["leaseOwner"] == "claude-ragw"
    # not allowed: other agents, roles outside the pattern, unknown roles, impersonating self
    assert c.get("/mailbox", headers=G("grokhf", "claude-ragw")).status_code == 403
    assert c.get("/mailbox", headers=G("fleetclaude", "grokkapitan")).status_code == 403
    assert c.get("/mailbox", headers=G("fleetclaude", "claude-nope")).status_code == 404
    assert c.get("/mailbox", headers=G("fleetclaude", "admin")).status_code == 403
    # role cannot approve
    assert "awaitingApproval" not in c.get("/mailbox", headers=G("fleetclaude", "claude-ragw")).json()


def test_spawn_then_reuse_then_new_run(c, fires):
    t1 = send(c, "grokragloader", "claude-ragw", context_id="x")
    assert t1["metadata"]["hub"]["spawn"] == "spawned"
    assert t1["metadata"]["claudeSession"]["url"] == "https://claude.ai/code/session_01"
    assert fires[0]["url"] == FIRE and fires[0]["token"] == TOKEN
    assert fires[0]["text"] == f"role=claude-ragw task={t1['id']} context={t1['contextId']}"
    # second task while the run is starting: reuse, no second fire
    t2 = send(c, "grokkapitan", "claude-ragw")
    assert t2["metadata"]["hub"]["spawn"] == "active" and len(fires) == 1
    # the run claims t1 (lease live) -> still active
    c.post(f"/tasks/{t1['id']}/claim", headers=G("fleetclaude", "claude-ragw"))
    assert send(c, "grokkapitan", "claude-ragw")["metadata"]["hub"]["spawn"] == "active"
    # run finishes; window passes -> a new task starts a new run
    for tid in [t1["id"]]:
        c.post(f"/tasks/{tid}/events", json={"state": "TASK_STATE_COMPLETED"}, headers=G("fleetclaude", "claude-ragw"))
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")
        conn.execute("UPDATE events SET created_at='2000-01-01T00:00:00.000000Z' WHERE type='claimed'")
    t4 = send(c, "grokkapitan", "claude-ragw")
    assert t4["metadata"]["hub"]["spawn"] == "spawned" and len(fires) == 2


def test_budget(c, fires, env):
    env.setenv("HUB_SPAWN_MAX_PER_HOUR", "1")
    from app import store
    assert send(c, "grokkapitan", "claude-ragw")["metadata"]["hub"]["spawn"] == "spawned"
    with store.tx() as conn:  # make the role look idle, but the hourly count stays
        conn.execute("UPDATE spawns SET created_at=?", (store._ago(1200),))
    assert send(c, "grokkapitan", "claude-ragw")["metadata"]["hub"]["spawn"] == "budget"
    assert len(fires) == 1


def test_disabled_missing_token_and_bad_route(c, fires, env):
    env.setenv("HUB_SPAWN_ENABLED", "false")
    t = send(c, "grokkapitan", "claude-ragw")
    assert "spawn" not in t["metadata"]["hub"]
    env.setenv("HUB_SPAWN_ENABLED", "true")
    env.setenv("HUB_SPAWN_TOKEN_CLAUDE_RAGW", "")
    assert send(c, "grokkapitan", "claude-ragw")["metadata"]["hub"]["spawn"] == "no_token"
    env.setenv("HUB_SPAWN_TOKEN_CLAUDE_RAGW", TOKEN)
    env.setenv("HUB_SPAWN_ROUTES", "claude-ragw=https://evil.example/fire")
    assert "spawn" not in send(c, "grokkapitan", "claude-ragw")["metadata"]["hub"]  # no valid route
    assert fires == []


def test_fire_failure_is_recorded_and_retryable(c, env):
    from app import spawner

    def boom(url, token, text):
        raise urllib.error.HTTPError(url, 429, "rate limited", {}, None)

    env.setattr(spawner, "_post_fire", boom)
    t = send(c, "grokkapitan", "claude-ragw")
    assert t["metadata"]["hub"]["spawn"] == "failed"
    assert t["status"]["state"] == "TASK_STATE_SUBMITTED"  # task still delivered
    assert "claudeSession" not in t["metadata"]
    calls = []
    env.setattr(spawner, "_post_fire", lambda u, k, x: calls.append(1) or {"claude_code_session_url": "https://claude.ai/code/s"})
    assert send(c, "grokkapitan", "claude-ragw")["metadata"]["hub"]["spawn"] == "spawned"  # failed spawn doesn't block


def test_gated_task_spawns_only_after_approval(c, fires):
    t = send(c, "grokkapitan", "claude-ragw", text="deploy it", intent="deploy")
    assert t["status"]["state"] == "TASK_STATE_AUTH_REQUIRED"
    assert "spawn" not in t["metadata"]["hub"] and fires == []
    r = c.post(f"/tasks/{t['id']}/approval", json={"decision": "approve"}, headers=G("marek")).json()
    assert r["metadata"]["hub"]["spawn"] == "spawned" and len(fires) == 1


def test_reply_to_input_required_can_respawn(c, fires):
    from app import store
    t = send(c, "grokragloader", "claude-ragw")
    c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude", "claude-ragw"))
    c.post(f"/tasks/{t['id']}/events", json={"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "which file?"}]}},
           headers=G("fleetclaude", "claude-ragw"))
    with store.tx() as conn:  # the run ended long ago
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")
        conn.execute("UPDATE events SET created_at='2000-01-01T00:00:00.000000Z' WHERE type='claimed'")
    r = c.post(f"/tasks/{t['id']}/events", json={"message": {"parts": [{"text": "file A"}]}}, headers=G("grokragloader")).json()
    assert r["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert r["metadata"]["hub"]["spawn"] == "spawned" and len(fires) == 2


def test_concurrent_tasks_spawn_once(env, fires):
    from app import spawner, store
    from app.main import app
    import time
    slow = []

    def fake(url, token, text):
        time.sleep(0.2)
        slow.append(text)
        return {"claude_code_session_url": "https://claude.ai/code/s"}

    env.setattr(spawner, "_post_fire", fake)
    with TestClient(app):
        pass  # init db
    store.init()
    tasks = [store.create_task("grokkapitan", "claude-ragw", {"parts": [{"text": str(i)}]}) for i in range(5)]
    outcomes = []
    threads = [threading.Thread(target=lambda t=t: outcomes.append(spawner.maybe_spawn(t)[1])) for t in tasks]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert sorted(outcomes) == ["active"] * 4 + ["spawned"]
    assert len(slow) == 1


def test_fire_token_never_logged_or_returned(c, fires, caplog):
    import logging
    with caplog.at_level(logging.INFO):
        t = send(c, "grokkapitan", "claude-ragw")
        agents = c.get("/agents", headers=G("fleetclaude")).json()
    assert TOKEN not in caplog.text and TOKEN not in str(t) and TOKEN not in str(agents)
