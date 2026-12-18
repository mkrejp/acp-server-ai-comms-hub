"""Hub-side Cursor Cloud Agents adapter (official v1 API, disabled by default)."""

from typing import Any

import pytest
from starlette.testclient import TestClient

from app import cursor_wake

GATEWAY = "gateway-key-0123456789-abcdefghijklmnop"
FIRE_HOOK = "https://api.anthropic.com/v1/claude_code/routines/trig_01HOOKHOOKHOOKHOOKHOOKHO/fire"
FIRE_DEV = "https://api.anthropic.com/v1/claude_code/routines/trig_01DEVDEVDEVDEVDEVDEVDEVD/fire"
TOKEN_HOOK = "sk-ant-oat01-hook-token-xxxxxxxxxxxxxxxx"
TOKEN_DEV = "sk-ant-oat01-dev-token-xxxxxxxxxxxxxxxxx"
CURSOR_KEY = "k" * 40
AGENT_ID = "bc-00000000-0000-0000-0000-000000000001"
AGENT_URL = f"https://cursor.com/agents/{AGENT_ID}"


@pytest.fixture()
def env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Minimal hub env with both developers registered and Cursor enabled."""
    for key, value in {
        "HUB_DB_PATH": str(tmp_path / "hub.sqlite3"),
        "HUB_GATEWAY_KEY": GATEWAY,
        "HUB_KNOWN_AGENTS": (
            "fleetclaude:claude, claude-hook:claude, claude-dev:claude, "
            "curcoderalpha:cursor, grokkapitan:grok, grokragloader:grok"
        ),
        "HUB_AGENT_DELEGATES": "fleetclaude=claude-*",
        "HUB_SPAWN_ENABLED": "true",
        "HUB_SPAWN_ROUTES": f"claude-hook={FIRE_HOOK}; claude-dev={FIRE_DEV}",
        "HUB_SPAWN_TOKEN_CLAUDE_HOOK": TOKEN_HOOK,
        "HUB_SPAWN_TOKEN_CLAUDE_DEV": TOKEN_DEV,
        "HUB_SPAWN_AGENTS": "claude-hook=grokkapitan; claude-dev=grokkapitan,grokragloader",
        "HUB_SPAWN_ALIASES": "fleetclaude=claude-hook",
        "HUB_CURSOR_API_KEY": CURSOR_KEY,
        "HUB_CURSOR_REPO": "https://github.com/mkrejp/acp-server-ai-comms-hub",
    }.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


@pytest.fixture()
def cursor_posts(env: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture official API POSTs; never hit the network."""
    calls: list[dict[str, Any]] = []

    def fake(path: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append({"path": path, "token": token, "body": body})
        if path == "/agents":
            return {
                "agent": {"id": AGENT_ID, "url": AGENT_URL, "status": "ACTIVE"},
                "run": {"id": "run-00000000-0000-0000-0000-000000000001"},
            }
        return {"run": {"id": "run-00000000-0000-0000-0000-000000000002"}}

    env.setattr(cursor_wake, "_post", fake)
    return calls


@pytest.fixture()
def c(env: pytest.MonkeyPatch) -> Any:
    from app.main import app
    with TestClient(app) as client:
        yield client


def G(who: str, role: str | None = None) -> dict[str, str]:
    """Gateway bearer, optional X-Act-For role."""
    headers = {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": who}
    if role:
        headers["X-Act-For"] = role
    return headers


def send(client: TestClient, who: str, to: str, text: str = "write the vault runbook", **meta: Any) -> dict[str, Any]:
    """SendMessage helper."""
    msg: dict[str, Any] = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": text}]}
    if meta:
        msg["metadata"] = meta
    response = client.post(
        f"/agents/{to}/a2a",
        json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": msg}},
        headers=G(who),
    )
    return response.json()["result"]["task"]


def test_disabled_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default: no HUB_CURSOR_API_KEY means the adapter is off."""
    monkeypatch.delenv("HUB_CURSOR_API_KEY", raising=False)
    assert cursor_wake.enabled() is False
    assert cursor_wake.api_key() is None


def test_api_base_rejects_non_official_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undocumented hosts are ignored; only api.cursor.com is used."""
    monkeypatch.setenv("HUB_CURSOR_API_URL", "https://evil.example/v1")
    assert cursor_wake.api_base() == cursor_wake.DEFAULT_API
    monkeypatch.setenv("HUB_CURSOR_API_URL", "https://api.cursor.com/v1")
    assert cursor_wake.api_base() == "https://api.cursor.com/v1"


def test_pool_picks_cursor_when_named(
    c: TestClient, cursor_posts: list[dict[str, Any]]
) -> None:
    """Explicit assignTo=curcoderalpha launches a Cursor agent from the hub, not Claude."""
    task = send(
        c, "grokkapitan", "fleetclaude", "write vault runbook v3.2",
        assignTo="curcoderalpha",
    )
    hub = task["metadata"]["hub"]
    assert hub["to"] == "curcoderalpha"
    assert hub["spawn"] == "spawned"
    assert hub["delivery"]["sessionUrl"] == AGENT_URL
    assert cursor_posts[0]["path"] == "/agents"
    assert cursor_posts[0]["token"] == CURSOR_KEY
    assert f"task={task['id']}" in cursor_posts[0]["body"]["prompt"]["text"]
    assert cursor_posts[0]["body"]["repos"][0]["url"].startswith("https://github.com/")
    claimed = c.post(
        f"/tasks/{task['id']}/claim",
        headers={"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "curcoderalpha"},
    ).json()
    assert claimed["metadata"]["hub"]["delivery"]["claimedBy"] == "curcoderalpha"
    assert claimed["metadata"]["hub"]["delivery"]["status"] == "claimed"


def test_follow_up_uses_official_runs_endpoint(
    c: TestClient, cursor_posts: list[dict[str, Any]]
) -> None:
    """A reply on the same task POSTs /agents/{id}/runs instead of creating another agent."""
    task = send(c, "grokkapitan", "curcoderalpha", "write vault runbook v3.2")
    assert cursor_posts[0]["path"] == "/agents"
    c.post(
        f"/tasks/{task['id']}/claim",
        headers={"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "curcoderalpha"},
    )
    c.post(
        f"/tasks/{task['id']}/events",
        json={"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "need a path"}]}},
        headers={"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "curcoderalpha"},
    )
    cursor_posts.clear()
    c.post(
        f"/tasks/{task['id']}/events",
        json={"message": {"parts": [{"text": "use the cheapest path"}]}},
        headers=G("grokkapitan"),
    )
    assert cursor_posts[0]["path"] == f"/agents/{AGENT_ID}/runs"
    assert "prompt" in cursor_posts[0]["body"]


def test_direct_send_to_cursor_does_not_retarget_to_claude(
    c: TestClient, cursor_posts: list[dict[str, Any]]
) -> None:
    """A task already addressed to curcoderalpha is not stolen by claude-dev."""
    task = send(c, "grokkapitan", "curcoderalpha", "write vault runbook v3.2")
    assert task["metadata"]["hub"]["to"] == "curcoderalpha"
    assert cursor_posts and cursor_posts[0]["path"] == "/agents"


def test_prompt_uses_display_name_not_hardcoded_coder_alpha(
    c: TestClient, cursor_posts: list[dict[str, Any]]
) -> None:
    """Each Cursor identity gets its own wake prompt (displayName, own as_role)."""
    send(c, "grokkapitan", "curcoderalpha", "write vault runbook v3.2")
    text = cursor_posts[0]["body"]["prompt"]["text"]
    assert "as_role=curcoderalpha" in text
    assert "You are curcoderalpha" in text
    assert "do not claim work for other Cursor ids" in text


def test_officer_inbox_wakes_via_cursor_api(
    c: TestClient, cursor_posts: list[dict[str, Any]], env: pytest.MonkeyPatch
) -> None:
    """A Cursor officer (kind=agen, not in the developer pool) still gets a hub wake."""
    env.setenv(
        "HUB_KNOWN_AGENTS",
        "fleetclaude:claude, claude-hook:claude, claude-dev:claude, "
        "curcoderalpha:cursor, cursorofficer:agen, grokkapitan:grok, grokragloader:grok",
    )
    from app import store
    store.ensure_agent("cursorofficer", "agen")
    task = send(c, "grokkapitan", "cursorofficer", "coordinate the F2 runbook")
    assert task["metadata"]["hub"]["to"] == "cursorofficer"
    assert task["metadata"]["hub"]["spawn"] == "spawned"
    assert cursor_posts and cursor_posts[0]["path"] == "/agents"
    text = cursor_posts[0]["body"]["prompt"]["text"]
    assert "as_role=cursorofficer" in text
    assert "curcoderalpha" not in text.split("\n")[0]


def test_last_seen_stamps_the_role_not_the_mcp_token(
    c: TestClient, env: pytest.MonkeyPatch
) -> None:
    """Inbox polls and claims update the acted-as role, not the gateway token id."""
    from app import store
    env.setenv("HUB_AGENT_DELEGATES", "fleetclaude=claude-*")
    store.ensure_agent("claude-dev", "claude")
    assert store.get_agent("fleetclaude")["lastSeenAt"] is None
    assert store.get_agent("claude-dev")["lastSeenAt"] is None
    c.get("/mailbox", headers=G("fleetclaude", "claude-dev"))
    assert store.get_agent("fleetclaude")["lastSeenAt"] is None
    seen = store.get_agent("claude-dev")["lastSeenAt"]
    assert seen
    task = send(c, "grokkapitan", "claude-dev", "Who owns the vault PR?", skill="status")
    c.post(f"/tasks/{task['id']}/claim", headers=G("fleetclaude", "claude-dev"))
    after = store.get_agent("claude-dev")["lastSeenAt"]
    assert after and after >= seen
    assert store.get_agent("fleetclaude")["lastSeenAt"] is None
