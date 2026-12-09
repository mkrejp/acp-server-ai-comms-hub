import os

import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://hub.example")
    from app.main import app

    with TestClient(app) as c:
        yield c


def H(key):
    return {"Authorization": f"Bearer {key}"}


def make_agent(c, agent_id, scopes=None, **kw):
    body = {"id": agent_id, "displayName": agent_id, **kw}
    if scopes:
        body["scopes"] = scopes
    r = c.post("/admin/agents", json=body, headers=H(ADMIN))
    assert r.status_code == 200, r.text
    return r.json()["key"]


def rpc(c, key, method, params, path="/agents/grok/a2a"):
    r = c.post(path, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers=H(key))
    assert r.status_code == 200, r.text
    return r.json()


def msg(text, **extra):
    return {"messageId": "m-" + text[:8], "role": "ROLE_USER", "parts": [{"text": text}], **extra}


@pytest.fixture()
def fleet(client):
    claude = make_agent(client, "claude", kind="claude")
    grok = make_agent(client, "grok", kind="grok", skills=[{"id": "code", "name": "Write code"}])
    other = make_agent(client, "cursor", kind="cursor")
    marek = make_agent(client, "marek", kind="human", scopes=["tasks:send", "tasks:receive", "agents:read", "approvals:decide"])
    return {"claude": claude, "grok": grok, "cursor": other, "marek": marek}


def test_health_and_cards(client, fleet):
    assert client.get("/healthz").json()["ok"] is True
    hub = client.get("/.well-known/agent-card.json").json()
    assert hub["supportedInterfaces"][0]["url"] == "https://hub.example/a2a"
    card = client.get("/agents/grok/.well-known/agent-card.json").json()
    assert card["supportedInterfaces"][0]["url"] == "https://hub.example/agents/grok/a2a"
    assert card["skills"][0]["id"] == "code"
    assert client.get("/agents/nope/.well-known/agent-card.json").status_code == 404


def test_auth_required(client, fleet):
    assert client.get("/mailbox").status_code == 401
    assert client.get("/mailbox", headers=H("bad")).status_code == 401
    assert client.post("/admin/agents", json={"id": "x"}, headers=H(fleet["claude"])).status_code == 403


def test_secretario_can_only_register_and_pause_pilot(client, monkeypatch):
    from app import store

    key = "test-dedicated-secretario-acp-worker-key"
    url = "/internal/v1/secretario/openrouterworker"
    assert client.put(url, headers=H(key)).status_code == 404
    monkeypatch.setenv("HUB_SECRETARIO_REGISTRAR_HASH", store.hash_key(key))
    assert client.put(url, headers=H(ADMIN)).status_code == 401
    assert client.put(url, headers=H(key), json={"issueKey": True}).status_code == 400
    assert client.post("/admin/agents", headers=H(key), json={"id": "anything"}).status_code == 401
    assert client.get("/mailbox", headers=H(key)).status_code == 401
    assert client.put("/internal/v1/secretario/anotherworker", headers=H(key)).status_code == 404
    assert client.put(url, headers=H(key)).status_code == 204
    assert client.put(url, headers=H(key)).status_code == 204
    assert store.get_agent("openrouterworker")["kind"] == "service"
    assert client.delete(url, headers=H(key)).status_code == 204
    assert client.delete(url, headers=H(key)).status_code == 204
    assert client.put(url, headers=H(key)).status_code == 204
    assert "openrouterworker" in store.get_pace()["levers"]["pausedAgents"]


def test_full_roundtrip(client, fleet):
    out = rpc(client, fleet["claude"], "SendMessage", {"message": msg("please refactor mobile-api")})
    task = out["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_SUBMITTED"
    tid = task["id"]

    inbox = client.get("/mailbox", headers=H(fleet["grok"])).json()["inbox"]
    assert [t["id"] for t in inbox] == [tid]
    # Not visible to an uninvolved agent
    r = rpc(client, fleet["cursor"], "GetTask", {"id": tid})
    assert r["error"]["code"] == -32001

    r = client.post(f"/tasks/{tid}/claim", json={}, headers=H(fleet["grok"]))
    assert r.json()["status"]["state"] == "TASK_STATE_WORKING"
    assert client.get("/mailbox", headers=H(fleet["grok"])).json()["inbox"] == []
    # Requester cannot claim
    assert client.post(f"/tasks/{tid}/claim", headers=H(fleet["claude"])).status_code == 403

    r = client.post(
        f"/tasks/{tid}/events",
        json={"state": "TASK_STATE_INPUT_REQUIRED", "message": msg("which module first?")},
        headers=H(fleet["grok"]),
    )
    assert r.json()["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    needs = client.get("/mailbox", headers=H(fleet["claude"])).json()["needsInput"]
    assert [t["id"] for t in needs] == [tid]

    # Claude answers via SendMessage with taskId -> back to Grok's inbox
    r = rpc(client, fleet["claude"], "SendMessage", {"message": msg("start with auth", taskId=tid)})
    assert r["result"]["task"]["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert [t["id"] for t in client.get("/mailbox", headers=H(fleet["grok"])).json()["inbox"]] == [tid]

    client.post(f"/tasks/{tid}/claim", headers=H(fleet["grok"]))
    r = client.post(
        f"/tasks/{tid}/events",
        json={
            "state": "TASK_STATE_COMPLETED",
            "artifact": {"name": "pr", "parts": [{"url": "https://github.com/x/y/pull/1"}]},
        },
        headers=H(fleet["grok"]),
    )
    done = r.json()
    assert done["status"]["state"] == "TASK_STATE_COMPLETED"
    assert done["artifacts"][0]["name"] == "pr"
    roles = [m["role"] for m in done["history"]]
    assert roles == ["ROLE_USER", "ROLE_AGENT", "ROLE_USER"]

    lst = rpc(client, fleet["claude"], "ListTasks", {}, path="/a2a")["result"]
    assert lst["totalSize"] == 1
    # terminal tasks cannot be changed
    assert client.post(f"/tasks/{tid}/events", json={"message": msg("x")}, headers=H(fleet["grok"])).status_code == 409


def test_legacy_method_names(client, fleet):
    r = rpc(client, fleet["claude"], "message/send", {"message": msg("hello")})
    assert r["result"]["kind"] == "task"
    r2 = rpc(client, fleet["claude"], "tasks/get", {"id": r["result"]["id"]})
    assert r2["result"]["id"] == r["result"]["id"]
    assert rpc(client, fleet["claude"], "message/stream", {})["error"]["code"] == -32004


def test_hub_router_target(client, fleet):
    r = rpc(client, fleet["grok"], "SendMessage", {"message": msg("ping", metadata={"target": "claude"})}, path="/a2a")
    assert r["result"]["task"]["metadata"]["hub"]["to"] == "claude"
    r = rpc(client, fleet["grok"], "SendMessage", {"message": msg("ping")}, path="/a2a")
    assert r["error"]["code"] == -32602


def test_deploy_gate(client, fleet):
    r = rpc(client, fleet["claude"], "SendMessage", {"message": msg("ship it"), "metadata": {"skill": "deploy"}})
    task = r["result"]["task"]
    tid = task["id"]
    assert task["status"]["state"] == "TASK_STATE_AUTH_REQUIRED"
    assert task["metadata"]["hub"]["gate"] == "deploy"
    assert client.get("/mailbox", headers=H(fleet["grok"])).json()["inbox"] == []
    assert client.post(f"/tasks/{tid}/claim", headers=H(fleet["grok"])).status_code == 409
    # agents cannot approve
    assert client.post(f"/tasks/{tid}/approval", json={"decision": "approve"}, headers=H(fleet["grok"])).status_code == 403
    pending = client.get("/mailbox", headers=H(fleet["marek"])).json()["awaitingApproval"]
    assert [t["id"] for t in pending] == [tid]
    r = client.post(f"/tasks/{tid}/approval", json={"decision": "approve", "reason": "ok"}, headers=H(fleet["marek"]))
    assert r.json()["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert [t["id"] for t in client.get("/mailbox", headers=H(fleet["grok"])).json()["inbox"]] == [tid]


def test_worker_requests_merge_gate_then_rejected(client, fleet):
    tid = rpc(client, fleet["claude"], "SendMessage", {"message": msg("fix bug")})["result"]["task"]["id"]
    client.post(f"/tasks/{tid}/claim", headers=H(fleet["grok"]))
    r = client.post(f"/tasks/{tid}/events", json={"state": "TASK_STATE_AUTH_REQUIRED"}, headers=H(fleet["grok"]))
    assert r.status_code == 400  # gate required
    r = client.post(
        f"/tasks/{tid}/events", json={"state": "TASK_STATE_AUTH_REQUIRED", "gate": "merge"}, headers=H(fleet["grok"])
    )
    assert r.json()["metadata"]["hub"]["gate"] == "merge"
    r = client.post(f"/tasks/{tid}/events", json={"state": "TASK_STATE_COMPLETED"}, headers=H(fleet["grok"]))
    assert r.status_code == 409
    r = client.post(f"/tasks/{tid}/approval", json={"decision": "reject"}, headers=H(fleet["marek"]))
    assert r.json()["status"]["state"] == "TASK_STATE_REJECTED"


def test_secret_redaction(client, fleet):
    token = "ghp_" + "a" * 36
    r = rpc(client, fleet["claude"], "SendMessage", {"message": msg(f"use token {token} please")})
    task = r["result"]["task"]
    assert token not in str(task)
    assert "[REDACTED by acp-hub]" in task["history"][0]["parts"][0]["text"]
    assert task["status"]["state"] == "TASK_STATE_AUTH_REQUIRED"
    assert task["metadata"]["hub"]["gate"] == "secret"


def test_cancel_and_revoke(client, fleet):
    tid = rpc(client, fleet["claude"], "SendMessage", {"message": msg("do x")})["result"]["task"]["id"]
    assert rpc(client, fleet["grok"], "CancelTask", {"id": tid})["error"]["data"]["reason"] == "FORBIDDEN"
    assert rpc(client, fleet["claude"], "CancelTask", {"id": tid})["result"]["status"]["state"] == "TASK_STATE_CANCELED"
    assert rpc(client, fleet["claude"], "CancelTask", {"id": tid})["error"]["code"] == -32002
    assert client.post("/admin/agents/claude/revoke", headers=H(ADMIN)).json()["revoked"] == 1
    assert client.get("/mailbox", headers=H(fleet["claude"])).status_code == 401


def test_expired_lease_returns_to_inbox(client, fleet, monkeypatch):
    from app import store

    tid = rpc(client, fleet["claude"], "SendMessage", {"message": msg("slow job")})["result"]["task"]["id"]
    client.post(f"/tasks/{tid}/claim", headers=H(fleet["grok"]))
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET lease_until='2000-01-01T00:00:00.000000Z' WHERE id=?", (tid,))
    assert [t["id"] for t in client.get("/mailbox", headers=H(fleet["grok"])).json()["inbox"]] == [tid]


def test_unknown_target(client, fleet):
    r = rpc(client, fleet["claude"], "SendMessage", {"message": msg("hi"), "metadata": {"target": "ghost"}}, path="/a2a")
    assert r["error"]["data"]["reason"] == "AGENT_NOT_FOUND"


@pytest.mark.parametrize("bad", ["", "short", "${{secret(48)}}", "x" * 31])
def test_weak_admin_key_disabled(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", bad)
    from app.main import app

    with TestClient(app) as c:
        r = c.post("/admin/agents", json={"id": "x"}, headers=H(bad or "none"))
        assert r.status_code == 401


GATEWAY = "gateway-key-0123456789-abcdefghijklmnop"


def test_gateway_act_as(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("HUB_APPROVER_AGENTS", "marek")
    from app.main import app

    def G(who, kind=None):
        h = {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": who}
        if kind:
            h["X-Agent-Kind"] = kind
        return h

    with TestClient(app) as c:
        # no X-Act-As, bad id, or impersonating admin -> 401
        assert c.get("/mailbox", headers={"Authorization": f"Bearer {GATEWAY}"}).status_code == 401
        assert c.get("/mailbox", headers=G("bad id!")).status_code == 401
        assert c.get("/mailbox", headers=G("admin")).status_code == 401
        # first call auto-registers
        assert c.get("/mailbox", headers=G("fleetgrok", "grok")).status_code == 200
        agents = {a["id"]: a for a in c.get("/agents", headers=G("fleetclaude", "claude")).json()["agents"]}
        assert agents["fleetgrok"]["kind"] == "grok" and "fleetclaude" in agents
        # task between gateway identities
        r = c.post(
            "/agents/fleetgrok/a2a",
            json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                  "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "hi"}],
                                         "metadata": {"intent": "deploy"}}}},
            headers=G("fleetclaude"),
        ).json()
        tid = r["result"]["task"]["id"]
        assert r["result"]["task"]["metadata"]["hub"]["from"] == "fleetclaude"
        # only configured approvers may decide; admin routes stay closed
        assert c.post(f"/tasks/{tid}/approval", json={"decision": "approve"}, headers=G("fleetgrok")).status_code == 403
        assert c.post(f"/tasks/{tid}/approval", json={"decision": "approve"}, headers=G("marek")).status_code == 200
        assert c.post("/admin/agents", json={"id": "x"}, headers=G("fleetclaude")).status_code == 403
        # a wrong key is not the gateway key
        assert c.get("/mailbox", headers={"Authorization": "Bearer nope", "X-Act-As": "fleetgrok"}).status_code == 401


def test_known_agents_seeded_before_first_call(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("HUB_KNOWN_AGENTS", "FleetClaude:claude, fleetgrok:grok cursor1 admin bad!id")
    from app.main import app

    G = {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "fleetgrok"}
    send = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "ping"}]}}}
    with TestClient(app) as c:
        agents = {a["id"]: a for a in c.get("/agents", headers=G).json()["agents"]}
        # roster seeded (lower-cased, default kind), invalid and reserved ids skipped
        assert set(agents) == {"fleetclaude", "fleetgrok", "cursor1", "bookieaccountantcodexgpt"}
        assert agents["bookieaccountantcodexgpt"]["displayName"] == "BookieAccountantCodexGPT"
        assert agents["bookieaccountantcodexgpt"]["lastSeenAt"] is None
        bookie = {**G, "X-Act-For": "bookieaccountantcodexgpt"}
        assert c.get("/mailbox", headers=bookie).status_code == 403
        codex_bookie = {**bookie, "X-Act-As": "codex"}
        result = c.get("/mailbox", headers=codex_bookie)
        assert result.status_code == 200
        assert result.json()["pausePolicy"]["agent"] == "bookieaccountantcodexgpt"
        assert agents["fleetclaude"]["kind"] == "claude" and agents["cursor1"]["kind"] == "agent"
        assert agents["fleetclaude"]["lastSeenAt"] is None
        # fleetclaude has never called in, but a task to it is accepted and waits in its inbox
        r = c.post("/agents/fleetclaude/a2a", json=send, headers=G).json()
        tid = r["result"]["task"]["id"]
        inbox = c.get("/mailbox", headers={**G, "X-Act-As": "fleetclaude"}).json()["inbox"]
        assert [t["id"] for t in inbox] == [tid]
        # an unknown agent still 404s, and the error names the known ones
        r = c.post("/agents/ghost/a2a", json=send, headers=G)
        assert r.status_code == 404 and "fleetclaude" in r.json()["error"]["message"]

    # restart with the same roster: nothing duplicated, existing agents kept
    with TestClient(app) as c:
        assert {"fleetclaude", "fleetgrok", "cursor1", "bookieaccountantcodexgpt", "codex"} == {
            row["id"] for row in c.get("/agents", headers=G).json()["agents"]
        }


def test_agent_display_names(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("HUB_KNOWN_AGENTS", "fleetclaude:claude, grokkapitan:grok, grokbuildreports:grok")
    monkeypatch.setenv(
        "HUB_AGENT_NAMES",
        "GrokKapitan=KapitánVšíInteligence;\ngrokbuildreports = Build  Reporty ; grokucetni=Účetní_Přehled;"
        " admin=Boss; bad id!=X; nonamehere; grokempty=",
    )
    from app.main import app

    def G(who):
        return {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": who}

    with TestClient(app) as c:
        agents = {a["id"]: a for a in c.get("/agents", headers=G("fleetclaude")).json()["agents"]}
        assert agents["grokkapitan"]["displayName"] == "KapitánVšíInteligence"
        assert agents["grokkapitan"]["kind"] == "grok"  # kind from HUB_KNOWN_AGENTS kept
        assert agents["grokbuildreports"]["displayName"] == "Build Reporty"  # whitespace collapsed
        assert agents["grokucetni"]["displayName"] == "Účetní_Přehled"  # created from names alone
        assert agents["grokucetni"]["kind"] == "agent"
        assert "admin" not in agents and "grokempty" not in agents
        assert agents["fleetclaude"]["displayName"] == "fleetclaude"  # unnamed agents keep their id
        card = c.get("/agents/grokkapitan/.well-known/agent-card.json").json()
        assert card["name"] == "KapitánVšíInteligence"
        r = c.post(
            "/agents/grokkapitan/a2a",
            json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                  "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "hi"}]}}},
            headers=G("fleetclaude"),
        ).json()
        hub = r["result"]["task"]["metadata"]["hub"]
        assert (hub["to"], hub["toName"], hub["fromName"]) == ("grokkapitan", "KapitánVšíInteligence", "fleetclaude")
        # the gateway acting as a named agent does not rename it
        c.get("/mailbox", headers=G("grokkapitan"))
        agents = {a["id"]: a for a in c.get("/agents", headers=G("fleetclaude")).json()["agents"]}
        assert agents["grokkapitan"]["displayName"] == "KapitánVšíInteligence"


def test_secret_assignment_must_be_on_one_line():
    from app import gates
    _, found = gates.redact_message({"parts": [{"text": "Please send one task with your own token:\n\na2a_send(to=x)"}]})
    assert found is False
    m, found = gates.redact_message({"parts": [{"text": "config token: abcdefgh12345678"}]})
    assert found is True and "abcdefgh12345678" not in m["parts"][0]["text"]
    _, found = gates.redact_message({"parts": [{"text": "password = 'hunter2hunter2'"}]})
    assert found is True


def test_log_lines_carry_message():
    import io
    import json as _j
    from app.main import _log, log
    buf = io.StringIO()
    old = log.handlers[0].setStream(buf)
    try:
        _log("task.created", task="t1", frm="a", gate=None)
    finally:
        log.handlers[0].setStream(old)
    d = _j.loads(buf.getvalue().strip().splitlines()[-1])
    assert d["message"] == "task.created task=t1 frm=a" and d["event"] == "task.created"
