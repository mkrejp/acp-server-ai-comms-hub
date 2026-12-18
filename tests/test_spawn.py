"""Claude roles: delegation (fleetclaude acts for claude-*) and the spawner."""

import threading
import urllib.error
from typing import Any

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


def test_officers_may_wake_every_role(c, fires, env):
    from app import spawner
    assert send(c, "grokhf", "claude-ragw")["metadata"]["hub"]["spawn"] == "sender_not_allowed"
    env.setenv("HUB_SPAWN_OFFICERS", "GrokHF, cursorofficer")
    assert send(c, "grokhf", "claude-ragw")["metadata"]["hub"]["spawn"] == "spawned" and len(fires) == 1
    assert spawner.allowed_senders("claude-ragw") == {"grokkapitan", "grokragloader", "grokhf", "cursorofficer"}
    assert spawner.allowed_senders("claude-added-later") == {"grokhf", "cursorofficer"}
    assert spawner.config_summary()["officers"] == ["cursorofficer", "grokhf"]


def test_officers_do_not_bypass_the_run_cap(c, fires, env):
    env.setenv("HUB_SPAWN_OFFICERS", "grokhf")
    env.setenv("HUB_SPAWN_MAX_PER_HOUR", "0")
    assert send(c, "grokhf", "claude-ragw")["metadata"]["hub"]["spawn"] == "budget" and fires == []


def test_officers_unset_adds_nobody_and_keeps_inheritance(env):
    from app import spawner
    env.setenv("HUB_SPAWN_AGENTS", "claude-hook=grokkapitan")
    env.setenv("HUB_SPAWN_WORKERS", "claude-hook=claude-dev")
    assert spawner.allowed_senders("claude-dev") == {"grokkapitan"}
    env.setenv("HUB_SPAWN_OFFICERS", "cursorofficer")  # an officer must not switch the inherited list off
    assert spawner.allowed_senders("claude-dev") == {"grokkapitan", "cursorofficer"}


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


def test_helm_message_opt_in_and_durable_one_attempt_budget(monkeypatch, tmp_path):
    import sqlite3
    from starlette.testclient import TestClient
    from app.main import app
    from app import store, spawner

    admin = "helm-test-admin-0123456789-abcdefghijk"
    token = "test-provider-trigger-0123456789"
    for k, v in {
        "HUB_ADMIN_KEY": admin,
        "HUB_DB_PATH": str(tmp_path / "hub.sqlite3"),
        "HUB_KNOWN_AGENTS": "claude-ragw:claude,grokdocs:grok",
        "HUB_SPAWN_ENABLED": "true",
        "HUB_SPAWN_ROUTES": "claude-ragw=https://api.anthropic.com/v1/claude_code/routines/trig_12345678/fire",
        "HUB_SPAWN_AGENTS": "claude-ragw=admin",
        "HUB_SPAWN_TOKEN_CLAUDE_RAGW": token,
        "HUB_HELM_WAKE_ENABLED": "true",
        "HUB_HELM_WAKE_ROLE": "claude-ragw",
    }.items():
        monkeypatch.setenv(k, v)

    calls = []

    def fire(url, auth, payload):
        calls.append(payload)
        assert auth == token
        assert "Private test body" not in payload and "context=" not in payload
        raise TimeoutError

    monkeypatch.setattr(spawner, "_post_fire", fire)
    auth = {"Authorization": f"Bearer {admin}"}
    with TestClient(app) as c:
        def send(role, wake, headers=auth):
            return c.post(f"/agents/{role}/a2a", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {
                    "parts": [{"text": "Private test body"}], "metadata": {
                        "skill": "helm-message", "helmWakeRequested": wake, "helmWake": {"phase": "spoof"},
                    },
                }},
            }).json()

        assert send("claude-ragw", False)["result"]["task"]["metadata"]["helmWake"]["phase"] == "queued"
        assert not calls
        assert send("grokdocs", True)["result"]["task"]["metadata"]["helmWake"]["phase"] == "no_route"
        assert not calls
        ordinary = c.post("/admin/agents", headers=auth, json={"id": "testcrew"}).json()["key"]
        assert "error" in send("claude-ragw", True, {"Authorization": "Bearer " + ordinary})
        store.set_agent_pause("claude-ragw", True, 0, "admin")
        assert send("claude-ragw", True)["result"]["task"]["metadata"]["helmWake"]["phase"] == "paused"
        assert not calls
        store.set_agent_pause("claude-ragw", False, 1, "admin")
        task = send("claude-ragw", True)["result"]["task"]
        assert task["metadata"]["helmWake"]["phase"] == "pending"
        assert calls == ["role=claude-ragw task=" + task["id"]]
        read = c.get("/tasks/" + task["id"], headers=auth).json()
        assert read["metadata"]["helmWake"]["phase"] == "unconfirmed"
        assert read["status"]["state"] == store.SUBMITTED
        assert send("claude-ragw", True)["result"]["task"]["metadata"]["helmWake"]["phase"] == "budget"
        assert len(calls) == 1
        with sqlite3.connect(tmp_path / "hub.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM spawns WHERE requested_by='system:helm-wake'").fetchone()[0] == 1


def test_helm_wake_confirms_provider_and_reply_remains_on_task(monkeypatch, tmp_path):
    from app import store, helm_wake, spawner

    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_HELM_WAKE_ENABLED", "true")
    monkeypatch.setenv("HUB_HELM_WAKE_ROLE", "claude-ragw")
    monkeypatch.setenv("HUB_SPAWN_ENABLED", "true")
    monkeypatch.setenv("HUB_SPAWN_ROUTES", "claude-ragw=https://api.anthropic.com/v1/claude_code/routines/trig_12345678/fire")
    monkeypatch.setenv("HUB_SPAWN_TOKEN_CLAUDE_RAGW", "test-provider-trigger-0123456789")
    calls = []

    def fire(*args):
        calls.append(args[2])
        return {"claude_code_session_url": "https://claude.ai/test"}

    monkeypatch.setattr(spawner, "_post_fire", fire)
    store.init()
    store.ensure_agent("claude-ragw")
    task = store.create_task("admin", "claude-ragw", {"parts": [{"text": "Question"}]},
                             skill=helm_wake.SKILL, metadata={"helmWakeRequested": True})
    _, wake = helm_wake.prepare(task)
    assert wake
    assert helm_wake.prepare(task)[1] is None
    helm_wake.send(wake)
    helm_wake.send(wake)
    assert len(calls) == 1
    received = store.get_task(task["id"], "claude-ragw")
    assert received["metadata"]["helmWake"]["phase"] == "sent"
    store.claim(task["id"], "claude-ragw", 60)
    store.post_event(task["id"], "claude-ragw", state=store.COMPLETED, message={"parts": [{"text": "Reply"}]})
    assert store.get_task(task["id"], "admin", admin=True)["history"][-1]["parts"] == [{"text": "Reply"}]


FIRE_HOOK = "https://api.anthropic.com/v1/claude_code/routines/trig_01HOOKHOOKHOOKHOOKHOOKHO/fire"
TOKEN_HOOK = "sk-ant-oat01-hook-token-xxxxxxxxxxxxxxxx"


@pytest.fixture()
def hook(env):
    env.setenv("HUB_KNOWN_AGENTS", "fleetclaude:claude, claude-ragw:claude, claude-hook:claude, grokkapitan:grok, grokragloader:grok, grokhf:grok")
    env.setenv("HUB_SPAWN_ROUTES", f"claude-ragw={FIRE}; claude-hook={FIRE_HOOK}")
    env.setenv("HUB_SPAWN_TOKEN_CLAUDE_HOOK", TOKEN_HOOK)
    env.setenv("HUB_SPAWN_AGENTS", "claude-ragw=grokkapitan,grokragloader; claude-hook=grokkapitan")
    env.setenv("HUB_SPAWN_ALIASES", "fleetclaude=claude-hook")
    return env


def test_alias_spawns_role_for_shared_identity(hook, fires, c):
    t1 = send(c, "grokkapitan", "fleetclaude")
    assert t1["metadata"]["hub"]["spawn"] == "spawned"
    assert fires[0]["url"] == FIRE_HOOK and fires[0]["token"] == TOKEN_HOOK
    assert fires[0]["text"] == f"role=claude-hook task={t1['id']} context={t1['contextId']} to=fleetclaude"
    # the role's own inbox and the aliased inbox share one run
    assert send(c, "grokkapitan", "claude-hook")["metadata"]["hub"]["spawn"] == "active"
    assert send(c, "grokkapitan", "fleetclaude")["metadata"]["hub"]["spawn"] == "active"
    assert len(fires) == 1
    # a claim on a fleetclaude task keeps the role active after the spawn window
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")
    c.post(f"/tasks/{t1['id']}/claim", headers=G("fleetclaude"))
    assert send(c, "grokkapitan", "fleetclaude")["metadata"]["hub"]["spawn"] == "active"
    # senders are the role's: grokhf may not wake it through the alias
    assert send(c, "grokhf", "fleetclaude")["metadata"]["hub"]["spawn"] == "sender_not_allowed"
    # other roles are untouched
    assert send(c, "grokragloader", "claude-ragw")["metadata"]["hub"]["spawn"] == "spawned"
    assert fires[1]["url"] == FIRE


def test_alias_needs_routed_role(hook, fires, c):
    hook.setenv("HUB_SPAWN_ALIASES", "fleetclaude=claude-nope; claude-ragw=claude-hook")
    from app import spawner
    assert spawner.aliases() == {}  # unrouted target role, and a routed role cannot be aliased away
    assert "spawn" not in send(c, "grokkapitan", "fleetclaude")["metadata"]["hub"]
    assert fires == []


def test_reply_to_input_required_wakes_while_spawn_is_recent(c: TestClient, fires: list[dict[str, Any]]) -> None:
    """Reply after INPUT_REQUIRED must fire a new run even if the last spawn/claim is seconds old.

    This is the 2026-12-14 failure: HookClaudius asked a question and the run ended; grokkapitan
    replied on the same task; the hub reported spawn=active and nobody woke.
    """
    t = send(c, "grokragloader", "claude-ragw")
    c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude", "claude-ragw"))
    c.post(
        f"/tasks/{t['id']}/events",
        json={"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "which file?"}]}},
        headers=G("fleetclaude", "claude-ragw"),
    )
    r = c.post(
        f"/tasks/{t['id']}/events",
        json={"message": {"parts": [{"text": "file A"}]}},
        headers=G("grokragloader"),
    ).json()
    assert r["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert r["metadata"]["hub"]["spawn"] == "spawned" and len(fires) == 2


def test_released_session_does_not_block_new_task(c: TestClient, fires: list[dict[str, Any]]) -> None:
    """A finished/released run must not leave the role 'active' for a later task."""
    t = send(c, "grokkapitan", "claude-ragw")
    c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude", "claude-ragw"))
    c.post(
        f"/tasks/{t['id']}/events",
        json={"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "need Marek"}]}},
        headers=G("fleetclaude", "claude-ragw"),
    )
    t2 = send(c, "grokkapitan", "claude-ragw")
    assert t2["metadata"]["hub"]["spawn"] == "spawned" and len(fires) == 2
    assert t2["id"] != t["id"]


def test_claim_ack_visible_after_lease_released(c: TestClient, fires: list[dict[str, Any]]) -> None:
    """Sender GetTask shows who claimed, when, and the session URL after the lease is gone."""
    t = send(c, "grokragloader", "claude-ragw")
    claimed = c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude", "claude-ragw")).json()
    d = claimed["metadata"]["hub"]["delivery"]
    assert d["claimedBy"] == "claude-ragw" and d["claimedAt"] and d["status"] == "claimed"
    assert d["sessionUrl"] == "https://claude.ai/code/session_01"
    c.post(
        f"/tasks/{t['id']}/events",
        json={"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "which file?"}]}},
        headers=G("fleetclaude", "claude-ragw"),
    )
    got = c.get(f"/tasks/{t['id']}", headers=G("grokragloader")).json()
    hub = got["metadata"]["hub"]
    assert hub["leaseOwner"] is None
    assert hub["delivery"]["lastClaimedBy"] == "claude-ragw"
    assert hub["delivery"]["sessionUrl"] == "https://claude.ai/code/session_01"
    assert hub["delivery"]["status"] == "claimed"


def test_unclaimed_timeout_retries_spawn(c: TestClient, fires: list[dict[str, Any]], env: Any) -> None:
    """An unclaimed fire older than HUB_SPAWN_UNCLAIMED_SECONDS must not block a retry."""
    env.setenv("HUB_SPAWN_UNCLAIMED_SECONDS", "60")
    t = send(c, "grokkapitan", "claude-ragw")
    assert t["metadata"]["hub"]["spawn"] == "spawned" and len(fires) == 1
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at=?", (store._ago(120),))
    got = c.get(f"/tasks/{t['id']}", headers=G("grokkapitan")).json()
    assert got["metadata"]["hub"]["spawn"] == "spawned" and len(fires) == 2
    t2 = send(c, "grokkapitan", "claude-ragw")
    assert t2["metadata"]["hub"]["spawn"] == "active"  # the retry just started; reuse it


def test_get_task_shows_unclaimed_status_before_retry_window(
    c: TestClient, fires: list[dict[str, Any]]
) -> None:
    """Before the unclaimed timeout, the sender sees spawned/waiting, not a silent SUBMITTED."""
    t = send(c, "grokkapitan", "claude-ragw")
    got = c.get(f"/tasks/{t['id']}", headers=G("grokkapitan")).json()
    d = got["metadata"]["hub"]["delivery"]
    assert got["metadata"]["hub"]["spawn"] == "spawned"
    assert d["status"] == "spawned" and d["claimedBy"] is None
    assert d["sessionUrl"] == "https://claude.ai/code/session_01"
    assert d["unclaimedAfterSeconds"] == 180
