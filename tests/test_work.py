"""Working time, reported tokens and the worked-on history of a task."""

from datetime import datetime, timedelta, timezone

import pytest
from test_deck_queue import ADMIN, D, H, bulk, c, env, keys, queue, rules, send  # noqa: F401  (fixtures)

T0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def put(task_id, *events):
    """Replace a task's log: (minute, actor, type, payload)."""
    import json
    from app import store
    with store.tx() as conn:
        conn.execute("DELETE FROM events WHERE task_id=?", (task_id,))
        for minute, actor, kind, payload in events:
            conn.execute("INSERT INTO events(task_id, actor, type, payload_json, created_at) VALUES (?,?,?,?,?)",
                         (task_id, actor, kind, json.dumps(payload),
                          (T0 + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")))


def of(task_id, minute=10 ** 5):
    from app import store, work
    with store.connect() as conn:
        return work.of(conn, task_id, T0 + timedelta(minutes=minute))


def st(name, **kw):
    return {"state": f"TASK_STATE_{name}", **kw}


def test_time_counts_only_while_somebody_works(c, keys):  # noqa: F811
    t = send(c)["result"]["task"]["id"]
    put(t, (0, "admin", "created", {}), (60, "a", "claimed", {}), (70, "a", "update", st("WORKING")),
        (75, "a", "update", st("INPUT_REQUIRED")), (300, "admin", "update", st("SUBMITTED")),
        (310, "b", "claimed", {}), (314, "b", "update", st("COMPLETED")))
    w = of(t)
    assert w["seconds"] == 19 * 60
    assert {p["agent"]: p["seconds"] for p in w["workedBy"]} == {"a": 900, "b": 240}
    assert [(h["by"], h["what"]) for h in w["history"]] == [
        ("admin", "created"), ("a", "claimed"), ("a", "input required"), ("admin", "submitted"), ("b", "claimed"), ("b", "completed")]


def test_a_long_silence_is_not_work_and_a_lost_task_stops_the_clock(c, keys):  # noqa: F811
    t = send(c)["result"]["task"]["id"]
    put(t, (0, "a", "claimed", {}), (600, "a", "update", st("COMPLETED")))
    assert of(t)["seconds"] == 900                                                       # capped at the heartbeat limit
    put(t, (0, "a", "claimed", {}), (5, "hub", "deck.returned", {"from": "a"}), (9, "hub", "deck.fed", {"to": "b"}))
    assert of(t)["seconds"] == 300
    put(t, (0, "a", "claimed", {}))
    assert of(t, 4)["seconds"] == 240 and of(t, 500)["seconds"] == 900                   # still running


def test_tokens_are_added_up_from_the_agents_reports(c, keys):  # noqa: F811
    t = send(c)["result"]["task"]["id"]
    me = H(keys["grokbuilder"])
    assert c.post(f"/tasks/{t}/claim", json={}, headers=me).status_code == 200

    def report(body, key=me):
        return c.post(f"/tasks/{t}/events", json=body, headers=key).status_code
    assert of(t)["tokensReported"] is False
    assert report({"usage": {"inputTokens": 1000, "outputTokens": 200, "model": "sonnet"}}) == 200
    assert report({"state": "TASK_STATE_COMPLETED", "message": {"parts": [{"text": "done"}]},
                   "usage": {"inputTokens": 500, "outputTokens": 100, "model": "sonnet"}}) == 200
    w = c.get(f"/tasks/{t}", headers=H()).json()["metadata"]["hub"]["work"]
    assert (w["inputTokens"], w["outputTokens"], w["models"], w["tokensReported"]) == (1500, 300, ["sonnet"], True)
    assert queue(c)["workLast24h"]["tasksWithTokens"] == 1


@pytest.mark.parametrize("bad", [{}, [], {"x": 1}, {"inputTokens": -1}, {"inputTokens": True}, {"inputTokens": 1.5},
                                 {"outputTokens": 10 ** 10}, {"model": ""}, {"model": "a\nb"}])
def test_bad_usage_is_refused(c, keys, bad):  # noqa: F811
    t = send(c)["result"]["task"]["id"]
    assert c.post(f"/tasks/{t}/events", json={"usage": bad, "state": "TASK_STATE_WORKING"},
                  headers=H(keys["grokbuilder"])).status_code == 400


def test_the_sender_cannot_report_usage_and_a_batch_has_totals(c, keys):  # noqa: F811
    t = send(c, key=keys["outsider"])["result"]["task"]["id"]
    assert c.post(f"/tasks/{t}/events", json={"usage": {"inputTokens": 5}}, headers=H(keys["outsider"])).status_code == 403
    rules(c, maxPerAgent=5)
    b = bulk(c, 2).json()
    assert c.get(f"/decks/batches/{b['id']}", headers=H()).json()["work"] == {
        "seconds": 0, "inputTokens": 0, "outputTokens": 0, "tasksWithTokens": 0}
