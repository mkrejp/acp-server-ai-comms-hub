from app import inbox_cadence as cadence
from test_hub import ADMIN, H, client, make_agent, msg, rpc


def test_regular_irregular_and_stale():
    assert cadence.summarize([], 1000)["lastCheckedAt"] is None
    assert cadence.summarize([1, 2, 3, 5], 5)["typicalSeconds"] is None
    assert cadence.summarize([1, 61, 166, 304], 310)["typicalSeconds"] is None
    regular = cadence.summarize([100, 160, 221, 280, 340, 400], 400)
    assert regular == {"lastCheckedAt": "1970-01-01T00:06:40+00:00", "typicalSeconds": 60, "stale": False}
    assert cadence.summarize([100, 160, 220, 280], 530)["stale"] is True


def test_only_real_mailbox_reads_feed_operator_status(client, monkeypatch):
    agent = make_agent(client, "dobbiedot")
    result = rpc(client, ADMIN, "SendMessage", {
        "message": msg("Test", metadata={"skill": "helm-message"}),
    }, path="/agents/dobbiedot/a2a")
    tid = result["result"]["task"]["id"]
    url = f"/tasks/{tid}"
    time_value = [100]
    monkeypatch.setattr(cadence, "time", type("Clock", (), {"time": staticmethod(lambda: time_value[0])}))
    assert client.get(url, headers=H(ADMIN)).json()["inboxCadence"]["lastCheckedAt"] is None
    assert client.get("/mailbox", headers=H(ADMIN)).status_code == 200
    assert client.get("/agents/me/pause", headers=H(agent)).status_code == 200
    assert client.get(url, headers=H(ADMIN)).json()["inboxCadence"]["lastCheckedAt"] is None
    for at in (100, 160, 220, 280):
        time_value[0] = at
        assert client.get("/mailbox", headers=H(agent)).status_code == 200
    assert client.get(url, headers=H(ADMIN)).json()["inboxCadence"]["typicalSeconds"] == 60
    assert "inboxCadence" not in client.get(url, headers=H(agent)).json()
