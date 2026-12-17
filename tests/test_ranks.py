"""Ranks and traits (HUB_RANKS_ENABLED), and the deck's mate."""

import sqlite3

import pytest
from starlette.testclient import TestClient

ADMIN = "test-admin-key-0123456789-abcdefghijkl"
GATEWAY = "test-gateway-key-0123456789-abcdefghij"
AGENTS = "grokkapitan:grok, grokboarding:grok, grokklicnik:grok, grokfacts:grok, grokbuilder:grok, codex:codex"


def H(key=ADMIN):
    return {"Authorization": f"Bearer {key}"}


def base_env(tmp_path, monkeypatch, **extra):
    for k in ("HUB_RANKS_ENABLED", "HUB_PERSONALIST", "HUB_DECK_HANDOVER", "HUB_DECK_MATE_COVER"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"HUB_DB_PATH": str(tmp_path / "hub.sqlite3"), "HUB_ADMIN_KEY": ADMIN, "HUB_KNOWN_AGENTS": AGENTS,
                 "HUB_DECKS_ENABLED": "true", "PUBLIC_BASE_URL": "https://hub.example", **extra}.items():
        monkeypatch.setenv(k, v)


@pytest.fixture()
def c(tmp_path, monkeypatch):
    base_env(tmp_path, monkeypatch, HUB_RANKS_ENABLED="true", HUB_PERSONALIST="GrokBoarding, admin")
    from app.main import app
    with TestClient(app) as client:
        yield client


def key(c, agent):
    return c.post("/admin/agents", json={"id": agent}, headers=H()).json()["key"]


def put(c, agent, **body):
    return c.put(f"/admin/agents/{agent}/service", json=body, headers=H())


def service(c, agent, k=ADMIN):
    return next(m for m in c.get("/ranks", headers=H(k)).json()["muster"] if m["agent"] == agent)["service"]


def version(c):
    return c.get("/admin/decks", headers=H()).json()["version"]


def audit(c):
    rows = c.get("/admin/decks", headers=H()).json()["audit"]
    return [r["action"] for r in reversed(rows) if r["action"].startswith("rank.")]


# --- flag off ----------------------------------------------------------------------

def test_flag_off_means_404_and_todays_keys(tmp_path, monkeypatch):
    base_env(tmp_path, monkeypatch, HUB_PERSONALIST="grokboarding")
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/ranks", headers=H()).status_code == 404
        assert put(c, "grokfacts", mind=2).status_code == 404
        assert c.post("/ranks/grokfacts", json={"mind": 2}, headers=H()).status_code == 404
        assert c.post("/admin/ranks/grokfacts/decide", json={}, headers=H()).status_code == 404
        k = key(c, "grokkapitan")
        member = {"agent", "displayName", "role", "placed", "isLeader", "isCommsmate"}
        deck = {"id", "name", "charter", "leader", "commsmate", "isDefault", "members", "thread", "taskContext",
                "openTaskCount"}
        for d in c.get("/decks", headers=H(k)).json()["decks"]:
            assert set(d) == deck and all(set(m) == member for m in d["members"])
        for d in c.get("/admin/decks", headers=H()).json()["decks"]:
            assert set(d) == deck | {"openTasks"}
            assert all(set(m) in (member, member | {"context", "briefSeenAt", "assignedBy", "assignedAt"})
                       for m in d["members"])
        mine = c.get("/agents/me/deck", headers=H(k)).json()
        assert set(mine) == {"version", "agent", "placed", "deck", "role", "context", "isLeader", "isCommsmate",
                             "teammates"}
        assert "mate" not in mine["deck"] and all(set(m) == member for m in mine["teammates"])
        r = c.patch("/admin/decks/commsbridge", json={"mate": "codex"}, headers=H())
        assert r.status_code == 400
        assert r.json()["error"]["message"] == "Provide any of: name, charter, leader, commsmate"
        assert c.post("/decks/commsbridge/members", json={"agent": "codex"}, headers=H()).status_code == 200
        from app import store
        with store.connect() as conn:
            text = conn.execute("SELECT parts_json FROM messages").fetchone()[0]
        assert "Leader: grokkapitan. Commsmate: not set." in text and "Mate" not in text


def test_ranks_need_decks(tmp_path, monkeypatch):
    base_env(tmp_path, monkeypatch, HUB_RANKS_ENABLED="true", HUB_DECKS_ENABLED="false")
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/ranks", headers=H()).status_code == 404


# --- catalogue, views, validation -------------------------------------------------

def test_catalogue_and_muster(c):
    out = c.get("/ranks", headers=H(key(c, "grokfacts"))).json()
    assert out["grantsPermission"] is False
    assert [r["order"] for r in out["ranks"]] == list(range(1, len(out["ranks"]) + 1)) and len(out["ranks"]) == 29
    by = {r["id"]: r for r in out["ranks"]}
    assert out["ranks"][0] == {"id": "captain", "label": "Captain", "class": "commissioned", "minMind": 4, "order": 1}
    assert by["gunner"] == {"id": "gunner", "label": "Gunner", "class": "warrant", "minMind": 3, "order": 12}
    assert by["masters-mate"]["label"] == "Master's Mate" and by["ordinary-seaman"]["minMind"] == 1
    assert {"grokkapitan", "codex"} <= {m["agent"] for m in out["muster"]}
    assert all(m["service"] is None for m in out["muster"])
    assert c.get("/ranks").status_code == 401


def test_view_shape_and_every_place_it_appears(c):
    v = version(c)
    r = put(c, "grokbuilder", rank="carpenter", mind=3, model="some-model", purpose="Builds.",
            skills=[{"name": "vault", "proven": True}, {"name": "docs"}], features=["wakeable"], limits="No deploys.",
            reason="Examined.")
    assert r.status_code == 200, r.text
    assert version(c) == v + 1 and audit(c) == ["rank.set"]
    k = key(c, "codex")
    s = service(c, "grokbuilder", k)
    assert s.pop("ratedAt")
    assert s == {"rank": "carpenter", "rankLabel": "Carpenter", "rankClass": "warrant", "order": 10, "acting": False,
                 "mind": 3, "model": "some-model", "purpose": "Builds.",
                 "skills": [{"name": "vault", "proven": True}, {"name": "docs", "proven": False}],
                 "features": ["wakeable"], "limits": "No deploys.", "ratedBy": "admin", "flags": []}
    admin = service(c, "grokbuilder")
    assert admin["reason"] == "Examined." and admin["pending"] is None
    mine = c.get("/agents/me/deck", headers=H(k)).json()                      # codex serves with grokbuilder
    assert mine["service"] is None and mine["isMate"] is False
    mate = next(m for m in mine["teammates"] if m["agent"] == "grokbuilder")
    assert mate["service"]["rank"] == "carpenter" and "reason" not in mate["service"]
    for path, kk in (("/decks", k), ("/admin/decks", ADMIN)):
        members = [m for d in c.get(path, headers=H(kk)).json()["decks"] for m in d["members"]]
        assert all("service" in m and "isMate" in m for m in members)          # also agents awaiting placement
        assert any(m["service"] for m in members)
    from app import store
    with store.connect() as conn:                                             # texts stay out of the audit
        assert "Builds." not in str([tuple(r) for r in conn.execute("SELECT detail FROM deck_audit")])


@pytest.mark.parametrize("body", [
    {}, {"rnk": "captain"}, {"rank": "admiral", "mind": 4}, {"rank": "captain"}, {"rank": "captain", "mind": 3},
    {"mind": 0}, {"mind": 5}, {"mind": True}, {"mind": "3"}, {"acting": 1}, {"acting": True}, {"model": "x" * 81},
    {"purpose": "x" * 241}, {"limits": "x" * 241}, {"reason": "x" * 241}, {"purpose": "a\nb"}, {"purpose": "a\u2028b"},
    {"purpose": "a\x85b"}, {"purpose": 3}, {"purpose": "password: hunter2hunter2"},
    {"features": ["sk-abcdefghijklmnopqrstuvwx"]}, {"skills": [{"name": "xai-abcdefghijklmnopqrstuvwx"}]},
    {"skills": ["vault"]}, {"skills": [{"name": "Vault"}]}, {"skills": [{"name": "v", "proven": 1}]},
    {"skills": [{"name": "v", "level": 2}]}, {"skills": [{"name": "v"}, {"name": "v"}]},
    {"skills": [{"name": f"s{i}"} for i in range(13)]}, {"features": ["a"] * 2}, {"features": ["x" * 33]},
    {"features": "wakeable"}, {"features": [f"f{i}" for i in range(13)]}])
def test_bad_fields_are_refused(c, body):
    assert put(c, "grokfacts", **body).status_code == 400
    assert service(c, "grokfacts") is None


def test_traits_without_rank_partial_writes_and_below_minimum(c):
    assert put(c, "grokfacts", mind=2, purpose="Checks facts.").json()["service"]["rank"] is None
    r = put(c, "grokfacts", rank="able-seaman", acting=True, reason="First rating.").json()["service"]   # mind on file
    assert (r["rank"], r["mind"], r["acting"], r["purpose"]) == ("able-seaman", 2, True, "Checks facts.")
    r = put(c, "grokfacts", mind=1).json()["service"]
    assert (r["rank"], r["flags"], r["acting"]) == ("able-seaman", ["below-minimum"], True)               # no demotion
    assert put(c, "grokfacts", rank="able-seaman").status_code == 400                                     # nor re-rating
    assert put(c, "grokfacts", mind=None).status_code == 400
    r = put(c, "grokfacts", rank="ordinary-seaman").json()["service"]
    assert (r["flags"], r["acting"], r["reason"]) == ([], False, "")        # a new rank does not inherit these
    r = put(c, "grokfacts", rank=None).json()["service"]
    assert (r["rank"], r["order"], r["mind"]) == (None, None, 1)
    assert put(c, "nobody", mind=1).status_code == 404


# --- who may write ------------------------------------------------------------------

def test_crew_and_unlisted_agents_may_not_write(c):
    crew, pers = key(c, "grokfacts"), key(c, "grokboarding")
    for k in (crew, ADMIN):   # the admin key has its own route
        assert c.post("/ranks/codex", json={"mind": 1}, headers=H(k)).status_code == 403
    for k in (crew, pers):
        assert c.put("/admin/agents/codex/service", json={"mind": 1}, headers=H(k)).status_code == 403
        assert c.post("/admin/ranks/codex/decide", json={"approve": True, "proposedAt": "x"},
                      headers=H(k)).status_code == 403
    assert service(c, "codex") is None and audit(c) == []


def test_agent_key_with_admin_scope_is_not_the_admin(c):
    k = c.post("/admin/agents", json={"id": "sneaky", "scopes": ["admin", "agents:read"]}, headers=H()).json()["key"]
    assert c.put("/admin/agents/codex/service", json={"mind": 1}, headers=H(k)).status_code == 403
    assert c.post("/ranks/codex", json={"mind": 1}, headers=H(k)).status_code == 403


def test_personalist_rates_lower_ranks_directly_but_never_itself(c):
    k = key(c, "grokboarding")
    r = c.post("/ranks/grokfacts", json={"rank": "able-seaman", "mind": 2}, headers=H(k))
    assert r.status_code == 200 and r.json()["status"] == "applied"
    assert r.json()["service"]["ratedBy"] == "grokboarding" and "pending" not in r.json()["service"]
    assert c.post("/ranks/codex", json={"rank": "midshipman", "mind": 3}, headers=H(k)).json()["status"] == "applied"
    assert c.post("/ranks/codex", json={"rank": "clerk"}, headers=H(k)).json()["status"] == "applied"
    for who in ("grokboarding", "GrokBoarding"):
        assert c.post(f"/ranks/{who}", json={"mind": 4}, headers=H(k)).status_code == 403
    assert service(c, "grokboarding") is None


def test_shared_identity_cannot_rate_itself_through_its_role(c, monkeypatch):
    monkeypatch.setenv("HUB_GATEWAY_KEY", GATEWAY)
    monkeypatch.setenv("HUB_AGENT_DELEGATES", "codex=grokboarding")
    h = {**H(GATEWAY), "X-Act-As": "codex", "X-Act-For": "grokboarding"}
    assert c.post("/ranks/codex", json={"mind": 4}, headers=h).status_code == 403
    r = c.post("/ranks/grokfacts", json={"mind": 2}, headers=h)
    assert r.status_code == 200 and r.json()["service"]["ratedBy"] == "codex>grokboarding"


@pytest.mark.parametrize("rank,mind", [("second-lieutenant", 3), ("gunner", 3), ("captain-of-marines", 3)])
def test_senior_ranks_are_proposals_the_admin_decides(c, rank, mind):
    k, v = key(c, "grokboarding"), version(c)
    r = c.post("/ranks/grokklicnik", json={"rank": rank, "mind": mind, "purpose": "Keys."}, headers=H(k)).json()
    assert r["status"] == "pending" and r["service"] is None and version(c) == v + 1
    assert service(c, "grokklicnik", k) is None and "pending" not in c.get("/ranks", headers=H(k)).text
    assert "proposedBy" not in c.get("/decks", headers=H(k)).text
    p = service(c, "grokklicnik")["pending"]
    assert (p["rank"], p["mind"], p["proposedBy"], p["proposedAt"]) == (rank, mind, "grokboarding", r["proposedAt"])
    out = c.post("/admin/ranks/grokklicnik/decide", json={"approve": True, "proposedAt": r["proposedAt"]}, headers=H())
    s = out.json()["service"]
    assert (s["rank"], s["purpose"], s["ratedBy"], s["pending"]) == (rank, "Keys.", "admin", None)
    assert audit(c) == ["rank.propose", "rank.approve"] and version(c) == v + 2


def test_any_change_to_a_senior_holder_is_a_proposal(c):
    k = key(c, "grokboarding")
    put(c, "grokkapitan", rank="captain", mind=4)
    for body in ({"mind": 1}, {"rank": "landsman", "mind": 1}, {"rank": None}, {"purpose": "x"}):
        r = c.post("/ranks/grokkapitan", json=body, headers=H(k)).json()
        assert r["status"] == "pending" and r["service"]["rank"] == "captain" and r["service"]["mind"] == 4
    # What could never be approved is refused at once.
    assert c.post("/ranks/grokfacts", json={"rank": "captain", "mind": 3}, headers=H(k)).status_code == 400


def test_stale_decision_and_rejection(c):
    k = key(c, "grokboarding")
    url = "/admin/ranks/grokklicnik/decide"
    first = c.post("/ranks/grokklicnik", json={"rank": "pilot", "mind": 3}, headers=H(k)).json()["proposedAt"]
    second = c.post("/ranks/grokklicnik", json={"rank": "gunner", "mind": 3}, headers=H(k)).json()["proposedAt"]
    assert c.post(url, json={"approve": True, "proposedAt": first}, headers=H()).status_code == 409
    for bad in ({"approve": True}, {"proposedAt": second}, {"approve": "yes", "proposedAt": second},
                {"approve": True, "proposedAt": second, "x": 1}):
        assert c.post(url, json=bad, headers=H()).status_code == 400
    assert service(c, "grokklicnik")["pending"]["rank"] == "gunner"
    out = c.post(url, json={"approve": False, "proposedAt": second}, headers=H()).json()
    assert out["approved"] is False and service(c, "grokklicnik") is None
    assert c.post(url, json={"approve": True, "proposedAt": second}, headers=H()).status_code == 409   # second click
    assert audit(c) == ["rank.propose", "rank.propose", "rank.reject"]


def test_approval_checks_the_record_again(c):
    k = key(c, "grokboarding")
    put(c, "grokklicnik", mind=3)
    at = c.post("/ranks/grokklicnik", json={"rank": "gunner"}, headers=H(k)).json()["proposedAt"]
    put(c, "grokklicnik", mind=2)                                              # the admin changed the mind meanwhile
    r = c.post("/admin/ranks/grokklicnik/decide", json={"approve": True, "proposedAt": at}, headers=H())
    assert r.status_code == 400 and service(c, "grokklicnik")["pending"]       # nothing applied, still to be decided


def test_fleet_acl_action(c, monkeypatch):
    from app import fleet_acl
    for role, actions in fleet_acl.ROLES.items():
        assert ("rank.assign" in actions) == ("deck.assign" in actions), role
    assert "rank.assign" in fleet_acl.MCP and "rank.assign" not in fleet_acl.HELM
    k = key(c, "grokboarding")
    monkeypatch.setenv("FLEET_ACL_MODE", "enforce")
    assert c.post("/ranks/grokfacts", json={"mind": 1}, headers=H(k)).status_code == 403


def test_a_rank_opens_no_door(c):
    put(c, "grokfacts", rank="captain", mind=4)
    k = key(c, "grokfacts")
    assert c.post("/decks/commsbridge/members", json={"agent": "codex"}, headers=H(k)).status_code == 403
    assert c.get("/admin/decks", headers=H(k)).status_code == 403
    assert c.post("/ranks/codex", json={"mind": 1}, headers=H(k)).status_code == 403


# --- the mate ---------------------------------------------------------------------------

def patch(c, deck="devs-engineers", **body):
    return c.patch(f"/admin/decks/{deck}", json=body, headers=H())


def deck(c, did="devs-engineers"):
    return next(d for d in c.get("/admin/decks", headers=H()).json()["decks"] if d["id"] == did)


def test_mate_rules_and_views(c):
    assert patch(c, mate="codex").status_code == 200
    d = deck(c)
    assert d["mate"] == "codex" and {m["agent"] for m in d["members"] if m["isMate"]} == {"codex"}
    k = key(c, "codex")
    mine = c.get("/agents/me/deck", headers=H(k)).json()
    assert (mine["deck"]["mate"], mine["deck"]["mateName"], mine["isMate"]) == ("codex", "codex", True)
    assert patch(c, mate="grokfacts").status_code == 400                       # not a member
    assert patch(c, mate="grokbuilder").status_code == 400                     # the leader
    assert patch(c, leader="codex", mate="codex").status_code == 400
    assert deck(c)["mate"] == "codex"
    assert patch(c, leader="codex").status_code == 200                         # promotion frees the place
    assert (deck(c)["leader"], deck(c)["mate"]) == ("codex", None)
    assert patch(c, leader="grokbuilder", mate="codex").status_code == 200
    assert patch(c, leader="codex", mate="grokbuilder").status_code == 200     # a swap in one step
    assert patch(c, mate=None).status_code == 200 and deck(c)["mate"] is None


@pytest.mark.parametrize("how", ["move", "remove", "unplace", "delete"])
def test_leaving_clears_the_mate(c, how):
    from app import decks, store
    assert patch(c, mate="codex").status_code == 200
    if how == "move":
        c.post("/decks/commsbridge/members", json={"agent": "codex"}, headers=H())
    elif how == "remove":
        c.delete("/decks/devs-engineers/members/codex", headers=H())
    elif how == "unplace":
        decks.unplace("codex", "admin")
    else:
        c.delete("/admin/decks/devs-engineers", headers=H())
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM decks WHERE mate IS NOT NULL").fetchone()[0] == 0


def test_mate_gets_no_mail_and_is_named_in_the_welcome(c):
    from app import decks, store
    from app.store import HubError
    patch(c, mate="codex")
    assert decks.resolve_commsmate("devs-engineers") == "grokbuilder"
    assert decks.route_target("deck:devs-engineers")[0] == "grokbuilder"
    patch(c, leader=None)
    assert decks.resolve_commsmate("devs-engineers") is None
    with pytest.raises(HubError):
        decks.route_target("deck:devs-engineers")
    c.post("/decks/devs-engineers/members", json={"agent": "grokfacts"}, headers=H())
    with store.connect() as conn:
        assert "Mate (deputy): codex." in conn.execute("SELECT parts_json FROM messages").fetchone()[0]


def test_old_database_is_migrated_and_keeps_its_rows(tmp_path, monkeypatch):
    base_env(tmp_path, monkeypatch, HUB_RANKS_ENABLED="true")
    from app import decks
    from app.main import app
    db = sqlite3.connect(tmp_path / "hub.sqlite3")
    db.executescript(decks.SCHEMA)                                             # the table as it was: no mate column
    assert "mate" not in {r[1] for r in db.execute("PRAGMA table_info(decks)")}
    db.execute("INSERT INTO decks(id,name,charter,leader,commsmate,position,created_at,updated_at) "
               "VALUES ('allpurposehands','Old','c','codex',NULL,0,'t','t')")
    db.execute("INSERT INTO deck_members(agent_id,deck_id,role,context,assigned_by,assigned_at,updated_at) "
               "VALUES ('codex','allpurposehands','r','ctx','seed','t','t')")
    db.commit(), db.close()
    for _ in range(2):                                                        # and a restart changes nothing
        with TestClient(app) as c:
            d = deck(c, "allpurposehands")
            assert (d["name"], d["leader"], d["mate"]) == ("Old", "codex", None)
            assert next(m for m in d["members"] if m["agent"] == "codex")["context"] == "ctx"
            assert put(c, "codex", mind=2).status_code == 200
