import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"


def H(key):
    return {"Authorization": f"Bearer {key}"}


def make_agent(c, agent_id, **kw):
    r = c.post("/admin/agents", json={"id": agent_id, "displayName": agent_id.title(), **kw}, headers=H(ADMIN))
    assert r.status_code == 200, r.text
    return r.json()["key"]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://hub.example")
    monkeypatch.setenv("HUB_DECKS_ENABLED", "true")
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture()
def fleet(client):
    keys = {a: make_agent(client, a) for a in ("grokkapitan", "grokbuilder", "grokdocs", "newbie", "stranger")}
    r = client.put("/admin/decks/officers", json={"agents": ["grokkapitan"]}, headers=H(ADMIN))
    assert r.status_code == 200, r.text
    return keys


def deck(c, key, deck_id):
    return next(d for d in c.get("/decks", headers=H(key)).json()["decks"] if d["id"] == deck_id)


def test_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.delenv("HUB_DECKS_ENABLED", raising=False)
    from app.main import app

    with TestClient(app) as c:
        assert c.get("/decks", headers=H(ADMIN)).status_code == 404
        assert c.get("/admin/decks", headers=H(ADMIN)).status_code == 404
        # Registration without a deck is unchanged, and a deck is refused while disabled.
        assert c.post("/admin/agents", json={"id": "a1"}, headers=H(ADMIN)).status_code == 200
        assert c.post("/admin/agents", json={"id": "a2", "deck": "x"}, headers=H(ADMIN)).status_code == 404
        assert c.get("/agents/a1/.well-known/agent-card.json").status_code == 200


def test_seed_layout_and_restart_is_idempotent(client, fleet):
    view = client.get("/admin/decks", headers=H(ADMIN)).json()
    names = [d["name"] for d in view["decks"]]
    assert names[0] == "CommsBridge" and names[-1] == "AllPurposeHands"
    comms = next(d for d in view["decks"] if d["id"] == "commsbridge")
    assert comms["leader"] == "grokkapitan"
    from app import decks

    assert decks.seed() is False
    assert len(client.get("/admin/decks", headers=H(ADMIN)).json()["decks"]) == len(names)


def test_unregistered_member_is_not_listed_until_agent_exists_but_unplaced_agents_show_in_default(client, fleet):
    default = deck(client, fleet["grokkapitan"], "allpurposehands")
    unplaced = {m["agent"] for m in default["members"] if not m["placed"]}
    assert {"newbie", "stranger"} <= unplaced
    me = client.get("/agents/me/deck", headers=H(fleet["newbie"])).json()
    assert me["placed"] is False and me["deck"]["id"] == "allpurposehands"


def test_my_deck_shows_teammates_and_marks_brief_read(client, fleet):
    r = client.post("/decks/commsbridge/members", json={"agent": "grokdocs", "role": "Docs", "context": "Write guides."},
                    headers=H(ADMIN))
    assert r.status_code == 200 and r.json()["moved"] is False  # grokdocs is seeded in CommsBridge
    admin = client.get("/admin/decks", headers=H(ADMIN)).json()
    member = next(m for d in admin["decks"] if d["id"] == "commsbridge" for m in d["members"] if m["agent"] == "grokdocs")
    assert member["briefSeenAt"] is None
    me = client.get("/agents/me/deck", headers=H(fleet["grokdocs"])).json()
    assert me["placed"] and me["role"] == "Docs" and me["context"] == "Write guides."
    assert me["deck"]["leader"] == "grokkapitan"
    assert "grokkapitan" in {m["agent"] for m in me["teammates"]}
    admin = client.get("/admin/decks", headers=H(ADMIN)).json()
    member = next(m for d in admin["decks"] if d["id"] == "commsbridge" for m in d["members"] if m["agent"] == "grokdocs")
    assert member["briefSeenAt"]


def test_roster_never_includes_context(client, fleet):
    client.post("/decks/commsbridge/members", json={"agent": "newbie", "context": "private brief"}, headers=H(ADMIN))
    text = client.get("/decks", headers=H(fleet["stranger"])).text
    assert "private brief" not in text


def test_officer_can_place_and_remove_others_only(client, fleet):
    k = fleet["grokkapitan"]
    r = client.post("/decks/devs-engineers/members", json={"agent": "newbie", "role": "Tester"}, headers=H(k))
    assert r.status_code == 200, r.text
    assert any(m["agent"] == "newbie" and m["placed"] for m in deck(client, k, "devs-engineers")["members"])
    assert client.delete("/decks/devs-engineers/members/newbie", headers=H(k)).status_code == 200
    me = client.get("/agents/me/deck", headers=H(fleet["newbie"])).json()
    assert me["placed"] is False
    # An officer may not change their own placement.
    assert client.post("/decks/devs-engineers/members", json={"agent": "grokkapitan"}, headers=H(k)).status_code == 403
    assert client.delete("/decks/commsbridge/members/grokkapitan", headers=H(k)).status_code == 403


def test_non_officer_cannot_place(client, fleet):
    k = fleet["stranger"]
    assert client.post("/decks/commsbridge/members", json={"agent": "newbie"}, headers=H(k)).status_code == 403
    assert client.delete("/decks/commsbridge/members/grokdocs", headers=H(k)).status_code == 403
    assert client.get("/admin/decks", headers=H(k)).status_code == 403
    assert client.post("/admin/decks", json={"name": "X"}, headers=H(k)).status_code == 403


def test_assign_unknown_agent_or_deck(client, fleet):
    assert client.post("/decks/commsbridge/members", json={"agent": "ghost"}, headers=H(ADMIN)).status_code == 404
    assert client.post("/decks/nope/members", json={"agent": "newbie"}, headers=H(ADMIN)).status_code == 404


def test_moving_vacates_leader_and_commsmate_slots(client, fleet):
    client.patch("/admin/decks/commsbridge", json={"commsmate": "grokdocs"}, headers=H(ADMIN))
    assert deck(client, ADMIN, "commsbridge")["commsmate"] == "grokdocs"
    client.post("/decks/devs-engineers/members", json={"agent": "grokdocs"}, headers=H(ADMIN))
    assert deck(client, ADMIN, "commsbridge")["commsmate"] is None


def test_leader_and_commsmate_must_be_members(client, fleet):
    r = client.patch("/admin/decks/commsbridge", json={"leader": "grokbuilder"}, headers=H(ADMIN))
    assert r.status_code == 400
    r = client.patch("/admin/decks/commsbridge", json={"commsmate": "grokdocs"}, headers=H(ADMIN))
    assert r.status_code == 200
    assert deck(client, ADMIN, "commsbridge")["commsmate"] == "grokdocs"


def test_create_rename_delete_deck(client, fleet):
    r = client.post("/admin/decks", json={"name": "Night Watch", "charter": "Out of hours cover."}, headers=H(ADMIN))
    assert r.status_code == 201 and r.json()["id"] == "night-watch"
    assert client.post("/admin/decks", json={"name": "night watch"}, headers=H(ADMIN)).status_code == 409
    client.post("/decks/night-watch/members", json={"agent": "newbie"}, headers=H(ADMIN))
    # Rename keeps the stable id.
    assert client.patch("/admin/decks/night-watch", json={"name": "Dawn Patrol"}, headers=H(ADMIN)).status_code == 200
    assert deck(client, ADMIN, "night-watch")["name"] == "Dawn Patrol"
    out = client.delete("/admin/decks/night-watch", headers=H(ADMIN)).json()
    assert out["movedTo"] == "allpurposehands" and out["moved"] == 1
    me = client.get("/agents/me/deck", headers=H(fleet["newbie"])).json()
    assert me["placed"] and me["deck"]["id"] == "allpurposehands"
    assert client.delete("/admin/decks/allpurposehands", headers=H(ADMIN)).status_code == 403


def test_rejects_credentials_and_oversize_text(client, fleet):
    secret = "Use token acph_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6"
    r = client.post("/decks/commsbridge/members", json={"agent": "newbie", "context": secret}, headers=H(ADMIN))
    assert r.status_code == 400
    r = client.post("/decks/commsbridge/members", json={"agent": "newbie", "role": "x" * 241}, headers=H(ADMIN))
    assert r.status_code == 400
    r = client.post("/decks/commsbridge/members", json={"agent": "newbie", "context": "x" * 4001}, headers=H(ADMIN))
    assert r.status_code == 400


def test_welcome_task_is_queued_without_wake(client, fleet):
    client.post("/decks/commsbridge/members", json={"agent": "newbie", "role": "Scribe", "context": "Read the board."},
                headers=H(ADMIN))
    box = client.get("/mailbox", headers=H(fleet["newbie"])).json()
    tasks = box["inbox"]
    assert len(tasks) == 1 and tasks[0]["metadata"]["deckAssignment"]["deck"] == "commsbridge"
    text = tasks[0]["history"][0]["parts"][0]["text"]
    assert "CommsBridge" in text and "Scribe" in text and "Read the board." in text
    # A pure re-brief in the same deck does not queue a second task.
    client.post("/decks/commsbridge/members", json={"agent": "newbie", "context": "Updated."}, headers=H(ADMIN))
    assert len(client.get("/mailbox", headers=H(fleet["newbie"])).json()["inbox"]) == 1


def test_register_agent_with_deck_in_one_call(client, fleet):
    r = client.post("/admin/agents", json={"id": "freshbot", "displayName": "Fresh", "deck": "devs-engineers",
                                           "role": "Builder", "context": "Fix bugs."}, headers=H(ADMIN))
    assert r.status_code == 200 and r.json()["deck"]["deck"] == "devs-engineers"
    me = client.get("/agents/me/deck", headers=H(r.json()["key"])).json()
    assert me["placed"] and me["deck"]["id"] == "devs-engineers" and me["role"] == "Builder"


def test_register_with_unknown_deck_creates_nothing(client, fleet):
    r = client.post("/admin/agents", json={"id": "ghostbot", "deck": "nope"}, headers=H(ADMIN))
    assert r.status_code == 404
    assert client.get("/agents/ghostbot/.well-known/agent-card.json").status_code == 404


def test_officer_list_is_validated_and_audited(client, fleet):
    assert client.put("/admin/decks/officers", json={"agents": ["ghost"]}, headers=H(ADMIN)).status_code == 404
    assert client.put("/admin/decks/officers", json={"agents": "grokkapitan"}, headers=H(ADMIN)).status_code == 400
    view = client.get("/admin/decks", headers=H(ADMIN)).json()
    assert view["officers"] == ["grokkapitan"]
    assert any(a["action"] == "officers" for a in view["audit"])


def test_version_increments_on_change(client, fleet):
    before = client.get("/decks", headers=H(ADMIN)).json()["version"]
    client.post("/decks/commsbridge/members", json={"agent": "newbie"}, headers=H(ADMIN))
    assert client.get("/decks", headers=H(ADMIN)).json()["version"] > before


def test_resolve_commsmate_falls_back_to_leader(client, fleet):
    from app import decks

    assert decks.resolve_commsmate("commsbridge") == "grokkapitan"
    client.patch("/admin/decks/commsbridge", json={"commsmate": "grokdocs"}, headers=H(ADMIN))
    assert decks.resolve_commsmate("commsbridge") == "grokdocs"
    assert decks.resolve_commsmate("missing") is None


def send_to(c, key, target, text="hello deck"):
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": text}]}}}
    return c.post(f"/agents/{target}/a2a", json=body, headers=H(key))


def test_deck_recipient_goes_to_commsmate_then_leader(client, fleet):
    d = client.post("/admin/decks", json={"name": "Relay"}, headers=H(ADMIN)).json()["id"]
    # No members yet: nothing to receive the message.
    assert send_to(client, fleet["stranger"], f"deck:{d}").status_code == 400
    for a in ("grokbuilder", "grokdocs"):
        client.post(f"/decks/{d}/members", json={"agent": a}, headers=H(ADMIN))
    client.patch(f"/admin/decks/{d}", json={"leader": "grokbuilder"}, headers=H(ADMIN))
    r = send_to(client, fleet["stranger"], f"deck:{d}")
    assert r.status_code == 200, r.text
    assert client.get("/mailbox", headers=H(fleet["grokbuilder"])).json()  # leader fallback got it
    client.patch(f"/admin/decks/{d}", json={"commsmate": "grokdocs"}, headers=H(ADMIN))
    assert send_to(client, fleet["stranger"], f"deck:{d}", "second").status_code == 200
    docs_inbox = client.get("/mailbox", headers=H(fleet["grokdocs"])).text
    assert "second" in docs_inbox and "second" not in client.get("/mailbox", headers=H(fleet["grokbuilder"])).text


def test_unknown_deck_recipient_is_404_and_disabled_hub_ignores_it(client, fleet, tmp_path, monkeypatch):
    assert send_to(client, fleet["stranger"], "deck:nope").status_code == 404
    monkeypatch.delenv("HUB_DECKS_ENABLED")
    assert send_to(client, fleet["stranger"], "deck:commsbridge").status_code == 404


def test_team_names_and_open_tasks(client, fleet):
    d = client.post("/admin/decks", json={"name": "Relay"}, headers=H(ADMIN)).json()["id"]
    for a in ("grokbuilder", "grokdocs"):
        client.post(f"/decks/{d}/members", json={"agent": a}, headers=H(ADMIN))
    client.patch(f"/admin/decks/{d}", json={"leader": "grokbuilder"}, headers=H(ADMIN))
    assert send_to(client, fleet["stranger"], f"deck:{d}", "one").status_code == 200  # context defaults to deck-<id>
    other = send_to(client, fleet["stranger"], "grokdocs", "unrelated")
    assert other.status_code == 200
    admin = next(x for x in client.get("/admin/decks", headers=H(ADMIN)).json()["decks"] if x["id"] == d)
    assert admin["thread"] == f"team-{d}" and admin["taskContext"] == f"deck-{d}"
    assert admin["openTaskCount"] == 1 and [t["to"] for t in admin["openTasks"]] == ["grokbuilder"]
    assert set(admin["openTasks"][0]) == {"id", "state", "to", "createdAt"}  # no message text
    roster = next(x for x in client.get("/decks", headers=H(fleet["grokdocs"])).json()["decks"] if x["id"] == d)
    assert roster["openTaskCount"] == 1 and "openTasks" not in roster
    mine = client.get("/agents/me/deck", headers=H(fleet["grokbuilder"])).json()["deck"]
    assert mine["thread"] == f"team-{d}" and mine["openTaskCount"] == 1 and len(mine["openTasks"]) == 1


def test_my_decks_is_the_list_form(client, fleet):
    one = client.get("/agents/me/deck", headers=H(fleet["grokdocs"])).json()
    many = client.get("/agents/me/decks", headers=H(fleet["grokdocs"])).json()
    assert [d["deck"]["id"] for d in many["decks"]] == [one["deck"]["id"]]
    assert client.get("/agents/me/decks", headers=H(fleet["newbie"])).json()["decks"] == []  # unplaced


def test_admin_sees_when_keys_were_issued_and_revoked_but_never_the_key(client, fleet):
    from app import store

    client.post("/admin/agents/newbie/revoke", headers=H(ADMIN))
    r = client.get("/admin/decks", headers=H(ADMIN))
    events = {(e["event"], e["agent"]): e for e in r.json()["keyEvents"]}
    assert {("registered", "newbie"), ("issued", "newbie"), ("revoked", "newbie")} <= set(events)
    assert ("revoked", "grokdocs") not in events
    assert set(events["issued", "newbie"]) == {"at", "event", "agent", "count"}
    for key in fleet.values():
        assert key not in r.text and store.hash_key(key) not in r.text
    assert "keyEvents" not in client.get("/decks", headers=H(fleet["grokkapitan"])).json()
