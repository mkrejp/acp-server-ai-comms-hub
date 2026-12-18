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


FIRE_DEV2 = "https://api.anthropic.com/v1/claude_code/routines/trig_01DEV2DEV2DEV2DEV2DEV2DE/fire"
TOKEN_DEV2 = "sk-ant-oat01-dev2-token-xxxxxxxxxxxxxxxx"


def test_curcoderalpha_without_key_is_skipped_for_claude_dev(
    c: TestClient, fires: list[dict[str, Any]], env: pytest.MonkeyPatch
) -> None:
    """Both developers registered; Cursor kind is not wakeable without HUB_CURSOR_API_KEY."""
    env.setenv(
        "HUB_KNOWN_AGENTS",
        "fleetclaude:claude, claude-hook:claude, claude-dev:claude, "
        "curcoderalpha:cursor, grokkapitan:grok, grokragloader:grok",
    )
    from app import store
    store.ensure_agent("curcoderalpha", "cursor")
    t = send(c, "grokkapitan", "fleetclaude", "write vault runbook v3.2")
    assert t["metadata"]["hub"]["to"] == "claude-dev"
    assert fires[0]["url"] == FIRE_DEV


def test_busy_developer_loses_to_next_in_pool(
    c: TestClient, fires: list[dict[str, Any]], env: pytest.MonkeyPatch
) -> None:
    """A live lease on claude-dev sends the next work task to the next wakeable id."""
    env.setenv(
        "HUB_SPAWN_ROUTES",
        f"claude-hook={FIRE_HOOK}; claude-dev={FIRE_DEV}; claude-dev2={FIRE_DEV2}",
    )
    env.setenv("HUB_SPAWN_TOKEN_CLAUDE_DEV2", TOKEN_DEV2)
    env.setenv("HUB_SPAWN_WORKERS", "fleetclaude=claude-dev,claude-dev2")
    env.setenv(
        "HUB_KNOWN_AGENTS",
        "fleetclaude:claude, claude-hook:claude, claude-dev:claude, claude-dev2:claude, "
        "grokkapitan:grok, grokragloader:grok",
    )
    from app import store
    store.ensure_agent("claude-dev2", "claude")
    first = send(c, "grokkapitan", "fleetclaude", "write vault runbook v3.2")
    assert first["metadata"]["hub"]["to"] == "claude-dev"
    c.post(f"/tasks/{first['id']}/claim", headers=G("fleetclaude", "claude-dev"))
    fires.clear()
    second = send(c, "grokkapitan", "fleetclaude", "implement the schema change")
    assert second["metadata"]["hub"]["to"] == "claude-dev2"
    assert fires[0]["url"] == FIRE_DEV2


def test_explicit_assign_to_selects_named_developer(
    c: TestClient, fires: list[dict[str, Any]], env: pytest.MonkeyPatch
) -> None:
    """Sender metadata.assignTo wins over cheapest-first when that id is wakeable."""
    env.setenv(
        "HUB_SPAWN_ROUTES",
        f"claude-hook={FIRE_HOOK}; claude-dev={FIRE_DEV}; claude-dev2={FIRE_DEV2}",
    )
    env.setenv("HUB_SPAWN_TOKEN_CLAUDE_DEV2", TOKEN_DEV2)
    env.setenv("HUB_SPAWN_WORKERS", "fleetclaude=claude-dev,claude-dev2")
    from app import store
    store.ensure_agent("claude-dev2", "claude")
    t = send(
        c, "grokkapitan", "fleetclaude", "write vault runbook v3.2",
        assignTo="claude-dev2",
    )
    assert t["metadata"]["hub"]["to"] == "claude-dev2"
    assert fires[0]["url"] == FIRE_DEV2


def test_unclaimed_timeout_tries_next_developer(
    c: TestClient, fires: list[dict[str, Any]], env: pytest.MonkeyPatch
) -> None:
    """After PR #42 unclaimed grace, GetTask retargets to the next developer and fires them."""
    env.setenv(
        "HUB_SPAWN_ROUTES",
        f"claude-hook={FIRE_HOOK}; claude-dev={FIRE_DEV}; claude-dev2={FIRE_DEV2}",
    )
    env.setenv("HUB_SPAWN_TOKEN_CLAUDE_DEV2", TOKEN_DEV2)
    env.setenv("HUB_SPAWN_WORKERS", "fleetclaude=claude-dev,claude-dev2")
    env.setenv("HUB_SPAWN_UNCLAIMED_SECONDS", "60")
    from app import store
    store.ensure_agent("claude-dev2", "claude")
    t = send(c, "grokkapitan", "fleetclaude", "write vault runbook v3.2")
    assert t["metadata"]["hub"]["to"] == "claude-dev"
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at=? WHERE task_id=?", (store._ago(120), t["id"]))
    fires.clear()
    got = c.get(f"/tasks/{t['id']}", headers=G("grokkapitan")).json()
    hub = got["metadata"]["hub"]
    assert hub["to"] == "claude-dev2"
    assert hub["developerTried"] == ["claude-dev"]
    assert fires[0]["url"] == FIRE_DEV2
    claimed = c.post(f"/tasks/{t['id']}/claim", headers=G("fleetclaude", "claude-dev2")).json()
    assert claimed["metadata"]["hub"]["delivery"]["claimedBy"] == "claude-dev2"


def test_adding_a_developer_is_config_only(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new id in HUB_SPAWN_WORKERS + registry is enough; routing has no per-id branch."""
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_SPAWN_WORKERS", "fleetclaude=newcoder")
    monkeypatch.setenv(
        "HUB_SPAWN_ROUTES",
        f"newcoder={FIRE_DEV}",
    )
    monkeypatch.setenv("HUB_SPAWN_TOKEN_NEWCODER", TOKEN_DEV)
    from app import store
    store.init()
    store.ensure_agent("fleetclaude", "claude")
    store.ensure_agent("newcoder", "claude")
    dest, kind = routing.resolve_recipient("fleetclaude", "dev", "write a runbook")
    assert dest == "newcoder" and kind == "worker"
    assert "newcoder" in routing.pools()["fleetclaude"]
    assert routing.wakeable("newcoder")


def test_developers_roster_endpoint(c: TestClient) -> None:
    """HookClaudius reads GET /developers; no secrets in the body."""
    body = c.get("/developers", headers=G("grokkapitan")).json()
    ids = [row["id"] for row in body["developers"]]
    assert "claude-dev" in ids
    assert "curcoderalpha" in ids
    assert body["cursor"]["keyEnv"] == "HUB_CURSOR_API_KEY"
    assert body["cursor"]["enabled"] is False
    assert "key" not in body["cursor"]


def test_is_cursor_agent_covers_onboarded_cursor_ids(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kind=cursor and cursor* with a dirty/truncated kind wake; grok-kind tests do not."""
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.delenv("HUB_CURSOR_AGENTS", raising=False)
    from app import dispatch, store
    store.init()
    store.ensure_agent("curcoderalpha", "cursor")
    store.ensure_agent("cursorofficer", "agen")
    store.ensure_agent("cursorhelper", "agent")
    store.ensure_agent("cursorofficer-grok", "grok")
    assert routing.is_cursor_agent("curcoderalpha")
    assert routing.is_cursor_agent("cursorofficer")
    assert routing.is_cursor_agent("cursorhelper")
    assert not routing.is_cursor_agent("cursorofficer-grok")
    assert not routing.is_cursor_agent("fleetclaude")
    assert dispatch.kind_of("cursorofficer") == "cursor"
    assert dispatch.kind_of("cursorofficer-grok") == "gateway"
    monkeypatch.setenv("HUB_CURSOR_AGENTS", "hookclaudius-cloud")
    store.ensure_agent("hookclaudius-cloud", "agent")
    assert routing.is_cursor_agent("hookclaudius-cloud")
    assert dispatch.kind_of("hookclaudius-cloud") == "cursor"


def test_truncated_kind_is_repaired_on_later_gateway_call(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored ``agen`` kind is replaced when the gateway later sends a real kind."""
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    from app import store
    store.init()
    store.ensure_agent("cursorofficer", "agen")
    assert store.get_agent("cursorofficer")["kind"] == "agen"
    store.ensure_agent("cursorofficer", "cursor")
    assert store.get_agent("cursorofficer")["kind"] == "cursor"
