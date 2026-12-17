"""agent_pause_snapshot exposes the agent's last Claude session (the Helm "Last run" link)."""
import json

import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"
AH = {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    return monkeypatch


def _insert_task(store, task_id, to, created, meta):
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO tasks(id, context_id, from_agent, to_agent, skill, state, metadata_json, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "ctx", "fleetclaude", to, "dev", "TASK_STATE_SUBMITTED", json.dumps(meta), created, created))


def test_last_session_is_the_newest_started_session(env):
    from app.main import app
    from app import store
    with TestClient(app) as c:
        c.post("/admin/agents", json={"id": "claude-dev", "displayName": "claude-dev", "kind": "claude"}, headers=AH)
        c.post("/admin/agents", json={"id": "claude-idle", "displayName": "claude-idle", "kind": "claude"}, headers=AH)
        old = {"claudeSession": {"url": "https://claude.ai/code/cse_old", "startedAt": "2026-12-01T10:00:00Z"}}
        new = {"claudeSession": {"url": "https://claude.ai/code/cse_new", "startedAt": "2026-12-17T21:22:18Z"}}
        _insert_task(store, "t-old", "claude-dev", "2026-12-01T10:00:00Z", old)
        _insert_task(store, "t-new", "claude-dev", "2026-12-17T21:22:17Z", new)
        _insert_task(store, "t-plain", "claude-dev", "2026-12-18T00:00:00Z", {})  # no session: ignored
        rows = {a["agent"]: a for a in store.agent_pause_snapshot()["agents"]}
    assert rows["claude-dev"]["lastSession"] == {
        "url": "https://claude.ai/code/cse_new", "startedAt": "2026-12-17T21:22:18Z", "taskId": "t-new"}
    assert rows["claude-idle"]["lastSession"] is None
