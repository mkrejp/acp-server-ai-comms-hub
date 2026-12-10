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

from . import decks, store

DONE, PENDING, NA, MANUAL, ATTENTION = "done", "pending", "na", "manual", "attention"
CORE = ("registered", "deck", "brief", "inbox")
GATEWAY_ID = re.compile(r"[a-z][a-z0-9]{1,47}\Z")


def env_key(agent_id: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", agent_id.upper())


def _step(step_id: str, label: str, status: str, detail: str = "", at: str | None = None) -> dict:
    return {"id": step_id, "label": label, "status": status, "detail": detail, "at": at}


def _table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _checkpoints(conn: sqlite3.Connection, agent: sqlite3.Row, default_deck: str | None) -> list[dict]:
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
    if not GATEWAY_ID.fullmatch(agent_id):
        out.append(_step("gateway", "Gateway token configured", NA, "A role or non-gateway identity"))
    elif inbox_ok:
        out.append(_step("gateway", "Gateway token configured", DONE, "Inferred: the agent reached its inbox"))
    else:
        out.append(_step("gateway", "Gateway token configured", MANUAL, "Set by the operator; see manual steps"))
    out.append(_step("webhook", "Wake-up webhook (optional)", MANUAL, "Only the gateway environment can confirm it"))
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
        for agent in rows:
            steps = _checkpoints(conn, agent, default)
            entry = _summary(agent, steps)
            if agent_id is not None:
                entry["checkpoints"] = steps
                entry["manualSteps"] = manual_steps(agent["id"], agent["display_name"])
            result.append(entry)
        if agent_id is not None:
            return result[0]
        return {"observedAt": store.now(), "awaitingPlacement": [a["agent"] for a in result if not a["placed"]],
                "agents": result}
