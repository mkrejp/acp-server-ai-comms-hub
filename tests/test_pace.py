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
    assert spawner.max_per_hour() == 0
    assert spawner.max_per_day() == 0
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
