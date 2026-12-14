"""Dispatcher vs cloud-worker routing and stale-lease handover."""

from typing import Any

import pytest
from starlette.testclient import TestClient

from app import routing

GATEWAY = "gateway-key-0123456789-abcdefghijklmnop"
FIRE_HOOK = "https://api.anthropic.com/v1/claude_code/routines/trig_01HOOKHOOKHOOKHOOKHOOKHO/fire"
FIRE_DEV = "https://api.anthropic.com/v1/claude_code/routines/trig_01DEVDEVDEVDEVDEVDEVDEVD/fire"
TOKEN_HOOK = "sk-ant-oat01-hook-token-xxxxxxxxxxxxxxxx"
TOKEN_DEV = "sk-ant-oat01-dev-token-xxxxxxxxxxxxxxxxx"


@pytest.mark.parametrize(
    ("skill", "text", "kind"),
    [
        ("status", "anything long that looks like work write a runbook", "dispatcher"),
        ("code", "hi?", "worker"),
        ("dev", "", "worker"),
        (None, "Who owns the vault PR?", "dispatcher"),
        (None, "write vault runbook v3.2 and review the low-credit process", "worker"),
        (None, "please implement the schema change", "worker"),
        (None, "do it", "worker"),
        ("", "Is the hub live?", "dispatcher"),
    ],
)
def test_classify(skill: str | None, text: str, kind: str) -> None:
    """Skill wins; short questions stay on the dispatcher; default is the worker."""
    assert routing.classify(skill, text) == kind


def test_resolve_without_worker_agent_keeps_intake(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Until claude-dev is registered, fleetclaude tasks stay on HookClaudius."""
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    from app import store
    store.init()
    store.ensure_agent("fleetclaude", "claude")
    dest, kind = routing.resolve_recipient("fleetclaude", None, "write a runbook")
    assert dest == "fleetclaude" and kind == "worker"


@pytest.fixture()
def env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for k, v in {
        "HUB_DB_PATH": str(tmp_path / "hub.sqlite3"),
        "HUB_GATEWAY_KEY": GATEWAY,
        "HUB_KNOWN_AGENTS": (
            "fleetclaude:claude, claude-hook:claude, claude-dev:claude, "
            "grokkapitan:grok, grokragloader:grok"
        ),
        "HUB_AGENT_DELEGATES": "fleetclaude=claude-*",
        "HUB_SPAWN_ENABLED": "true",
        "HUB_SPAWN_ROUTES": f"claude-hook={FIRE_HOOK}; claude-dev={FIRE_DEV}",
        "HUB_SPAWN_TOKEN_CLAUDE_HOOK": TOKEN_HOOK,
        "HUB_SPAWN_TOKEN_CLAUDE_DEV": TOKEN_DEV,
        "HUB_SPAWN_AGENTS": "claude-hook=grokkapitan; claude-dev=grokkapitan,grokragloader",
        "HUB_SPAWN_ALIASES": "fleetclaude=claude-hook",
    }.items():
        monkeypatch.setenv(k, v)
    return monkeypatch


@pytest.fixture()
def fires(env: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(url: str, token: str, text: str) -> dict[str, str]:
        calls.append({"url": url, "token": token, "text": text})
        n = len(calls)
        return {
            "claude_code_session_id": f"dev_{n:02d}",
            "claude_code_session_url": f"https://claude.ai/code/dev_{n:02d}",
        }

    from app import spawner
    env.setattr(spawner, "_post_fire", fake)
    return calls


@pytest.fixture()
def c(env: pytest.MonkeyPatch) -> Any:
    from app.main import app
    with TestClient(app) as client:
        yield client


def G(who: str, role: str | None = None) -> dict[str, str]:
    h = {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": who}
    if role:
        h["X-Act-For"] = role
    return h


def send(c: TestClient, who: str, to: str, text: str = "write the vault runbook", **meta: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": text}]}
    if meta:
        msg["metadata"] = meta
    r = c.post(
        f"/agents/{to}/a2a",
        json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": msg}},
        headers=G(who),
    )
    return r.json()["result"]["task"]


def test_work_task_to_fleetclaude_retargets_and_spawns_worker(
    c: TestClient, fires: list[dict[str, Any]]
) -> None:
    """Dev work on fleetclaude becomes a claude-dev task and fires that routine, not HookClaudius."""
    t = send(c, "grokkapitan", "fleetclaude", "write vault runbook v3.2, artifacts only")
    hub = t["metadata"]["hub"]
    assert hub["to"] == "claude-dev"
    assert hub["routedFrom"] == "fleetclaude"
    assert hub["route"] == "worker"
    assert hub["spawn"] == "spawned"
    assert fires[0]["url"] == FIRE_DEV and fires[0]["token"] == TOKEN_DEV
    assert "role=claude-dev" in fires[0]["text"]
    claimed = c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude", "claude-dev")).json()
    d = claimed["metadata"]["hub"]["delivery"]
    assert d["claimedBy"] == "claude-dev" and d["status"] == "claimed"
    assert d["sessionUrl"].startswith("https://claude.ai/code/")


def test_status_question_stays_on_dispatcher(c: TestClient, fires: list[dict[str, Any]]) -> None:
    """Short status questions still wake HookClaudius."""
    t = send(c, "grokkapitan", "fleetclaude", "Who owns the vault PR?", skill="status")
    assert t["metadata"]["hub"]["to"] == "fleetclaude"
    assert "routedFrom" not in t["metadata"]["hub"]
    assert t["metadata"]["hub"]["spawn"] == "spawned"
    assert fires[0]["url"] == FIRE_HOOK


def test_short_who_question_without_skill_stays_on_hook(
    c: TestClient, fires: list[dict[str, Any]]
) -> None:
    t = send(c, "grokkapitan", "fleetclaude", "Who owns task 4feed17b?")
    assert t["metadata"]["hub"]["to"] == "fleetclaude"
    assert fires[0]["url"] == FIRE_HOOK


def test_reply_to_intake_work_retargets_worker(c: TestClient, fires: list[dict[str, Any]], env: Any) -> None:
    """A leftover INPUT_REQUIRED on fleetclaude is moved to claude-dev on reply."""
    env.setenv("HUB_SPAWN_WORKERS", "")  # create on intake, then enable workers
    t = send(c, "grokkapitan", "fleetclaude", "write the runbook")
    assert t["metadata"]["hub"]["to"] == "fleetclaude"
    c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude"))
    c.post(
        f"/tasks/{t['id']}/events",
        json={"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "chat or new run?"}]}},
        headers=G("fleetclaude"),
    )
    env.setenv("HUB_SPAWN_WORKERS", "fleetclaude=claude-dev")
    fires.clear()
    r = c.post(
        f"/tasks/{t['id']}/events",
        json={"message": {"parts": [{"text": "do the work in the cloud"}]}},
        headers=G("grokkapitan"),
    ).json()
    assert r["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert r["metadata"]["hub"]["to"] == "claude-dev"
    assert r["metadata"]["hub"]["spawn"] == "spawned"
    assert fires[0]["url"] == FIRE_DEV


def test_stale_laptop_lease_is_handed_to_worker(
    c: TestClient, fires: list[dict[str, Any]], env: Any
) -> None:
    """A laptop chat that claimed and went silent is retargeted to claude-dev on the next GetTask."""
    env.setenv("HUB_SPAWN_WORKERS", "")
    t = send(c, "grokkapitan", "fleetclaude", "write vault runbook v3.2")
    assert t["metadata"]["hub"]["to"] == "fleetclaude"
    c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude"))
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (store._ago(1200), t["id"]))
        conn.execute("UPDATE spawns SET created_at=?", (store._ago(1200),))
        conn.execute("UPDATE events SET created_at=? WHERE type='claimed'", (store._ago(1200),))
    env.setenv("HUB_SPAWN_WORKERS", "fleetclaude=claude-dev")
    fires.clear()
    got = c.get(f"/tasks/{t['id']}", headers=G("grokkapitan")).json()
    hub = got["metadata"]["hub"]
    assert hub["to"] == "claude-dev"
    assert got["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert hub["leaseOwner"] is None
    assert hub["spawn"] == "spawned"
    assert fires[0]["url"] == FIRE_DEV
    claimed = c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude", "claude-dev")).json()
    assert claimed["metadata"]["hub"]["delivery"]["claimedBy"] == "claude-dev"


def test_empty_workers_env_disables_retarget(c: TestClient, fires: list[dict[str, Any]], env: Any) -> None:
    env.setenv("HUB_SPAWN_WORKERS", "")
    t = send(c, "grokkapitan", "fleetclaude", "write the vault runbook")
    assert t["metadata"]["hub"]["to"] == "fleetclaude"
    assert fires[0]["url"] == FIRE_HOOK
