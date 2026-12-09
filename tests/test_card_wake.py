import json
from types import SimpleNamespace
from unittest.mock import patch

from app import card_wake, store
from test_hub import ADMIN, H, client, make_agent


def configure(monkeypatch, agent):
    monkeypatch.setenv("HUB_CARD_WAKE_ENABLED", "true")
    monkeypatch.setenv("HUB_CARD_WAKE_ALLOWED_HOSTS", "routine.example.com")
    monkeypatch.setenv("HUB_CARD_WAKE_ROUTES", json.dumps({
        agent: {"type":"webhook", "url":"https://routine.example.com/trigger"}
    }))
    monkeypatch.setenv(card_wake._token_name(agent), "test-key-not-a-real-credential-000000")


def test_actual_minimal_trigger_and_owned_status(client, monkeypatch):
    agent = "grokdocs"
    worker = make_agent(client, agent)
    unrelated = make_agent(client, "someone-else")
    configure(monkeypatch, agent)
    calls = []

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_): pass

    def send(req, **kw):
        calls.append((req.full_url, json.loads(req.data)))
        assert req.get_header("Authorization", "").startswith("Bearer ")
        return Response()

    monkeypatch.setattr(card_wake.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=send))
    path = f"/admin/agents/{agent}/wake"
    k = {"requestKey": "a" * 64}
    snapshot = client.get("/admin/agents/pause", headers=H(ADMIN)).json()
    assert any(a["agent"] == agent and a.get("cardWakeAvailable") for a in snapshot["agents"])
    assert client.post(path, headers=H(worker), json=k).status_code == 403
    assert client.post(path, headers=H(ADMIN), json={"requestKey":"bogus"}).status_code == 400
    r = client.post(path, headers=H(ADMIN), json=k)
    assert r.status_code == 202
    tid = r.json()["id"]
    assert calls == [("https://routine.example.com/trigger", {"taskId": tid})]
    assert client.post(path, headers=H(ADMIN), json=k).json()["id"] == tid
    assert client.post(path, headers=H(ADMIN), json={"requestKey":"b" * 64}).status_code == 429
    assert len(calls) == 1
    assert client.get(f"/tasks/{tid}", headers=H(unrelated)).status_code == 404
    assert client.get("/mailbox", headers=H(worker)).json()["inbox"][0]["id"] == tid
    assert client.post(f"/tasks/{tid}/claim", headers=H(worker), json={}).status_code == 200
    def reply(key, text, **fields):
        return client.post(f"/tasks/{tid}/events", headers=H(key), json={
            "state":store.COMPLETED, "message":{"parts":[{"text": text}]}, **fields,
        })
    assert reply(ADMIN, "Pretend worker").status_code == 403
    assert reply(worker, "a" * 161).status_code == 400
    assert reply(worker, "Checked", artifact={"parts":[{"text":"other data"}]}).status_code == 400
    assert reply(worker, "Inbox checked: two messages pending.").status_code == 200
    final = client.get(f"/tasks/{tid}", headers=H(ADMIN)).json()
    assert final["metadata"]["helmWake"]["phase"] == "sent"
    assert final["history"][-1]["parts"][0]["text"] == "Inbox checked: two messages pending."
    assert final["history"][-1]["metadata"]["author"] == agent


def test_unconfigured_paused_and_non_model_agent(client, monkeypatch):
    agent = "dobbiedot"
    make_agent(client, agent)
    path = f"/admin/agents/{agent}/wake"
    key = {"requestKey": "c" * 64}
    assert client.post(path, headers=H(ADMIN), json=key).status_code == 409
    configure(monkeypatch, agent)
    store.set_agent_pause(agent, True, 0, "admin")
    assert client.post(path, headers=H(ADMIN), json=key).json()["error"]["code"] == "WAKE_PAUSED"
    store.set_agent_pause(agent, False, 1, "admin")
    mock = []
    monkeypatch.setattr(card_wake, "_post_webhook", lambda *args: mock.append(args[1]) or True)
    response = client.post(path, headers=H(ADMIN), json=key)
    assert response.status_code == 202
    assert mock == [response.json()["id"]]


def test_claude_uses_the_real_role_trigger_shape(client, monkeypatch):
    agent = "claude-ragw"
    make_agent(client, agent)
    monkeypatch.setenv("HUB_CARD_WAKE_ENABLED", "true")
    monkeypatch.setenv("HUB_CARD_WAKE_ROUTES", json.dumps({agent:{"type":"claude"}}))
    monkeypatch.setenv("HUB_SPAWN_ENABLED", "true")
    monkeypatch.setenv("HUB_SPAWN_ROUTES", agent+"=https://api.anthropic.com/v1/claude_code/routines/trig_12345678/fire")
    monkeypatch.setenv("HUB_SPAWN_TOKEN_CLAUDE_RAGW", "test-token-not-real-0000000000")
    with patch.object(card_wake.spawner, "_post_fire", return_value={"claude_code_session_url":"https://claude.ai/test"}) as fired:
        response = client.post(f"/admin/agents/{agent}/wake", headers=H(ADMIN), json={"requestKey":"d"*64})
    assert response.status_code == 202
    assert fired.call_args.args[-1] == f"role={agent} task={response.json()['id']}"


def configure_github(monkeypatch, agent):
    monkeypatch.setenv("HUB_CARD_WAKE_ENABLED", "true")
    monkeypatch.setenv("HUB_CARD_WAKE_GITHUB_REPOS", "captain/private-helm")
    monkeypatch.setenv("HUB_CARD_WAKE_ROUTES", json.dumps({
        agent: {"type":"github_pr", "repo":"captain/private-helm", "pr":31},
    }))
    monkeypatch.setenv(card_wake._token_name(agent), "test-key-not-a-real-credential-000000")


def test_github_signal_is_only_opaque_id_and_no_replay(client, monkeypatch):
    make_agent(client, "dobbiedot")
    configure_github(monkeypatch, "dobbiedot")
    calls = []

    class Response:
        def __init__(self, status, body): self.status, self.body = status, body
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _): return json.dumps(self.body).encode()

    def send(req, **kw):
        calls.append((req.full_url, req.method, json.loads(req.data) if req.data else None))
        if req.method == "GET":
            return Response(200, {"state":"open","draft":True,"number":31,
                "base":{"repo":{"full_name":"captain/private-helm","private":True}}},
            )
        return Response(201, {})

    monkeypatch.setattr(card_wake.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=send))
    path = "/admin/agents/dobbiedot/wake"
    key = {"requestKey":"e"*64}
    r = client.post(path, headers=H(ADMIN), json=key)
    assert r.status_code == 202
    tid = r.json()["id"]
    assert calls == [
        ("https://api.github.com/repos/captain/private-helm/pulls/31", "GET", None),
        ("https://api.github.com/repos/captain/private-helm/issues/31/comments", "POST", {"body": f"helm-wake-v1 {tid}"}),
    ]
    assert client.post(path, headers=H(ADMIN), json=key).status_code == 200
    assert len(calls) == 2
    task = client.get("/tasks/"+tid, headers=H(ADMIN)).json()
    assert task["metadata"]["helmWakeTransport"] == "github_pr"
    assert task["metadata"]["helmWake"]["phase"] == "sent"


def test_github_route_refuses_public_changed_and_closed_destinations(monkeypatch):
    configure_github(monkeypatch, "dobbiedot")
    route = card_wake.routes()["dobbiedot"]

    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _): return json.dumps(body).encode()

    for body in [
        {"state":"open","draft":True,"number":31,"base":{"repo":{"full_name":"captain/private-helm","private":False}}},
        {"state":"closed","draft":True,"number":31,"base":{"repo":{"full_name":"captain/private-helm","private":True}}},
        {"state":"open","draft":True,"number":31,"base":{"repo":{"full_name":"other/private-helm","private":True}}},
        {"state":"open","draft":False,"number":31,"base":{"repo":{"full_name":"captain/private-helm","private":True}}},
    ]:
        attempts = []
        def read(req, **kw):
            attempts.append(req.method)
            assert req.method == "GET"
            return Response()
        monkeypatch.setattr(card_wake.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=read))
        import pytest
        with pytest.raises(card_wake.GitHubWakeDestinationRejected):
            card_wake._post_github(route, "00000000-0000-0000-0000-000000000000")
        assert attempts == ["GET"]


def test_dobbiedot_ten_minute_cooldown_without_increasing_hourly_or_fleet_caps(client, monkeypatch):
    agent = "dobbiedot"
    make_agent(client, agent)
    configure_github(monkeypatch, agent)
    sent = []
    monkeypatch.setattr(card_wake, "_post_github", lambda route, task: sent.append(task) or True)
    ts = "2026-01-01T10:00:00.000000Z"
    monkeypatch.setattr(store, "now", lambda: ts)
    monkeypatch.setattr(store, "_ago", lambda seconds: card_wake._shift_timestamp(ts, -seconds))
    url = f"/admin/agents/{agent}/wake"
    def request(char):
        return client.post(url, headers=H(ADMIN), json={"requestKey": char * 64})
    def row():
        snapshot = client.get("/admin/agents/pause", headers=H(ADMIN)).json()
        return next(a for a in snapshot["agents"] if a["agent"] == agent)

    assert row()["cardWakeCooldownSeconds"] == 600
    first = request("1")
    assert first.status_code == 202
    assert row()["cardWakeAvailableAt"] == "2026-01-01T10:10:00.000000Z"
    ts = "2026-01-01T10:09:59.999999Z"
    assert request("2").status_code == 429
    assert request("1").json()["id"] == first.json()["id"]
    ts = "2026-01-01T10:10:00.000000Z"
    assert request("2").status_code == 202
    ts = "2026-01-01T10:20:00.000000Z"
    assert request("3").status_code == 429
    assert row()["cardWakeAvailableAt"] == "2026-01-01T11:00:00.000000Z"
    assert len(sent) == 2

    for hour, key in [(11, "3"), (12, "4"), (13, "5")]:
        ts = f"2026-01-01T{hour:02d}:00:00.000000Z"
        assert request(key).status_code == 202
    ts = "2026-01-01T14:00:00.000000Z"
    assert request("6").status_code == 429
    assert len(sent) == 5
    assert card_wake.cooldown_seconds("grokdocs") == 86400
