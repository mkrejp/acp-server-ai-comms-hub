"""Fleet pace: validation, store round-trip, spawner overrides, and the HTTP routes."""

import pytest
from starlette.testclient import TestClient

ADMIN = "pace-admin-key-0123456789-abcdefghijkl"
GATEWAY = "pace-gateway-key-0123456789-abcdefghij"
READ = "pace-read-key-0123456789-abcdefghijkl"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k, v in {
        "HUB_DB_PATH": str(tmp_path / "hub.sqlite3"),
        "HUB_ADMIN_KEY": ADMIN,
        "HUB_GATEWAY_KEY": GATEWAY,
        "HUB_PACE_READ_KEY": READ,
        "HUB_SPAWN_ENABLED": "true",
        "HUB_SPAWN_MAX_PER_HOUR": "6",
        "HUB_SPAWN_MAX_PER_DAY": "30",
    }.items():
        monkeypatch.setenv(k, v)
    return monkeypatch


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        yield client


# --- pace module -------------------------------------------------------------

def test_normalize_fills_defaults_and_rejects_unknown():
    from app import pace
    levers = pace.normalize_levers({"spawn": False})
    assert levers["spawn"] is False
    assert levers["maxHour"] == pace.PRESETS["half"]["maxHour"]  # default fills the rest
    assert levers["pausedAgents"] == []
    with pytest.raises(pace.PaceError):
        pace.normalize_levers({"nope": 1})
    with pytest.raises(pace.PaceError):
        pace.normalize_levers({"query": "openai"})
    with pytest.raises(pace.PaceError):
        pace.normalize_levers({"maxHour": -1})
    with pytest.raises(pace.PaceError):
        pace.normalize_levers({"spawn": "true"})  # string, not bool


def test_name_for_matches_presets_and_custom():
    from app import pace
    for name, preset in pace.PRESETS.items():
        assert pace.name_for(pace.normalize_levers(dict(preset))) == name
    custom = pace.normalize_levers({"maxHour": 7})
    assert pace.name_for(custom) == "custom"
    paused = pace.normalize_levers(dict(pace.PRESETS["half"], pausedAgents=["grokhf"]))
    assert pace.name_for(paused) == "custom"  # a pause is never a named preset


def test_validate_accepts_pace_name_and_overrides():
    from app import pace
    doc = pace.validate({"pace": "full"}, by="marek")
    assert doc["pace"] == "full" and doc["levers"]["chat"] is True and doc["setBy"] == "marek"
    doc2 = pace.validate({"pace": "full", "levers": {"chat": False}}, by="marek")
    assert doc2["pace"] == "custom" and doc2["levers"]["chat"] is False
    with pytest.raises(pace.PaceError):
        pace.validate({"pace": "ludicrous"}, by="marek")


# --- store round-trip --------------------------------------------------------

def test_dev_slow_preset_and_return_to_slow():
    from app import pace

    dev = pace.validate({"pace": "dev_slow"}, by="helm")
    assert dev["pace"] == "dev_slow"
    assert dev["levers"]["devOnly"] is True
    assert dev["levers"]["ingest"] == 1  # one development ingest at a time
    assert dev["levers"]["spawn"] is True

    slow = pace.validate({"pace": "slow"}, by="helm", previous=dev)
    assert slow["pace"] == "slow"
    assert not slow["levers"].get("devOnly", False)
    assert slow["levers"]["ingest"] == 1


def test_store_pace_roundtrip(env):
    from app import pace, store
    store.init()
    assert store.get_pace() is None
    doc = pace.validate({"pace": "slow"}, by="marek")
    store.set_pace(doc, "marek")
    assert store.get_pace()["pace"] == "slow"


# --- spawner reads the stored pace, env is the fallback ----------------------

def test_spawner_prefers_pace_then_env(env):
    from app import pace, spawner, store
    store.init()
    assert spawner.enabled() is True              # from env
    assert spawner.max_per_hour() == 6            # from env
    store.set_pace(pace.validate({"pace": "stop"}, by="marek"), "marek")
    assert spawner.enabled() is False             # pace may tighten
    assert spawner.max_per_hour() == 5 and spawner.max_per_day() == 10   # for hold-exempt tasks only
    store.set_pace(pace.validate({"levers": {"maxHour": 3}}, by="marek"), "marek")
    assert spawner.max_per_hour() == 3            # tighter than env 6
    assert spawner.enabled() is True              # this doc has no spawn:false (validated without `previous`)


def test_pace_never_loosens_env(env, monkeypatch):
    """QA H-1: ringing HALF/FULL must not enable spawning or lift a cap the operator set."""
    from app import pace, spawner, store
    store.init()
    monkeypatch.setenv("HUB_SPAWN_MAX_PER_HOUR", "2")
    monkeypatch.setenv("HUB_SPAWN_MAX_PER_DAY", "5")
    store.set_pace(pace.validate({"pace": "full"}, by="marek"), "marek")   # full = 12/h, 80/day, spawn on
    assert spawner.max_per_hour() == 2 and spawner.max_per_day() == 5       # env is the ceiling
    monkeypatch.delenv("HUB_SPAWN_ENABLED")
    assert spawner.enabled() is False                                       # pace cannot switch spawn ON
    monkeypatch.setenv("HUB_SPAWN_ENABLED", "true")
    assert spawner.enabled() is True


def test_spawner_paused_roles(env):
    from app import pace, spawner, store
    store.init()
    assert spawner.paused_roles() == set()
    store.set_pace(pace.validate({"levers": {"pausedAgents": ["Claude-RAGW"]}}, by="marek"), "marek")
    assert spawner.paused_roles() == {"claude-ragw"}


# --- HTTP routes -------------------------------------------------------------

def test_get_pace_needs_a_key_and_returns_default(c):
    assert c.get("/pace").status_code == 401
    r = c.get("/pace", headers={"Authorization": f"Bearer {READ}"})
    assert r.status_code == 200
    body = r.json()
    assert body["pace"] == "half" and body["setBy"] is None  # default before any set


def test_set_pace_is_admin_only_and_roundtrips(c):
    assert c.post("/admin/pace", json={"pace": "slow"}).status_code == 401
    assert c.post("/admin/pace", json={"pace": "slow"},
                  headers={"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "grokkapitan"}).status_code == 403
    r = c.post("/admin/pace", json={"pace": "full"}, headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200 and r.json()["pace"] == "full"
    got = c.get("/pace", headers={"Authorization": f"Bearer {ADMIN}"}).json()
    assert got["pace"] == "full" and got["setBy"] == "admin" and got["levers"]["chat"] is True


def test_individual_pause_is_conditional_and_survives_global_pace(c):
    from app import store

    store.ensure_agent("groktester")
    admin = {"Authorization": f"Bearer {ADMIN}"}
    path = "/admin/agents/groktester/pause"
    body = {"paused": True, "expectedVersion": 0}
    assert c.post(path, json=body).status_code == 401
    assert c.post("/admin/agents/unknown/pause", headers=admin, json=body).status_code == 404
    result = c.post(path, headers=admin, json=body)
    assert result.json()["levers"]["pausedAgents"] == ["groktester"]
    assert result.json()["version"] == 1
    assert c.post(path, headers=admin, json=body).status_code == 409
    assert c.post(path, headers=admin, json={**body, "expectedVersion": 1}).json()["version"] == 1
    ring = c.post("/admin/pace", headers=admin, json={"pace": "full"}).json()
    assert ring["levers"]["pausedAgents"] == ["groktester"]
    resumed = c.post(path, headers=admin, json={"paused": False, "expectedVersion": ring["version"]})
    assert resumed.json()["levers"]["pausedAgents"] == []


def test_paused_worker_can_drain_but_cannot_start_new_work(c):
    from app import store

    worker = "groktester"
    store.ensure_agent("helm")
    store.ensure_agent(worker)
    message = {"role": "user", "parts": [{"text": "Test task"}]}
    active = store.create_task("helm", worker, message)["id"]
    queued = store.create_task("helm", worker, message)["id"]
    store.claim(active, worker, 60)
    store.set_agent_pause(worker, True, 0, "admin")

    assert store.mailbox(worker)["pausePolicy"] == {
        "agent": worker, "paused": True, "commandVersion": 1, "acknowledged": False, "paceLimit": None,
    }
    assert store.mailbox(worker)["inbox"] == []
    assert c.get("/admin/agents/pause").status_code == 401
    snapshot = c.get(f"/admin/agents/{worker}/pause", headers=A).json()
    row = snapshot["agents"][0]
    assert row.pop("lastSeenAt") == store.get_agent(worker)["lastSeenAt"]
    assert row.pop("pausedAt") and row.pop("workStartedAt") and row.pop("lastActiveAt")
    assert row.pop("resumedAt") is None and row.pop("workStoppedAt") is None
    assert row.pop("autoPaused") is False
    assert snapshot["agents"] == [{"agent": worker, "name": worker, "kind": "agent", "paused": True,
                                   "activeLeases": 1, "pendingSpawns": 0, "commandVersion": 1, "ack": None, "controllable": True,
                                   "manuallyPaused": True, "paceLimit": None, "lastSession": None}]
    with pytest.raises(store.HubError, match="paused for new work"):
        store.claim(queued, worker, 60)
    with pytest.raises(store.HubError, match="paused for new work"):
        store.post_event(queued, worker, state=store.WORKING)
    assert store.reserve_spawn(worker, queued, "helm", active_window=60,
                               max_per_hour=4, max_per_day=8) == (None, "paused")
    store.claim(active, worker, 60)
    assert store.post_event(active, worker, state=store.COMPLETED)["status"]["state"] == store.COMPLETED
    assert store.agent_pause_snapshot(worker)["agents"][0]["activeLeases"] == 0


@pytest.mark.parametrize("global_pace", ["stop", "standby"])
def test_worker_and_relay_receive_policy_without_waking_workers(c, env, global_pace):
    from app import store

    env.setenv("HUB_PAUSE_RELAY_AGENTS", "relay")
    worker = {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "worker"}
    relay = {**worker, "X-Act-As": "relay"}
    assert c.get("/agents/me/pause", headers=R).status_code == 401
    assert c.get("/agents/pause-feed", headers=worker).status_code == 403
    ring = c.post("/admin/pace", headers=A, json={"pace": global_pace}).json()
    path = "/admin/agents/worker/pause"
    assert c.post(path, headers=relay, json={"paused": True, "expectedVersion": ring["version"]}).status_code == 403
    paused = c.post(path, headers=A, json={"paused": True, "expectedVersion": ring["version"]}).json()

    own = c.get("/agents/me/pause", headers=worker)
    assert own.json()["agents"] == [{"agent": "worker", "paused": True, "commandVersion": paused["version"], "paceLimit": None}]
    assert own.json()["globalPace"] == global_pace
    assert c.get("/agents/me/pause", headers={**worker, "If-None-Match": own.headers["etag"]}).status_code == 304
    assert {"agent": "worker", "paused": True, "commandVersion": paused["version"], "paceLimit": None} in c.get("/agents/pause-feed", headers=relay).json()["agents"]
    assert c.get("/pace", headers=R).json()["globalPace"] == global_pace

    resumed = c.post(path, headers=A, json={"paused": False, "expectedVersion": paused["version"]}).json()
    feed = c.get("/agents/pause-feed", headers=relay).json()
    assert feed["version"] == resumed["version"] and feed["globalPace"] == global_pace
    assert {"agent": "worker", "paused": False, "commandVersion": resumed["version"], "paceLimit": None} in feed["agents"]
    assert store.spawn_stats()["last24h"] == []


def test_set_pace_rejects_bad_body(c):
    r = c.post("/admin/pace", json={"pace": "ludicrous"}, headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_PARAMS"


def test_gateway_key_may_read_but_not_set(c):
    assert c.get("/pace", headers={"Authorization": f"Bearer {GATEWAY}"}).status_code == 200


# --- QA follow-ups -----------------------------------------------------------

def test_ring_keeps_paused_agents_and_levers_patch(env):
    """QA P-3: a ring must not wipe pausedAgents; a levers-only body patches the previous levers."""
    from app import pace
    first = pace.validate({"levers": {"pausedAgents": ["grokhf"], "rateTokenPerMin": 25}}, by="m")
    named = pace.validate({"pace": "full"}, by="m", previous=first)
    assert named["levers"]["pausedAgents"] == ["grokhf"] and named["levers"]["rateTokenPerMin"] == 120
    explicit = pace.validate({"pace": "full", "levers": {"pausedAgents": []}}, by="m", previous=first)
    assert explicit["levers"]["pausedAgents"] == []                          # caller can still clear it
    patched = pace.validate({"levers": {"maxHour": 3}}, by="m", previous=first)
    assert patched["levers"]["rateTokenPerMin"] == 25 and patched["levers"]["pausedAgents"] == ["grokhf"]
    assert pace.validate({"pace": "slow"}, by="m")["levers"]["pausedAgents"] == []   # nothing stored yet


def test_unhashable_pace_is_a_400_not_a_500(c):
    for bad in (["stop"], {"x": 1}, 5):
        r = c.post("/admin/pace", json={"pace": bad}, headers={"Authorization": f"Bearer {ADMIN}"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_PARAMS"


# --- version + delivery receipts ----------------------------------------------

A = {"Authorization": f"Bearer {ADMIN}"}
R = {"Authorization": f"Bearer {READ}"}


def test_version_increments_per_ring_and_default_is_zero(c):
    assert c.get("/pace", headers=R).json()["version"] == 0
    assert c.post("/admin/pace", json={"pace": "stop"}, headers=A).json()["version"] == 1
    assert c.post("/admin/pace", json={"pace": "half"}, headers=A).json()["version"] == 2
    assert c.get("/pace", headers=R).json()["version"] == 2


def test_etag_returns_304_until_the_pace_changes(c):
    c.post("/admin/pace", json={"pace": "slow"}, headers=A)
    r = c.get("/pace", headers=R)
    etag = r.headers["etag"]
    assert c.get("/pace", headers={**R, "If-None-Match": etag}).status_code == 304
    c.post("/admin/pace", json={"pace": "full"}, headers=A)
    assert c.get("/pace", headers={**R, "If-None-Match": etag}).status_code == 200


def test_get_headers_and_ack_record_who_applied_what(c):
    c.post("/admin/pace", json={"pace": "stop"}, headers=A)                       # version 1
    c.get("/pace", headers={**R, "X-Agent-Id": "RAG-ingest", "X-Pace-Version": "1"})
    c.get("/pace", headers={**R, "X-Agent-Id": "cursor-a"})                        # read, applied nothing
    assert c.post("/pace/ack", json={"agent": "grokhf", "version": 1}, headers=R).status_code == 200
    got = c.get("/admin/pace/acks", headers=A).json()
    by = {a["agent"]: a for a in got["agents"]}
    assert got["version"] == 1 and by["rag-ingest"]["onCurrent"] is True and by["grokhf"]["onCurrent"] is True
    assert by["cursor-a"]["onCurrent"] is False and by["cursor-a"]["appliedVersion"] is None
    assert by["rag-ingest"]["latencySeconds"] >= 0
    c.post("/admin/pace", json={"pace": "half"}, headers=A)                       # version 2: everyone behind
    assert all(not a["onCurrent"] for a in c.get("/admin/pace/acks", headers=A).json()["agents"])


def test_ack_validation_and_auth(c):
    c.post("/admin/pace", json={"pace": "stop"}, headers=A)
    assert c.post("/pace/ack", json={"agent": "x", "version": 1}).status_code == 401
    for bad in ({"agent": "bad id!", "version": 1}, {"agent": "x", "version": "1"},
                {"agent": "x", "version": True}, {"agent": "x", "version": 99}, {"version": 1}):
        r = c.post("/pace/ack", json=bad, headers=R)
        assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_PARAMS", bad
    # a future version via the GET header is ignored, not recorded as applied
    c.get("/pace", headers={**R, "X-Agent-Id": "liar", "X-Pace-Version": "99"})
    by = {a["agent"]: a for a in c.get("/admin/pace/acks", headers=A).json()["agents"]}
    assert by["liar"]["appliedVersion"] is None


def test_acks_are_admin_only(c):
    assert c.get("/admin/pace/acks").status_code == 401
    assert c.get("/admin/pace/acks", headers=R).status_code == 401       # a read key is not an agent identity
    assert c.get("/admin/pace/acks", headers={"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "grokkapitan"}).status_code == 403


def test_agent_ack_reports_runtime_context_and_feedback(c):
    worker = {"Authorization": f"Bearer {GATEWAY}", "X-Act-As": "worker"}
    path = "/agents/me/pause/ack"
    c.get("/agents/me/pause", headers=worker)
    command = "/admin/agents/worker/pause"
    assert c.post(command, headers=A, json={"paused": True, "expectedVersion": 0}).status_code == 200
    report = {"commandVersion": 1, "model": "example-model", "contextWindowTokens": 200000,
              "contextUsedPercent": 37.5, "message": "Concern: a long-running task is still draining."}
    assert c.post(path, headers=R, json=report).status_code == 401
    assert c.post(path, headers=worker, json={**report, "contextUsedPercent": 101}).status_code == 400
    assert c.post(path, headers={**worker, "X-Act-As": "other"}, json=report).status_code == 409
    ack = c.post(path, headers=worker, json=report)
    assert ack.status_code == 200
    assert {key: ack.json()[key] for key in report} == report
    c.post("/admin/pace", headers=A, json={"pace": "stop"})
    row = c.get("/admin/agents/worker/pause", headers=A).json()["agents"][0]
    assert row["ack"] == ack.json() and row["commandVersion"] == 1
    assert c.post(command, headers=A, json={"paused": False, "expectedVersion": 2}).status_code == 200
    assert c.post(path, headers=worker, json=report).status_code == 409
    assert c.get("/admin/agents/worker/pause", headers=A).json()["agents"][0]["ack"] is None


def test_roster_shows_when_an_agent_was_seen_worked_and_was_paused(c):
    from app import autopause, store

    def row(agent="groktester"):
        return store.agent_pause_snapshot(agent)["agents"][0]

    store.ensure_agent("helm")
    store.ensure_agent("groktester")
    assert [row()[k] for k in ("pausedAt", "resumedAt", "workStartedAt", "workStoppedAt")] == [None] * 4
    task = store.create_task("helm", "groktester", {"role": "user", "parts": [{"text": "x"}]})["id"]
    store.claim(task, "groktester", 60)
    started = row()["workStartedAt"]
    assert started and row()["workStoppedAt"] is None and row()["lastActiveAt"] >= started
    store.post_event(task, "groktester", state=store.WORKING)
    assert row()["workStoppedAt"] is None                      # progress is not the end
    store.post_event(task, "groktester", state=store.COMPLETED)
    assert row()["workStoppedAt"] >= started
    assert row("helm")["workStoppedAt"] is None                # the requester did not do the work

    v = store.set_agent_pause("groktester", True, 0, "admin")["version"]
    first = row()
    assert first["pausedAt"] and first["resumedAt"] is None and first["autoPaused"] is False
    v = store.set_agent_pace_limit("groktester", "slow", v, "admin")["version"]
    assert row()["pausedAt"] == first["pausedAt"]              # a speed limit is not a pause
    store.set_agent_pause("groktester", False, v, "admin")
    assert row()["resumedAt"] >= first["pausedAt"] and row()["pausedAt"] == first["pausedAt"]
    with store.tx() as conn:
        autopause._save(conn, {"agents": {"groktester": {"since": store.now(), "period": store.now()}}}, autopause.KEY)
    assert row()["autoPaused"] is False                        # a leftover record does not mark a running agent


# --- run caps of 18 Dec 2026 -------------------------------------------------

def test_run_caps_per_speed():
    from app import pace
    assert {n: (p["maxHour"], p["maxDay"]) for n, p in pace.PRESETS.items()} == {
        "stop": (5, 10), "standby": (8, 20), "dev_slow": (20, 50), "slow": (10, 25), "half": (25, 100), "full": (50, 200)}


def _store_raw(store, levers):
    store.set_setting(store.PACE_KEY, {"pace": "x", "levers": levers, "setBy": "m", "setAt": "t", "version": 86,
                                       "agentPaceLimits": {"grokhf": "slow"}})
    with store.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key=?", (store.CAPS_KEY,))


@pytest.mark.parametrize("name,old", [("stop", (0, 0)), ("standby", (1, 4)), ("slow", (2, 10)), ("dev_slow", (2, 10)), ("half", (6, 30)), ("full", (12, 80))])
def test_a_speed_stored_with_the_old_caps_gets_the_new_ones_once(env, name, old):
    from app import pace, store
    store.init()
    levers = {**pace.PRESETS[name], "maxHour": old[0], "maxDay": old[1], "pausedAgents": ["grokdocs"]}
    _store_raw(store, levers)
    store.init()
    doc = store.get_pace()
    assert doc["levers"] == {**pace.PRESETS[name], "pausedAgents": ["grokdocs"]}
    assert pace.base_name(doc) == name and doc["version"] == 86 and doc["agentPaceLimits"] == {"grokhf": "slow"}
    # a later hand-tuned return to the old numbers is respected
    store.set_setting(store.PACE_KEY, {**doc, "levers": levers})
    store.init()
    assert store.get_pace()["levers"] == levers


def test_hand_tuned_levers_and_an_empty_store_are_left_alone(env):
    from app import pace, store
    store.init()
    assert store.get_pace() is None
    levers = {**pace.PRESETS["half"], "maxHour": 3, "maxDay": 30, "pausedAgents": []}
    _store_raw(store, levers)
    store.init()
    assert store.get_pace()["levers"] == levers


def test_env_is_still_the_ceiling(env):
    from app import pace, spawner, store
    store.init()
    store.set_pace(pace.validate({"pace": "half"}, by="m"), "m")
    assert (spawner.max_per_hour(), spawner.max_per_day()) == (6, 30)
    env.setenv("HUB_SPAWN_MAX_PER_HOUR", "50")
    env.setenv("HUB_SPAWN_MAX_PER_DAY", "200")
    assert (spawner.max_per_hour(), spawner.max_per_day()) == (25, 100)
    store.set_pace(pace.validate({"pace": "full"}, by="m"), "m")
    assert (spawner.max_per_hour(), spawner.max_per_day()) == (50, 200)
