import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"


def H(key):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    from app.main import app

    with TestClient(app) as c:
        yield c


def register(c, agent_id, **kw):
    r = c.post("/admin/agents", json={"id": agent_id, "displayName": "Fresh Bot", **kw}, headers=H(ADMIN))
    assert r.status_code == 200, r.text
    return r.json()["key"]


def steps(c, agent):
    r = c.get(f"/admin/boarding/{agent}", headers=H(ADMIN))
    assert r.status_code == 200, r.text
    return r.json(), {s["id"]: s["status"] for s in r.json()["checkpoints"]}


def test_requires_admin_and_flag(client, tmp_path, monkeypatch):
    key = register(client, "freshbot")
    assert client.get("/admin/boarding", headers=H(key)).status_code == 403
    assert client.get("/admin/boarding").status_code == 401
    assert client.get("/admin/boarding/nope", headers=H(ADMIN)).status_code == 404


def test_flag_off_is_404(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.delenv("HUB_DECKS_ENABLED", raising=False)
    from app.main import app

    with TestClient(app) as c:
        assert c.get("/admin/boarding", headers=H(ADMIN)).status_code == 404


def test_new_agent_walks_through_every_checkpoint(client, monkeypatch):
    key = register(client, "freshbot")
    report, st = steps(client, "freshbot")
    assert st["registered"] == "done" and st["key"] == "done"
    assert st["deck"] == "pending" and st["brief"] == "pending" and st["inbox"] == "pending"
    assert st["gateway"] == "manual" and st["webhook"] == "manual" and st["pause"] == "na"
    assert report["ready"] is False and report["placed"] is False

    client.post("/decks/commsbridge/members", json={"agent": "freshbot", "role": "Scribe"}, headers=H(ADMIN))
    _, st = steps(client, "freshbot")
    assert st["deck"] == "done" and st["welcome"] == "done" and st["brief"] == "pending"

    client.get("/agents/me/deck", headers=H(key))
    client.get("/mailbox", headers=H(key))
    assert client.post("/pace/ack", json={"agent": "freshbot", "version": 0}, headers=H(ADMIN)).status_code == 200
    report, st = steps(client, "freshbot")
    assert st["brief"] == "done" and st["inbox"] == "done" and st["pace"] == "done" and st["gateway"] == "done"
    # The wake path is required (Marek, 10 Dec 2026): without one the agent is not ready.
    assert st["wake"] == "pending" and report["ready"] is False and report["pending"] == ["wake"]
    monkeypatch.setenv("HUB_DISPATCH_WAKE_TARGETS", "claude-*=spawner; freshbot=none; *=gateway")
    report, st = steps(client, "freshbot")
    assert st["wake"] == "done" and "Deliberately" in next(s for s in report["checkpoints"] if s["id"] == "wake")["detail"]
    assert report["ready"] is True and report["pending"] == []


def test_rebrief_makes_the_brief_unread_again(client):
    key = register(client, "freshbot", deck="commsbridge")
    client.get("/agents/me/deck", headers=H(key))
    assert steps(client, "freshbot")[1]["brief"] == "done"
    client.post("/decks/commsbridge/members", json={"agent": "freshbot", "context": "New facts."}, headers=H(ADMIN))
    assert steps(client, "freshbot")[1]["brief"] == "pending"


def test_seeded_members_have_no_welcome_task(client):
    register(client, "grokdocs")
    assert steps(client, "grokdocs")[1]["welcome"] == "na"


def test_revoked_keys_need_attention_and_unacked_pause_is_pending(client):
    register(client, "freshbot")
    client.post("/admin/agents/freshbot/revoke", headers=H(ADMIN))
    assert steps(client, "freshbot")[1]["key"] == "attention"
    version = client.get("/admin/agents/pause", headers=H(ADMIN)).json()["version"]
    client.post("/admin/agents/freshbot/pause", json={"paused": True, "expectedVersion": version}, headers=H(ADMIN))
    assert steps(client, "freshbot")[1]["pause"] == "pending"


def test_fleet_summary_lists_awaiting_placement(client):
    register(client, "freshbot")
    register(client, "placedbot", deck="commsbridge")
    out = client.get("/admin/boarding", headers=H(ADMIN)).json()
    assert "freshbot" in out["awaitingPlacement"] and "placedbot" not in out["awaitingPlacement"]
    assert all("checkpoints" not in a for a in out["agents"])


def test_manual_steps_name_variables_but_never_values(client):
    register(client, "freshbot")
    report, _ = steps(client, "freshbot")
    flat = str(report["manualSteps"])
    assert "MCP_TOKEN_FRESHBOT_HASH" in flat and "MCP_WEBHOOK_URL_FRESHBOT" in flat
    assert "mint_agent_tokens.py" in flat and "freshbot=Fresh Bot:board,a2a" in flat
    register(client, "claude-ragw2")
    role, _ = steps(client, "claude-ragw2")
    assert role["manualSteps"][0]["title"] == "No gateway token"
