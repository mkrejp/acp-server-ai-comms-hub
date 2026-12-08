import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import documentator as worker, store
from test_hub import ADMIN, H, client, make_agent, msg, rpc


@pytest.fixture()
def crew(client, monkeypatch):
    sender = make_agent(client, "dobbiedot")
    recipient = make_agent(client, worker.ROLE)
    stranger = make_agent(client, "stranger")
    monkeypatch.setenv("HUB_DOCUMENTATOR_ENABLED", "true")
    monkeypatch.setenv("HUB_DOCUMENTATOR_XAI_KEY", "mock-only")
    monkeypatch.setenv("HUB_DOCUMENTATOR_SENDERS", "dobbiedot")
    calls = []

    def generate(source):
        calls.append(source)
        return "# Draft", {"input_tokens": 15, "output_tokens": 3}

    monkeypatch.setattr(worker, "_generate", generate)
    return sender, recipient, stranger, calls


def send(client, key, *, public=True, skill=worker.SKILL, text="Public example"):
    out = rpc(client, key, "SendMessage", {
        "message": msg(text, metadata={"skill": skill, "publicSource": public}),
    }, path=f"/agents/{worker.ROLE}/a2a")
    return out["result"]["task"]


def get(client, key, task):
    return client.get(f"/tasks/{task['id']}", headers=H(key)).json()


def retry(client, task, key=ADMIN):
    return client.post(f"/admin/documentator/{task['id']}/retry", headers=H(key))


def queue():
    return store.create_task("dobbiedot", worker.ROLE, msg("Public fixture"),
                             skill=worker.SKILL, metadata={"publicSource": True})


def test_event_builds_draft_and_records_usage(client, crew):
    sender, _, stranger, calls = crew
    task = send(client, sender)
    assert task["metadata"]["hub"]["documentator"] == "reserved"
    result = get(client, sender, task)
    assert result["status"]["state"] == store.COMPLETED
    assert result["artifacts"][0]["parts"] == [{"text": "# Draft"}]
    assert client.get(f"/tasks/{task['id']}", headers=H(stranger)).status_code == 404
    assert retry(client, task).status_code == 409
    assert calls == ["Public example"]
    with store.connect() as conn:
        row = conn.execute("SELECT * FROM documentator_attempts").fetchone()
        assert row["brief_sha"] == worker.BRIEF_SHA and row["outcome"] == "completed"
        assert json.loads(row["usage_json"]) == {"input_tokens": 15, "output_tokens": 3}


def test_only_explicit_public_text_and_allowed_senders(client, crew):
    sender, _, stranger, calls = crew
    assert send(client, stranger)["metadata"]["hub"]["documentator"] == "ineligible"
    assert send(client, sender, public=False)["metadata"]["hub"]["documentator"] == "ineligible"
    assert send(client, sender, text="ø" * 4100)["metadata"]["hub"]["documentator"] == "invalid_source"
    assert send(client, sender, skill="deploy")["status"]["state"] == store.AUTH_REQUIRED
    private = send(client, sender, text="Authorization: Bearer acph_" + "Z" * 45)
    assert private["status"]["state"] == store.AUTH_REQUIRED
    assert retry(client, private).status_code == 409
    assert not calls


def test_default_disabled_acl_pause_and_stop(client, crew, monkeypatch):
    sender, _, _, calls = crew
    monkeypatch.delenv("HUB_DOCUMENTATOR_ENABLED")
    assert send(client, sender)["status"]["state"] == store.SUBMITTED
    monkeypatch.setenv("HUB_DOCUMENTATOR_ENABLED", "true")
    monkeypatch.setenv("FLEET_ACL_MODE", "shadow")
    assert send(client, sender)["status"]["state"] == store.SUBMITTED
    monkeypatch.setenv("FLEET_ACL_MODE", "off")
    store.set_agent_pause(worker.ROLE, True, 0, "admin")
    assert send(client, sender)["metadata"]["hub"]["documentator"] == "paused"
    store.set_agent_pause(worker.ROLE, False, 1, "admin")
    task = queue()
    job, _ = worker.reserve(task["id"])
    store.update_pace(lambda prev: {**prev, "levers": {**prev["levers"], "spawn": False}})
    worker.run(job)
    assert get(client, sender, task)["status"]["state"] == store.SUBMITTED
    assert retry(client, task).json()["documentator"] == "paused"
    assert not calls


def test_single_live_claim_and_concurrent_reservations(client, crew):
    sender, recipient, _, calls = crew
    tasks = [queue(), queue()]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda task: worker.reserve(task["id"]), tasks))
    assert {outcome for _, outcome in results} == {"reserved", "busy"}
    job = next(job for job, _ in results if job)
    assert client.post(f"/tasks/{job.task_id}/claim", json={}, headers=H(recipient)).status_code == 409
    attempt = client.post(f"/tasks/{job.task_id}/events", json={"state": store.COMPLETED}, headers=H(recipient))
    assert attempt.status_code == 409
    assert retry(client, {"id": job.task_id}, key=sender).status_code == 403
    snapshot = client.get(f"/admin/agents/{worker.ROLE}/pause", headers=H(ADMIN)).json()["agents"][0]
    assert snapshot["activeLeases"] == 1 and snapshot["onDemand"] is True
    assert snapshot["lastSeenAt"]

    worker.run(job)
    assert len(calls) == 1


def test_restart_recovers_without_using_history(client, crew):
    sender, _, _, calls = crew
    task = queue()
    previous, _ = worker.reserve(task["id"])
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET lease_until=? WHERE id=?", (store._ago(1), task["id"]))
        conn.execute("UPDATE documentator_attempts SET lease_until=? WHERE task_id=?", (store._ago(1), task["id"]))
    store.post_event(task["id"], "dobbiedot", message=msg("not part of public source"))
    store.init()
    worker.init()
    assert retry(client, task).status_code == 202
    worker.run(previous)
    assert calls == ["Public fixture"]
    assert get(client, sender, task)["status"]["state"] == store.COMPLETED
    with store.connect() as conn:
        statuses = [r[0] for r in conn.execute("SELECT outcome FROM documentator_attempts ORDER BY seq")]
    assert statuses == ["interrupted", "completed"]


def test_failed_calls_count_and_budget_survives_restart(client, crew, monkeypatch):
    sender, _, _, _ = crew
    monkeypatch.setattr(worker, "MAX_CALLS_PER_24H", 2)
    calls = []

    def fail(source):
        calls.append(source)
        raise TimeoutError

    monkeypatch.setattr(worker, "_generate", fail)
    task = send(client, sender)
    assert get(client, sender, task)["status"]["state"] == store.SUBMITTED
    assert retry(client, task).status_code == 202
    assert get(client, sender, task)["status"]["state"] == store.FAILED
    worker.init()
    assert send(client, sender)["metadata"]["hub"]["documentator"] == "budget"
    assert len(calls) == 2


def test_cancel_before_send_or_during_provider_call(client, crew, monkeypatch):
    sender, _, _, calls = crew
    task = queue()
    job, _ = worker.reserve(task["id"])
    store.cancel(task["id"], "dobbiedot")
    worker.run(job)
    assert not calls

    task = queue()
    job, _ = worker.reserve(task["id"])

    def generate(_source):
        store.cancel(task["id"], "dobbiedot")
        return "Too late", {}

    monkeypatch.setattr(worker, "_generate", generate)
    worker.run(job)
    result = get(client, sender, task)
    assert result["status"]["state"] == store.CANCELED and not result["artifacts"]


def test_secret_in_output_is_not_saved(client, crew, monkeypatch):
    sender, _, _, _ = crew
    monkeypatch.setattr(worker, "_generate", lambda _: ("Authorization: Bearer acph_" + "Z" * 45, {}))
    task = send(client, sender)
    result = get(client, sender, task)
    assert result["metadata"]["hub"]["gate"] == "secret" and not result["artifacts"]


def test_provider_contract(monkeypatch):
    from io import BytesIO

    response = BytesIO(json.dumps({
        "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "Draft"},
        ]}], "usage": {"input_tokens": 19, "output_tokens": 1},
    }).encode())

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == "https://api.x.ai/v1/responses"
            assert request.get_method() == "POST"
            body = json.loads(request.data)
            assert body["max_output_tokens"] == 800 and not body["store"]
            assert "tools" not in body and "previous_response_id" not in body
            assert body["model"] == worker.MODEL and body["input"][-1]["content"] == "Public"
            return response

    monkeypatch.setenv("HUB_DOCUMENTATOR_XAI_KEY", "test")
    monkeypatch.setattr(worker, "build_opener", lambda *_: Opener())
    assert worker._generate("Public") == ("Draft", {"input_tokens": 19, "output_tokens": 1})


def test_gateway_explicit_public_opt_in_and_one_call_limit(client, crew, monkeypatch):
    sender, _, _, calls = crew
    gateway_key = "gateway-test-123456789-abcdefghijklmnop"
    monkeypatch.setenv("HUB_GATEWAY_KEY", gateway_key)
    monkeypatch.setenv("HUB_DOCUMENTATOR_DAY_CAP", "1")
    path = "/agents/grokdocs/a2a"

    def send_through_gateway(text):
        response = client.post(path, headers={**H(gateway_key), "X-Act-As": "dobbiedot"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {"message": msg(text, metadata={"skill": worker.SKILL})},
        })
        return response.json()["result"]["task"]

    assert send_through_gateway("not public")["metadata"]["hub"]["documentator"] == "ineligible"
    assert send(client, sender, public=False, text="[public-source]\nDo not send")["metadata"]["hub"]["documentator"] == "ineligible"
    one = send_through_gateway("[public-source]\nPublic fixture")
    assert get(client, sender, one)["status"]["state"] == store.COMPLETED
    assert calls == ["Public fixture"]
    assert send_through_gateway("[public-source]\nAnother fixture")["metadata"]["hub"]["documentator"] == "budget"
