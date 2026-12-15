"""Onboarding checkpoints per agent, computed from data the Hub already records.

Nothing here polls, wakes an agent or writes: it reads the registry, keys, deck placement,
inbox history, pace sightings and pause receipts. What the Hub cannot see (the gateway token
and webhook live in the gateway's environment) is reported as a manual step with variable
*names* only, never values. The one inference: a successful inbox read proves the agent's
gateway identity works.
"""
from __future__ import annotations

import json
import re
import sqlite3

from . import agent_profile, card_wake, decks, dispatch, store

DONE, PENDING, NA, MANUAL, ATTENTION = "done", "pending", "na", "manual", "attention"
CORE = ("registered", "deck", "brief", "inbox", "wake", "contact")  # contact: mate card since 15 Dec 2026
GATEWAY_ID = re.compile(r"[a-z][a-z0-9]{1,47}\Z")
CHECK_IDS = frozenset({"registered", "key", "deck", "welcome", "brief", "inbox", "pace", "pause", "gateway", "webhook",
                       "wake", "contact"})
MANUAL_ITEMS = ("gateway", "webhook")  # what a human can confirm; the Hub cannot see either
# Verification wording: pass / fail / unobservable.
VERDICT = {DONE: "pass", NA: "pass", PENDING: "fail", ATTENTION: "fail", MANUAL: "unobservable"}
NEXT_ACTION = {
    "key": "All Hub keys are revoked: re-register with a key, or treat the agent as retired.",
    "deck": "Place the agent in a deck (Helm Decks, or an officer's deck_assign).",
    "welcome": "Queue the welcome task again: POST /admin/boarding/{id}/welcome.",
    "brief": "Ask the agent to read its deck brief (MCP deck_get).",
    "inbox": "Ask the agent to check its inbox once (MCP a2a_inbox).",
    "pace": "Ask the agent to read the fleet pace (MCP fleet_speed_get, then fleet_speed_ack).",
    "pause": "Ask the agent to acknowledge its pause order (MCP a2a_pause_ack).",
    "gateway": "Mint the gateway token and set its variables (manual steps), then confirm it here.",
    "wake": ("Give the agent a wake path: a Claude role route, a gateway webhook (MCP_WEBHOOK_URL_<ID>), "
             "a waker agent (boarding field wakeVia), or mark it not wakeable with <id>=none in "
             "HUB_DISPATCH_WAKE_TARGETS."),
    "contact": ("Set the mate contact card: POST /admin/boarding/{id}/profile with chatUrl (https), "
                "summary (one longer sentence), and contact {ids|skills|howto}."),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS boarding_manual (
    agent_id      TEXT NOT NULL,
    item          TEXT NOT NULL,
    confirmed_by  TEXT NOT NULL,
    confirmed_at  TEXT NOT NULL,
    PRIMARY KEY (agent_id, item)
);
"""


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def env_key(agent_id: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", agent_id.upper())


def _step(step_id: str, label: str, status: str, detail: str = "", at: str | None = None) -> dict:
    return {"id": step_id, "label": label, "status": status, "detail": detail, "at": at}


def _table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _wake_step(agent_id: str, hooked) -> dict:
    """Required: Helm's Wake up (and the dispatcher) can reach the agent, or it is deliberately unwakeable."""
    label = "Wake path"
    route = card_wake.resolve(agent_id, require_enabled=False, hooked=hooked)
    if route is not None:
        if route.transport == "via":
            detail = f"Woken by {route.role} (its {route.path} route)"
        else:
            detail = {"claude": f"Claude run ({route.role or agent_id})", "gateway": "Gateway webhook",
                      "webhook": "Own webhook", "github_pr": "GitHub PR signal"}.get(route.transport, route.transport)
        if route.path == "gateway" and hooked is None:
            return _step("wake", label, MANUAL, detail + ": the gateway did not confirm a webhook")
        return _step("wake", label, DONE, detail)
    if any(pat == agent_id and target == "none" for pat, target in dispatch.wake_targets()):
        return _step("wake", label, DONE, "Deliberately not wakeable (HUB_DISPATCH_WAKE_TARGETS)")
    return _step("wake", label, PENDING, "No wake path yet")


def _checkpoints(conn: sqlite3.Connection, agent: sqlite3.Row, default_deck: str | None,
                 hooked=card_wake._UNSET) -> list[dict]:
    agent_id = agent["id"]
    out = [_step("registered", "Registered on the Hub", DONE, agent["kind"], agent["created_at"])]

    keys = conn.execute(
        "SELECT COUNT(*) AS n, SUM(revoked_at IS NULL) AS live FROM agent_keys WHERE agent_id=?", (agent_id,)
    ).fetchone()
    if not keys["n"]:
        out.append(_step("key", "Hub key", NA, "Gateway identity: no Hub key is needed"))
    elif keys["live"]:
        out.append(_step("key", "Hub key", DONE, f"{keys['live']} active"))
    else:
        out.append(_step("key", "Hub key", ATTENTION, "All keys are revoked"))

    member = conn.execute("SELECT * FROM deck_members WHERE agent_id=?", (agent_id,)).fetchone()
    if member:
        out.append(_step("deck", "Deck assigned", DONE, member["deck_id"], member["assigned_at"]))
    else:
        out.append(_step("deck", "Deck assigned", PENDING, f"Awaiting placement in {default_deck or 'a deck'}"))

    if not member:
        out.append(_step("welcome", "Welcome task delivered", PENDING, "Delivered when the agent is placed"))
        out.append(_step("brief", "Deck brief read", PENDING, "Not placed yet"))
    else:
        task = conn.execute(
            "SELECT state, created_at FROM tasks WHERE to_agent=? AND skill=? ORDER BY created_at DESC LIMIT 1",
            (agent_id, decks.WELCOME_SKILL),
        ).fetchone()
        if task:
            out.append(_step("welcome", "Welcome task delivered", DONE, task["state"].removeprefix("TASK_STATE_"),
                             task["created_at"]))
        elif member["assigned_by"] == "seed":
            out.append(_step("welcome", "Welcome task delivered", NA, "Placed by the initial layout"))
        else:
            out.append(_step("welcome", "Welcome task delivered", PENDING, "No welcome task found"))
        seen = member["brief_seen_at"]
        if seen and seen >= member["updated_at"]:
            out.append(_step("brief", "Deck brief read", DONE, "GET /agents/me/deck", seen))
        else:
            out.append(_step("brief", "Deck brief read", PENDING,
                             "The agent has not read its current brief (deck_get / GET /agents/me/deck)"))

    samples = None
    if _table_exists(conn, "inbox_check_history"):
        row = conn.execute("SELECT samples_json FROM inbox_check_history WHERE agent_id=?", (agent_id,)).fetchone()
        try:
            samples = json.loads(row["samples_json"]) if row else None
        except ValueError:
            samples = None
    if samples:
        out.append(_step("inbox", "First inbox check seen", DONE, f"{len(samples)} recent check(s)"))
    else:
        out.append(_step("inbox", "First inbox check seen", PENDING, "The agent has not checked its inbox yet"))

    ack = conn.execute("SELECT last_seen_at FROM pace_acks WHERE agent_id=?", (agent_id,)).fetchone()
    out.append(_step("pace", "Fleet pace seen", DONE, "", ack["last_seen_at"]) if ack
               else _step("pace", "Fleet pace seen", PENDING, "No pace sighting yet (self-reported by the agent or captain)"))

    receipt = conn.execute(
        "SELECT command_version, receipt_json FROM agent_pause_receipts WHERE agent_id=?", (agent_id,)).fetchone()
    if not receipt:
        out.append(_step("pause", "Pause order acknowledged", NA, "No individual order outstanding"))
    elif receipt["receipt_json"]:
        out.append(_step("pause", "Pause order acknowledged", DONE, f"command v{receipt['command_version']}"))
    else:
        out.append(_step("pause", "Pause order acknowledged", PENDING,
                         f"Order v{receipt['command_version']} not acknowledged"))

    inbox_ok = bool(samples)
    confirmed = {}
    if _table_exists(conn, "boarding_manual"):
        confirmed = {r["item"]: r for r in conn.execute(
            "SELECT item, confirmed_by, confirmed_at FROM boarding_manual WHERE agent_id=?", (agent_id,))}
    if not GATEWAY_ID.fullmatch(agent_id):
        out.append(_step("gateway", "Gateway token configured", NA, "A role or non-gateway identity"))
    elif inbox_ok:
        out.append(_step("gateway", "Gateway token configured", DONE, "Inferred: the agent reached its inbox"))
    elif "gateway" in confirmed:
        c = confirmed["gateway"]
        out.append(_step("gateway", "Gateway token configured", DONE, f"Confirmed by {c['confirmed_by']}",
                         c["confirmed_at"]))
    else:
        out.append(_step("gateway", "Gateway token configured", MANUAL, "Set by the operator; see manual steps"))
    if hooked is card_wake._UNSET:
        hooked = card_wake.gateway_hooked()
    if hooked is not None and card_wake.env_key(agent_id) in hooked:
        out.append(_step("webhook", "Wake-up webhook (optional)", DONE, "Reported by the gateway"))
    elif "webhook" in confirmed:
        c = confirmed["webhook"]
        out.append(_step("webhook", "Wake-up webhook (optional)", DONE, f"Confirmed by {c['confirmed_by']}",
                         c["confirmed_at"]))
    else:
        out.append(_step("webhook", "Wake-up webhook (optional)", MANUAL, "Only the gateway environment can confirm it"))
    out.append(_wake_step(agent_id, hooked))
    profile = agent_profile.get(agent_id)
    if agent_profile.contact_ready(profile):
        out.append(_step("contact", "Mate contact card", DONE, "summary + chatUrl + contact"))
    else:
        missing = []
        if not (isinstance(profile.get("summary"), str) and profile["summary"].strip()):
            missing.append("summary")
        if not (isinstance(profile.get("chatUrl"), str) and profile["chatUrl"].startswith("https://")):
            missing.append("chatUrl")
        contact = profile.get("contact") or {}
        if not (
            (isinstance(contact.get("ids"), dict) and contact["ids"])
            or (isinstance(contact.get("skills"), list) and contact["skills"])
            or (isinstance(contact.get("howto"), str) and contact["howto"].strip())
        ):
            missing.append("contact")
        out.append(_step("contact", "Mate contact card", PENDING,
                         "Need " + ", ".join(missing) if missing else "Incomplete mate contact card"))
    return out


def _summary(agent: sqlite3.Row, steps: list[dict]) -> dict:
    by_id = {s["id"]: s for s in steps}
    todo = [s["id"] for s in steps if s["status"] in (PENDING, ATTENTION)]
    return {
        "agent": agent["id"], "displayName": agent["display_name"], "kind": agent["kind"],
        "deck": by_id["deck"]["detail"] if by_id["deck"]["status"] == DONE else None,
        "placed": by_id["deck"]["status"] == DONE,
        "ready": all(by_id[c]["status"] == DONE for c in CORE),
        "pending": todo,
        "done": sum(1 for s in steps if s["status"] == DONE),
        "total": sum(1 for s in steps if s["status"] != NA),
    }


def manual_steps(agent_id: str, display_name: str) -> list[dict]:
    """What only the operator can do, as variable and command *names*. Never contains a value."""
    if not GATEWAY_ID.fullmatch(agent_id):
        return [{"title": "No gateway token", "detail": "This id is a role or cannot be a gateway token id "
                 "(lowercase letters and digits, 2-48 characters, starting with a letter).", "variables": []}]
    key = env_key(agent_id)
    safe_name = " ".join(display_name.replace(";", " ").replace("=", " ").replace(":", " ").split()) or agent_id
    return [
        {"title": "Mint the gateway token (on your own machine)",
         "command": f'python3 scripts/mint_agent_tokens.py --agent "{agent_id}={safe_name}:board,a2a" '
                    "--existing-board <current list> --existing-a2a <current list> "
                    "--existing-known <current list> --existing-names <current list>",
         "detail": "mcpserv-dev-lodge. The raw token goes only to the local mode-600 file.", "variables": []},
        {"title": "Set gateway variables (mcpserv-dev-lodge)", "detail": "Redeploys the gateway.",
         "variables": [f"MCP_TOKEN_{key}_HASH", f"MCP_TOKEN_{key}_ISSUED_AT", "MCP_BOARD_TOKENS", "MCP_A2A_TOKENS"]},
        {"title": "Register the name on the Hub (acp-hub)", "detail": "Optional when registered through Helm.",
         "variables": ["HUB_KNOWN_AGENTS", "HUB_AGENT_NAMES"]},
        {"title": "Give the agent its token", "detail": f"Copy it to /home/box/secrets/mcpserv-dev-lodge/{agent_id} "
         "(mode 600), then the agent calls a2a_agents, a2a_inbox and deck_get.", "variables": []},
        {"title": "Optional: wake-up webhook (mcpserv-dev-lodge)", "detail": "Needed for push wake-ups and to be a "
         "commsmate with a webhook; otherwise the A2A inbox is used.",
         "variables": [f"MCP_WEBHOOK_URL_{key}", f"MCP_WEBHOOK_SECRET_{key}"]},
    ]


def report(agent_id: str | None = None) -> dict:
    with store.connect() as conn:
        default = decks._default_id(conn)
        rows = conn.execute(
            "SELECT * FROM agents WHERE id != 'admin' AND (? IS NULL OR id=?) ORDER BY id", (agent_id, agent_id)
        ).fetchall()
        if agent_id is not None and not rows:
            raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
        result = []
        hooked = card_wake.gateway_hooked()
        profiles = agent_profile.all_profiles()
        for agent in rows:
            steps = _checkpoints(conn, agent, default, hooked)
            entry = _summary(agent, steps)
            entry.update(profiles.get(agent["id"], {"chatUrl": None, "wakeVia": None, "summary": None, "contact": {}}))
            if agent_id is not None:
                entry["checkpoints"] = steps
                entry["manualSteps"] = manual_steps(agent["id"], agent["display_name"])
            result.append(entry)
        if agent_id is not None:
            return result[0]
        return {"observedAt": store.now(), "awaitingPlacement": [a["agent"] for a in result if not a["placed"]],
                "agents": result}


# --- human confirmations, welcome resend, verification wording -------------------------

def confirm_manual(agent_id: str, item, confirmed, actor: str) -> dict:
    """Record (or clear) a human's confirmation of something the Hub cannot observe."""
    agent_id = decks._agent_id(agent_id)
    if item not in MANUAL_ITEMS:
        raise store.HubError("INVALID_PARAMS", "item must be one of: " + ", ".join(MANUAL_ITEMS))
    if type(confirmed) is not bool:
        raise store.HubError("INVALID_PARAMS", "confirmed must be true or false")
    if store.get_agent(agent_id) is None:
        raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
    with store.tx() as conn:
        if confirmed:
            conn.execute(
                """INSERT INTO boarding_manual(agent_id,item,confirmed_by,confirmed_at) VALUES (?,?,?,?)
                   ON CONFLICT(agent_id,item) DO UPDATE SET confirmed_by=excluded.confirmed_by,
                     confirmed_at=excluded.confirmed_at""", (agent_id, item, actor, store.now()))
        else:
            conn.execute("DELETE FROM boarding_manual WHERE agent_id=? AND item=?", (agent_id, item))
        decks._audit(conn, actor, "boarding.manual", None, agent_id, f"{item}={'yes' if confirmed else 'no'}")
    return report(agent_id)


def resend_welcome(agent_id: str) -> dict:
    agent_id = decks._agent_id(agent_id)
    with store.connect() as conn:
        row = conn.execute("SELECT deck_id FROM deck_members WHERE agent_id=?", (agent_id,)).fetchone()
    if not row:
        raise store.HubError("CONFLICT", "Place the agent in a deck first", 409)
    decks._welcome(agent_id, row["deck_id"])
    return report(agent_id)


def verify(agent_id: str, checks: list[str] | None = None) -> dict:
    """One agent's checkpoints as pass / fail / unobservable, with the next human-readable action."""
    full = report(agent_id)
    rows = []
    for step in full["checkpoints"]:
        if checks and step["id"] not in checks:
            continue
        detail = step["detail"] if step["status"] != NA else f"not applicable: {step['detail']}"
        rows.append({"id": step["id"], "label": step["label"], "status": VERDICT[step["status"]],
                     "detail": detail, "at": step["at"]})
    nxt = next((NEXT_ACTION[s["id"]] for s in full["checkpoints"]
                if s["status"] in (PENDING, ATTENTION) or (s["id"] == "gateway" and s["status"] == MANUAL)), None)
    return {"agent": full["agent"], "displayName": full["displayName"], "deck": full["deck"],
            "placed": full["placed"], "ready": full["ready"], "checks": rows,
            "nextAction": nxt.replace("{id}", full["agent"]) if nxt else None}


def verify_report(agents: list[str] | None = None) -> dict:
    """The verification report for all (or the listed) agents. Read-only; no model."""
    if agents is None:
        with store.connect() as conn:
            agents = [r["id"] for r in conn.execute("SELECT id FROM agents WHERE id != 'admin' ORDER BY id")]
    out = []
    for agent_id in agents:
        try:
            out.append(verify(agent_id))
        except store.HubError:
            out.append({"agent": agent_id, "error": "not registered"})
    totals = {v: sum(1 for a in out for c in a.get("checks", []) if c["status"] == v)
              for v in ("pass", "fail", "unobservable")}
    return {"observedAt": store.now(), "agents": out, "totals": totals,
            "awaitingPlacement": [a["agent"] for a in out if a.get("placed") is False]}
