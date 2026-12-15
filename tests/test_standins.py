"""Stand-ins for paused agents (HUB_STANDINS) and the escalation target (HUB_ESCALATE_TO)."""

from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

GATEWAY = "gateway-key-0123456789-abcdefghijklmnop"
ADMIN = "admin-key-0123456789-abcdefghijklmnopqrstuv"
AH = {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k, v in {
        "HUB_DB_PATH": str(tmp_path / "hub.sqlite3"),
        "HUB_GATEWAY_KEY": GATEWAY,
        "HUB_ADMIN_KEY": ADMIN,
        "HUB_KNOWN_AGENTS": "grokkapitan:grok, grokdocs:grok, grokcontent:grok, grokragloader:grok, "
                            "grokhelper:grok, grokspare:grok, claude-hook:claude",
        "HUB_DISPATCH_ENABLED": "true",
        "HUB_DISPATCH_LOOP": "false",
        "HUB_DISPATCH_DRY_RUN": "false",
        "HUB_DISPATCH_WAKE_TARGETS": "*=none",
    }.items():
        monkeypatch.setenv(k, v)
    for k in ("HUB_STANDINS", "HUB_ESCALATE_TO"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        yield client


def send(c, who, to, text="do it", **meta):
    msg = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": text}]}
    if meta:
        msg["metadata"] = meta
    r = c.post(f"/agents/{to}/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                          "params": {"message": msg}},
               headers={"Authorization": f"Bearer {GATEWAY}", "X-Act-As": who})
    return r.json()["result"]["task"]


def pause(c, agent, paused=True):
    version = c.get("/admin/agents/pause", headers=AH).json()["version"]
    r = c.post(f"/admin/agents/{agent}/pause", json={"paused": paused, "expectedVersion": version}, headers=AH)
    assert r.status_code == 200, r.text


def quiet_pause(agent, paused=True):
    """Pause through the store: no sweep hook runs, so a test can choose when tasks move."""
    from app import store
    store.set_agent_pause(agent, paused, store.get_pace()["version"] if store.get_pace() else 0, "admin")


def _to(task_id):
    from app import store
    with store.connect() as conn:
        return conn.execute("SELECT to_agent FROM tasks WHERE id=?", (task_id,)).fetchone()[0]


def status(c):
    return c.get("/admin/dispatch/status", headers=AH).json()


# --- parsing -----------------------------------------------------------------

def test_parse_refuses_ragloader_loops_and_junk():
    from app import standins
    m, ign = standins.parse_standins(
        "grokdocs=grokdocs,grokhelper,grokhelper,b!d; grokragloader=grokhelper; a=; junk; "
        "grokdocs=grokspare; grokhelper=grokdocs")
    assert m == {"grokdocs": ["grokhelper"], "grokhelper": ["grokdocs"]}  # a cycle is allowed, never followed
    reasons = " | ".join(i["reason"] for i in ign)
    assert "single RAG writer" in reasons and "self-reference" in reasons and "duplicate entry" in reasons
    assert any(i["entry"].startswith("grokragloader") for i in ign)
    assert any(i["reason"] == "no valid stand-in" for i in ign) and any("form" in i["reason"] for i in ign)


# --- unset: nothing changes -----------------------------------------------------------

def test_unset_means_unchanged(c):
    pause(c, "grokdocs")
    t = send(c, "grokkapitan", "grokdocs")
    assert t["metadata"]["hub"]["to"] == "grokdocs" and "standin" not in t["metadata"]
    from app import dispatch, standins
    assert standins.sweep() == [] and dispatch.tick()["standins"] == []
    st = status(c)
    assert st["escalation"] == {"target": "grokkapitan", "configured": [], "fallback": False}
    assert st["standins"]["map"] == {} and st["standins"]["movedLast24h"] == 0


# --- creation --------------------------------------------------------------------------

def test_paused_agent_task_goes_to_first_available_standin(c, env):
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper,grokspare")
    early = send(c, "grokkapitan", "grokdocs")        # not paused: stays
    assert early["metadata"]["hub"]["to"] == "grokdocs"
    pause(c, "grokdocs")
    assert _to(early["id"]) == "grokhelper"           # pausing moves what was waiting
    t = send(c, "grokkapitan", "grokdocs", "please")
    hub = t["metadata"]["hub"]
    assert hub["to"] == "grokhelper" and hub["from"] == "grokkapitan"
    s = t["metadata"]["standin"]
    assert s["for"] == "grokdocs" and s["originalTarget"] == "grokdocs" and s["to"] == "grokhelper" and s["at"]
    from app import store
    with store.connect() as conn:
        evs = [r["type"] for r in conn.execute("SELECT type FROM events WHERE task_id=? ORDER BY seq", (t["id"],))]
    assert evs == ["created", "standin"]
    # one owner: the requester sees it, the paused agent cannot claim it, the stand-in can
    assert status(c)["standins"]["movedLast24h"] == 2
    with pytest.raises(store.HubError) as e:
        store.claim(t["id"], "grokdocs", 60)
    assert e.value.code == "FORBIDDEN"
    assert store.claim(t["id"], "grokhelper", 60)["metadata"]["hub"]["to"] == "grokhelper"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2  # nothing was copied
    # the requester still replies on the same task id
    store.post_event(t["id"], "grokkapitan", message={"parts": [{"text": "more"}]})


def test_first_standin_paused_uses_next_and_unregistered_is_skipped(c, env):
    env.setenv("HUB_STANDINS", "grokdocs=nobody,grokhelper,grokspare")
    pause(c, "grokdocs")
    pause(c, "grokhelper")
    assert send(c, "grokkapitan", "grokdocs")["metadata"]["hub"]["to"] == "grokspare"
    pause(c, "grokspare")
    t = send(c, "grokkapitan", "grokdocs")            # nobody available: stays and waits as today
    assert t["metadata"]["hub"]["to"] == "grokdocs" and "standin" not in t["metadata"]


def test_resume_sends_only_new_tasks_back(c, env):
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper")
    pause(c, "grokdocs")
    old = send(c, "grokkapitan", "grokdocs")
    pause(c, "grokdocs", False)
    assert _to(old["id"]) == "grokhelper"
    assert send(c, "grokkapitan", "grokdocs")["metadata"]["hub"]["to"] == "grokdocs"


def test_ragloader_and_rag_write_never_move(c, env):
    env.setenv("HUB_STANDINS", "grokragloader=grokhelper; grokdocs=grokhelper")
    pause(c, "grokragloader")
    pause(c, "grokdocs")
    assert send(c, "grokkapitan", "grokragloader")["metadata"]["hub"]["to"] == "grokragloader"
    t = send(c, "grokkapitan", "grokdocs", skill="rag-write")
    assert t["metadata"]["hub"]["to"] == "grokdocs"
    from app import standins
    assert standins.sweep() == []
    st = status(c)["standins"]
    assert "grokragloader" not in st["map"] and any("single RAG writer" in i["reason"] for i in st["ignored"])


def test_gated_claimed_working_and_answered_tasks_stay(c, env):
    from app import standins, store
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper")
    waiting = send(c, "grokkapitan", "grokdocs", "a")
    claimed = send(c, "grokkapitan", "grokdocs", "b")
    store.claim(claimed["id"], "grokdocs", 600)
    gated = send(c, "grokkapitan", "grokdocs", "merge it", skill="merge")
    asking = send(c, "grokkapitan", "grokdocs", "c")
    store.claim(asking["id"], "grokdocs", 600)
    store.post_event(asking["id"], "grokdocs", state=store.INPUT_REQUIRED)
    answered = send(c, "grokkapitan", "grokdocs", "d")
    store.post_event(answered["id"], "grokdocs", message={"parts": [{"text": "on it"}]})
    done = send(c, "grokkapitan", "grokdocs", "e")
    store.claim(done["id"], "grokdocs", 600)
    store.post_event(done["id"], "grokdocs", state=store.COMPLETED)
    quiet_pause("grokdocs")
    moved = standins.sweep()
    assert [m["task"] for m in moved] == [waiting["id"]]
    assert _to(waiting["id"]) == "grokhelper"
    for t in (claimed, gated, asking, answered, done):
        assert _to(t["id"]) == "grokdocs", t["id"]


def test_no_chains_and_no_loops(c, env):
    from app import standins
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper; grokhelper=grokdocs")
    pause(c, "grokdocs")
    pause(c, "grokhelper")
    t = send(c, "grokkapitan", "grokdocs")            # both paused: stays, no ping-pong
    assert _to(t["id"]) == "grokdocs" and standins.sweep() == []
    pause(c, "grokhelper", False)
    assert [m["to"] for m in standins.sweep()] == ["grokhelper"]
    pause(c, "grokhelper")                            # the stand-in is paused later: a moved task is not moved again
    pause(c, "grokdocs", False)
    assert standins.sweep() == [] and _to(t["id"]) == "grokhelper"


def test_waiting_task_is_moved_by_the_tick_and_attempts_reset(c, env):
    from app import dispatch, standins, store
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper")
    env.delenv("HUB_STANDINS")
    pause(c, "grokdocs")
    t = send(c, "grokkapitan", "grokdocs")
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper")
    assert _to(t["id"]) == "grokdocs"                 # configured only after creation: it waits
    with store.tx() as conn:
        conn.execute("INSERT INTO dispatch_deliveries(task_id, agent_id, attempts, phase, updated_at) "
                     "VALUES (?,?,3,'dead_letter','x')", (t["id"], "grokdocs"))
    env.setenv("HUB_DISPATCH_DRY_RUN", "true")
    assert [m["task"] for m in dispatch.tick()["standins"]] == [t["id"]] and _to(t["id"]) == "grokdocs"  # dry run
    env.setenv("HUB_DISPATCH_DRY_RUN", "false")
    out = dispatch.tick()
    assert [m["to"] for m in out["standins"]] == ["grokhelper"] and _to(t["id"]) == "grokhelper"
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM dispatch_deliveries WHERE task_id=?", (t["id"],)).fetchone()[0] == 0 \
            or conn.execute("SELECT agent_id, attempts FROM dispatch_deliveries WHERE task_id=?",
                            (t["id"],)).fetchone()["agent_id"] != "grokdocs"
    row = next(a for a in dispatch.status()["agents"] if a["agent"] == "grokhelper")
    assert row["deadLetter"] == []


def test_pausing_moves_waiting_tasks_immediately(c, env):
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper")
    t = send(c, "grokkapitan", "grokdocs")
    pause(c, "grokdocs")
    assert _to(t["id"]) == "grokhelper"


def test_standin_wake_path_is_the_existing_one(c, env):
    """A stand-in with a wake route is fired by the spawner as for any task; sender rules stay."""
    from app import spawner
    fires = []
    env.setattr(spawner, "_post_fire", lambda u, tok, text: fires.append(text) or {
        "claude_code_session_url": "https://claude.ai/code/s"})
    env.setenv("HUB_SPAWN_ENABLED", "true")
    env.setenv("HUB_SPAWN_ROUTES", "claude-hook=https://api.anthropic.com/v1/claude_code/routines/trig_01ABCDEFGHIJKLMNOPQRSTUV/fire")
    env.setenv("HUB_SPAWN_TOKEN_CLAUDE_HOOK", "sk-ant-oat01-hook-token-xxxxxxxxxxxxxxxx")
    env.setenv("HUB_SPAWN_AGENTS", "claude-hook=grokkapitan")
    env.setenv("HUB_STANDINS", "grokdocs=claude-hook")
    pause(c, "grokdocs")
    t = send(c, "grokkapitan", "grokdocs", "status?", skill="status")
    assert t["metadata"]["hub"]["to"] == "claude-hook" and len(fires) == 1
    other = send(c, "grokcontent", "grokdocs", "status?", skill="status")   # sender not allowed: moved, not fired
    assert other["metadata"]["hub"]["to"] == "claude-hook" and len(fires) == 1


# --- concurrency -------------------------------------------------------------------------

def test_claim_wins_then_move_refuses_and_move_wins_then_claim_refuses(c, env):
    from app import standins, store
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper")
    a = send(c, "grokkapitan", "grokdocs")
    b = send(c, "grokkapitan", "grokdocs")
    store.claim(a["id"], "grokdocs", 600)               # claim first
    quiet_pause("grokdocs")
    moved = standins.sweep()
    assert [m["task"] for m in moved] == [b["id"]] and _to(a["id"]) == "grokdocs"
    with pytest.raises(store.HubError):                  # move first
        store.claim(b["id"], "grokdocs", 600)


# --- escalation ---------------------------------------------------------------------------

def _dead_letter(c):
    from app import dispatch
    send(c, "grokkapitan", "grokdocs")
    return dispatch.tick(datetime.now(timezone.utc) + timedelta(minutes=100))


def test_escalation_default_goes_to_grokkapitan(c):
    out = _dead_letter(c)
    from app import store
    assert store.get_task(out["escalation"], "grokkapitan")["metadata"]["hub"]["to"] == "grokkapitan"


def test_escalation_uses_first_registered_unpaused(c, env):
    env.setenv("HUB_ESCALATE_TO", "ghost, grokhelper, claude-hook")
    pause(c, "grokkapitan")
    st = status(c)["escalation"]
    assert st["target"] == "grokhelper" and not st["fallback"]
    out = _dead_letter(c)
    from app import store
    assert store.get_task(out["escalation"], "grokhelper")["metadata"]["hub"]["to"] == "grokhelper"
    pause(c, "grokhelper")
    assert status(c)["escalation"]["target"] == "claude-hook"


def test_escalation_nobody_qualifies_keeps_today_and_says_so(c, env):
    env.setenv("HUB_ESCALATE_TO", "ghost,grokhelper")
    pause(c, "grokhelper")
    st = status(c)["escalation"]
    assert st["target"] == "grokkapitan" and st["fallback"] is True and st["reason"]
    out = _dead_letter(c)
    from app import store
    assert store.get_task(out["escalation"], "grokkapitan")["metadata"]["hub"]["to"] == "grokkapitan"


def test_status_reports_map_ignored_and_no_secrets(c, env):
    env.setenv("HUB_STANDINS", "grokdocs=grokhelper; grokragloader=grokhelper")
    pause(c, "grokdocs")
    st = status(c)
    assert st["standins"]["map"] == {"grokdocs": ["grokhelper"]}
    assert st["standins"]["active"] == {"grokdocs": "grokhelper"}
    assert len(st["standins"]["ignored"]) == 1
    assert "key" not in str(st["standins"]).lower()


# --- permissions and failures ---------------------------------------------------

def _row(task_id):
    from app import store
    with store.connect() as conn:
        return dict(conn.execute("SELECT to_agent, state FROM tasks WHERE id=?", (task_id,)).fetchone())


def test_enforced_policy_limits_stand_ins_to_those_the_sender_may_reach(c, env):
    from app import fleet_acl, standins, store
    task = send(c, "grokhelper", "grokdocs")["id"]
    env.setenv("HUB_STANDINS", "grokdocs=claude-hook,grokspare")
    quiet_pause("grokdocs")
    env.setenv("FLEET_ACL_MODE", "enforce")
    assert standins.sweep() == [] and _row(task)["to_agent"] == "grokdocs"  # no grant: the task waits
    with store.tx() as conn:
        conn.execute("INSERT INTO fleet_principals VALUES ('bot:grokhelper','bot','h','active',?)", (store.now(),))
        conn.execute("INSERT INTO fleet_grants(subject_type,subject_id,role,scope_type,scope_id) "
                     "VALUES ('principal','bot:grokhelper','crew','resource','agent:grokspare')")
    assert standins.sweep(dry_run=True) == [{"task": task, "from": "grokdocs", "to": "grokspare"}]
    standins.sweep()
    assert _row(task)["to_agent"] == "grokspare"  # the first stand-in is skipped, the permitted one gets it


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_policy_not_enforced_means_no_restriction(c, env, mode):
    from app import standins
    task = send(c, "grokhelper", "grokdocs")["id"]
    env.setenv("HUB_STANDINS", "grokdocs=claude-hook")
    quiet_pause("grokdocs")
    env.setenv("FLEET_ACL_MODE", mode)
    standins.sweep()
    assert _row(task)["to_agent"] == "claude-hook"


def test_a_failing_cover_never_fails_the_send(c, env):
    from app import standins, store
    env.setattr(standins, "cover", lambda task_id: 1 / 0)
    task = send(c, "grokhelper", "grokdocs")["id"]
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE to_agent='grokdocs'").fetchone()[0] == 1
    assert _row(task)["state"] == store.SUBMITTED


def test_a_live_lease_without_an_owner_is_left_alone(c, env):
    from app import standins, store
    task = send(c, "grokhelper", "grokdocs")["id"]
    env.setenv("HUB_STANDINS", "grokdocs=claude-hook")
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET lease_until=? WHERE id=?", (store._later(600), task))
    quiet_pause("grokdocs")
    assert standins.sweep() == [] and _row(task)["to_agent"] == "grokdocs"
