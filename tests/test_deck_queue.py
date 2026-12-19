"""Deck queues: orders wait at the deck, its own rules hand them out, the officer in charge hears about stalls."""

from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"
D = "devs-engineers"
CREW = ("claude-dev", "curcoderalpha", "grokbuilder", "grokrepos")


def H(key=ADMIN):
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for k, v in {"HUB_DB_PATH": str(tmp_path / "hub.sqlite3"), "HUB_ADMIN_KEY": ADMIN, "HUB_DECKS_ENABLED": "true",
                 "HUB_DECK_QUEUES": "true", "HUB_DISPATCH_ENABLED": "true", "HUB_DISPATCH_LOOP": "false",
                 "HUB_DISPATCH_DRY_RUN": "false", "HUB_DISPATCH_WAKE_TARGETS": "*=gateway",
                 "PUBLIC_BASE_URL": "https://hub.example"}.items():
        monkeypatch.setenv(k, v)
    from app import dispatch
    calls = []
    monkeypatch.setattr(dispatch, "wake_via_gateway", lambda agent, tasks, attempt: calls.append((agent, len(tasks))) or "woke")
    monkeypatch.wakes = calls
    return monkeypatch


@pytest.fixture()
def c(env):
    from app.main import app
    with TestClient(app) as client:
        yield client


@pytest.fixture()
def keys(c):
    out = {}
    for a in (*CREW, "grokkapitan", "grokragloader", "outsider"):
        r = c.post("/admin/agents", json={"id": a, "displayName": a, "kind": "grok"}, headers=H())
        assert r.status_code == 200, r.text
        out[a] = r.json()["key"]
    for a in CREW:
        assert c.post(f"/decks/{D}/members", json={"agent": a, "welcome": False}, headers=H()).status_code == 200
    assert c.patch(f"/admin/decks/{D}", json={"leader": "grokbuilder"}, headers=H()).status_code == 200
    return out


def T(minutes=0):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def send(c, key=ADMIN, to=f"deck:{D}", text="do it", skill=None):
    r = c.post(f"/agents/{to}/a2a", headers=H(key), json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
        "message": {"parts": [{"text": text}]}, "metadata": {"skill": skill} if skill else {}}})
    assert r.status_code == 200, r.text
    return r.json()


def rules(c, key=ADMIN, deck=D, **kw):
    return c.patch(f"/decks/{deck}/queue", json=kw, headers=H(key))


def queue(c, key=ADMIN, deck=D):
    r = c.get(f"/decks/{deck}/queue", headers=H(key))
    assert r.status_code == 200, r.text
    return r.json()


def bulk(c, n=5, who=ADMIN, deck=D, **kw):
    return c.post(f"/decks/{deck}/queue/bulk", headers=H(who), json={"title": "Check", "items": [f"item {i}" for i in range(n)], **kw})


def owners(c, deck=D):
    out = {}
    for o in queue(c, deck=deck)["orders"]:
        out[o["to"]] = out.get(o["to"], 0) + 1
    return out


def finish(task_id, agent, state="COMPLETED"):
    from app import store
    store.claim(task_id, agent, 600)
    with store.tx() as conn:
        conn.execute("UPDATE tasks SET state=? WHERE id=?", (f"TASK_STATE_{state}", task_id))


def pace(c, level):
    assert c.post("/admin/pace", json={"pace": level}, headers=H()).status_code == 200


# --- the queue belongs to the deck -----------------------------------------------------------

def test_off_by_default_keeps_the_old_routing(c, env, keys):
    env.delenv("HUB_DECK_QUEUES")
    task = send(c)["result"]["task"]
    assert task["metadata"]["hub"]["to"] == "grokbuilder"
    assert c.get(f"/decks/{D}/queue", headers=H()).status_code == 404
    assert "queue" not in c.get("/decks", headers=H()).json()["decks"][0]


def test_every_deck_has_a_queue_from_its_creation(c, keys):
    assert all(d["queue"]["mode"] == "duty" for d in c.get("/decks", headers=H()).json()["decks"])
    new = c.post("/admin/decks", json={"name": "New Deck"}, headers=H()).json()["id"]
    q = queue(c, deck=new)
    assert q["address"] == "deck:new-deck" and q["policy"]["minPace"] == "dev_slow" and q["waiting"] == 0
    assert queue(c, deck="ragcontentingest")["policy"]["minPace"] == "slow"          # content rests at DEV SLOW


def test_duty_mode_gives_the_order_to_the_leader_and_the_dispatcher_wakes_him_once(c, env, keys):
    from app import dispatch
    for _ in range(3):
        assert send(c)["result"]["task"]["metadata"]["hub"]["to"] == "grokbuilder"
    assert send(c)["result"]["task"]["metadata"]["hub"]["to"] == f"deck:{D}"          # maxPerAgent 3: this one waits
    dispatch.tick(T(1))
    assert env.wakes == [("grokbuilder", 3)]
    q = queue(c)
    assert (q["waiting"], q["inProgress"], q["onDuty"]) == (1, 3, "grokbuilder")


def test_the_one_in_charge_gets_it_before_the_leader(c, env, keys):
    from app import deck_queue
    env.setattr(deck_queue, "holder", lambda conn, deck: "claude-dev")
    assert send(c)["result"]["task"]["metadata"]["hub"]["to"] == "claude-dev"


def test_nobody_available_waits_and_goes_out_later(c, keys):
    from app import store
    store.set_agent_pause("grokbuilder", True, (store.get_pace() or {"version": 0})["version"], "marek")
    assert send(c)["result"]["task"]["metadata"]["hub"]["to"] == f"deck:{D}"
    assert rules(c, workers=["claude-dev"]).status_code == 200                        # a worker steps in
    assert owners(c) == {"claude-dev": 1}


# --- rules ------------------------------------------------------------------------------------

def test_spread_deals_evenly_within_the_limits(c, env, keys):
    from app import dispatch
    rules(c, mode="spread", workers=["claude-dev", "curcoderalpha"], maxPerAgent=2, maxInProgress=3)
    assert bulk(c, 10).status_code == 201
    assert owners(c) == {"claude-dev": 2, "curcoderalpha": 1, None: 7}
    dispatch.tick(T(1))
    assert sorted(env.wakes) == [("claude-dev", 2), ("curcoderalpha", 1)]             # 10 orders, 2 wakes


def test_the_next_orders_follow_when_work_is_done_until_the_batch_is_finished(c, keys):
    from app import deck_queue
    rules(c, mode="spread", workers=["claude-dev", "curcoderalpha"], maxPerAgent=2, maxInProgress=4, startAt=5)
    batch = bulk(c, 7).json()
    assert batch["inProgress"] == 4 and batch["waiting"] == 3
    for _ in range(4):
        for o in [o for o in queue(c)["orders"] if o["to"]]:
            finish(o["id"], o["to"])
        deck_queue.feed(T(1))                                                          # below startAt, still running
    done = c.get(f"/decks/batches/{batch['id']}", headers=H()).json()
    assert done["done"] == 7 and done["finishedAt"] and queue(c)["orders"] == []


def test_start_trigger_by_count_and_by_waiting_time(c, keys):
    from app import deck_queue
    rules(c, startAt=3, startAfterMinutes=30)
    send(c), send(c)
    assert owners(c) == {None: 2}
    assert deck_queue.feed(T(10)) == [] and len(deck_queue.feed(T(31))) == 2
    rules(c, startAt=3, startAfterMinutes=0)
    send(c, text="alone")
    assert owners(c)[None] == 1
    assert bulk(c, 1, urgent=True).json()["inProgress"] == 1                           # urgent starts the queue


def test_pace_hold_and_hours_rest_the_queue(c, keys):
    from app import deck_queue
    pace(c, "standby")
    send(c)
    assert queue(c)["resting"] == "waits for speed DEV SLOW" and owners(c) == {None: 1}
    pace(c, "dev_slow")
    rules(c, mode="hold")
    assert deck_queue.feed() == [] and queue(c)["resting"] == "on hold"
    noon = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)                          # 12:00 in Prague
    assert deck_queue.in_hours("22:00-06:00", noon) is False and deck_queue.in_hours("11:30-12:30", noon) is True
    assert deck_queue.in_hours("22:00-06:00", noon + timedelta(hours=11)) is True
    rules(c, mode="duty", hours="22:00-06:00")
    assert deck_queue.feed(noon) == [] and len(deck_queue.feed(noon + timedelta(hours=11))) == 1


def test_routes_send_a_kind_of_order_to_one_member(c, keys):
    rules(c, routes={"Review": "grokrepos"})
    assert send(c, skill="review")["result"]["task"]["metadata"]["hub"]["to"] == "grokrepos"
    assert send(c)["result"]["task"]["metadata"]["hub"]["to"] == "grokbuilder"


def test_only_ragloader_gets_rag_writes(c, keys):
    rules(c, mode="spread", workers=["claude-dev"], routes={"rag-write": "claude-dev"})
    t = send(c, skill="rag-write")["result"]["task"]
    assert t["metadata"]["hub"]["to"] == f"deck:{D}"
    r = c.post(f"/decks/{D}/queue/dispatch", json={"tasks": [t["id"]], "agent": "claude-dev"}, headers=H())
    assert r.json()["skipped"] == [t["id"]]
    assert c.post(f"/decks/{D}/queue/take", json={}, headers=H(keys["claude-dev"])).json()["tasks"] == []


@pytest.mark.parametrize("bad", [
    {}, {"x": 1}, {"mode": "fast"}, {"maxPerAgent": 0}, {"maxPerAgent": True}, {"maxInProgress": 101}, {"hours": "25:00-1:00"},
    {"minPace": "stop"}, {"workers": ["outsider"]}, {"workers": "claude-dev"}, {"routes": {"a": "outsider"}}, {"wake": "loud"}])
def test_bad_rules_are_refused(c, keys, bad):
    assert rules(c, **bad).status_code == 400


def test_inbox_mode_never_wakes(c, env, keys):
    from app import dispatch
    rules(c, wake="inbox")
    send(c)
    dispatch.tick(T(5))
    assert env.wakes == [] and owners(c) == {"grokbuilder": 1}


def test_lead_mode_one_notice_then_deal_or_take(c, env, keys):
    from app import dispatch
    rules(c, mode="lead")
    bulk(c, 6)
    inbox = c.get("/mailbox", headers=H(keys["grokbuilder"])).json()["inbox"]
    assert [t["metadata"]["hub"]["skill"] for t in inbox] == ["deck-queue"] and "6 úloh" in inbox[0]["history"][0]["parts"][0]["text"]
    dispatch.tick(T(1))
    assert env.wakes == [("grokbuilder", 1)]
    ids = [o["id"] for o in queue(c)["orders"]]
    lead = H(keys["grokbuilder"])
    r = c.post(f"/decks/{D}/queue/dispatch", json={"tasks": ids[:2], "agent": "claude-dev"}, headers=lead)
    assert r.json()["moved"] == ids[:2]
    got = c.post(f"/decks/{D}/queue/take", json={"count": 10}, headers=H(keys["grokrepos"])).json()["tasks"]
    assert [t["id"] for t in got] == ids[2:5] and got[0]["status"]["state"] == "TASK_STATE_WORKING"   # maxPerAgent 3
    assert owners(c) == {"claude-dev": 2, "grokrepos": 3, None: 1}


# --- who may do what -----------------------------------------------------------------------------

def test_permissions(c, keys):
    for who, code in (("outsider", 403), ("claude-dev", 403), ("grokbuilder", 200)):
        assert rules(c, key=keys[who], maxPerAgent=4).status_code == code, who
        assert bulk(c, 1, who=keys[who]).status_code == (201 if code == 200 else 403), who
    assert c.get(f"/decks/{D}/queue", headers=H(keys["claude-dev"])).status_code == 200
    assert c.get(f"/decks/{D}/queue", headers=H(keys["outsider"])).status_code == 403
    assert c.post(f"/decks/{D}/queue/take", json={}, headers=H(keys["outsider"])).status_code == 403
    # the lead stays inside his deck; the officer in charge of CommsBridge may reach every deck
    t = send(c)["result"]["task"]["id"]
    to_rag = {"tasks": [t], "deck": "ragcontentingest"}
    assert c.post(f"/decks/{D}/queue/dispatch", json=to_rag, headers=H(keys["grokbuilder"])).status_code == 403
    assert c.post(f"/decks/{D}/queue/dispatch", json={"tasks": [t], "agent": "outsider"},
                  headers=H(keys["grokbuilder"])).status_code == 403
    assert rules(c, key=keys["grokkapitan"], maxPerAgent=5).status_code == 200
    assert c.post(f"/decks/{D}/queue/dispatch", json=to_rag, headers=H(keys["grokkapitan"])).json()["moved"] == [t]
    assert queue(c, deck="ragcontentingest")["orders"][0]["id"] == t


def test_batch_rules(c, keys):
    a = bulk(c, 3, who=keys["grokbuilder"], **{"title": "One", "key": "k1"})
    b = bulk(c, 9, who=keys["grokbuilder"], **{"title": "Two", "key": "k1"})
    assert a.status_code == 201 and b.status_code == 200 and b.json()["id"] == a.json()["id"] and b.json()["total"] == 3
    for bad in ({"items": []}, {"items": ["x"] * 201}, {"items": ["x" * 4001]}, {"items": ["ok", 5]}, {"title": ""},
                {"skill": "handover"}, {"intent": "merge"}, {"items": ["fine", "xai-" + "a1" * 15 + ""]}):
        assert bulk(c, 2, **bad).status_code == 400, bad
    assert queue(c)["waiting"] + queue(c)["inProgress"] == 3                           # nothing of a bad batch stays


def test_cancel_leaves_work_in_hand_and_the_sender_gets_one_report(c, keys):
    from app import deck_queue
    batch = bulk(c, 5, who=keys["grokbuilder"]).json()
    r = c.delete(f"/decks/batches/{batch['id']}", headers=H(keys["grokbuilder"])).json()
    assert r["canceledNow"] == 2 and r["inProgress"] == 3
    for o in queue(c)["orders"]:
        finish(o["id"], "grokbuilder")
    deck_queue.feed(), deck_queue.feed()
    skills = [t["metadata"]["hub"]["skill"] for t in c.get("/mailbox", headers=H(keys["grokbuilder"])).json()["inbox"]]
    assert skills == ["batch-report"]


def test_mareks_orders_may_start_runs_agents_orders_keep_their_sender_rules(c, keys):
    from app import deck_queue
    mine = send(c)["result"]["task"]
    theirs = send(c, key=keys["outsider"])["result"]["task"]
    assert deck_queue.vouched(mine) is True and deck_queue.vouched(theirs) is False
    assert deck_queue.vouched({"id": "nope"}) is False


def test_a_secret_in_an_order_waits_for_approval_in_the_queue(c, keys):
    t = send(c, text="use xai-" + "a1" * 15 + "")["result"]["task"]
    assert t["status"]["state"] == "TASK_STATE_AUTH_REQUIRED" and t["metadata"]["hub"]["to"] == f"deck:{D}"


# --- when it does not move ------------------------------------------------------------------------

def test_an_untaken_order_goes_to_somebody_else_then_is_stuck(c, keys):
    from app import deck_queue
    rules(c, mode="spread", workers=["claude-dev", "curcoderalpha", "grokrepos"], returnMinutes=30)
    t = send(c)["result"]["task"]
    seen = [t["metadata"]["hub"]["to"]]
    for k in (1, 2):
        deck_queue.feed(T(31 * k))
        seen.append(queue(c)["orders"][0]["to"])
    assert sorted(seen) == ["claude-dev", "curcoderalpha", "grokrepos"]
    deck_queue.feed(T(31 * 3))
    q = queue(c)
    assert q["stuck"] == 1 and q["orders"][0]["to"] is None and deck_queue.feed(T(200)) == []


def test_a_claimed_order_is_never_taken_back(c, keys):
    from app import deck_queue, store
    t = send(c)["result"]["task"]["id"]
    store.claim(t, "grokbuilder", 600)
    deck_queue.feed(T(600))
    assert owners(c) == {"grokbuilder": 1}
    r = c.post(f"/decks/{D}/queue/dispatch", json={"tasks": [t], "agent": "claude-dev"}, headers=H())
    assert r.json() == {"moved": [], "skipped": [t], "to": "claude-dev"}


def test_the_watch_tells_the_officer_once_and_again_only_when_it_changes(c, keys):
    from app import deck_queue, store
    t = send(c)["result"]["task"]["id"]
    store.claim(t, "grokbuilder", 600)
    assert deck_queue.watch(T(60)) is None
    assert deck_queue.watch(T(130)) == {"to": "grokkapitan", "decks": [D]}
    assert deck_queue.watch(T(140)) is None                                            # already told
    inbox = c.get("/mailbox", headers=H(keys["grokkapitan"])).json()["inbox"]
    text = inbox[0]["history"][0]["parts"][0]["text"]
    assert inbox[0]["metadata"]["hub"]["skill"] == "deck-stalled" and D in text and "grokbuilder" in text
    assert deck_queue.watch(T(130 + 6 * 60 + 5)) is not None                           # still standing after 6 hours
    finish(t, "grokbuilder")
    assert deck_queue.watch(T(900)) is None


def test_a_resting_or_long_but_moving_queue_is_not_a_stall(c, keys):
    from app import deck_queue
    rules(c, mode="hold")
    bulk(c, 3)
    assert deck_queue.watch(T(500)) is None
    rules(c, mode="duty", maxPerAgent=1)
    with_one_done = [o for o in queue(c)["orders"] if o["to"]][0]
    finish(with_one_done["id"], "grokbuilder")
    assert deck_queue.watch(T(60)) is None


def test_deleting_a_deck_moves_its_orders_to_the_default_deck(c, keys):
    new = c.post("/admin/decks", json={"name": "Short Lived"}, headers=H()).json()["id"]
    t = send(c, to=f"deck:{new}")["result"]["task"]["id"]
    assert c.delete(f"/admin/decks/{new}", headers=H()).status_code == 200
    assert t in [o["id"] for o in queue(c, deck="allpurposehands")["orders"]]


def test_unknown_deck_and_full_queue(c, env, keys):
    from app import deck_queue
    assert c.post("/agents/deck:nope/a2a", headers=H(), json={}).status_code == 404
    rules(c, mode="hold")
    env.setattr(deck_queue, "MAX_QUEUED", 2)
    send(c), send(c)
    r = c.post(f"/agents/deck:{D}/a2a", headers=H(), json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
        "message": {"parts": [{"text": "x"}]}}})
    assert r.status_code == 409 and bulk(c, 1).status_code == 409


# --- links to files: the queue carries orders, never the data ------------------------------------------

SHA = "hold:" + "ab" * 32


def test_every_order_can_link_to_its_files(c, keys):
    rules(c, mode="hold")
    r = bulk(c, files=[{"ref": SHA, "name": "catalogue.csv"}], items=[
        "first", {"text": "second", "files": [{"ref": "sftp://crew@hold.example:2022/shared/scan.pdf", "note": "page 3"}]}])
    assert r.status_code == 201, r.text
    from app import store
    tasks = [store.get_task(o["id"], "admin", True) for o in queue(c)["orders"]]
    assert [len(t["metadata"]["files"]) for t in tasks] == [1, 2]
    assert tasks[1]["history"][0]["parts"][1]["text"] == (
        f"Soubory a data:\n- catalogue.csv: {SHA}\n- sftp://crew@hold.example:2022/shared/scan.pdf (page 3)")


def test_links_work_on_any_task_and_bad_ones_are_refused(c, keys):
    def to_agent(files):
        return c.post("/agents/grokbuilder/a2a", headers=H(), json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
            "message": {"parts": [{"text": "x"}]}, "metadata": {"files": files}}}).json()
    t = to_agent(["https://example.com/data.json", SHA])["result"]["task"]
    assert [f["ref"] for f in t["metadata"]["files"]] == ["https://example.com/data.json", SHA]
    for bad in ("x", [5], ["http://example.com/a"], ["hold:abc"], ["file:///etc/passwd"], [{"ref": SHA, "x": 1}], [SHA] * 21,
                ["sftp://crew:pass@host/a"], ["https://u@host/a"], ["https://s3.example/a?X-Amz-Signature=abc"],
                ["https://host/a?token=abc"], [{"ref": SHA, "name": "two\nlines"}], ["https://host/a b"], ["https://"]):
        assert "error" in to_agent(bad), bad


def test_toolkit_is_optional_and_unknown_servers_need_marek(c, env, keys):
    env.setenv("HUB_CONNECT_ALLOWED_HOSTS", "mcp.good.example")
    rules(c, mode="hold")
    kit = {"plugins": ["pdf"], "connect": [{"kind": "mcp", "name": "Good", "url": "https://mcp.good.example/mcp", "note": "read only"},
                                           {"kind": "acp", "name": "Other", "url": "https://other.example/acp"}, {"kind": "mcp", "name": "Named"}]}
    assert bulk(c, toolkit=kit, items=["uses the batch kit", {"text": "own kit", "toolkit": {"tools": ["a2a_send"]}}]).status_code == 201
    send(c, text="ordinary")
    from app import store
    a, b, plain = [store.get_task(o["id"], "admin", True) for o in queue(c)["orders"]]
    assert [x["cleared"] for x in a["metadata"]["toolkit"]["connect"]] == [True, False, False]
    text = a["history"][0]["parts"][1]["text"]
    assert text.count("NENÍ schváleno") == 2 and "Pluginy: pdf" in text and "read only" in text
    assert b["metadata"]["toolkit"] == {"tools": ["a2a_send"]}
    assert "toolkit" not in plain["metadata"] and len(plain["history"][0]["parts"]) == 1


def test_bad_toolkits_are_refused(c, keys):
    for bad in ([], {"x": 1}, {"tools": "a"}, {"tools": ["a\nb"]}, {"plugins": ["x"] * 21}, {"connect": [{"name": "x"}]},
                {"connect": [{"kind": "ftp", "name": "x"}]}, {"connect": [{"kind": "mcp", "name": "x", "url": "http://a.example"}]},
                {"connect": [{"kind": "mcp", "name": "x", "url": "https://a.example/?api_key=1"}]},
                {"connect": [{"kind": "mcp", "name": "x", "token": "y"}]}, {"connect": [{"kind": "mcp", "name": "x"}] * 11}):
        assert bulk(c, 1, toolkit=bad).status_code == 400, bad


# --- found by the independent test of 19 Dec ---

def deal(c, ids, key=ADMIN, **to):
    return c.post(f"/decks/{D}/queue/dispatch", json={"tasks": ids, **to}, headers=H(key))


def test_dealing_out_respects_the_rests(c, keys):
    assert c.put("/admin/decks/officers", json={"agents": ["grokkapitan"]}, headers=H()).status_code == 200
    rules(c, mode="hold")
    ids = [x["id"] for x in (bulk(c, 4), queue(c))[1]["orders"]]
    lead, officer = keys["grokbuilder"], keys["grokkapitan"]
    r = deal(c, ids[:1], lead, agent="grokrepos")
    assert r.status_code == 409 and "on hold" in r.text
    assert deal(c, ids[:1], officer, agent="grokrepos").json()["moved"] == ids[:1]
    pace(c, "stop")
    for who in (lead, officer):
        assert deal(c, ids[1:2], who, agent="grokrepos").status_code == 409
    assert deal(c, ids[1:2], officer, deck="commsbridge").json()["moved"] == ids[1:2]     # only another queue, wakes nobody
    assert deal(c, ids[2:3], agent="grokrepos").json()["moved"] == ids[2:3]               # Marek may


def test_off_leaves_files_and_toolkit_of_a_task_alone(c, env, keys):
    env.setenv("HUB_DECK_QUEUES", "false")
    r = c.post("/agents/grokrepos/a2a", headers=H(), json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
        "message": {"parts": [{"text": "x"}]}, "metadata": {"files": "as before", "toolkit": "zz"}}})
    assert "error" not in r.json() and "as before" in r.text and "Soubory a data" not in r.text


@pytest.mark.parametrize("ref", [
    "https://hooks.slack.com/services/T0/B0/abc", "https://discord.com/api/webhooks/1/abc", "https://api.telegram.org/bot1:abc/x",
    "https://x.example/a#access_token=abc", "https://x.example/a?access=" + "a1" * 16, "https://x.example/a?x=eyJhbGci.abc.def",
    "https://localhost/x", "https://169.254.169.254/latest", "sftp://10.0.0.4/x", "https://hub.internal/x", "https://x.example:99999/a",
    "https://127.1/x", "https://0x7f.1/x", "https://0177.0.0.1/x", "https://x.example/a?Authorization=abc"])
def test_links_with_access_or_inside_addresses_are_refused(ref):
    from app import links
    from app.store import HubError
    with pytest.raises(HubError):
        links.clean([ref])


def test_ordinary_links_pass():
    from app import links
    refs = ["https://docs.google.com/document/d/1AbCdEf/edit?tab=t.0#heading=h.abc", "https://github.com/a/b/blob/" + "a1" * 20 + "/x.py#L3",
            "sftp://crew@files.example.com:2222/shared/a.csv", "https://153.52.100.24/x",
            "https://x.example/a?sha=" + "a1" * 20 + "&id=" + "b2" * 16 + "&tokenizer=bpe&page=2"]
    assert [x["ref"] for x in links.clean(refs)] == refs


def test_capitals_do_not_pass_the_merge_gate(c, keys):
    assert bulk(c, 1, skill="MERGE").status_code == 400
    from app import gates
    assert gates.detect_gate(" Deploy ", None) == "deploy" and gates.detect_gate(None, {"intent": "MERGE"}) == "merge"


def test_rag_writes_can_move_to_another_deck_but_only_to_the_loader(c, keys):
    rules(c, mode="hold")
    bulk(c, 1, skill="rag-write")
    ids = [o["id"] for o in queue(c)["orders"]]
    assert deal(c, ids, agent="grokrepos").json()["skipped"] == ids
    assert deal(c, ids, deck="ragcontentingest").json()["moved"] == ids


def test_a_custom_speed_without_runs_rests_the_queue():
    from app import deck_queue
    p = deck_queue.default_policy(D)
    for zero in ("maxHour", "maxDay"):
        assert deck_queue._closed({"pace": "custom", "levers": {"spawn": True, zero: 0}}, p, T()) == "runs are switched off"


def test_a_deck_named_batches_and_a_word_ending_in_sk(c, keys):
    assert c.post("/admin/decks", json={"name": "Batches"}, headers=H()).status_code == 201
    assert queue(c, deck="batches")["address"] == "deck:batches"
    from app import gates
    assert not gates.redact_message({"parts": [{"text": "see task-0123456789abcdef01234567"}]})[1]
    assert gates.redact_message({"parts": [{"text": "key=" + "sk-" + "a1" * 12}]})[1]
