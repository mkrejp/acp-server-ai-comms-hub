"""Export and import of the fleet's layout as one JSON document (``fleet.config/1``): decks, queue rules, placement, officers.

Never contains keys, tokens, webhook addresses or tasks. Import is careful by design:
it first returns the list of changes and their ``plan`` hash, and applies them only when that hash is sent back;
it never registers an agent, makes a key, deletes a deck or removes a member; what the file leaves out stays as it is;
and placing agents queues no welcome task. The import itself hands nothing out and wakes nobody; from the next tick on
each queue goes on by its new rules.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from . import deck_queue, decks, store
from .store import HubError

SCHEMA = "fleet.config/1"
SCHEMAS = ("order", "batch", "queue", "config")
DECK_KEYS = {"id", "name", "charter", "leader", "commsmate", "mate", "queue", "members"}


def schema(name: str) -> dict:
    if name not in SCHEMAS:
        raise HubError("NOT_FOUND", "Schemas: " + ", ".join(SCHEMAS), 404)
    return json.loads((Path(__file__).parent / "schemas" / f"{name}.json").read_text(encoding="utf-8"))


def export() -> dict:
    with store.connect() as conn:
        out = []
        for d in conn.execute("SELECT * FROM decks ORDER BY position, name").fetchall():
            out.append({
                "id": d["id"], "name": d["name"], "charter": d["charter"],
                "leader": d["leader"], "commsmate": d["commsmate"], "mate": d["mate"],
                "queue": deck_queue.policy_of(conn, d["id"]),
                "members": [{"agent": m["agent_id"], "role": m["role"], "context": m["context"]} for m in conn.execute(
                    "SELECT * FROM deck_members WHERE deck_id=? ORDER BY agent_id", (d["id"],))]})
        agents = [{"id": r["id"], "displayName": r["display_name"], "kind": r["kind"]}
                  for r in conn.execute("SELECT id, display_name, kind FROM agents ORDER BY id")]
    return {"schema": SCHEMA, "exportedAt": store.now(), "officers": decks.officers(), "decks": out, "agents": agents}


def _bad(text: str) -> HubError:
    return HubError("INVALID_PARAMS", text)


def _read(config: Any) -> dict:
    """Shape and texts, checked before anything is compared or written."""
    if not isinstance(config, dict) or config.get("schema") != SCHEMA or \
            set(config) - {"schema", "exportedAt", "officers", "decks", "agents"}:
        raise _bad(f"config must be a {SCHEMA} document")
    rows = config.get("decks")
    if not isinstance(rows, list) or len(rows) > 100:
        raise _bad("decks must be a list of at most 100")
    ids, placed = set(), {}
    for d in rows:
        if not isinstance(d, dict) or set(d) - DECK_KEYS:
            raise _bad("A deck takes: " + ", ".join(sorted(DECK_KEYS)))
        deck = decks._agent_id(d.get("id"))
        decks._text(d.get("name"), f"{deck}: name", decks.MAX_NAME, required=True)
        if deck in ids:
            raise _bad(f"{deck} is there twice")
        ids.add(deck)
        decks._no_secret(decks._text(d.get("charter"), f"{deck}: charter", decks.MAX_CHARTER, multiline=True), f"{deck}: charter")
        members = d.get("members", [])
        if not isinstance(members, list):
            raise _bad(f"{deck}: members must be a list")
        for m in members:
            if not isinstance(m, dict) or set(m) - {"agent", "role", "context"}:
                raise _bad(f"{deck}: a member takes agent, role and context")
            agent = decks._agent_id(m.get("agent"))
            if agent in placed:
                raise _bad(f"{agent} is placed twice: {placed[agent]} and {deck}")
            placed[agent] = deck
            decks._text(m.get("role"), f"{agent}: role", decks.MAX_ROLE)
            decks._no_secret(decks._text(m.get("context"), f"{agent}: context", decks.MAX_CONTEXT, multiline=True), f"{agent}: context")
        if not isinstance(d.get("queue", {}), dict):
            raise _bad(f"{deck}: queue must be an object")
    officers = config.get("officers")
    if officers is not None and (not isinstance(officers, list) or len(officers) > 20):
        raise _bad("officers must be a list of at most 20 agent ids")
    return config


def _plan(config: dict) -> tuple[list[dict], list[str]]:
    """(changes in the order they are applied, remarks). Reads only."""
    from . import ranks
    slots = [s for s in decks.SLOTS if s != "mate" or ranks.enabled()]
    changes, notes = [], []
    with store.connect() as conn:
        known = {r["id"] for r in conn.execute("SELECT id FROM agents")}
        have = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM decks")}
        at = {r["agent_id"]: dict(r) for r in conn.execute("SELECT * FROM deck_members")}
        after = {a: m["deck_id"] for a, m in at.items()}
        for d in config["decks"]:
            if d["id"] not in have:
                if decks.slug(d["name"]) != d["id"]:
                    raise _bad(f"New deck {d['id']}: its id must be '{decks.slug(d['name'])}', made from the name")
                if any(x["name"].lower() == d["name"].lower() for x in have.values()):
                    raise _bad(f"A deck named {d['name']} already exists under another id")
                changes.append({"do": "create deck", "deck": d["id"], "name": d["name"], "charter": d.get("charter") or ""})
        for d in config["decks"]:
            for m in d.get("members", []):
                agent = m["agent"].lower()
                if agent not in known:
                    notes.append(f"{agent} is not registered here: skipped")
                    continue
                old = at.get(agent)
                want = {k: m[k].strip() for k in ("role", "context") if isinstance(m.get(k), str)}
                if not old or old["deck_id"] != d["id"]:
                    changes.append({"do": "place", "agent": agent, "deck": d["id"], "from": old["deck_id"] if old else None, **want})
                elif any(old[k] != v for k, v in want.items()):
                    changes.append({"do": "brief", "agent": agent, "deck": d["id"], **want})
                after[agent] = d["id"]
        for d in config["decks"]:
            old = have.get(d["id"], {"name": d["name"], "charter": d.get("charter") or "", "leader": None, "commsmate": None, "mate": None})
            diff = {k: d[k] for k in ("name", "charter") if isinstance(d.get(k), str) and d[k].strip() != old[k]}
            for slot in slots:
                if slot in d and d[slot] != old[slot]:
                    if d[slot] is not None and after.get(decks._agent_id(d[slot])) != d["id"]:
                        notes.append(f"{d['id']}: {d[slot]} cannot be {slot}, not a member here")
                        continue
                    diff[slot] = d[slot]
            if diff:
                changes.append({"do": "update deck", "deck": d["id"], "set": diff, "was": {k: old[k] for k in diff if k != "charter"}})
            if d.get("queue"):
                now = deck_queue.policy_of(conn, d["id"])
                rules = {k: v for k, v in d["queue"].items() if now.get(k, object()) != v}
                if rules:
                    deck_queue.clean(conn, d["id"], rules, members={a for a, dk in after.items() if dk == d["id"]})
                    changes.append({"do": "queue rules", "deck": d["id"], "set": rules, "was": {k: now.get(k) for k in rules}})
        names = {r["name"].lower(): i for i, r in have.items()}
        for d in config["decks"]:
            name = d["name"].strip().lower()
            if names.setdefault(name, d["id"]) != d["id"]:
                raise _bad(f"The name {d['name']} belongs to deck {names[name]}; rename that one first, in an import of its own")
        listed = {d["id"] for d in config["decks"]}
        notes += [f"{i} is not in the file: left as it is" for i in have if i not in listed]
    if config.get("officers") is not None:
        want = sorted({decks._agent_id(a) for a in config["officers"]})
        gone = [a for a in want if a not in known]
        notes += [f"officer {a} is not registered here: skipped" for a in gone]
        want = [a for a in want if a in known]
        if want != decks.officers():
            changes.append({"do": "officers", "set": want, "was": decks.officers()})
    return changes, notes


def load(data: Any, actor: str) -> dict:
    """Preview, or with the preview's ``plan`` hash the import itself."""
    if not isinstance(data, dict) or set(data) - {"config", "plan"}:
        raise _bad("Provide config, and plan to apply it")
    config = _read(data.get("config"))
    if data.get("plan") is None:
        return _load(config, None, actor)
    with store.joined():  # nobody changes the fleet between the check and the last write; all of it or nothing
        return _load(config, data["plan"], actor)


def _load(config: dict, wanted: Any, actor: str) -> dict:
    changes, notes = _plan(config)
    plan = hashlib.sha256(json.dumps(changes, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    out = {"changes": changes, "notes": notes, "plan": plan, "applied": False}
    if wanted is None:
        return out
    if wanted != plan:
        raise HubError("CONFLICT", "The fleet changed since the preview; look at the new preview first", 409)
    for x in changes:
        if x["do"] == "create deck":
            decks.create_deck(x["name"], x["charter"], actor)
        elif x["do"] in ("place", "brief"):
            decks.assign(x["deck"], x["agent"], x.get("role"), x.get("context"), actor, welcome=False)
        elif x["do"] == "update deck":
            decks.update_deck(x["deck"], x["set"], actor)
        elif x["do"] == "queue rules":
            deck_queue.write_policy(x["deck"], x["set"], actor)
        else:
            decks.set_officers(x["set"], actor)
    return {**out, "applied": True}
