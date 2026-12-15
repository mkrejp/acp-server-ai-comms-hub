"""Helm Wake up follows the dispatch wake target, per-path budgets, waker relay, chat link (Marek, 10 Dec 2026)."""
import json
from types import SimpleNamespace

import pytest

from app import agent_profile, card_wake, dispatch, store
from test_hub import ADMIN, H, client, make_agent  # noqa: F401 (fixture)

FIRE = "https://api.anthropic.com/v1/claude_code/routines/trig_12345678/fire"
GW = "https://gateway.example/internal/v1/wake"


@pytest.fixture(autouse=True)
def fresh_cache():
    card_wake._hooked_cache.update(url=None, at=0.0, keys=None)
    yield
    card_wake._hooked_cache.update(url=None, at=0.0, keys=None)


def follow(monkeypatch, targets="claude-*=spawner; fleetclaude=spawner; *=gateway"):
    monkeypatch.setenv("HUB_CARD_WAKE_ENABLED", "true")
    monkeypatch.setenv("HUB_CARD_WAKE_FOLLOW_DISPATCH", "true")
    monkeypatch.setenv("HUB_DISPATCH_WAKE_TARGETS", targets)
    monkeypatch.setenv("HUB_SPAWN_ENABLED", "true")
    monkeypatch.setenv("HUB_SPAWN_ROUTES", f"claude-hook={FIRE}")
    monkeypatch.setenv("HUB_SPAWN_TOKEN_CLAUDE_HOOK", "test-token-not-real-0000000000")
    monkeypatch.setenv("HUB_SPAWN_ALIASES", "fleetclaude=claude-hook")


def gateway(monkeypatch, keys):
    """Configure the gateway wake target and what /wake-targets answers (None = endpoint missing)."""
    monkeypatch.setenv("HUB_DISPATCH_GATEWAY_WAKE_URL", GW)
    monkeypatch.setenv("HUB_DISPATCH_GATEWAY_WAKE_TOKEN", "t" * 40)
    seen = []

    class Response:
        status = 200
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _=None): return json.dumps(self.body).encode()

    def opener(*_):
        def open_(req, **kw):
            seen.append((req.full_url, req.get_method()))
            if keys is None:
                raise OSError("no such endpoint")
            return Response({"v": 1, "keys": keys})
        return SimpleNamespace(open=open_)

    monkeypatch.setattr(card_wake.urllib.request, "build_opener", opener)
    return seen


def row(c, agent):
    snapshot = c.get("/admin/agents/pause", headers=H(ADMIN)).json()
    return next(a for a in snapshot["agents"] if a["agent"] == agent)


def wake(c, agent, char):
    return c.post(f"/admin/agents/{agent}/wake", headers=H(ADMIN), json={"requestKey": char * 64})


def test_off_without_follow_flag(client, monkeypatch):
    make_agent(client, "grokdocs")
    gateway(monkeypatch, ["GROKDOCS"])
    monkeypatch.setenv("HUB_CARD_WAKE_ENABLED", "true")
    assert "cardWakeAvailable" not in row(client, "grokdocs")
    assert wake(client, "grokdocs", "a").json()["error"]["code"] == "WAKE_NOT_CONFIGURED"


def test_alias_spawner_route_for_fleetclaude(client, monkeypatch):
    make_agent(client, "fleetclaude")
    follow(monkeypatch)
    r = row(client, "fleetclaude")
    assert r["cardWakeAvailable"] and r["cardWakeTransport"] == "claude" and r["cardWakeCooldownSeconds"] == 3600
    fired = []
    monkeypatch.setattr(card_wake.spawner, "_post_fire",
                        lambda url, token, text: fired.append((url, text)) or {"claude_code_session_url": "https://claude.ai/x"})
    res = wake(client, "fleetclaude", "b")
    assert res.status_code == 202
    tid = res.json()["id"]
    assert fired == [(FIRE, f"role=claude-hook task={tid} to=fleetclaude")]
    task = client.get(f"/tasks/{tid}", headers=H(ADMIN)).json()
    assert task["metadata"]["helmWake"]["phase"] == "sent"
    assert wake(client, "fleetclaude", "c").status_code == 429  # 1 h per-role cooldown


def test_gateway_route_only_for_agents_the_gateway_reports(client, monkeypatch):
    for a in ("grokdocs", "grokfoto"):
        make_agent(client, a)
    follow(monkeypatch, "claude-*=spawner; grok*=digest:grokkapitan; *=gateway")
    seen = gateway(monkeypatch, ["GROKDOCS"])
    assert row(client, "grokdocs")["cardWakeTransport"] == "gateway"
    assert row(client, "grokdocs")["cardWakeCooldownSeconds"] == 900
    assert "cardWakeAvailable" not in row(client, "grokfoto")
    assert seen[0] == (GW + "-targets", "GET")
    calls = []
    monkeypatch.setattr(dispatch, "wake_via_gateway", lambda agent, ids, attempt: calls.append((agent, ids)) or "woke")
    tid = wake(client, "grokdocs", "d").json()["id"]
    assert calls == [("grokdocs", [tid])]
    assert client.get(f"/tasks/{tid}", headers=H(ADMIN)).json()["metadata"]["helmWakeTransport"] == "gateway"


def test_unknown_gateway_list_keeps_button_and_no_route_costs_nothing(client, monkeypatch):
    make_agent(client, "grokfoto")
    follow(monkeypatch)
    gateway(monkeypatch, None)  # an older gateway without /wake-targets
    assert row(client, "grokfoto")["cardWakeAvailable"] is True
    monkeypatch.setattr(dispatch, "wake_via_gateway", lambda *a: "no_route")
    tid = wake(client, "grokfoto", "e").json()["id"]
    assert client.get(f"/tasks/{tid}", headers=H(ADMIN)).json()["metadata"]["helmWake"]["phase"] == "no_route"
    # Nothing reached the agent, so the cooldown is not spent.
    assert row(client, "grokfoto")["cardWakeAvailableAt"] is None
    assert wake(client, "grokfoto", "f").status_code == 202


def test_spawner_then_gateway_fallback_after_definite_non_delivery(client, monkeypatch):
    make_agent(client, "fleetgrok")
    follow(monkeypatch, "fleetgrok=gateway>spawner; claude-*=spawner")
    monkeypatch.setenv("HUB_SPAWN_ROUTES", f"fleetgrok={FIRE}")
    monkeypatch.setenv("HUB_SPAWN_TOKEN_FLEETGROK", "test-token-not-real-0000000000")
    gateway(monkeypatch, None)
    monkeypatch.setattr(dispatch, "wake_via_gateway", lambda *a: "no_route")
    fired = []
    monkeypatch.setattr(card_wake.spawner, "_post_fire",
                        lambda url, token, text: fired.append(text) or {"claude_code_session_url": "https://claude.ai/x"})
    tid = wake(client, "fleetgrok", "1").json()["id"]
    assert fired == [f"role=fleetgrok task={tid}"]
    assert client.get(f"/tasks/{tid}", headers=H(ADMIN)).json()["metadata"]["helmWake"]["phase"] == "sent"


def test_uncertain_gateway_result_never_falls_back(client, monkeypatch):
    make_agent(client, "fleetgrok")
    follow(monkeypatch, "fleetgrok=gateway>spawner")
    monkeypatch.setenv("HUB_SPAWN_ROUTES", f"fleetgrok={FIRE}")
    monkeypatch.setenv("HUB_SPAWN_TOKEN_FLEETGROK", "test-token-not-real-0000000000")
    gateway(monkeypatch, None)
    monkeypatch.setattr(dispatch, "wake_via_gateway", lambda *a: "failed")
    fired = []
    monkeypatch.setattr(card_wake.spawner, "_post_fire", lambda *a: fired.append(a) or {})
    tid = wake(client, "fleetgrok", "2").json()["id"]
    assert fired == []
    assert client.get(f"/tasks/{tid}", headers=H(ADMIN)).json()["metadata"]["helmWake"]["phase"] == "unconfirmed"


def test_gateway_wakes_share_the_dispatch_fleet_cap(client, monkeypatch):
    make_agent(client, "grokdocs")
    follow(monkeypatch)
    gateway(monkeypatch, ["GROKDOCS"])
    monkeypatch.setenv("HUB_DISPATCH_FLEET_DAY_CAP", "2")
    with store.tx() as conn:
        for _ in range(2):
            conn.execute("INSERT INTO dispatch_wakes(agent_id, result, created_at) VALUES ('x','woke',?)", (store.now(),))
    assert wake(client, "grokdocs", "3").json()["error"]["code"] == "WAKE_BUDGET"


def test_waker_relay(client, monkeypatch):
    make_agent(client, "dobbiedot")
    kapitan = make_agent(client, "grokkapitan")
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    follow(monkeypatch, "claude-*=spawner; dobbiedot=none; *=gateway")
    gateway(monkeypatch, ["GROKKAPITAN"])
    assert "cardWakeAvailable" not in row(client, "dobbiedot")
    bad = client.post("/admin/boarding/dobbiedot/profile", headers=H(ADMIN), json={"wakeVia": "dobbiedot"})
    assert bad.status_code == 400
    ok = client.post("/admin/boarding/dobbiedot/profile", headers=H(ADMIN),
                     json={"wakeVia": "grokkapitan", "chatUrl": "https://chatgpt.com/g/g-abc/c/123"})
    assert ok.status_code == 200 and ok.json()["wakeVia"] == "grokkapitan"
    r = row(client, "dobbiedot")
    assert r["cardWakeVia"] == "grokkapitan" and r["cardWakeTransport"] == "gateway"
    assert r["chatUrl"] == "https://chatgpt.com/g/g-abc/c/123" and r["wakeVia"] == "grokkapitan"
    calls = []
    monkeypatch.setattr(dispatch, "wake_via_gateway", lambda agent, ids, attempt: calls.append((agent, ids)) or "woke")
    tid = wake(client, "dobbiedot", "4").json()["id"]
    assert len(calls) == 1 and calls[0][0] == "grokkapitan"
    relay = client.get(f"/tasks/{calls[0][1][0]}", headers=H(kapitan)).json()
    assert relay["metadata"]["hub"]["skill"] == "helm-wake-relay" and relay["contextId"] == tid
    assert "dobbiedot" in relay["history"][0]["parts"][0]["text"] and tid in relay["history"][0]["parts"][0]["text"]
    assert client.get(f"/tasks/{tid}", headers=H(kapitan)).status_code == 404  # the waker never sees the inbox check
    # The waker answers with one short line, like an inbox check.
    rid = relay["id"]
    assert client.post(f"/tasks/{rid}/events", headers=H(kapitan), json={
        "state": store.COMPLETED, "message": {"parts": [{"text": "x" * 161}]}}).status_code == 400
    assert client.post(f"/tasks/{rid}/events", headers=H(kapitan), json={
        "state": store.COMPLETED, "message": {"parts": [{"text": "Woke dobbiedot."}]}}).status_code == 200
    # Agents cannot forge relay tasks.
    sent = client.post("/agents/dobbiedot/a2a", headers=H(kapitan), json={
        "jsonrpc": "2.0", "id": 1, "method": "message/send",
        "params": {"message": {"role": "user", "parts": [{"text": "hi"}], "messageId": "m1"},
                   "metadata": {"skill": "helm-wake-relay"}}})
    assert "Inbox check tasks can only be created" in sent.text


def test_chat_url_validation(client, monkeypatch):
    make_agent(client, "gptagent")
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    url = "/admin/boarding/gptagent/profile"
    for bad in ["http://chatgpt.com/c/1", "https://user:pw@x.example/c", "https://x.example/c?token=abc",
                "https://x.example/ c", "javascript:alert(1)"]:
        assert client.post(url, headers=H(ADMIN), json={"chatUrl": bad}).status_code == 400, bad
    assert client.post(url, headers=H(ADMIN), json={"other": 1}).status_code == 400
    assert client.post(url, headers=H(ADMIN), json={"wakeVia": "nobody"}).status_code == 404
    good = "https://chatgpt.com/c/6939a1b2-0000"
    assert client.post(url, headers=H(ADMIN), json={"chatUrl": good}).json()["chatUrl"] == good
    assert agent_profile.get("gptagent") == {
        "chatUrl": good, "wakeVia": None, "summary": None, "contact": {},
    }
    board = client.get("/admin/boarding/gptagent", headers=H(ADMIN)).json()
    assert board["chatUrl"] == good
    assert client.post(url, headers=H(ADMIN), json={"chatUrl": ""}).json()["chatUrl"] is None


def test_mate_contact_card(client, monkeypatch):
    make_agent(client, "cursorofficer")
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    url = "/admin/boarding/cursorofficer/profile"
    assert client.post(url, headers=H(ADMIN), json={"contact": {"evil": 1}}).status_code == 400
    assert client.post(url, headers=H(ADMIN), json={
        "summary": "Bearer crsr_abcdefghijklmnopqrstuvwxyz",
    }).status_code == 400
    body = {
        "chatUrl": "https://cursor.com/agents/bc-c761b8db-7afc-4447-978a-cb71a658b8d6",
        "summary": (
            "CursorSecondOfficer is the fleet's second officer and dispatcher: board and A2A only, "
            "covering Kapitán and ClaudeFirstOfficer when they are away."
        ),
        "contact": {
            "ids": {
                "automation": "b28ad247-b2ed-4cef-a79f-a626db45502d",
                "aliases": ["CursorSecondOfficer", "cursor-second-officer"],
            },
            "skills": ["dispatch", "board", "a2a", "pace"],
            "howto": "A2A to cursorofficer; Helm Wake uses gateway webhook.",
            "notes": "Dispatcher only — no code/PRs.",
        },
    }
    ok = client.post(url, headers=H(ADMIN), json=body)
    assert ok.status_code == 200
    data = ok.json()
    assert data["summary"].startswith("CursorSecondOfficer")
    assert data["contact"]["ids"]["automation"].startswith("b28ad247")
    board = client.get("/admin/boarding/cursorofficer", headers=H(ADMIN)).json()
    assert board["ready"] is False or {s["id"]: s["status"] for s in board["checkpoints"]}.get("contact") == "done"
    contact_step = {s["id"]: s for s in board["checkpoints"]}["contact"]
    assert contact_step["status"] == "done"
    agents = client.get("/agents", headers=H(ADMIN)).json()["agents"]
    row = next(a for a in agents if a["id"] == "cursorofficer")
    assert row["chatUrl"] == body["chatUrl"] and row["contact"]["skills"] == body["contact"]["skills"]
    agent = client.get("/agents/cursorofficer/.well-known/agent-card.json", headers=H(ADMIN)).json()
    assert agent["summary"].startswith("CursorSecondOfficer") and agent["chatUrl"] == body["chatUrl"]


def test_boarding_wake_checkpoint(client, monkeypatch):
    for a in ("grokdocs", "grokfoto", "codex"):
        make_agent(client, a)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    monkeypatch.setenv("HUB_DISPATCH_WAKE_TARGETS", "codex=none; *=gateway")
    gateway(monkeypatch, ["GROKDOCS"])

    def check(agent):
        rep = client.get(f"/admin/boarding/{agent}", headers=H(ADMIN)).json()
        return {s["id"]: s for s in rep["checkpoints"]}

    assert check("grokdocs")["wake"]["status"] == "done" and check("grokdocs")["webhook"]["status"] == "done"
    assert check("grokfoto")["wake"]["status"] == "pending"
    assert check("codex")["wake"]["status"] == "done"  # deliberately not wakeable
    client.post("/admin/boarding/grokfoto/profile", headers=H(ADMIN), json={"wakeVia": "grokdocs"})
    assert check("grokfoto")["wake"]["detail"] == "Woken by grokdocs (its gateway route)"
