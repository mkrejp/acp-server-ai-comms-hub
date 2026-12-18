"""Dispatch (webhook-tasks-consumer): what is due, backoff, dead-letter, routed, Claude wakes, heartbeat."""

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from starlette.testclient import TestClient

GATEWAY = "gateway-key-0123456789-abcdefghijklmnop"
ADMIN = "admin-key-0123456789-abcdefghijklmnopqrstuv"
FIRE = "https://api.anthropic.com/v1/claude_code/routines/trig_01HOOKHOOKHOOKHOOKHOOKHO/fire"
TOKEN = "sk-ant-oat01-hook-token-xxxxxxxxxxxxxxxx"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k, v in {
        "HUB_DB_PATH": str(tmp_path / "hub.sqlite3"),
        "HUB_GATEWAY_KEY": GATEWAY,
        "HUB_ADMIN_KEY": ADMIN,
        "HUB_KNOWN_AGENTS": "fleetclaude:claude, claude-hook:claude, grokkapitan:grok, grokdocs:grok",
        "HUB_AGENT_DELEGATES": "fleetclaude=claude-*",
        "HUB_SPAWN_ENABLED": "true",
        "HUB_SPAWN_ROUTES": f"claude-hook={FIRE}",
        "HUB_SPAWN_TOKEN_CLAUDE_HOOK": TOKEN,
        "HUB_SPAWN_AGENTS": "claude-hook=grokkapitan",
        "HUB_SPAWN_ALIASES": "fleetclaude=claude-hook",
        "HUB_DISPATCH_ENABLED": "true",
        "HUB_DISPATCH_LOOP": "false",
        "HUB_DISPATCH_DRY_RUN": "false",
        "HUB_DISPATCH_WAKE_TARGETS": "claude-*=spawner; fleetclaude=spawner; *=gateway",
    }.items():
        monkeypatch.setenv(k, v)
    return monkeypatch


@pytest.fixture()
def fires(env):
    calls = []

    def fake(url, token, text):
        calls.append(text)
        return {"claude_code_session_id": "s", "claude_code_session_url": "https://claude.ai/code/s"}

    from app import spawner
    env.setattr(spawner, "_post_fire", fake)
    return calls


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        yield client


def G(who):
    return {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": who}


def send(c, who, to, text="do it", **meta):
    msg = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": text}]}
    if meta:
        msg["metadata"] = meta
    r = c.post(f"/agents/{to}/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                          "params": {"message": msg}}, headers=G(who))
    return r.json()["result"]["task"]


def at(minutes):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def test_backoff_then_dead_letter_without_route(c, env):
    from app import dispatch
    t = send(c, "grokkapitan", "grokdocs")
    out = dispatch.tick(at(0))
    assert out["results"] == [{"agent": "grokdocs", "result": "no_route", "tasks": 1}]
    assert dispatch.due(at(1))["agents"] == []          # backoff 3 min
    assert dispatch.due(at(1))["nextDue"] is not None
    for minutes in (20, 40):                             # past the coalescing window each time
        assert dispatch.tick(at(minutes))["results"][0]["result"] == "no_route"
    final = dispatch.tick(at(80))                        # past the claim deadline after 3 attempts
    assert final["results"] == [] and final["deadLettered"] == [t["id"]]
    later = dispatch.due(at(200))["agents"]
    assert [a["agent"] for a in later] == ["grokkapitan"]  # only the escalation, grokdocs stays dead
    assert later[0]["tasks"] == [final["escalation"]]
    st = c.get("/admin/dispatch/status", headers={"Authorization": f"Bearer {ADMIN}"}).json()
    row = next(a for a in st["agents"] if a["agent"] == "grokdocs")
    assert row["deadLetter"] == [t["id"]]


def _capped_task(c, env):
    """A task for claude-hook that arrives when the hourly run cap is used up by other roles' runs."""
    from app import store
    env.setenv("HUB_SPAWN_MAX_PER_HOUR", "1")
    with store.tx() as conn:
        conn.execute("INSERT INTO spawns(role, task_id, requested_by, status, created_at, updated_at) "
                     "VALUES ('claude-dev','x','grokkapitan','ok',?,?)", (store.now(), store.now()))
    t = send(c, "grokkapitan", "claude-hook")
    assert t["metadata"]["hub"]["spawn"] == "budget"
    return t


def _delivery(task_id):
    from app import store
    with store.connect() as conn:
        return dict(conn.execute("SELECT * FROM dispatch_deliveries WHERE task_id=?", (task_id,)).fetchone())


def _free_the_cap():
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")


def test_run_cap_costs_no_attempt_and_wakes_when_a_slot_frees(c, env, fires):
    from app import dispatch
    t = _capped_task(c, env)
    for minutes in (0, 4, 14, 42, 80, 120):              # past 4 tries and past the claim deadline
        out = dispatch.tick(at(minutes))
        assert out["deadLettered"] == []
        assert {"agent": "claude-hook", "result": "no_route", "tasks": 1} in out["results"]
    d = _delivery(t["id"])
    assert (d["attempts"], d["phase"]) == (0, "pending") and fires == []
    assert "claude-hook" not in [a["agent"] for a in dispatch.due(at(121))["agents"]]  # every 3 min, not every tick
    row = next(a for a in dispatch.status()["agents"] if a["agent"] == "claude-hook")
    assert (row["pending"], row["heldByCap"], row["deadLetter"]) == (1, 1, [])
    assert "claude-hook" not in dispatch.status()["health"]  # a used-up cap is not a broken agent
    _free_the_cap()
    assert {"agent": "claude-hook", "result": "woke", "tasks": 1} in dispatch.tick(at(124))["results"]
    assert len(fires) == 1 and _delivery(t["id"])["attempts"] == 1


def test_run_cap_past_the_deadline_is_escalated_once_per_task(c, env, fires):
    from app import dispatch, store
    t = _capped_task(c, env)
    assert dispatch.tick(at(0))["escalation"] is None
    first = dispatch.tick(at(40))["escalation"]          # HALF/FULL claim deadline is 30 min, SLOW 90
    first = first or dispatch.tick(at(95))["escalation"]
    assert first
    with store.connect() as conn:
        meta = conn.execute("SELECT metadata_json FROM tasks WHERE id=?", (first,)).fetchone()[0]
    assert t["id"] in meta
    for minutes in (200, 400):                           # past the escalation rate limit, still held
        assert dispatch.tick(at(minutes))["escalation"] is None
    assert _delivery(t["id"])["phase"] == "pending"


def test_run_cap_does_not_use_up_the_last_real_attempt(c, env, fires):
    from app import dispatch, store
    t = _capped_task(c, env)
    dispatch.tick(at(0))
    with store.tx() as conn:                             # three real failures before the cap filled up
        conn.execute("UPDATE dispatch_deliveries SET attempts=3 WHERE task_id=?", (t["id"],))
    assert dispatch.tick(at(100))["deadLettered"] == []
    _free_the_cap()
    assert {"agent": "claude-hook", "result": "woke", "tasks": 1} in dispatch.tick(at(104))["results"]


def test_dry_run_wakes_nobody_and_does_not_spend_attempts(c, env, fires):
    env.setenv("HUB_DISPATCH_DRY_RUN", "true")
    from app import dispatch
    send(c, "grokkapitan", "fleetclaude")
    fires.clear()                                        # the request path fired; the loop must not
    from app import store
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")
    out = dispatch.tick(at(0))
    assert out["results"][0]["result"] == "dry_run" and fires == []
    assert dispatch.status()["wakesToday"] == 0


def test_fleetclaude_wakes_hookclaudius_once(c, env, fires):
    from app import dispatch
    t1 = send(c, "grokkapitan", "fleetclaude")
    assert t1["metadata"]["hub"]["spawn"] == "spawned"   # the request path already fired
    fires.clear()
    from app import store
    with store.tx() as conn:                             # pretend the run ended without touching it
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")
    out = dispatch.tick(at(0))
    assert out["results"] == [{"agent": "fleetclaude", "result": "woke", "tasks": 1}]
    assert len(fires) == 1 and "to=fleetclaude" in fires[0]
    send(c, "grokkapitan", "fleetclaude")                # new work inside the window: coalesced
    assert dispatch.due(at(5))["agents"] == []


def test_routed_task_is_not_woken_again(c, env):
    from app import dispatch
    t = send(c, "grokkapitan", "grokdocs")
    msg = {"messageId": "r", "role": "ROLE_AGENT", "parts": [{"text": "routed to Claude/x"}], "taskId": t["id"]}
    c.post("/agents/grokdocs/a2a", json={"jsonrpc": "2.0", "id": 2, "method": "SendMessage",
                                          "params": {"message": msg}}, headers=G("grokdocs"))
    assert dispatch.due(at(0))["agents"] == []
    assert dispatch.status()["agents"][0]["routed"] == 1


def test_expired_lease_is_due_again_and_claim_resets(c, env):
    from app import dispatch, store
    t = send(c, "grokkapitan", "grokdocs")
    dispatch.tick(at(0))
    c.post(f"/tasks/{t['id']}/claim", json={"leaseSeconds": 60}, headers=G("grokdocs"))
    assert dispatch.due(at(0.5))["agents"] == []         # live lease
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET lease_until='2000-01-01T00:00:00.000000Z' WHERE id=?", (t["id"],))
    due = dispatch.due(at(30))
    assert due["agents"][0]["tasks"] == [t["id"]] and due["agents"][0]["attempt"] == 1


def test_stop_only_wakes_for_marek(c, env):
    from app import dispatch, store
    from app import pace
    send(c, "grokkapitan", "grokdocs")
    store.update_pace(lambda doc: {**doc, "levers": {**doc["levers"], **pace.PRESETS["stop"]}})
    plan = dispatch.due(at(0))
    assert plan["pace"] == "stop" and plan["agents"] == []


def test_dispatch_retries_spawn_after_unclaimed_timeout(
    c: TestClient, env: Any, fires: list[str]
) -> None:
    """A Claude wake that nobody claimed must fire again once the startup grace expires."""
    from app import dispatch, store

    env.setenv("HUB_SPAWN_UNCLAIMED_SECONDS", "60")
    t = send(c, "grokkapitan", "fleetclaude")
    assert t["metadata"]["hub"]["spawn"] == "spawned"
    fires.clear()
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at=?", (store._ago(120),))
    out = dispatch.tick(at(0))
    assert out["results"] == [{"agent": "fleetclaude", "result": "woke", "tasks": 1}]
    assert len(fires) == 1


def test_heartbeat_renews_lease(c, env):
    from app import store
    t = send(c, "grokkapitan", "grokdocs")
    c.post(f"/tasks/{t['id']}/claim", json={"leaseSeconds": 60}, headers=G("grokdocs"))
    before = store.get_task(t["id"], "grokdocs")["metadata"]["hub"]["leaseUntil"]
    c.post(f"/tasks/{t['id']}/events", json={"state": "TASK_STATE_WORKING"}, headers=G("grokdocs"))
    after = store.get_task(t["id"], "grokdocs")["metadata"]["hub"]["leaseUntil"]
    assert after > before


def test_idempotency_key_returns_same_task(c, env):
    a = send(c, "grokkapitan", "grokdocs", idempotencyKey="board:x:1")
    b = send(c, "grokkapitan", "grokdocs", idempotencyKey="board:x:1")
    assert a["id"] == b["id"]
    assert send(c, "grokkapitan", "grokdocs", idempotencyKey="board:x:2")["id"] != a["id"]


def test_disabled_answers_404(c, env):
    env.setenv("HUB_DISPATCH_ENABLED", "false")
    r = c.get("/admin/dispatch/status", headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 404


def test_failed_hookclaudius_wake_escalates_and_marks_failing(c, env):
    from app import dispatch, spawner, store

    def boom(url, token, text):
        raise OSError("down")

    env.setattr(spawner, "_post_fire", boom)
    send(c, "grokkapitan", "fleetclaude")                 # the request path fails too
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")
    out = dispatch.tick(at(0))
    assert out["results"][0]["result"] == "failed" and out["escalation"]
    st = dispatch.status()
    assert st["health"]["claude-hook"]["state"] == "failing"
    assert [a["agent"] for a in st["alerts"]] == ["claude-hook"]
    esc = store.get_task(out["escalation"], "grokkapitan")
    assert esc["metadata"]["hub"]["to"] == "grokkapitan" and esc["metadata"]["hub"]["skill"] == "dispatch-escalation"
    # a second failure inside the hour does not escalate again
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")
    assert dispatch.tick(at(20))["escalation"] is None
    # a successful wake clears the alert
    env.setattr(spawner, "_post_fire", lambda u, t, x: {"claude_code_session_url": "https://claude.ai/code/s"})
    with store.tx() as conn:
        conn.execute("UPDATE spawns SET created_at='2000-01-01T00:00:00.000000Z'")
    assert dispatch.tick(at(60))["results"][0]["result"] == "woke"
    assert dispatch.status()["alerts"] == []


def test_dead_letter_escalates_once(c, env):
    from app import dispatch
    t = send(c, "grokkapitan", "grokdocs")
    for minutes in (0, 20, 40):
        dispatch.tick(at(minutes))
    out = dispatch.tick(at(80))
    assert out["deadLettered"] == [t["id"]] and out["escalation"]
    assert dispatch.status()["health"]["grokdocs"]["state"] == "failing"


def test_fleet_cap_follows_pace(env):
    from app import dispatch
    assert [dispatch._fleet_day_cap(p) for p in ("slow", "dev_slow", "half", "full")] == [100, 100, 150, 200]
    env.setenv("HUB_DISPATCH_FLEET_DAY_CAP", "120")
    assert dispatch._fleet_day_cap("full") == 120 and dispatch._fleet_day_cap("slow") == 100


def test_fleet_cap_follows_pace(c, env):
    from app import dispatch
    assert [dispatch._fleet_day_cap(p) for p in ("slow", "dev_slow", "half", "full")] == [100, 150, 150, 200]
    env.setenv("HUB_DISPATCH_FLEET_DAY_CAP", "30")
    assert dispatch._fleet_day_cap("full") == 30
    env.setenv("HUB_DISPATCH_FLEET_DAY_CAP", "500")
    assert dispatch._fleet_day_cap("slow") == 100


def test_dry_run_logs_inventory_once(c, env, caplog):
    env.setenv("HUB_DISPATCH_DRY_RUN", "true")
    import logging
    from app import dispatch
    dispatch._last_inventory = None
    t = send(c, "grokkapitan", "grokdocs", text="secret text must not be logged")
    with caplog.at_level(logging.INFO, logger="acp-hub"):
        dispatch.tick(at(0))
        dispatch.tick(at(5))
    lines = [r.getMessage() for r in caplog.records if "dispatch.dry_task" in r.getMessage()]
    assert len(lines) == 1 and t["id"][:8] in lines[0] and "secret text" not in lines[0]


# --- admin: bulk cancel and purge ---------------------------------------------

def A():
    return {"Authorization": f"Bearer {ADMIN}"}


def test_admin_bulk_cancel_and_purge(c):
    t1 = send(c, "grokdocs", "grokkapitan", "one")["id"]
    t2 = send(c, "grokdocs", "grokkapitan", "two")["id"]
    t3 = send(c, "grokkapitan", "grokdocs", "other sender")["id"]
    # Refused: no selector, bad types, non-admin.
    assert c.post("/admin/tasks/cancel", headers=A(), json={}).status_code == 400
    assert c.post("/admin/tasks/cancel", headers=A(), json={"ids": "x"}).status_code == 400
    assert c.post("/admin/tasks/cancel", headers=A(), json={"from": "grokdocs", "dryRun": "no"}).status_code == 400
    assert c.post("/admin/tasks/cancel", headers=G("grokdocs"), json={"from": "grokdocs"}).status_code == 403
    # Dry run is the default and changes nothing.
    r = c.post("/admin/tasks/cancel", headers=A(), json={"from": "grokdocs"}).json()
    assert r["dryRun"] is True and r["count"] == 2 and not {"text", "parts"} & set(r["tasks"][0])
    assert c.get(f"/tasks/{t1}", headers=A()).json()["status"]["state"] != "TASK_STATE_CANCELED"
    # Purge never touches live tasks.
    assert c.post("/admin/tasks/purge", headers=A(), json={"ids": [t1], "dryRun": False}).json()["count"] == 0
    assert c.get(f"/tasks/{t1}", headers=A()).status_code == 200
    # Real cancel, by filter; the other sender's task stays.
    r = c.post("/admin/tasks/cancel", headers=A(), json={"from": "grokdocs", "dryRun": False}).json()
    assert r["count"] == 2 and not r["dryRun"]
    assert c.get(f"/tasks/{t1}", headers=A()).json()["status"]["state"] == "TASK_STATE_CANCELED"
    assert c.get(f"/tasks/{t3}", headers=A()).json()["status"]["state"] != "TASK_STATE_CANCELED"
    # Already terminal: a second cancel finds nothing.
    assert c.post("/admin/tasks/cancel", headers=A(), json={"ids": [t1], "dryRun": False}).json()["count"] == 0
    # Purge the finished ones for good; one metadata-only audit event is left.
    r = c.post("/admin/tasks/purge", headers=A(), json={"ids": [t1, t2, t3], "dryRun": False}).json()
    assert r["count"] == 2
    assert c.get(f"/tasks/{t1}", headers=A()).status_code == 404
    assert c.get(f"/tasks/{t3}", headers=A()).status_code == 200
    from app import store
    with store.connect() as conn:
        ev = conn.execute("SELECT type, payload_json FROM events WHERE task_id=?", (t1,)).fetchall()
        assert [e["type"] for e in ev] == ["purged"] and "one" not in ev[0]["payload_json"]
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE task_id=?", (t1,)).fetchone()[0] == 0

# --- wake targets and the digest for Kapitán (be27f295 / 6354f037) -------------------------

KNOWN = ("fleetclaude:claude, claude-hook:claude, grokkapitan:grok, grokdocs:grok, fleetgrok:grok, "
         "boardingcoord:service, dobbiedot:chatgpt, codex:agent")
REC_MAP = ("claude-*=spawner; fleetclaude=spawner; grokklicnik=gateway; grok*=digest:grokkapitan; "
           "grokkapitan=gateway; fleetgrok=spawner>gateway; boardingcoord=spawner>gateway; *=none")


def test_wake_target_map_defaults(env):
    env.delenv("HUB_DISPATCH_WAKE_TARGETS")
    from app import dispatch
    t = dispatch.target_of
    # No env: the behaviour from before the digest work (Claude roles spawn, everyone else the gateway).
    assert t("claude-ragw") == "spawner" and t("fleetclaude") == "spawner"
    assert t("grokdocs") == "gateway" and t("fleetgrok") == "gateway" and t("boardingcoord") == "gateway"
    # The decided map is opt-in through the env variable; fleetgrok and boardingcoord are never none.
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", REC_MAP + "; grokdocs=gateway; bad; x=nope; y=spawner>spawner")
    assert t("grokdocs") == "gateway" and t("grokklicnik") == "gateway"
    assert t("grokucetni") == "digest:grokkapitan" and t("dobbiedot") == "none"
    assert t("fleetgrok") == "spawner" and dispatch.fallback_of("fleetgrok") == "gateway"
    assert t("boardingcoord") == "spawner" and dispatch.fallback_of("boardingcoord") == "gateway"
    assert dispatch.fallback_of("grokdocs") is None and t("y") == "none"


def test_grok_digest_swallows_klicnik_without_exact_gateway(env):
    """Without grokklicnik=gateway, grok* digest wins: INPUT_REQUIRED still needs the lodge webhook."""
    env.setenv(
        "HUB_DISPATCH_WAKE_TARGETS",
        "claude-*=spawner; fleetclaude=spawner; grok*=digest:grokkapitan; "
        "grokkapitan=gateway; fleetgrok=spawner>gateway; boardingcoord=spawner>gateway; *=none",
    )
    from app import dispatch
    assert dispatch.target_of("grokklicnik") == "digest:grokkapitan"
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", REC_MAP)
    assert dispatch.target_of("grokklicnik") == "gateway"
    assert dispatch.target_of("grokucetni") == "digest:grokkapitan"


@pytest.fixture()
def digest_env(env):
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", "grok*=digest:grokkapitan; grokkapitan=gateway; *=none")
    env.setenv("HUB_KNOWN_AGENTS", "fleetclaude:claude, grokkapitan:grok, grokdocs:grok, grokucetni:grok, codex:agent")
    return env


def test_digest_groups_grok_tasks_and_respects_window(digest_env, c):
    from app import dispatch, store
    sent = []
    digest_env.setattr(dispatch, "send_digest_via_gateway", lambda d: sent.append(d) or "woke")
    a = send(c, "codex", "grokdocs", text="please review docs")
    b = send(c, "codex", "grokucetni", text="ledger check")
    out = dispatch.tick(at(0))
    assert len(sent) == 1 and sent[0]["lead"] == "grokkapitan" and sent[0]["total"] == 2
    assert {i["to"] for i in sent[0]["items"]} == {"grokdocs", "grokucetni"}
    import json as _json
    leaked = dispatch._one_line(_json.dumps([{"text": "token sk-ant-api03-" + "x" * 40}]))
    assert "x" * 40 not in leaked
    assert {r["via"] for r in out["results"]} == {"grokkapitan"}
    assert dispatch.status()["wakesToday"] == 1           # one digest = one wake
    # a new task inside the window (HALF: 30 min) waits; after the window it goes out
    send(c, "codex", "grokdocs", text="another")
    dispatch.tick(at(10))
    assert len(sent) == 1
    dispatch.tick(at(45))
    assert len(sent) == 2 and sent[1]["total"] == 3
    assert sent[1]["idempotency_key"] != sent[0]["idempotency_key"]


def test_digest_unchanged_is_not_resent(digest_env, c):
    from app import dispatch
    sent = []
    digest_env.setattr(dispatch, "send_digest_via_gateway", lambda d: sent.append(d) or "woke")
    send(c, "codex", "grokdocs")
    dispatch.tick(at(0))
    from app import store
    with store.tx() as conn:                               # make the task due again with nothing changed
        conn.execute("UPDATE dispatch_deliveries SET next_attempt_at='2000-01-01T00:00:00.000000Z'")
    dispatch.tick(at(60))
    assert len(sent) == 1


def test_digest_urgent_merge_skips_window(digest_env, c):
    from app import dispatch
    sent = []
    digest_env.setattr(dispatch, "send_digest_via_gateway", lambda d: sent.append(d) or "woke")
    send(c, "codex", "grokdocs")
    dispatch.tick(at(0))
    send(c, "codex", "grokucetni", text="merge it", intent="merge")   # gated: waits for Marek
    dispatch.tick(at(5))
    assert len(sent) == 2 and sent[1]["urgent"] is True
    assert any(i.get("urgent") and "merge" in i["state"] for i in sent[1]["items"])


def test_none_targets_are_never_woken(digest_env, c):
    from app import dispatch
    send(c, "grokdocs", "codex")
    assert dispatch.due(at(0))["agents"] == []


def test_digest_dry_run_sends_nothing(digest_env, c):
    digest_env.setenv("HUB_DISPATCH_DRY_RUN", "true")
    from app import dispatch
    sent = []
    digest_env.setattr(dispatch, "send_digest_via_gateway", lambda d: sent.append(d) or "woke")
    send(c, "codex", "grokdocs")
    out = dispatch.tick(at(0))
    assert sent == [] and out["results"][0]["result"] == "dry_run"


def test_fallback_spawner_then_gateway(env, fires):
    env.setenv("HUB_KNOWN_AGENTS", KNOWN)
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", REC_MAP)
    from app import dispatch
    from app.main import app
    gw = []
    env.setattr(dispatch, "wake_via_gateway", lambda a, t, n: gw.append(a) or "woke")
    with TestClient(app) as c:
        send(c, "codex", "fleetgrok")
        send(c, "codex", "boardingcoord")
        out = dispatch.tick(at(0))
    # No spawn route for either: the spawner answers no_route, the gateway fallback wakes them.
    assert sorted(gw) == ["boardingcoord", "fleetgrok"]
    assert {r["agent"]: r["result"] for r in out["results"]} == {"boardingcoord": "woke", "fleetgrok": "woke"}


def test_fallback_failed_stays_failed_and_respects_cap(env, fires):
    env.setenv("HUB_KNOWN_AGENTS", KNOWN)
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", REC_MAP)
    env.setenv("HUB_DISPATCH_FLEET_DAY_CAP", "1")
    from app import dispatch
    from app.main import app
    gw = []
    env.setattr(dispatch, "wake_via_gateway", lambda a, t, n: gw.append(a) or "failed")
    with TestClient(app) as c:
        send(c, "codex", "fleetgrok")
        send(c, "codex", "boardingcoord")
        out = dispatch.tick(at(0))
    # One gateway wake fits under the cap; the second fallback is held, not sent.
    assert len(gw) == 1
    results = {r["agent"]: r["result"] for r in out["results"]}
    assert sorted(results.values()) == ["failed", "no_route"]


def test_none_target_task_is_dead_lettered_and_escalated(env, fires):
    env.setenv("HUB_KNOWN_AGENTS", KNOWN)
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", REC_MAP)
    from app import dispatch
    from app.main import app
    with TestClient(app) as c:
        t = send(c, "grokdocs", "dobbiedot")["id"]
        assert dispatch.tick(at(0))["deadLettered"] == []            # still within the claim deadline
        out = dispatch.tick(at(100))                                  # past it (90 min at this pace)
        assert out["deadLettered"] == [t] and out["escalation"]
        assert dispatch.tick(at(200))["deadLettered"] == []           # once, not every tick
        st = c.get("/admin/dispatch/status", headers={"Authorization": f"Bearer {ADMIN}"}).json()
        assert any(a["agent"] == "dobbiedot" for a in st["alerts"])


def test_none_target_dry_run_has_no_side_effects(env, fires):
    env.setenv("HUB_KNOWN_AGENTS", KNOWN)
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", REC_MAP)
    env.setenv("HUB_DISPATCH_DRY_RUN", "true")
    from app import dispatch
    from app.main import app
    with TestClient(app) as c:
        send(c, "grokdocs", "dobbiedot")
        assert dispatch.tick(at(300))["deadLettered"] == []


def test_urgent_gated_task_triggers_a_digest_by_itself(digest_env, c):
    from app import dispatch
    sent = []
    digest_env.setattr(dispatch, "send_digest_via_gateway", lambda d: sent.append(d) or "woke")
    send(c, "codex", "grokdocs", text="merge it", intent="merge")    # gated at once: no other task is due
    assert dispatch.due(at(0))["agents"] == []
    dispatch.tick(at(0))
    assert len(sent) == 1 and sent[0]["urgent"] is True and sent[0]["items"][0]["to"] == "grokdocs"
    dispatch.tick(at(1))
    assert len(sent) == 1                                              # unchanged, not resent


def test_digest_counts_against_the_fleet_cap(digest_env, c):
    digest_env.setenv("HUB_DISPATCH_FLEET_DAY_CAP", "1")
    from app import dispatch, store
    sent = []
    digest_env.setattr(dispatch, "send_digest_via_gateway", lambda d: sent.append(d) or "woke")
    send(c, "codex", "grokdocs")
    dispatch.tick(at(0))
    assert len(sent) == 1
    send(c, "codex", "grokucetni")
    out = dispatch.tick(at(40))                                        # window over, cap (1) used up
    assert len(sent) == 1 and out["heldDigests"] == ["grokkapitan"]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM dispatch_wakes WHERE result='woke'").fetchone()[0] == 1


def test_fallback_does_not_override_an_intentional_spawn_skip(env, fires):
    env.setenv("HUB_KNOWN_AGENTS", KNOWN)
    env.setenv("HUB_DISPATCH_WAKE_TARGETS", "fleetclaude=spawner>gateway; *=none")
    env.setenv("HUB_SPAWN_ENABLED", "false")        # the spawner is switched off on purpose
    from app import dispatch
    from app.main import app
    gw = []
    env.setattr(dispatch, "wake_via_gateway", lambda a, t, n: gw.append(a) or "woke")
    with TestClient(app) as c:
        send(c, "codex", "fleetclaude")
        out = dispatch.tick(at(0))
    assert gw == [] and out["results"][0]["result"] == "no_route"


def test_one_tick_cannot_pass_the_fleet_cap(digest_env, c):
    digest_env.setenv("HUB_DISPATCH_FLEET_DAY_CAP", "1")
    digest_env.setenv("HUB_DISPATCH_WAKE_TARGETS", "grok*=digest:grokkapitan; grokkapitan=gateway; codex=gateway; *=none")
    from app import dispatch
    sent, gw = [], []
    digest_env.setattr(dispatch, "send_digest_via_gateway", lambda d: sent.append(d) or "woke")
    digest_env.setattr(dispatch, "wake_via_gateway", lambda a, t, n: gw.append(a) or "woke")
    send(c, "grokdocs", "codex")          # a plain gateway wake: takes the only slot
    send(c, "codex", "grokdocs")          # would be a digest: must be held, not sent beyond the cap
    out = dispatch.tick(at(0))
    assert gw == ["codex"] and sent == [] and out["heldDigests"] == ["grokkapitan"]
