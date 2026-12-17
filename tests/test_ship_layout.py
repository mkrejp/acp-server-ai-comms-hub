"""scripts/apply_ship_layout.py against a real local server."""

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parent.parent
SCRIPT, LAYOUT = ROOT / "scripts" / "apply_ship_layout.py", ROOT / "docs" / "ship-layout.json"
ADMIN = "test-admin-key-0123456789-abcdefghijkl"
OLD = ("adminbillingdeck", "novitaworkersdeck", "openrouterworkersdeck", "specialistagents-deck")

spec = importlib.util.spec_from_file_location("apply_ship_layout", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def layout():
    return json.loads(LAYOUT.read_text(encoding="utf-8"))


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    """The seeded hub with every agent of the layout registered, plus one the layout does not know."""
    agents = [a for d in layout()["decks"] for a in d["members"] if a != "grokobec"] + ["stranger"]
    for k, v in {"HUB_DB_PATH": str(tmp_path / "hub.sqlite3"), "HUB_ADMIN_KEY": ADMIN, "HUB_DECKS_ENABLED": "true",
                 "HUB_RANKS_ENABLED": "true", "HUB_KNOWN_AGENTS": " ".join(agents),
                 "PUBLIC_BASE_URL": "https://hub.example"}.items():
        monkeypatch.setenv(k, v)
    from app.main import app
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    from app import decks
    office = decks.create_deck("AI Resources Mgmt", "", "admin")["id"]
    assert office == "ai-resources-mgmt"
    decks.assign(office, "grokboarding", None, None, "admin")
    decks.assign("specialistagents-deck", "groksecese", "Secese pilot", "Line one.\nLine two.", "admin")
    decks.assign("allpurposehands", "groktester", "Tester", "Test brief.", "admin")
    decks.update_deck("commsbridge", {"charter": "Marek's own rules.", "commsmate": "gptagent"}, "admin")
    yield f"http://127.0.0.1:{port}", tmp_path
    server.should_exit = True
    thread.join(10)


def run(hub, *args, key=ADMIN, code=0):
    url, cwd = hub
    env = {**os.environ, "HUB_BASE_URL": url, "HUB_ADMIN_KEY": key, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
    p = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    out = p.stdout + p.stderr
    assert p.returncode == code, out
    assert ADMIN not in out and "Line one" not in out and "Traceback" not in out
    return out


def state():
    """Decks without the fields a write always changes."""
    from app import decks
    view = decks.admin_view()
    return {d["id"]: {"name": d["name"], "charter": d["charter"], "leader": d["leader"], "mate": d["mate"],
                      "commsmate": d["commsmate"],
                      "members": {m["agent"]: (m["role"], m.get("context"), m["placed"]) for m in d["members"]}}
            for d in view["decks"]}


def version():
    from app import decks
    return decks.admin_view()["version"]


def snapshots(hub):
    return sorted(hub[1].glob("ship-layout-before-*.json"))


def test_the_layout_file_is_consistent():
    from app import decks, ranks
    data = layout()
    members = [a for d in data["decks"] for a in d["members"]]
    assert set(data["service"]) == set(members) and len(members) == len(set(members)) == 41
    for d in data["decks"]:
        assert d["charter"] and len(d["charter"]) < 200
        for slot in ("leader", "mate"):
            assert d[slot] is None or d[slot] in d["members"]
    for agent, s in data["service"].items():
        assert s["mind"] is None, f"{agent}: nobody has been examined yet"
        assert s["rank"] is None or s["rank"] in ranks.RANKS
        assert s["purpose"] is None or ranks.check({"purpose": s["purpose"]})
    for did in data["retire"]:
        assert did in {decks.slug(n) for n, _, _ in decks.SEED_LAYOUT}


def test_dry_run_writes_nothing(hub):
    before, v = state(), version()
    out = run(hub)
    assert "Dry run" in out and "move groksecese: specialistagents-deck -> librarycrewdeck (briefing kept)" in out
    assert "awaiting examination" in out and "not on the hub, skipped: grokobec" in out
    assert "not in the file, left alone: stranger" in out
    assert state() == before and version() == v and snapshots(hub) == []


def test_apply_then_again_is_a_no_op_and_restore_goes_back(hub):
    from app import decks, ranks, store

    def welcomes():
        with store.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM tasks WHERE skill='deck-assignment'").fetchone()[0]
    before, waiting = state(), welcomes()
    out = run(hub, "--apply")
    assert "Done." in out
    assert welcomes() == waiting                                                # nobody gets a task that could wake them
    now = state()
    for d in layout()["decks"]:
        cur = now[d["id"]]
        assert (cur["name"], cur["leader"], cur["mate"]) == (d["name"], d["leader"], d["mate"])
        assert set(d["members"]) - {"grokobec"} <= set(cur["members"])
    assert now["librarycrewdeck"]["members"]["groksecese"] == ("Secese pilot", "Line one.\nLine two.", True)
    assert now["sick-bay"]["members"]["groktester"] == ("Tester", "Test brief.", True)
    assert now["sick-bay"]["members"]["grokcontent"] == ("", "", True)
    assert now["commsbridge"]["charter"] == "Marek's own rules." and now["magazine"]["charter"]
    assert set(OLD) <= set(now)                                                 # kept without --delete-empty
    assert now["allpurposehands"]["members"]["stranger"][2] is False
    with store.connect() as conn:
        views = ranks.views(conn)
    assert all(v["rank"] is None and v["mind"] is None for v in views.values())  # nobody rated without an examination
    assert views["grokragloader"]["purpose"]

    v, files = version(), snapshots(hub)
    assert len(files) == 1 and files[0].stat().st_mode & 0o077 == 0
    assert "Nothing to change." in run(hub, "--apply")
    assert version() == v and snapshots(hub) == files

    out = run(hub, "--apply", "--delete-empty")
    assert "old deck specialistagents-deck stays: grokobec" in out               # still has a member
    assert {d for d in OLD if d in state()} == {"specialistagents-deck"}

    decks.assign("librarycrewdeck", "groksecese", "Secese pilot", "Edited since.", "admin")
    assert "Dry run" in run(hub, "--restore", str(files[0])) and "sick-bay" in state()
    run(hub, "--apply", "--restore", str(files[0]))
    after = state()
    assert set(after) == set(before) | {"sick-bay", "magazine"}
    assert after["specialistagents-deck"]["members"]["groksecese"][1] == "Edited since."
    for did, old in before.items():
        assert {k: after[did][k] for k in ("name", "charter", "leader", "mate", "commsmate")} == \
               {k: old[k] for k in ("name", "charter", "leader", "mate", "commsmate")}
        if did != "allpurposehands":
            assert set(after[did]["members"]) == set(old["members"])
    # Agents that waited in intake and were placed elsewhere wait again; those placed in intake itself stay placed.
    assert after["allpurposehands"]["members"]["claude-dev"][2] is False
    assert "Nothing to change." in run(hub, "--apply", "--restore", str(files[0]))


def test_a_deck_with_open_tasks_is_not_deleted(hub):
    from app import store
    store.create_task("admin", "novitaworker", {"parts": [{"text": "work"}]}, context_id="deck-novitaworkersdeck")
    out = run(hub, "--apply", "--delete-empty")
    assert "old deck novitaworkersdeck stays: 1 open task(s)" in out
    assert "novitaworkersdeck" in state() and "adminbillingdeck" not in state()


def test_a_deck_filled_after_the_plan_is_not_deleted(hub, capsys):
    from app import decks
    decks.assign("ai-resources-mgmt", "grokucetni", None, None, "admin")
    client = script.Hub(hub[0], ADMIN)
    script.run(client, [{"text": "x", "method": "DELETE", "path": "/admin/decks/adminbillingdeck", "body": None,
                         "check_empty": "adminbillingdeck"}])                  # the bookkeeper still serves there
    assert "kept" in capsys.readouterr().out and "adminbillingdeck" in state()


def test_a_filled_in_mind_level_writes_the_rank(hub):
    from app import ranks, store
    data = layout()
    data["service"]["grokucetni"]["mind"] = 3
    data["service"]["grokkapitan"]["mind"] = 3                                # too low for a captain
    path = hub[1] / "examined.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    out = run(hub, "--apply", "--layout", str(path), code=1)
    assert "needs a mind level of at least 4" in out and "run again to continue" in out
    data["service"]["grokkapitan"]["mind"] = 4
    path.write_text(json.dumps(data), encoding="utf-8")
    run(hub, "--apply", "--layout", str(path))
    with store.connect() as conn:
        views = ranks.views(conn)
    assert (views["grokucetni"]["rank"], views["grokucetni"]["acting"]) == ("purser", True)
    assert views["grokkapitan"]["rank"] == "captain"
    assert "Nothing to change." in run(hub, "--apply", "--layout", str(path))


def test_without_ranks_the_decks_still_move(hub, monkeypatch):
    monkeypatch.setenv("HUB_RANKS_ENABLED", "false")
    out = run(hub, "--apply")
    assert "service records skipped" in out and "mate claude-dev of devs-engineers skipped" in out
    assert "Nothing to change." in run(hub, "--apply")
    monkeypatch.setenv("HUB_RANKS_ENABLED", "true")
    assert state()["commsbridge"]["name"] == "Quarterdeck" and state()["commsbridge"]["mate"] is None


def test_bad_configuration_stops_without_the_key(hub, tmp_path):
    assert "Invalid or revoked key" in run(hub, key="another-key-0123456789-abcdefghijklmnop", code=1)
    assert "HUB_ADMIN_KEY is not set" in run(hub, key="", code=1)
    assert "https address" in run(("http://hub.example", tmp_path), code=1)
    assert "not a layout" in run(hub, "--layout", "nope.json", code=1)
    assert "snapshot file" in run(hub, "--restore", str(LAYOUT), code=1)


def test_welcome_tasks_only_on_request_and_only_the_admin_may_skip_them(hub):
    import httpx
    from app import decks, store
    run(hub, "--apply", "--welcome")
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE skill='deck-assignment' AND to_agent='grokcontent'").fetchone()[0] == 1
    url = hub[0] + "/decks/librarycrewdeck/members"
    head = {"Authorization": f"Bearer {ADMIN}"}
    assert httpx.post(url, json={"agent": "grokfoto", "welcome": "no"}, headers=head).status_code == 400
    decks.set_officers(["grokkapitan"], "admin")
    key = store.upsert_agent("grokkapitan", "K", issue_key=True)["key"]
    officer = {"Authorization": f"Bearer {key}"}
    assert httpx.post(url, json={"agent": "grokfoto", "welcome": False}, headers=officer).status_code == 400
    assert httpx.post(url, json={"agent": "grokfoto"}, headers=officer).status_code == 200
