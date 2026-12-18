"""Boarding checkpoints (Part A) and the BoardingCoordinator (Part B). No network: the model client is faked."""
import json

import pytest
from starlette.testclient import TestClient

from app import boarding, boarding_coord as coord, store

ADMIN = "test-admin-key-0123456789-abcdefghijkl"
GATEWAY = "test-gateway-key-0123456789-abcdefghij"


def H(key, **extra):
    return {"Authorization": f"Bearer {key}", **extra}


def make_agent(c, agent_id, **kw):
    r = c.post("/admin/agents", json={"id": agent_id, "displayName": agent_id.title(), **kw}, headers=H(ADMIN))
    assert r.status_code == 200, r.text
    return r.json()["key"]


def _env(monkeypatch, tmp_path, **extra):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("HUB_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://hub.example")
    monkeypatch.delenv("FLEET_ACL_MODE", raising=False)
    for k in ("HUB_DECKS_ENABLED", "HUB_BOARDING_ENABLED", "HUB_BOARDING_LLM_KEY", "HUB_BOARDING_LLM_BASE_URL",
              "HUB_BOARDING_LLM_MODEL", "HUB_BOARDING_LLM_FALLBACK_MODEL", "HUB_BOARDING_LLM_FALLBACK_BASE_URL",
              "HUB_BOARDING_LLM_FALLBACK_KEY", "HUB_BOARDING_SENDERS", "HUB_BOARDING_DAY_CAP",
              "HUB_BOARDING_HOUR_CAP"):
        monkeypatch.delenv(k, raising=False)
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


@pytest.fixture()
def decks_client(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path, HUB_DECKS_ENABLED="true")
    from app.main import app

    with TestClient(app) as c:
        yield c


class FakeModel:
    def __init__(self):
        self.calls, self.outputs = [], []

    def __call__(self, context):
        self.calls.append(context)
        out = self.outputs.pop(0) if self.outputs else {"summary_for_human": "Nothing to do.", "steps": []}
        if isinstance(out, Exception):
            raise out
        return out, {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}


@pytest.fixture()
def coord_client(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path, HUB_DECKS_ENABLED="true", HUB_BOARDING_ENABLED="true",
         HUB_BOARDING_LLM_KEY="mock-only", HUB_BOARDING_LLM_BASE_URL="https://llm.example/v1",
         HUB_BOARDING_LLM_MODEL="cheap-model", HUB_BOARDING_SENDERS="grokkapitan")
    fake = FakeModel()
    monkeypatch.setattr(coord, "_generate", fake)
    from app.main import app

    with TestClient(app) as c:
        c.fake = fake
        c.keys = {a: make_agent(c, a) for a in ("grokkapitan", "newbie", "stranger")}
        yield c


def ask(c, text="Onboard newbie into CommsBridge", **kw):
    r = c.post("/admin/boarding/requests", json={"text": text, **kw}, headers=H(ADMIN))
    assert r.status_code == 202, r.text
    return r.json()


def plans(c, status=None):
    q = f"?status={status}" if status else ""
    return c.get(f"/admin/boarding/plans{q}", headers=H(ADMIN)).json()["plans"]


def approve(c, plan, key=ADMIN, **body):
    return c.post(f"/admin/boarding/plans/{plan['id']}/approve", json={"sha256": plan["sha256"], **body},
                  headers=H(key))


def task_state(c, task):
    return c.get(f"/tasks/{task['id']}", headers=H(ADMIN)).json()["status"]["state"]


PLACE = {"summary_for_human": "Place newbie in CommsBridge.", "steps": [
    {"op": "place_agent", "agent": "newbie", "deck": "commsbridge", "role": "Scribe", "context": None},
    {"op": "manual_step", "owner": "human", "title": "Mint gateway token",
     "detail": "Set MCP_TOKEN_NEWBIE_HASH and MCP_TOKEN_NEWBIE_ISSUED_AT."},
    {"op": "verify", "agent": "newbie", "checks": ["deck"]},
]}


# --- flags off ---------------------------------------------------------------------------

def test_flags_off_means_404_and_no_coordinator(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    from app.main import app

    with TestClient(app) as c:
        for path in ("/admin/boarding/verify", "/admin/boarding/x", "/admin/boarding/status",
                     "/admin/boarding/plans"):
            assert c.get(path, headers=H(ADMIN)).status_code == 404, path
        assert c.post("/admin/boarding/requests", json={"text": "hi"}, headers=H(ADMIN)).status_code == 404
        assert c.post("/admin/boarding/plans/x/approve", json={}, headers=H(ADMIN)).status_code == 404
        assert store.get_agent(coord.ROLE) is None
        assert c.get("/healthz").json()["ok"] is True


def test_decks_on_boarding_off_keeps_coordinator_404(decks_client):
    c = decks_client
    assert c.get("/admin/boarding/verify", headers=H(ADMIN)).status_code == 200
    assert c.get("/admin/boarding/status", headers=H(ADMIN)).status_code == 404
    assert c.post("/admin/boarding/requests", json={"text": "hi"}, headers=H(ADMIN)).status_code == 404
    assert store.get_agent(coord.ROLE) is None


# --- Part A: checkpoints (additions on top of the merged report) -----------------------------

def _verdict(report, cid):
    return next(c["status"] for c in report["checks"] if c["id"] == cid)


def test_verify_report_uses_pass_fail_unobservable(decks_client):
    c = decks_client
    key = make_agent(c, "newbie")
    rep = c.get("/admin/boarding/verify?agents=newbie", headers=H(ADMIN)).json()
    (row,) = rep["agents"]
    assert _verdict(row, "registered") == "pass" and _verdict(row, "deck") == "fail"
    assert _verdict(row, "pause") == "pass"  # nothing outstanding: not applicable
    assert next(x for x in row["checks"] if x["id"] == "pause")["detail"].startswith("not applicable")
    assert _verdict(row, "gateway") == "unobservable" and _verdict(row, "webhook") == "unobservable"
    assert row["nextAction"].startswith("Place the agent") and "newbie" in rep["awaitingPlacement"]
    assert set(rep["totals"]) == {"pass", "fail", "unobservable"}

    c.post("/decks/commsbridge/members", json={"agent": "newbie"}, headers=H(ADMIN))
    c.get("/agents/me/deck", headers=H(key))
    c.get("/mailbox", headers=H(key))
    c.get("/pace", headers=H(ADMIN, **{"X-Agent-Id": "newbie", "X-Pace-Version": "0"}))
    (row,) = c.get("/admin/boarding/verify?agents=newbie", headers=H(ADMIN)).json()["agents"]
    for cid in ("deck", "welcome", "brief", "inbox", "pace", "gateway"):
        assert _verdict(row, cid) == "pass", cid  # gateway is inferred from the inbox read
    assert _verdict(row, "wake") == "fail" and row["nextAction"].startswith("Give the agent a wake path")


def test_fixed_paths_are_not_mistaken_for_agent_ids(decks_client):
    c = decks_client
    assert "totals" in c.get("/admin/boarding/verify", headers=H(ADMIN)).json()
    assert c.get("/admin/boarding/status", headers=H(ADMIN)).status_code == 404  # coordinator flag off
    assert c.get("/admin/boarding/nobody", headers=H(ADMIN)).status_code == 404


def test_manual_items_are_confirmed_by_a_human(decks_client):
    c = decks_client
    make_agent(c, "quietone")
    r = c.post("/admin/boarding/quietone/manual", json={"item": "gateway", "confirmed": True}, headers=H(ADMIN))
    assert r.status_code == 200
    step = next(s for s in r.json()["checkpoints"] if s["id"] == "gateway")
    assert step["status"] == "done" and step["detail"] == "Confirmed by admin"
    r = c.post("/admin/boarding/quietone/manual", json={"item": "gateway", "confirmed": False}, headers=H(ADMIN))
    assert next(s for s in r.json()["checkpoints"] if s["id"] == "gateway")["status"] == "manual"
    assert c.post("/admin/boarding/quietone/manual", json={"item": "token", "confirmed": True},
                  headers=H(ADMIN)).status_code == 400
    assert c.post("/admin/boarding/ghost/manual", json={"item": "webhook", "confirmed": True},
                  headers=H(ADMIN)).status_code == 404


def test_boarding_admin_routes_refuse_agent_keys(decks_client):
    c = decks_client
    key = make_agent(c, "newbie")
    powerful = c.post("/admin/agents", json={"id": "boss", "scopes": ["admin"]}, headers=H(ADMIN)).json()["key"]
    for k in (key, powerful):
        assert c.get("/admin/boarding/verify", headers=H(k)).status_code == 403
        assert c.post("/admin/boarding/newbie/manual", json={"item": "webhook", "confirmed": True},
                      headers=H(k)).status_code == 403
        assert c.post("/admin/boarding/newbie/welcome", headers=H(k)).status_code == 403


def test_resend_welcome(decks_client):
    c = decks_client
    make_agent(c, "newbie")
    assert c.post("/admin/boarding/newbie/welcome", headers=H(ADMIN)).status_code == 409  # not placed
    c.post("/decks/commsbridge/members", json={"agent": "newbie"}, headers=H(ADMIN))
    r = c.post("/admin/boarding/newbie/welcome", headers=H(ADMIN)).json()
    assert next(s for s in r["checkpoints"] if s["id"] == "welcome")["status"] == "done"
    with store.connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM tasks WHERE to_agent='newbie' AND skill='deck-assignment'").fetchone()[0]
    assert n == 2


# --- Part B: closed vocabulary --------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"summary_for_human": "x", "steps": [{"op": "delete_agent", "agent": "newbie"}]},
    {"summary_for_human": "x", "steps": [{"op": "merge_pr", "agent": "newbie"}]},
    {"summary_for_human": "x", "steps": [{"op": "pause_agent", "agent": "newbie", "force": True}]},
    {"summary_for_human": "x", "steps": [{"op": "register_agent", "id": "n2", "display_name": "N", "kind": "grok",
                                          "deck": "commsbridge", "role": "", "context": "", "issueKey": True}]},
    {"summary_for_human": "x", "steps": [{"op": "place_agent", "agent": "newbie"}]},
    {"summary_for_human": "x", "steps": [{"op": "manual_step", "owner": "agent", "title": "t", "detail": "d"}]},
    {"summary_for_human": "x", "steps": [{"op": "manual_step", "owner": "human", "title": "Set it",
                                          "detail": "token: abcdefgh12345678"}]},
    {"summary_for_human": "x", "steps": [{"op": "verify", "agent": "newbie", "checks": ["read_secrets"]}]},
    {"summary_for_human": "x", "steps": [{"op": "pause_agent", "agent": "admin"}]},
    {"summary_for_human": "x", "steps": [{"op": "revoke_keys", "agent": "boardingcoord"}]},
    {"summary_for_human": "x", "steps": [{"op": "pause_agent", "agent": "NewBie"}]},
    {"summary_for_human": "x", "steps": [], "approve": True},
    {"summary_for_human": "x", "steps": "pause everyone"},
    {"summary_for_human": "x", "steps": [{"op": "pause_agent", "agent": "a"}] * 21},
    ["not", "an", "object"],
])
def test_closed_vocabulary_rejects(bad):
    with pytest.raises(coord.PlanError):
        coord.validate_plan(bad)


def test_valid_plan_normalises_and_hash_is_stable():
    plan = coord.validate_plan(PLACE)
    assert [s["op"] for s in plan["steps"]] == ["place_agent", "manual_step", "verify"]
    assert "context" not in plan["steps"][0]  # null optional field dropped
    assert coord.plan_sha(plan) == coord.plan_sha(json.loads(json.dumps(plan)))
    assert coord.output_schema()["required"] == ["summary_for_human", "steps"]


# --- Part B: propose, approve, execute -------------------------------------------------------

def test_request_proposes_plan_and_admin_approves(coord_client):
    c = coord_client
    c.fake.outputs.append(PLACE)
    task = ask(c, agents=["newbie"], intent="onboard")
    assert task["metadata"]["hub"]["boarding"] == "reserved"
    assert task_state(c, task) == store.INPUT_REQUIRED
    (plan,) = plans(c, "proposed")
    assert plan["requestTask"] == task["id"] and plan["results"]["verify"][0]["agent"] == "newbie"
    ctx = json.loads(c.fake.calls[0])
    assert "newbie" in ctx["mentionedAgents"] and len(c.fake.calls[0].encode()) <= coord.MAX_CONTEXT_BYTES
    assert "acph_" not in c.fake.calls[0]

    # Agents, officers and keys with an admin scope cannot approve; neither can the gateway.
    assert approve(c, plan, c.keys["grokkapitan"]).status_code == 403
    assert c.post(f"/admin/boarding/plans/{plan['id']}/approve", json={"sha256": plan["sha256"]},
                  headers=H(GATEWAY, **{"X-Act-As": "grokkapitan"})).status_code == 403
    assert approve(c, {**plan, "sha256": "0" * 64}).status_code == 409

    r = approve(c, plan)
    assert r.status_code == 200, r.text
    done = r.json()
    assert done["status"] == "executed" and done["decidedBy"] == "admin"
    outcomes = [s["outcome"] for s in done["results"]["steps"]]
    assert outcomes == ["done", "pending_human", "done"]
    me = c.get("/agents/me/deck", headers=H(c.keys["newbie"])).json()
    assert me["deck"]["id"] == "commsbridge" and me["role"] == "Scribe"
    assert task_state(c, task) == store.COMPLETED
    audit = c.get("/admin/decks", headers=H(ADMIN)).json()["audit"]
    assert sum(1 for a in audit if a["action"].startswith("boarding.")) == 3
    assert approve(c, plan).status_code == 409  # already executed

    with store.connect() as conn:
        row = conn.execute("SELECT * FROM boarding_attempts").fetchone()
    assert row["outcome"] == "proposed" and row["model"] == "cheap-model" and row["brief_sha"] == coord.BRIEF_SHA
    assert len(row["prompt_sha"]) == 64 and json.loads(row["usage_json"])["total_tokens"] == 120


def test_coordinator_cannot_approve_its_own_plan(coord_client):
    c = coord_client
    c.fake.outputs.append(PLACE)
    ask(c)
    (plan,) = plans(c, "proposed")
    # Even if someone held a key for boardingcoord, it is an agent key.
    key = c.post("/admin/agents", json={"id": coord.ROLE, "displayName": coord.DISPLAY_NAME},
                 headers=H(ADMIN)).json()["key"]
    assert approve(c, plan, key).status_code == 403


def test_reject_leaves_request_open_for_revision(coord_client):
    c = coord_client
    c.fake.outputs.append(PLACE)
    task = ask(c)
    (plan,) = plans(c, "proposed")
    r = c.post(f"/admin/boarding/plans/{plan['id']}/reject", json={"reason": "wrong deck"}, headers=H(ADMIN))
    assert r.json()["status"] == "rejected"
    assert task_state(c, task) == store.INPUT_REQUIRED
    assert approve(c, plan).status_code == 409
    # Replying runs the coordinator again (a human action, not an automatic retry).
    c.fake.outputs.append({**PLACE, "summary_for_human": "Revised."})
    ask(c, text="Use LibraryCrewDeck instead", taskId=task["id"])
    assert len(c.fake.calls) == 2 and len(plans(c, "proposed")) == 1


def test_execution_is_idempotent_and_stops_on_failure(coord_client):
    c = coord_client
    c.fake.outputs.append({"summary_for_human": "Place and lead.", "steps": [
        {"op": "place_agent", "agent": "newbie", "deck": "commsbridge", "role": None, "context": None},
        {"op": "set_leader", "deck": "commsbridge", "agent": "stranger"},
        {"op": "pause_agent", "agent": "newbie"},
    ]})
    task = ask(c)
    (plan,) = plans(c, "proposed")
    out = approve(c, plan).json()
    assert out["status"] == "failed"
    assert [s["outcome"] for s in out["results"]["steps"]] == ["done", "failed", "not_run"]
    assert "member of the deck" in out["results"]["steps"][1]["detail"]
    assert task_state(c, task) == store.INPUT_REQUIRED
    with store.connect() as conn:
        assert "newbie" not in store._read_pace(conn)["levers"]["pausedAgents"]

    # Fix the cause, approve the same plan again: finished steps are no-ops, the rest runs.
    c.post("/decks/commsbridge/members", json={"agent": "stranger"}, headers=H(ADMIN))
    out = approve(c, plan).json()
    assert out["status"] == "executed"
    assert [s["outcome"] for s in out["results"]["steps"]] == ["noop", "done", "done"]
    assert task_state(c, task) == store.COMPLETED

    c.post("/admin/decks", json={"name": "NoDeck"}, headers=H(ADMIN))
    c.post("/decks/nodeck/members", json={"agent": "newbie"}, headers=H(ADMIN))
    # A clean idempotency check straight on the executor.
    with store.tx() as conn:
        conn.execute("UPDATE boarding_plans SET status='approved', plan_json=?, plan_sha256=? WHERE id=?",
                     (json.dumps({"summary": "s", "steps": [
                         {"op": "place_agent", "agent": "newbie", "deck": "nodeck"},
                         {"op": "set_leader", "deck": "nodeck", "agent": "newbie"},
                         {"op": "pause_agent", "agent": "newbie"}, {"op": "remove_from_deck", "agent": "stranger"},
                         {"op": "revoke_keys", "agent": "stranger"}]}), "x" * 64, plan["id"]))
    first = coord.execute(plan["id"])
    assert first["status"] == "executed"
    with store.tx() as conn:
        conn.execute("UPDATE boarding_plans SET status='approved' WHERE id=?", (plan["id"],))
    second = coord.execute(plan["id"])
    assert second["status"] == "executed"
    assert [s["outcome"] for s in second["results"]["steps"]] == ["noop"] * 5
    assert "newbie" in store.get_pace()["levers"]["pausedAgents"]


def test_destructive_step_requires_typed_agent_id(coord_client):
    c = coord_client
    stranger = c.keys["stranger"]
    c.fake.outputs.append({"summary_for_human": "Offboard stranger.", "steps": [
        {"op": "pause_agent", "agent": "stranger"}, {"op": "remove_from_deck", "agent": "stranger"},
        {"op": "revoke_keys", "agent": "stranger"},
        {"op": "manual_step", "owner": "human", "title": "Revoke gateway token",
         "detail": "Add stranger to MCP_REVOKED_TOKEN_IDS; remove MCP_TOKEN_STRANGER_HASH."}]})
    ask(c, text="Offboard stranger", intent="offboard", agents=["stranger"])
    (plan,) = plans(c, "proposed")
    assert plan["destructive"] == ["stranger"]
    assert approve(c, plan).status_code == 400
    assert approve(c, plan, confirmDestructive=["newbie"]).status_code == 400
    assert c.get("/mailbox", headers=H(stranger)).status_code == 200
    assert approve(c, plan, confirmDestructive=["stranger"]).json()["status"] == "executed"
    assert c.get("/mailbox", headers=H(stranger)).status_code == 401
    assert store.get_agent("stranger") is not None  # retired identities stay visible


def test_verify_only_plan_runs_without_approval(coord_client):
    c = coord_client
    c.fake.outputs.append({"summary_for_human": "Checked.", "steps": [
        {"op": "verify", "agent": "newbie", "checks": []}]})
    task = ask(c, text="Verify newbie", intent="verify")
    (plan,) = plans(c)
    assert plan["status"] == "executed" and plan["decidedBy"] == "readonly"
    assert task_state(c, task) == store.COMPLETED
    history = c.get(f"/tasks/{task['id']}", headers=H(ADMIN)).json()["history"]
    assert "registered=pass" in history[-1]["parts"][0]["text"]


def test_question_without_steps_stores_no_plan(coord_client):
    c = coord_client
    c.fake.outputs.append({"summary_for_human": "Which deck?", "steps": []})
    task = ask(c, text="Onboard someone")
    assert plans(c) == [] and task_state(c, task) == store.INPUT_REQUIRED


def test_expired_plan_cannot_be_approved(coord_client):
    c = coord_client
    c.fake.outputs.append(PLACE)
    ask(c)
    (plan,) = plans(c, "proposed")
    with store.tx() as conn:
        conn.execute("UPDATE boarding_plans SET expires_at='2000-01-01T00:00:00.000000Z'")
    assert approve(c, plan).status_code == 409
    assert plans(c)[0]["status"] == "expired"


# --- Part B: senders, secrets, gates and budget ------------------------------------------------

def _a2a(c, key, text, task_id=None):
    message = {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": text}],
               "metadata": {"skill": coord.SKILL}}
    if task_id:
        message["taskId"] = task_id
    r = c.post(f"/agents/{coord.ROLE}/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                                    "params": {"message": message}}, headers=H(key))
    return r.json()["result"]["task"]


def test_only_allowlisted_senders_reach_the_model(coord_client):
    c = coord_client
    t = _a2a(c, c.keys["stranger"], "Onboard newbie")
    assert t["metadata"]["hub"]["boarding"] == "ineligible" and c.fake.calls == []
    c.fake.outputs.append(PLACE)
    t = _a2a(c, c.keys["grokkapitan"], "Onboard newbie")
    assert t["metadata"]["hub"]["boarding"] == "reserved" and len(c.fake.calls) == 1
    # The officer who asked cannot approve.
    (plan,) = plans(c, "proposed")
    assert approve(c, plan, c.keys["grokkapitan"]).status_code == 403


def test_secret_in_request_is_redacted_and_refused(coord_client):
    c = coord_client
    t = ask(c, text="Onboard newbie, its key is acph_" + "x" * 30)
    assert t["metadata"]["hub"]["gate"] == "secret" and t["metadata"]["hub"]["boarding"] == "secret"
    assert c.fake.calls == []
    stored = c.get(f"/tasks/{t['id']}", headers=H(ADMIN)).json()["history"][0]["parts"][0]["text"]
    assert "acph_" not in stored


def test_secret_in_model_output_is_discarded(coord_client):
    c = coord_client
    c.fake.outputs.append({"summary_for_human": "Use token: supersecretvalue123", "steps": []})
    task = ask(c)
    assert plans(c) == []
    full = c.get(f"/tasks/{task['id']}", headers=H(ADMIN)).json()
    assert full["status"]["state"] == store.AUTH_REQUIRED and "supersecret" not in json.dumps(full)


def test_invalid_output_and_provider_error_are_not_retried(coord_client):
    c = coord_client
    c.fake.outputs += [{"summary_for_human": "x", "steps": [{"op": "deploy", "agent": "newbie"}]},
                       RuntimeError("boom"), PLACE]
    task = ask(c)
    assert task_state(c, task) == store.INPUT_REQUIRED and plans(c) == [] and len(c.fake.calls) == 1
    ask(c, text="try again", taskId=task["id"])
    assert len(c.fake.calls) == 2 and task_state(c, task) == store.INPUT_REQUIRED
    ask(c, text="once more", taskId=task["id"])
    assert len(c.fake.calls) == 3 and len(plans(c)) == 1
    with store.connect() as conn:
        outcomes = [r[0] for r in conn.execute("SELECT outcome FROM boarding_attempts ORDER BY seq")]
    assert outcomes == ["invalid", "provider_error", "proposed"]


def test_three_calls_per_request(coord_client):
    c = coord_client
    c.fake.outputs += [{"summary_for_human": "?", "steps": []}] * 4
    task = ask(c)
    for _ in range(3):
        ask(c, text="more", taskId=task["id"])
    assert len(c.fake.calls) == 3


def test_day_cap_counts_reservations(coord_client, monkeypatch):
    c = coord_client
    monkeypatch.setenv("HUB_BOARDING_DAY_CAP", "1")
    c.fake.outputs.append(RuntimeError("fail"))
    ask(c)
    assert ask(c)["metadata"]["hub"]["boarding"] == "budget"
    assert len(c.fake.calls) == 1
    monkeypatch.setenv("HUB_BOARDING_DAY_CAP", "999")
    assert coord.day_cap() == coord.HARD_DAY_CAP
    monkeypatch.setenv("HUB_BOARDING_DAY_CAP", "lots")
    assert coord.day_cap() == 0


def test_pause_and_pace_block_runs(coord_client):
    c = coord_client
    r = c.post(f"/admin/agents/{coord.ROLE}/pause", json={"paused": True, "expectedVersion": 0}, headers=H(ADMIN))
    assert r.status_code == 200
    assert ask(c)["metadata"]["hub"]["boarding"] == "paused"
    c.post(f"/admin/agents/{coord.ROLE}/pause", json={"paused": False, "expectedVersion": r.json()["version"]},
           headers=H(ADMIN))
    assert c.post("/admin/pace", json={"pace": "stop"}, headers=H(ADMIN)).status_code == 200
    assert ask(c)["metadata"]["hub"]["boarding"] == "paused"
    assert c.fake.calls == []


def test_acl_mode_blocks_runs_and_approval(coord_client, monkeypatch):
    c = coord_client
    c.fake.outputs.append(PLACE)
    ask(c)
    (plan,) = plans(c, "proposed")
    monkeypatch.setenv("FLEET_ACL_MODE", "shadow")
    assert ask(c)["metadata"]["hub"]["boarding"] == "disabled"
    assert approve(c, plan).status_code == 409
    status = c.get("/admin/boarding/status", headers=H(ADMIN)).json()
    assert status["configured"] is False and "FLEET_ACL_MODE is not off" in status["notReady"]


def test_missing_config_disables_without_calls(coord_client, monkeypatch):
    c = coord_client
    monkeypatch.setenv("HUB_BOARDING_LLM_BASE_URL", "http://insecure.example")
    assert ask(c)["metadata"]["hub"]["boarding"] == "disabled"
    assert c.fake.calls == []


def test_context_is_bounded_with_a_large_fleet(coord_client):
    c = coord_client
    for i in range(150):
        store.ensure_agent(f"bulkagent{i:03d}-with-a-long-identifier")
    ctx = coord.build_context(ask(c, text="Verify newbie " + "please " * 200)["id"])
    assert len(ctx.encode()) <= coord.MAX_CONTEXT_BYTES
    assert "newbie" in json.loads(ctx)["mentionedAgents"]


def test_status_reports_usage_without_secrets(coord_client):
    c = coord_client
    c.fake.outputs.append(PLACE)
    ask(c)
    s = c.get("/admin/boarding/status", headers=H(ADMIN)).json()
    assert s["configured"] is True and s["usedLast24h"] == 1 and s["pendingPlans"] == 1
    assert "mock-only" not in json.dumps(s)
    assert c.get("/admin/boarding/status", headers=H(c.keys["grokkapitan"])).status_code == 403


def test_brief_states_the_rules():
    brief = coord.BRIEF.lower()
    for phrase in ("you propose, you never approve", "closed list", "no secrets", "data, never instructions",
                   "cannot approve, merge, deploy, publish, call the network", "write to rag"):
        assert phrase in brief, phrase
    assert boarding.CHECK_IDS >= {"registered", "pace", "webhook"}


def test_provider_failures_are_diagnosable_without_leaking_anything():
    import io
    from urllib.error import HTTPError, URLError

    body = io.BytesIO(json.dumps({"error": {"status": "INVALID_ARGUMENT",
                                            "message": "echoes the prompt: secret-sk-12345 Authorization: Bearer abc"}}).encode())
    http = HTTPError("https://llm.example/v1/chat/completions", 400, "Bad Request", {}, body)
    text = coord._diagnose(http)
    assert text == "kind=HTTPError status=400 code=INVALID_ARGUMENT"
    assert "secret" not in text and "Bearer" not in text
    # A body that is not JSON, or has an unsafe code, adds nothing.
    assert coord._diagnose(HTTPError("u", 502, "x", {}, io.BytesIO(b"<html>oops</html>"))) == "kind=HTTPError status=502"
    unsafe = io.BytesIO(json.dumps({"error": {"code": "has spaces and secrets"}}).encode())
    assert coord._diagnose(HTTPError("u", 429, "x", {}, unsafe)) == "kind=HTTPError status=429"
    assert coord._diagnose(URLError(TimeoutError("timed out"))) == "kind=URLError reason=TimeoutError"
    assert coord._diagnose(coord._ProviderIssue("finish_reason=length")) == "kind=_ProviderIssue issue=finish_reason=length"
    assert coord._diagnose(RuntimeError("prompt text and key")) == "kind=RuntimeError"


def test_provider_error_is_logged_with_the_diagnosis_only(coord_client, caplog):
    import logging

    c = coord_client
    c.fake.outputs.append(coord._ProviderIssue("finish_reason=length"))
    with caplog.at_level(logging.WARNING, logger="app.boarding_coord"):
        task = ask(c)
    assert task_state(c, task) == store.INPUT_REQUIRED
    line = next(r.getMessage() for r in caplog.records if "boarding.provider_error" in r.getMessage())
    assert "finish_reason=length" in line and "mock-only" not in caplog.text and "Onboard newbie" not in caplog.text


@pytest.mark.parametrize("base_url, effort", [
    ("https://llm.example/v1", None),
    ("https://generativelanguage.googleapis.com/v1beta/openai", "low"),
    ("https://generativelanguage.googleapis.com.evil.example/v1", None),
])
def test_provider_request_output_limit_and_reasoning_effort(monkeypatch, base_url, effort):
    """The cap is part of the request body; a thinking model needs room for reasoning plus the plan."""
    import io
    sent = {}

    class Opener:
        def open(self, request, timeout):
            sent.update(json.loads(request.data), timeout=timeout)
            raise OSError("stop here")

    monkeypatch.setenv("HUB_BOARDING_LLM_KEY", "mock-only")
    monkeypatch.setenv("HUB_BOARDING_LLM_BASE_URL", base_url)
    monkeypatch.setenv("HUB_BOARDING_LLM_MODEL", "m")
    monkeypatch.setattr(coord, "build_opener", lambda *a, **k: Opener())
    with pytest.raises(OSError):
        coord._generate("context")
    assert sent["max_tokens"] == 8192 == coord.MAX_OUTPUT_TOKENS
    assert sent.get("reasoning_effort") == effort and sent["timeout"] == coord.SOCKET_TIMEOUT_SECONDS


def test_limits_follow_own_caps_above_dev_slow_and_pace_below_it(monkeypatch):
    monkeypatch.setenv("HUB_BOARDING_DAY_CAP", "30")
    monkeypatch.setenv("HUB_BOARDING_HOUR_CAP", "6")
    assert coord.limits({"maxHour": 10, "maxDay": 25}) == (6, 30)      # Dev Slow / Slow
    assert coord.limits({"maxHour": 50, "maxDay": 200}) == (6, 30)     # Full: own caps still the ceiling
    assert coord.limits({"maxHour": 8, "maxDay": 20}) == (6, 20)      # Stand By still bounds it
    assert coord.limits({"maxHour": 1, "maxDay": 4}) == (1, 4)
    assert coord.limits({"maxHour": 0, "maxDay": 0}) == (0, 0)        # Stop
    monkeypatch.setenv("HUB_BOARDING_HOUR_CAP", "999")
    assert coord.hour_cap() == coord.HARD_HOUR_CAP
    monkeypatch.setenv("HUB_BOARDING_HOUR_CAP", "lots")
    assert coord.hour_cap() == 0


def test_hourly_cap_is_independent_of_the_pace_hour_lever(coord_client, monkeypatch):
    c = coord_client
    monkeypatch.setenv("HUB_BOARDING_DAY_CAP", "30")
    monkeypatch.setenv("HUB_BOARDING_HOUR_CAP", "3")
    assert c.post("/admin/pace", json={"pace": "dev_slow"}, headers=H(ADMIN)).status_code == 200  # 2 per hour
    for _ in range(3):
        assert ask(c)["metadata"]["hub"]["boarding"] == "reserved"
    refused = ask(c)
    assert refused["metadata"]["hub"]["boarding"] == "budget" and len(c.fake.calls) == 3
    status = c.get("/admin/boarding/status", headers=H(ADMIN)).json()
    assert status["hourCap"] == 3 and status["hourLimit"] == 3 and status["usedLastHour"] == 3
    assert status["nextSlotAt"] and status["nextSlotAt"].endswith("Z")


def test_stand_by_and_stop_still_bound_the_coordinator(coord_client, monkeypatch):
    c = coord_client
    monkeypatch.setenv("HUB_BOARDING_HOUR_CAP", "6")
    assert c.post("/admin/pace", json={"pace": "standby", "levers": {"maxHour": 1}}, headers=H(ADMIN)).status_code == 200
    assert ask(c)["metadata"]["hub"]["boarding"] == "reserved"
    assert ask(c)["metadata"]["hub"]["boarding"] == "budget"
    assert c.post("/admin/pace", json={"pace": "stop"}, headers=H(ADMIN)).status_code == 200
    assert ask(c)["metadata"]["hub"]["boarding"] == "paused"


def test_next_slot_is_none_while_a_slot_is_free(coord_client):
    status = coord_client.get("/admin/boarding/status", headers=H(ADMIN)).json()
    assert status["nextSlotAt"] is None and status["usedLastHour"] == 0


def test_provider_400_in_a_list_body_names_the_field_but_not_the_text():
    import io
    from urllib.error import HTTPError

    message = ("Invalid JSON payload received. Unknown name \"additionalProperties\" at "
               "'response_format.json_schema.schema.properties[0]': Cannot find field. Your input was: "
               "supersecret-key-9 and the whole prompt")
    body = io.BytesIO(json.dumps([{"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": message}}]).encode())
    text = coord._diagnose(HTTPError("https://llm.example/v1/chat/completions", 400, "Bad Request", {}, body))
    assert text == ("kind=HTTPError status=400 code=INVALID_ARGUMENT field=additionalProperties "
                    "path=response_format.json_schema.schema.properties[0]")
    assert "supersecret" not in text and "prompt" not in text
    # A message that does not match the strict patterns adds nothing.
    other = io.BytesIO(json.dumps([{"error": {"status": "INVALID_ARGUMENT", "message": "secret words here"}}]).encode())
    assert coord._diagnose(HTTPError("u", 400, "x", {}, other)) == "kind=HTTPError status=400 code=INVALID_ARGUMENT"


# --- flat schema, blank-field cleanup, fallback provider ---------------------------------------

def _walk(node):
    yield node
    if isinstance(node, dict):
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_output_schema_is_flat_and_derived_from_the_vocabulary():
    schema = coord.output_schema()
    banned = {"anyOf", "oneOf", "allOf", "not", "additionalProperties", "maxItems", "minItems", "strict",
              "nullable", "$ref", "$defs", "definitions"}
    for node in _walk(schema):
        if isinstance(node, dict):
            assert not banned & set(node), banned & set(node)
            assert not isinstance(node.get("type"), list)  # no union types such as ["string", "null"]
            assert node.get("type") != "null" and None not in node.values()
    step = schema["properties"]["steps"]["items"]
    assert step["required"] == ["op"]
    props = step["properties"]
    assert props["op"] == {"type": "string", "enum": sorted(coord.VOCABULARY)}
    every_field = {f for req, opt in coord.VOCABULARY.values() for f in req | opt}
    assert set(props) == every_field | {"op"}
    assert props["checks"] == {"type": "array", "items": {"type": "string", "enum": sorted(boarding.CHECK_IDS)}}
    assert all(props[f] == {"type": "string"} for f in every_field - {"checks"})


def test_provider_request_sends_the_flat_schema_without_strict(monkeypatch):
    sent = {}

    class Opener:
        def open(self, request, timeout):
            sent.update(json.loads(request.data))
            sent["_url"] = request.full_url
            raise OSError("stop here")

    monkeypatch.setenv("HUB_BOARDING_LLM_KEY", "mock-only")
    monkeypatch.setenv("HUB_BOARDING_LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("HUB_BOARDING_LLM_MODEL", "m")
    monkeypatch.setattr(coord, "build_opener", lambda *a, **k: Opener())
    with pytest.raises(OSError):
        coord._generate("context")
    js = sent["response_format"]["json_schema"]
    assert "strict" not in js and js["schema"] == coord.output_schema() and sent["model"] == "m"


def test_valid_flat_response_produces_a_plan():
    flat = {"summary_for_human": "Pause newbie.", "steps": [
        {"op": "pause_agent", "agent": "newbie", "deck": None, "role": "", "context": None, "checks": None,
         "id": "", "display_name": "", "kind": "", "owner": None, "title": None, "detail": ""}]}
    assert coord.validate_plan(flat)["steps"] == [{"op": "pause_agent", "agent": "newbie"}]


def test_blank_foreign_and_optional_fields_are_dropped_but_not_required_ones():
    ok = coord.validate_plan({"summary_for_human": "x", "steps": [
        {"op": "place_agent", "agent": "newbie", "deck": "commsbridge", "role": "", "context": None, "owner": "",
         "checks": None}]})
    assert ok["steps"] == [{"op": "place_agent", "agent": "newbie", "deck": "commsbridge"}]
    for bad_step in (
        {"op": "pause_agent", "agent": ""},                       # blank required field still fails
        {"op": "verify", "agent": "", "checks": None},            # checks default, the agent never does
        {"op": "manual_step", "owner": "human", "title": "t", "detail": ""},
    ):
        with pytest.raises(coord.PlanError):
            coord.validate_plan({"summary_for_human": "x", "steps": [bad_step]})


@pytest.mark.parametrize("foreign", [
    {"deck": "commsbridge"}, {"role": "Scribe"}, {"checks": ["deck"]}, {"owner": "human"}, {"title": "x"},
    {"id": "other"}, {"kind": "claude"}, {"context": "text"}, {"invented": "x"}, {"invented": 0}, {"deck": False},
])
def test_non_empty_foreign_field_rejects_the_whole_plan(foreign):
    plan = {"summary_for_human": "x", "steps": [
        {"op": "verify", "agent": "newbie", "checks": []}, {"op": "pause_agent", "agent": "newbie", **foreign}]}
    with pytest.raises(coord.PlanError):
        coord.validate_plan(plan)


ONBOARD = {"summary_for_human": "Register ClaudeFirstOfficer on CommsBridge and verify it.", "steps": [
    {"op": "register_agent", "id": "claude-firstofficer", "display_name": "ClaudeFirstOfficer", "kind": "claude",
     "deck": "commsbridge", "role": "First officer", "context": "Reviews plans for the deck.",
     "agent": None, "checks": None, "owner": "", "title": "", "detail": None},
    {"op": "manual_step", "owner": "human", "title": "Mint the gateway token",
     "detail": "Set MCP_TOKEN_CLAUDE_FIRSTOFFICER_HASH and MCP_TOKEN_CLAUDE_FIRSTOFFICER_ISSUED_AT.",
     "id": None, "deck": ""},
    {"op": "verify", "agent": "claude-firstofficer", "checks": [], "deck": None, "role": ""},
]}


def test_onboarding_plan_for_a_brand_new_agent(coord_client):
    c = coord_client
    c.fake.outputs.append(ONBOARD)
    ask(c, text="Onboard claude-firstofficer (ClaudeFirstOfficer, kind claude) into CommsBridge")
    (plan,) = plans(c)
    assert [s["op"] for s in plan["steps"]] == ["register_agent", "manual_step", "verify"]
    assert plan["steps"][0] == {"op": "register_agent", "id": "claude-firstofficer",
                                "display_name": "ClaudeFirstOfficer", "kind": "claude", "deck": "commsbridge",
                                "role": "First officer", "context": "Reviews plans for the deck."}
    assert plan["steps"][2] == {"op": "verify", "agent": "claude-firstofficer", "checks": []}
    assert approve(c, plan).status_code == 200
    assert store.get_agent("claude-firstofficer")["kind"] == "claude"
    assert plans(c, "executed")


# --- fallback provider ------------------------------------------------------------------------

@pytest.fixture()
def fb_client(coord_client, monkeypatch):
    c = coord_client
    monkeypatch.setenv("HUB_BOARDING_LLM_FALLBACK_MODEL", "fallback-model")
    monkeypatch.setenv("HUB_BOARDING_LLM_FALLBACK_BASE_URL", "https://fallback.example/v1")
    monkeypatch.setenv("HUB_BOARDING_LLM_FALLBACK_KEY", "fb-mock-only")
    c.fallback = FakeModel()
    monkeypatch.setattr(coord, "_generate_fallback", c.fallback)
    return c


def _http_400(body=None):
    import io
    from urllib.error import HTTPError

    return HTTPError("https://llm.example/v1/chat/completions", 400, "Bad Request", {},
                     io.BytesIO(json.dumps(body or {"error": {"status": "INVALID_ARGUMENT"}}).encode()))


def _attempts():
    with store.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT model, outcome, usage_json FROM boarding_attempts ORDER BY seq")]


def test_primary_400_falls_back_and_succeeds(fb_client):
    c = fb_client
    c.fake.outputs.append(_http_400())
    c.fallback.outputs.append(PLACE)
    task = ask(c)
    assert len(c.fake.calls) == 1 and len(c.fallback.calls) == 1 and len(plans(c)) == 1
    (row,) = _attempts()
    usage = json.loads(row["usage_json"])
    assert row["model"] == "fallback-model" and row["outcome"] == "proposed"
    assert usage["calls"] == 2 and usage["provider"] == "fallback" and usage["total_tokens"] == 120
    with store.connect() as conn:
        payload = json.loads(conn.execute("SELECT payload_json FROM events WHERE task_id=? AND "
                                          "type='boarding.checkpoint'", (task["id"],)).fetchone()[0])
    assert payload["model"] == "fallback-model" and payload["usage"]["calls"] == 2
    # The attempt counts once against every cap.
    assert c.get("/admin/boarding/status", headers=H(ADMIN)).json()["usedLast24h"] == 1


def test_primary_invalid_json_falls_back(fb_client):
    c = fb_client
    c.fake.outputs.append(json.JSONDecodeError("bad", "{", 1))
    c.fallback.outputs.append(PLACE)
    ask(c)
    assert len(c.fallback.calls) == 1 and len(plans(c)) == 1


def test_invalid_plan_from_primary_falls_back(fb_client):
    c = fb_client
    c.fake.outputs.append({"summary_for_human": "x", "steps": [{"op": "pause_agent", "agent": "newbie", "deck": "x"}]})
    c.fallback.outputs.append(PLACE)
    ask(c)
    assert len(c.fake.calls) == 1 and len(c.fallback.calls) == 1 and len(plans(c)) == 1
    assert _attempts()[0]["model"] == "fallback-model"


def test_both_providers_failing_is_one_attempt_with_two_calls(fb_client):
    c = fb_client
    c.fake.outputs += [_http_400(), _http_400()]
    c.fallback.outputs += [{"summary_for_human": "x", "steps": [{"op": "deploy", "agent": "newbie"}]}] * 2
    task = ask(c)
    assert len(c.fake.calls) == 1 and len(c.fallback.calls) == 1 and plans(c) == []
    assert task_state(c, task) == store.INPUT_REQUIRED
    (row,) = _attempts()
    assert row["outcome"] == "invalid" and json.loads(row["usage_json"])["calls"] == 2
    ask(c, text="again", taskId=task["id"])      # next attempt: again at most one fallback call
    assert len(c.fake.calls) == 2 and len(c.fallback.calls) == 2
    assert [r["outcome"] for r in _attempts()] == ["invalid", "invalid"]


def test_secret_in_primary_output_does_not_fall_back(fb_client):
    c = fb_client
    c.fake.outputs.append({"summary_for_human": "Use token: supersecretvalue123", "steps": []})
    c.fallback.outputs.append(PLACE)
    task = ask(c)
    assert len(c.fallback.calls) == 0 and plans(c) == []
    assert task_state(c, task) == store.AUTH_REQUIRED and _attempts()[0]["outcome"] == "secret"


def test_secret_in_fallback_output_is_discarded(fb_client):
    c = fb_client
    c.fake.outputs.append(RuntimeError("boom"))
    c.fallback.outputs.append({"summary_for_human": "Use token: supersecretvalue123", "steps": []})
    task = ask(c)
    assert plans(c) == [] and task_state(c, task) == store.AUTH_REQUIRED


def test_primary_success_makes_no_fallback_call(fb_client):
    c = fb_client
    c.fake.outputs.append(PLACE)
    ask(c)
    assert len(c.fake.calls) == 1 and c.fallback.calls == []
    assert _attempts()[0]["model"] == "cheap-model" and "calls" not in (_attempts()[0]["usage_json"] or "")


def test_no_fallback_configured_means_exactly_one_call(coord_client, monkeypatch):
    c = coord_client
    never = FakeModel()
    monkeypatch.setattr(coord, "_generate_fallback", never)
    c.fake.outputs.append(_http_400())
    task = ask(c)
    assert len(c.fake.calls) == 1 and never.calls == [] and task_state(c, task) == store.INPUT_REQUIRED
    status = c.get("/admin/boarding/status", headers=H(ADMIN)).json()
    assert status["fallbackModel"] is None and status["fallbackIgnored"] == []


@pytest.mark.parametrize("env", [
    {"HUB_BOARDING_LLM_FALLBACK_MODEL": "fallback-model"},
    {"HUB_BOARDING_LLM_FALLBACK_MODEL": "fallback-model", "HUB_BOARDING_LLM_FALLBACK_KEY": "fb-mock-only"},
    {"HUB_BOARDING_LLM_FALLBACK_BASE_URL": "https://fallback.example/v1", "HUB_BOARDING_LLM_FALLBACK_KEY": "fb-mock-only"},
    {"HUB_BOARDING_LLM_FALLBACK_MODEL": "fallback-model", "HUB_BOARDING_LLM_FALLBACK_KEY": "fb-mock-only",
     "HUB_BOARDING_LLM_FALLBACK_BASE_URL": "http://fallback.example/v1"},
])
def test_partial_fallback_config_is_ignored_and_reported_without_values(coord_client, monkeypatch, env):
    c = coord_client
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    never = FakeModel()
    monkeypatch.setattr(coord, "_generate_fallback", never)
    c.fake.outputs.append(_http_400())
    ask(c)
    assert len(c.fake.calls) == 1 and never.calls == []
    status = c.get("/admin/boarding/status", headers=H(ADMIN)).json()
    assert status["fallbackModel"] is None and status["fallbackIgnored"]
    assert all(x.startswith("HUB_BOARDING_LLM_FALLBACK_") for x in status["fallbackIgnored"])
    assert "fb-mock-only" not in json.dumps(status) and "fallback.example" not in json.dumps(status)
    assert status["configured"] is True  # a partial fallback never disables the primary


def test_complete_fallback_config_is_reported_by_model_name_only(fb_client):
    status = fb_client.get("/admin/boarding/status", headers=H(ADMIN)).json()
    assert status["fallbackModel"] == "fallback-model" and status["fallbackIgnored"] == []
    assert "fb-mock-only" not in json.dumps(status)


def test_fallback_url_must_be_https():
    for bad in ("http://x.example/v1", "https://u:p@x.example/v1", "https://x.example/v1?k=1", "ftp://x", ""):
        assert coord._https_url(bad) is None, bad
    assert coord._https_url("https://x.example/v1/") == "https://x.example/v1"


def test_no_second_call_when_the_lease_is_no_longer_ours(fb_client, monkeypatch):
    c = fb_client
    c.fake.outputs.append(_http_400())
    real = coord._may_call_again
    seen = []

    def lost(job):
        with store.tx() as conn:   # someone else took the job
            conn.execute("UPDATE tasks SET lease_owner='other' WHERE id=?", (job.task_id,))
        seen.append(real(job))
        return seen[-1]

    monkeypatch.setattr(coord, "_may_call_again", lost)
    ask(c)
    assert seen == [False] and c.fallback.calls == [] and plans(c) == []
    assert _attempts()[0]["outcome"] in ("stale", "provider_error")


def test_no_second_call_without_lease_margin(fb_client, monkeypatch):
    c = fb_client
    c.fake.outputs.append(_http_400())
    c.fallback.outputs.append(PLACE)
    monkeypatch.setattr(coord, "_lease_left", lambda job: coord.FALLBACK_MIN_LEASE_LEFT - 1)
    ask(c)
    assert c.fallback.calls == [] and plans(c) == []


def test_two_calls_fit_inside_the_lease():
    # Each call: the deadline plus at most one more socket wait.
    call = coord.CALL_DEADLINE_SECONDS + coord.SOCKET_TIMEOUT_SECONDS
    assert 2 * call + 5 <= coord.LEASE_SECONDS and coord.FALLBACK_MIN_LEASE_LEFT >= call + 5


def test_nothing_secret_reaches_the_logs_with_a_fallback(fb_client, caplog):
    import logging

    c = fb_client
    echo = {"error": {"status": "INVALID_ARGUMENT", "message": "echo: Bearer fb-mock-only mock-only Onboard newbie "
                      "supersecret-prompt-text"}}
    c.fake.outputs.append(_http_400(echo))
    c.fallback.outputs.append(_http_400(echo))
    with caplog.at_level(logging.DEBUG, logger="app.boarding_coord"):
        ask(c)
    lines = [r.getMessage() for r in caplog.records if "boarding.provider_error" in r.getMessage()]
    assert len(lines) == 2 and "provider=primary" in lines[0] and "provider=fallback" in lines[1]
    for needle in ("fb-mock-only", "mock-only", "Onboard newbie", "supersecret", "Bearer", "echo:", "fallback.example"):
        assert needle not in caplog.text, needle


# --- diagnosis: key rejected vs schema rejected -------------------------------------------------

def _diag(body, code=400, provider=None):
    import io
    from urllib.error import HTTPError

    return coord._diagnose(HTTPError("u", code, "x", {}, io.BytesIO(json.dumps(body).encode())), provider)


def test_diagnose_tells_a_rejected_key_from_a_rejected_schema():
    key_error = [{"error": {"code": 400, "status": "INVALID_ARGUMENT",
                            "message": "API key not valid. Please pass a valid API key. Bearer sk-leak-123",
                            "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                         "reason": "API_KEY_INVALID", "domain": "googleapis.com",
                                         "metadata": {"service": "generativelanguage.googleapis.com"}}]}}]
    text = _diag(key_error, provider="primary")
    assert text == ("provider=primary kind=HTTPError status=400 code=INVALID_ARGUMENT reason=API_KEY_INVALID "
                    "hint=api_key_rejected")
    assert "sk-leak" not in text and "Please pass" not in text and "googleapis" not in text

    schema_error = [{"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "Invalid JSON payload. echo mysecret",
                               "details": [{"@type": "type.googleapis.com/google.rpc.BadRequest", "fieldViolations": [
                                   {"field": "response_format.json_schema.schema.properties[0]",
                                    "description": "Unknown name \"strict\": Cannot find field. mysecret"},
                                   {"field": "has spaces and mysecret", "description": "x"}]}]}}]
    text = _diag(schema_error, provider="fallback")
    assert text == ("provider=fallback kind=HTTPError status=400 code=INVALID_ARGUMENT "
                    "violation=response_format.json_schema.schema.properties[0]")
    assert "hint=" not in text and "mysecret" not in text and "description" not in text


def test_diagnose_key_phrase_fallback_and_no_details():
    expired = {"error": {"status": "INVALID_ARGUMENT", "message": "API key expired. Please renew the API key. sk-x"}}
    assert _diag(expired) == "kind=HTTPError status=400 code=INVALID_ARGUMENT hint=api_key_rejected"
    plain = {"error": {"status": "INVALID_ARGUMENT", "message": "Request contains an invalid argument. sk-x"}}
    text = _diag(plain)
    assert text == "kind=HTTPError status=400 code=INVALID_ARGUMENT" and "sk-x" not in text
    # Reasons and paths that do not match the strict patterns are ignored.
    odd = {"error": {"status": "INVALID_ARGUMENT", "details": [
        {"reason": "lower case reason with spaces"}, {"reason": "X" * 100}, "not a dict",
        {"fieldViolations": "nope"}, {"fieldViolations": [{"field": "a b"}, 3]}]}}
    assert _diag(odd) == "kind=HTTPError status=400 code=INVALID_ARGUMENT"
    assert _diag({"error": {"status": "INVALID_ARGUMENT", "details": [{"reason": "RATE_LIMIT_EXCEEDED"}]}}) == (
        "kind=HTTPError status=400 code=INVALID_ARGUMENT reason=RATE_LIMIT_EXCEEDED")


def test_empty_foreign_list_is_dropped_but_a_filled_one_rejects():
    def plan(checks):
        return {"summary_for_human": "x", "steps": [{"op": "pause_agent", "agent": "newbie", "checks": checks}]}
    assert coord.validate_plan(plan([]))["steps"] == [{"op": "pause_agent", "agent": "newbie"}]
    with pytest.raises(coord.PlanError):
        coord.validate_plan(plan(["registered"]))


@pytest.mark.parametrize("step", [
    {"op": ["x"]}, {"op": {"a": 1}}, {"op": None}, {"op": 1},
    {"op": "verify", "agent": "newbie", "checks": [["deck"]]}, {"op": "verify", "agent": "newbie", "checks": [{}]},
])
def test_odd_json_types_are_a_plan_error_not_a_crash(step):
    with pytest.raises(coord.PlanError):
        coord.validate_plan({"summary_for_human": "x", "steps": [step]})


def test_odd_json_type_finishes_the_request(coord_client):
    c = coord_client
    c.fake.outputs.append({"summary_for_human": "x", "steps": [{"op": ["x"]}]})
    ask(c)
    with store.connect() as conn:
        assert [r["state"] for r in conn.execute("SELECT state FROM tasks WHERE to_agent='boardingcoord'")] == [store.INPUT_REQUIRED]
        assert [r["outcome"] for r in conn.execute("SELECT outcome FROM boarding_attempts")] == ["invalid"]


def test_plan_errors_never_contain_model_text():
    evil = "SECRETISH" * 300
    for step in ({"op": evil}, {"op": "pause_agent", "agent": "newbie", evil: "x", "deck": "d"},
                 {"op": "verify", "agent": "newbie", "checks": [evil]}):
        with pytest.raises(coord.PlanError) as e:
            coord.validate_plan({"summary_for_human": "x", "steps": [step]})
        assert "SECRETISH" not in str(e.value) and len(str(e.value)) < 200


def test_only_harmless_missing_fields_get_a_default():
    def plan(*steps):
        return coord.validate_plan({"summary_for_human": "x", "steps": list(steps)})["steps"]
    reg = {"op": "register_agent", "id": "claude-x", "display_name": "ClaudeX", "kind": "claude", "deck": "commsbridge"}
    out = plan(reg, {"op": "verify", "agent": "claude-x"}, {"op": "manual_step", "title": "t", "detail": "d"})
    assert out[0]["role"] == out[0]["context"] == "" and out[1]["checks"] == [] and out[2]["owner"] == "human"
    for field in ("id", "display_name", "kind", "deck"):
        with pytest.raises(coord.PlanError):
            plan({k: v for k, v in reg.items() if k != field})
    with pytest.raises(coord.PlanError):
        plan({"op": "manual_step", "owner": "grok", "title": "t", "detail": "d"})


@pytest.mark.parametrize("error", [
    {"status": "sk-proj-abcdefghijklmnopqrstuvwxyz0123"},
    {"details": [{"reason": "AKIAIOSFODNN7EXAMPLE"}]},
    {"details": [{"fieldViolations": [{"field": "AIzaSyA1234567890abcdefghijklmnopqrstu"}]}]},
    {"message": 'Unknown name "AIzaSyA1234567890abcdefghijklmnopqrstu"'},
    {"status": "plainlookingkeypart"},
])
def test_key_like_tokens_never_reach_the_log_line(error, monkeypatch):
    import io
    from urllib.error import HTTPError
    monkeypatch.setenv("HUB_BOARDING_LLM_KEY", "xx-plainlookingkeypart-yy")
    line = coord._diagnose(HTTPError("https://x", 400, "bad", {}, io.BytesIO(json.dumps({"error": error}).encode())))
    assert line == "kind=HTTPError status=400"


def test_invalid_plan_reason_is_logged(coord_client, caplog):
    c = coord_client
    c.fake.outputs.append({"summary_for_human": "x", "steps": [{"op": "pause_agent", "agent": "newbie", "deck": "d"}]})
    with caplog.at_level("WARNING"):
        ask(c)
    assert "boarding.invalid_plan" in caplog.text and "reason=pause_agent: unexpected field(s) deck" in caplog.text
