"""Export and import of decks, queue rules and placement as JSON."""

import json

import pytest
from test_deck_queue import ADMIN, D, H, c, env, keys, queue, rules  # noqa: F401  (fixtures)


def export(c):
    r = c.get("/admin/fleet/export", headers=H())
    assert r.status_code == 200, r.text
    return r.json()


def load(c, config, plan=None):
    return c.post("/admin/fleet/import", headers=H(), json={"config": config, **({"plan": plan} if plan else {})})


def test_an_export_comes_back_without_changes_and_holds_no_keys(c, keys):  # noqa: F811
    rules(c, mode="spread", workers=["claude-dev"], routes={"review": "grokrepos"})
    out = export(c)
    r = load(c, json.loads(json.dumps(out))).json()
    assert r["changes"] == [] and r["applied"] is False
    text = json.dumps(out)
    assert ADMIN not in text and not any(k in text for k in keys.values())


def test_preview_then_apply_and_the_result_matches_the_file(c, keys):  # noqa: F811
    conf = export(c)
    dev = next(d for d in conf["decks"] if d["id"] == D)
    dev.update(commsmate="claude-dev", queue={**dev["queue"], "mode": "spread", "workers": ["claude-dev", "outsider"]})
    dev["members"].append({"agent": "outsider", "role": "helper", "context": ""})
    conf["decks"].append({"id": "night-watch", "name": "Night Watch", "leader": "grokrepos", "queue": {"hours": "22:00-06:00"},
                          "members": [{"agent": "grokrepos"}, {"agent": "ghost"}]})
    dev["members"] = [m for m in dev["members"] if m["agent"] != "grokrepos"]
    conf["officers"] = ["grokkapitan"]
    r = load(c, conf).json()
    assert [x["do"] for x in r["changes"]] == ["create deck", "place", "place", "update deck", "queue rules", "update deck", "queue rules", "officers"]
    assert any("ghost" in n for n in r["notes"]) and r["applied"] is False
    assert "night-watch" not in [d["id"] for d in export(c)["decks"]]                       # a preview writes nothing
    assert load(c, conf, "0" * 64).status_code == 409
    done = load(c, conf, r["plan"])
    assert done.status_code == 200 and done.json()["applied"] is True
    assert load(c, conf).json()["changes"] == []
    q = queue(c, deck="night-watch")
    assert q["policy"]["hours"] == "22:00-06:00" and q["policy"]["maxPerAgent"] == 3
    assert c.get("/mailbox", headers=H(keys["grokrepos"])).json()["inbox"] == []             # nobody is woken


def test_a_stale_preview_is_refused(c, keys):  # noqa: F811
    conf = export(c)
    next(d for d in conf["decks"] if d["id"] == D)["queue"]["maxPerAgent"] = 7
    plan = load(c, conf).json()["plan"]
    rules(c, maxPerAgent=5)
    assert load(c, conf, plan).status_code == 409


def test_what_the_file_leaves_out_stays(c, keys):  # noqa: F811
    before = export(c)
    r = load(c, {"schema": "fleet.config/1", "decks": []}).json()
    assert r["changes"] == [] and len(r["notes"]) == len(before["decks"])


@pytest.mark.parametrize("bad", [
    {}, {"schema": "x", "decks": []}, {"schema": "fleet.config/1"}, {"schema": "fleet.config/1", "decks": [{"id": "a"}]},
    {"schema": "fleet.config/1", "decks": [{"id": "other", "name": "New One"}]},
    {"schema": "fleet.config/1", "decks": [{"id": D, "name": "D", "keys": []}]},
    {"schema": "fleet.config/1", "decks": [{"id": D, "name": "D", "queue": {"mode": "x"}}]},
    {"schema": "fleet.config/1", "decks": [{"id": D, "name": "D", "queue": {"workers": ["outsider"]}}]},
    {"schema": "fleet.config/1", "decks": [{"id": D, "name": "D", "members": [{"agent": "a"}, {"agent": "a"}]}]},
    {"schema": "fleet.config/1", "decks": [{"id": D, "name": "D", "members": [{"agent": "a", "context": "password: hunter2hunter2"}]}]}])
def test_bad_files_are_refused(c, keys, bad):  # noqa: F811
    assert load(c, bad).status_code == 400


def test_only_marek_and_public_schemas(c, keys):  # noqa: F811
    assert c.get("/admin/fleet/export", headers=H(keys["grokkapitan"])).status_code == 403
    assert c.post("/admin/fleet/import", json={}, headers=H(keys["grokkapitan"])).status_code == 403
    for name in ("order", "batch", "queue", "config"):
        assert c.get(f"/schemas/{name}").json()["$id"] == f"fleet.{name}/1"
    assert c.get("/schemas/../main").status_code == 404 and c.get("/schemas/x").status_code == 404


def test_schemas_agree_with_the_code(c, keys):  # noqa: F811
    from app import deck_queue as q, fleet_config
    jsonschema = pytest.importorskip("jsonschema")
    s = fleet_config.schema("queue")["properties"]
    assert set(s) == set(q.DEFAULTS) and s["mode"]["enum"] == list(q.MODES)
    assert all((s[k]["minimum"], s[k]["maximum"], s[k]["default"]) == (*q.RANGES[k], q.DEFAULTS[k]) for k in q.RANGES)
    jsonschema.validate(export(c), fleet_config.schema("config"))
    jsonschema.validate({"title": "T", "items": ["a", {"text": "b", "files": ["hold:" + "0" * 64]}]}, fleet_config.schema("batch"))


def test_a_taken_name_is_refused_in_the_preview(c, keys):  # noqa: F811
    conf = export(c)
    a, b = conf["decks"][0], conf["decks"][1]
    a["name"] = b["name"].upper()
    b["name"] = "Something Else"
    assert load(c, conf).status_code == 400


def test_an_import_that_fails_half_way_changes_nothing(c, env, keys):  # noqa: F811
    from app import decks
    from app.store import HubError
    conf = export(c)
    conf["decks"].append({"id": "night-watch", "name": "Night Watch", "members": [{"agent": "outsider"}]})
    conf["officers"] = ["grokkapitan"]
    plan = load(c, conf).json()["plan"]

    def boom(*_):
        raise HubError("CONFLICT", "boom", 409)
    env.setattr(decks, "set_officers", boom)
    before = {k: v for k, v in export(c).items() if k != "exportedAt"}
    assert load(c, conf, plan).status_code == 409
    assert {k: v for k, v in export(c).items() if k != "exportedAt"} == before


def test_an_import_hands_nothing_out_by_itself(c, env, keys):  # noqa: F811
    from test_deck_queue import bulk
    rules(c, mode="hold")
    bulk(c, 2)
    conf = export(c)
    next(d for d in conf["decks"] if d["id"] == D)["queue"]["mode"] = "spread"
    assert load(c, conf, load(c, conf).json()["plan"]).status_code == 200
    from app import store
    with store.connect() as conn:
        assert {r[0] for r in conn.execute("SELECT to_agent FROM tasks WHERE skill IS NULL OR skill!='deck-welcome'")} >= {f"deck:{D}"}
