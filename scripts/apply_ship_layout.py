#!/usr/bin/env python3
"""Bring the hub's decks in line with docs/ship-layout.json. Prints the plan; writes only with --apply.

    HUB_BASE_URL=https://... HUB_ADMIN_KEY=... python3 scripts/apply_ship_layout.py [--apply [--delete-empty]]
    ... python3 scripts/apply_ship_layout.py --restore ship-layout-before-<time>.json [--apply]

Standard library only. The address and the admin key come from the environment and the key is never printed.
Before the first write the current decks and service records are saved to a file (it contains the briefings: keep it
private). See docs/ranks.md for what --restore brings back and what it cannot.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DEFAULT_LAYOUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "ship-layout.json")
DEFAULT_DECK = "allpurposehands"


class Stop(Exception):
    """A problem to show without a traceback."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # the key must not follow a redirect to another host
        return None


class Hub:
    def __init__(self, base: str, key: str):
        url = urllib.parse.urlsplit(base)
        local = url.hostname in ("localhost", "127.0.0.1", "::1")
        if not url.hostname or url.username or not (url.scheme == "https" or (local and url.scheme == "http")):
            raise Stop("HUB_BASE_URL must be an https address without credentials")
        if not key:
            raise Stop("HUB_ADMIN_KEY is not set")
        self.base, self._key = base.rstrip("/"), key
        self._open = urllib.request.build_opener(_NoRedirect).open

    def call(self, method: str, path: str, body: dict | None = None, *, missing_ok: bool = False) -> dict | None:
        req = urllib.request.Request(
            self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                     "User-Agent": "acp-hub-ship-layout/1"})
        try:
            with self._open(req, timeout=30) as res:
                return json.loads(res.read())
        except urllib.error.HTTPError as e:
            if e.code == 404 and missing_ok:
                return None
            try:
                message = json.loads(e.read())["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = "no details"
            raise Stop(f"{method} {path}: HTTP {e.code}, {message}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Stop(f"{method} {path}: {type(e).__name__}") from None

    def state(self) -> dict:
        """Decks with briefings, registered ids, and the muster list (None while HUB_RANKS_ENABLED is off)."""
        return {"decks": self.call("GET", "/admin/decks")["decks"],
                "agents": sorted(a["id"] for a in self.call("GET", "/agents")["agents"]),
                "ranks": self.call("GET", "/ranks", missing_ok=True)}


def read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data["decks"], list):
            raise ValueError
        return data
    except (OSError, ValueError, KeyError):
        raise Stop(f"{path} is missing or is not a layout or snapshot file") from None


def layout_target(data: dict) -> dict:
    seen: dict[str, str] = {}
    for deck in data["decks"]:
        for agent in deck["members"]:
            if agent in seen:
                raise Stop(f"{agent} is listed in both {seen[agent]} and {deck['id']}")
            seen[agent] = deck["id"]
        for slot in ("leader", "mate"):
            if deck[slot] and deck[slot] not in deck["members"]:
                raise Stop(f"{slot} {deck[slot]} is not a member of {deck['id']}")
    return {"decks": data["decks"], "retire": data.get("retire", []), "service": data.get("service", {}),
            "texts": {}, "unplaced": [], "exact": False}


def snapshot_target(data: dict) -> dict:
    """The before-state as a target: names, charters, placements and slots. Service records are not part of it."""
    if data.get("kind") != "ship-layout-snapshot":
        raise Stop("--restore needs a snapshot file written by this script")
    decks, texts, unplaced = [], {}, []
    for d in data["decks"]:
        placed = [m for m in d["members"] if m["placed"]]
        unplaced += [m["agent"] for m in d["members"] if not m["placed"]]
        texts.update({m["agent"]: (m["role"], m["context"]) for m in placed})
        decks.append({"id": d["id"], "name": d["name"], "charter": d["charter"], "leader": d["leader"],
                      "commsmate": d["commsmate"], **({"mate": d["mate"]} if "mate" in d else {}),
                      "members": [m["agent"] for m in placed]})
    return {"decks": decks, "retire": [], "service": {}, "texts": texts, "unplaced": unplaced, "exact": True}


def build_plan(live: dict, target: dict, *, delete_empty: bool = False, welcome: bool = False) -> tuple[list[dict], list[str]]:
    """The writes in order, and the remarks. Pure: the effect of earlier steps on the slots is simulated."""
    ops: list[dict] = []
    notes: list[str] = []
    ranks_on = live["ranks"] is not None
    decks = {d["id"]: {**d, "mate": d.get("mate")} for d in live["decks"]}
    people = {m["agent"]: m for d in live["decks"] for m in d["members"]}
    where = {m["agent"]: d["id"] for d in live["decks"] for m in d["members"] if m["placed"]}
    registered = set(live["agents"])  # a deck can also hold ids that never registered: those cannot be moved

    def op(text: str, method: str, path: str, body: dict | None = None, **extra) -> None:
        ops.append({"text": text, "method": method, "path": path, "body": body, **extra})

    def quote(value: str) -> str:
        return urllib.parse.quote(value, safe="")

    wanted = {a: d["id"] for d in target["decks"] for a in d["members"]}
    for agent in sorted(set(wanted) - registered):
        notes.append(f"not on the hub, skipped: {agent} (meant for {wanted[agent]})")
    for agent in sorted(registered - set(wanted) - set(target["unplaced"])):
        notes.append(f"not in the file, left alone: {agent} (in {where.get(agent, 'intake, awaiting placement')})")
    for did in sorted(set(decks) - {d["id"] for d in target["decks"]} - set(target["retire"])):
        notes.append(f"deck not in the file, left alone: {did}")

    # 1. new decks. The id is the slug of the first name, so a deck is created under its id and renamed if needed.
    for d in target["decks"]:
        if d["id"] not in decks:
            first = d["name"] if _slug(d["name"]) == d["id"] else d["id"]
            op(f"create deck {d['id']} \"{first}\"", "POST", "/admin/decks", {"name": first, "charter": d["charter"]},
               expect_id=d["id"])
            decks[d["id"]] = {"id": d["id"], "name": first, "charter": d["charter"], "leader": None, "mate": None,
                              "commsmate": None, "members": [], "openTaskCount": 0}
    # 2. names and charters
    for d in target["decks"]:
        cur, body = decks[d["id"]], {}
        if cur["name"] != d["name"]:
            body["name"] = d["name"]
        if cur["charter"] != d["charter"]:
            if target["exact"] or not cur["charter"]:
                body["charter"] = d["charter"]
            else:
                notes.append(f"deck {d['id']} already has another charter, kept")
        if body:
            text = [f"rename \"{cur['name']}\" to \"{d['name']}\""] if "name" in body else []
            op(f"deck {d['id']}: " + ", ".join(text + (["set charter"] if "charter" in body else [])),
               "PATCH", f"/admin/decks/{quote(d['id'])}", body)
    # 3. placements. A move without role and context would clear them, so the existing text always travels along.
    for d in target["decks"]:
        for agent in d["members"]:
            if agent not in registered or where.get(agent) == d["id"]:
                continue
            old, me = where.get(agent), people.get(agent, {})
            role, context = ((me.get("role", ""), me.get("context", "")) if old
                             else target["texts"].get(agent, ("", "")))
            op(f"move {agent}: {old or 'intake'} -> {d['id']}" + (" (briefing kept)" if role or context else ""),
               "POST", f"/decks/{quote(d['id'])}/members", {"agent": agent, "role": role, "context": context, "welcome": welcome})
            for slot in ("leader", "mate", "commsmate"):
                if old and decks[old][slot] == agent:
                    decks[old][slot] = None
                    if slot == "commsmate":
                        notes.append(f"{agent} stops being commsmate of {old}: its mail goes to the leader")
            where[agent] = d["id"]
    for agent in target["unplaced"]:
        if agent in where and where[agent] != DEFAULT_DECK:
            op(f"return {agent} to intake", "DELETE", f"/decks/{quote(where[agent])}/members/{quote(agent)}")
            for slot in ("leader", "mate", "commsmate"):
                if decks[where[agent]][slot] == agent:
                    decks[where[agent]][slot] = None
            del where[agent]
        elif agent in where:
            notes.append(f"{agent} was awaiting placement and stays placed in {DEFAULT_DECK}")
    # 4. leader, mate (and commsmate when restoring)
    for d in target["decks"]:
        cur, want = decks[d["id"]], {}
        for slot in ("leader", "mate", "commsmate"):
            if slot not in d:
                continue
            if slot == "mate" and not ranks_on:
                if d[slot]:
                    notes.append(f"mate {d[slot]} of {d['id']} skipped: HUB_RANKS_ENABLED is off")
                continue
            if d[slot] and where.get(d[slot]) != d["id"]:
                notes.append(f"{slot} of {d['id']} unchanged: {d[slot]} is not on the hub")
                continue
            want[slot] = d[slot]
        final = {s: want.get(s, cur[s]) for s in ("leader", "mate")}
        if final["mate"] and final["mate"] == final["leader"]:
            notes.append(f"mate of {d['id']} would be its leader {final['leader']}: slots left alone")
            continue
        changed = [s for s in want if want[s] != cur[s]]
        if changed:
            # leader and mate travel together, so swapping them is one valid step
            op(f"deck {d['id']}: " + ", ".join(f"{s} {cur[s] or 'none'} -> {want[s] or 'none'}" for s in changed),
               "PATCH", f"/admin/decks/{quote(d['id'])}", want)
            cur.update(want)
        if not cur["leader"] and not cur["commsmate"]:
            notes.append(f"deck {d['id']} has no leader and no commsmate: mail to deck:{d['id']} is refused")
    # 5. service records. Nobody gets a rank without an examined mind level.
    muster = {m["agent"]: m["service"] or {} for m in live["ranks"]["muster"]} if ranks_on else {}
    labels = {r["id"]: r["label"] for r in live["ranks"]["ranks"]} if ranks_on else {}
    if target["service"] and not ranks_on:
        notes.append("service records skipped: HUB_RANKS_ENABLED is off")
    for agent, want in target["service"].items() if ranks_on else ():
        if agent not in registered:
            continue
        cur, body = muster.get(agent, {}), {}
        rank, acting = want.get("rank"), bool(want.get("acting"))
        title = f"{labels.get(rank, rank)}{' (acting)' if acting else ''}"
        if rank and want.get("mind") is None:
            if cur.get("rank") != rank:
                notes.append(f"{agent}: {title}, awaiting examination" + (
                    f" (now rated {cur['rank']}, kept)" if cur.get("rank") else ""))
        elif rank and (cur.get("rank"), cur.get("acting"), cur.get("mind")) != (rank, acting, want["mind"]):
            body.update(rank=rank, acting=acting, mind=want["mind"])
        if want.get("purpose") and cur.get("purpose", "") != want["purpose"]:
            body["purpose"] = want["purpose"]
        if body:
            text = [f"rate {title}, mind {want['mind']} (was {cur.get('rank') or 'unrated'})"] if "rank" in body else []
            op(f"{agent}: " + ", ".join(text + (["set purpose"] if "purpose" in body else [])),
               "PUT", f"/admin/agents/{quote(agent)}/service", body)
    # 6. old decks
    for did in target["retire"]:
        if did not in decks:
            continue
        left = sorted(a for a, at in where.items() if at == did)
        tasks = decks[did]["openTaskCount"]
        if did == DEFAULT_DECK or left or tasks:
            notes.append(f"old deck {did} stays: " + (", ".join(left) if left else f"{tasks} open task(s)"
                                                      if tasks else "it is the default deck"))
        elif delete_empty:
            op(f"delete empty deck {did}", "DELETE", f"/admin/decks/{quote(did)}", check_empty=did)
        else:
            notes.append(f"old deck {did} is or will be empty: add --delete-empty to delete it")
    return ops, notes


def _slug(name: str) -> str:
    return "-".join("".join(c if c.isascii() and c.isalnum() else " " for c in name.lower()).split())


def save_snapshot(live: dict, path: str) -> None:
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump({"kind": "ship-layout-snapshot", "savedAt": datetime.now(timezone.utc).isoformat(), **live}, f,
                      ensure_ascii=False, indent=1)
    except OSError as e:
        raise Stop(f"cannot write the snapshot {path}: {e.strerror}; nothing was changed") from None


def run(hub: Hub, ops: list[dict]) -> None:
    for n, op in enumerate(ops, 1):
        if op.get("check_empty"):  # look again right before: the hub would move members, not refuse
            now = next((d for d in hub.state()["decks"] if d["id"] == op["check_empty"]), None)
            if now is None or now["members"] or now["openTaskCount"]:
                print(f"  kept    {n}. {op['check_empty']} is gone, or no longer empty")
                continue
        try:
            out = hub.call(op["method"], op["path"], op["body"])
            if op.get("expect_id") and out["id"] != op["expect_id"]:
                raise Stop(f"the hub gave the new deck the id {out['id']} instead of {op['expect_id']}")
        except Stop as e:
            raise Stop(f"step {n} of {len(ops)} failed ({op['text']}): {e}. "
                       f"{n - 1} step(s) done; run again to continue, or --restore the snapshot") from None
        print(f"  done    {n}. {op['text']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Apply the ship layout to the hub (dry run unless --apply).")
    ap.add_argument("--layout", default=DEFAULT_LAYOUT, help="layout file (default docs/ship-layout.json)")
    ap.add_argument("--apply", action="store_true", help="write the changes")
    ap.add_argument("--delete-empty", action="store_true", help="also delete the old decks that are empty")
    ap.add_argument("--welcome", action="store_true", help="queue a welcome task per move (this can wake agents)")
    ap.add_argument("--snapshot", help="where to save the before-state (default ship-layout-before-<time>.json)")
    ap.add_argument("--restore", metavar="SNAPSHOT", help="go back to a saved before-state instead")
    args = ap.parse_args(argv)
    try:
        if args.restore and args.delete_empty:
            raise Stop("--delete-empty cannot be combined with --restore")
        target = snapshot_target(read_json(args.restore)) if args.restore else layout_target(read_json(args.layout))
        hub = Hub(os.environ.get("HUB_BASE_URL", "").strip(), os.environ.get("HUB_ADMIN_KEY", "").strip())
        live = hub.state()
        ops, notes = build_plan(live, target, delete_empty=args.delete_empty, welcome=args.welcome)
        for note in notes:
            print(f"  note    {note}")
        if not ops:
            print("Nothing to change.")
            return 0
        print(f"Plan, {len(ops)} change(s):")
        for n, op in enumerate(ops, 1):
            print(f"  {'plan':7} {n}. {op['text']}")
        if not args.apply:
            print("Dry run: nothing was written. Add --apply to write.")
            return 0
        path = args.snapshot or datetime.now(timezone.utc).strftime("ship-layout-before-%Y%m%dT%H%M%S%fZ.json")
        save_snapshot(live, path)
        print(f"Before-state saved to {path} (contains briefings: keep it private).")
        run(hub, ops)
        print("Done.")
        return 0
    except Stop as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
