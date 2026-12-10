"""Boarding checkpoints: how far each agent is through onboarding, from data the Hub already has.

Nothing here polls or schedules. Every checkpoint is read from rows the Hub already writes:

=================  ==============================================================
registered         ``agents`` row
deck_assigned      ``deck_members`` row (otherwise the agent is awaiting placement)
welcome_delivered  a ``deck-assignment`` task addressed to the agent
brief_read         ``deck_members.brief_seen_at`` at or after the last placement change
first_inbox_read   ``inbox_check_history`` has a sample
pause_ack          ``agent_pause_receipts`` holds a receipt for the current command
pace_seen          ``pace_acks`` shows the current pace version
=================  ==============================================================

Facts that live outside the Hub (gateway token, gateway lists, Hub roster variables, the raw
token on the agent's box, an optional webhook) are *manual* items: the Hub cannot observe them,
so a human confirms each one and the confirmation is stored with who and when.

Gated by ``HUB_DECKS_ENABLED`` like the rest of the deck work. Additive tables only.
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import decks, store
from .store import HubError

PASS, FAIL, UNOBSERVABLE = "pass", "fail", "unobservable"
WELCOME_SKILL = decks.WELCOME_SKILL
GATEWAY_ID_RE = re.compile(r"^[a-z][a-z0-9]{1,47}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS boarding_manual (
    agent_id      TEXT NOT NULL,
    item          TEXT NOT NULL,
    confirmed_by  TEXT NOT NULL,
    confirmed_at  TEXT NOT NULL,
    PRIMARY KEY (agent_id, item)
);
"""

# Observed checkpoints, in boarding order. (id, label)
CHECKPOINTS = (
    ("registered", "Registered in the Hub"),
    ("deck_assigned", "Deck assigned"),
    ("welcome_delivered", "Welcome task delivered"),
    ("brief_read", "Deck brief read"),
    ("first_inbox_read", "First inbox read"),
    ("pause_ack", "Pause order acknowledged"),
    ("pace_seen", "Current pace seen"),
)
# Manual items: the Hub cannot see these. (id, label, optional)
MANUAL_ITEMS = (
    ("gateway_token", "Gateway token minted and its hash set on mcpserv-dev-lodge", False),
    ("gateway_lists", "Agent added to the gateway access lists", False),
    ("hub_roster", "Agent added to the Hub roster variables", False),
    ("token_delivered", "Raw token placed in the agent's own secret store", False),
    ("webhook", "Wake webhook configured (optional)", True),
)
CHECK_IDS = {c for c, _ in CHECKPOINTS} | {m for m, _, _ in MANUAL_ITEMS}

NEXT_ACTIONS = {
    "registered": "Register the agent (Helm 'Register agent', or POST /admin/agents).",
    "deck_assigned": "Place the agent in a deck (Helm Decks manager, or an officer's deck_assign).",
    "welcome_delivered": "Queue the welcome task again: POST /admin/boarding/agents/{id}/welcome.",
    "brief_read": "Ask the agent to read its deck brief (MCP deck_get, or GET /agents/me/deck).",
    "first_inbox_read": "Ask the agent to check its inbox once (MCP a2a_inbox).",
    "pause_ack": "Ask the agent to acknowledge its pause order (MCP a2a_pause_ack).",
    "pace_seen": "Ask the agent to read the fleet pace (MCP fleet_speed_get, then fleet_speed_ack).",
    "gateway_token": "Mint a gateway token and set its hash variables (see manual steps).",
    "gateway_lists": "Add the id to the gateway access lists (see manual steps).",
    "hub_roster": "Add the id to the Hub roster variables (see manual steps).",
    "token_delivered": "Copy the raw token from the local 0600 file into the agent's own secret store.",
}


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def env_id(agent: str) -> str:
    """How the gateway spells an id inside variable names."""
    return agent.upper().replace("-", "_")


def manual_steps(agent: str, display_name: str | None = None) -> list[dict]:
    """The exact commands and variable NAMES a human runs to board ``agent``. Never values."""
    name = display_name or agent
    e = env_id(agent)
    steps = [
        {"item": "gateway_token", "where": "your own machine, in mcpserv-dev-lodge",
         "command": (f'python3 scripts/mint_agent_tokens.py --agent "{agent}={name}:board,a2a" '
                     "--existing-board <current MCP_BOARD_TOKENS> --existing-a2a <current MCP_A2A_TOKENS> "
                     "--existing-known <current HUB_KNOWN_AGENTS> --existing-names <current HUB_AGENT_NAMES>"),
         "variables": [f"MCP_TOKEN_{e}_HASH", f"MCP_TOKEN_{e}_ISSUED_AT"], "service": "mcpserv-dev-lodge",
         "note": "Stdout is hashes and lists only. The raw token goes to a local mode-600 file."},
        {"item": "gateway_lists", "service": "mcpserv-dev-lodge",
         "variables": ["MCP_BOARD_TOKENS", "MCP_A2A_TOKENS"],
         "note": "Replace with the lists the script printed. Add MCP_FLEET_NOTIFY_TOKENS only for notify access."},
        {"item": "hub_roster", "service": "acp-hub", "variables": ["HUB_KNOWN_AGENTS", "HUB_AGENT_NAMES"],
         "note": "Replace with the lists the script printed."},
        {"item": "token_delivered", "where": "the agent's box",
         "command": f"/home/box/secrets/mcpserv-dev-lodge/{agent} (mode 600)",
         "note": "Copy the raw token from the 0600 file. Never paste it into chat, tasks, the board or Helm."},
        {"item": "webhook", "service": "mcpserv-dev-lodge", "optional": True,
         "variables": [f"MCP_WEBHOOK_URL_{e}", f"MCP_WEBHOOK_SECRET_{e}"],
         "note": "Only if the agent should be woken by an outbound webhook (https only)."},
    ]
    if not GATEWAY_ID_RE.match(agent):
        steps[0]["warning"] = "Gateway token ids must match ^[a-z][a-z0-9]{1,47}$; pick a gateway-compatible id."
    return steps


def offboarding_steps(agent: str) -> list[dict]:
    """Manual checklist after pause + remove_from_deck + revoke_keys. Names only."""
    e = env_id(agent)
    return [
        {"item": "gateway_revoke", "service": "mcpserv-dev-lodge", "variables": ["MCP_REVOKED_TOKEN_IDS"],
         "note": f"Add {agent} to the list so a leaked token stops at once."},
        {"item": "gateway_token_vars", "service": "mcpserv-dev-lodge",
         "variables": [f"MCP_TOKEN_{e}_HASH", f"MCP_TOKEN_{e}_ISSUED_AT"], "note": "Remove both."},
        {"item": "gateway_lists", "service": "mcpserv-dev-lodge",
         "variables": ["MCP_BOARD_TOKENS", "MCP_A2A_TOKENS", "MCP_FLEET_NOTIFY_TOKENS"],
         "note": f"Remove {agent} from each list it is in."},
        {"item": "webhook", "service": "mcpserv-dev-lodge",
         "variables": [f"MCP_WEBHOOK_URL_{e}", f"MCP_WEBHOOK_SECRET_{e}"], "note": "Remove if present."},
        {"item": "hub_roster", "service": "acp-hub", "variables": ["HUB_KNOWN_AGENTS", "HUB_AGENT_NAMES"],
         "note": "Remove from HUB_KNOWN_AGENTS. Keep the display name if the retired card should stay readable."},
        {"item": "helm_card", "service": "central-helm-controls",
         "note": "Mark the card retired. The Hub keeps the agent row and its task history."},
    ]


# --- manual confirmations ------------------------------------------------------------

def confirm_manual(agent: str, item: Any, confirmed: Any, actor: str) -> dict:
    agent = decks._agent_id(agent)
    if item not in {m for m, _, _ in MANUAL_ITEMS}:
        raise HubError("INVALID_PARAMS", "item must be one of: " + ", ".join(m for m, _, _ in MANUAL_ITEMS))
    if type(confirmed) is not bool:
        raise HubError("INVALID_PARAMS", "confirmed must be true or false")
    if store.get_agent(agent) is None:
        raise HubError("AGENT_NOT_FOUND", f"Agent '{agent}' is not registered", 404)
    with store.tx() as conn:
        if confirmed:
            conn.execute(
                """INSERT INTO boarding_manual(agent_id,item,confirmed_by,confirmed_at) VALUES (?,?,?,?)
                   ON CONFLICT(agent_id,item) DO UPDATE SET confirmed_by=excluded.confirmed_by,
                     confirmed_at=excluded.confirmed_at""", (agent, item, actor, store.now()))
        else:
            conn.execute("DELETE FROM boarding_manual WHERE agent_id=? AND item=?", (agent, item))
        decks._audit(conn, actor, "boarding.manual", None, agent, f"{item}={'yes' if confirmed else 'no'}")
    return report_for(agent)


def resend_welcome(agent: str) -> dict:
    agent = decks._agent_id(agent)
    with store.connect() as conn:
        row = conn.execute("SELECT deck_id FROM deck_members WHERE agent_id=?", (agent,)).fetchone()
    if not row:
        raise HubError("CONFLICT", "Place the agent in a deck first", 409)
    decks._welcome(agent, row["deck_id"])
    return report_for(agent)


# --- checkpoints ---------------------------------------------------------------------

def _check(cid: str, label: str, status: str, detail: str = "", at: str | None = None) -> dict:
    out = {"id": cid, "label": label, "status": status, "detail": detail}
    if at:
        out["at"] = at
    return out


def _cadence(conn, agent: str) -> int | None:
    try:
        row = conn.execute("SELECT samples_json FROM inbox_check_history WHERE agent_id=?", (agent,)).fetchone()
    except Exception:  # table missing on a very old volume
        return None
    samples = json.loads(row["samples_json"]) if row else []
    return samples[-1] if samples else None


def _agent_report(conn, agent: dict, member, welcome, policy: dict, pace_row, receipt, manual: dict,
                  deck_names: dict[str, str]) -> dict:
    agent_id = agent["id"]
    labels = dict(CHECKPOINTS)
    checks = [_check("registered", labels["registered"], PASS, f"kind {agent['kind']}", agent["created_at"])]
    if member:
        checks.append(_check("deck_assigned", labels["deck_assigned"], PASS,
                             deck_names.get(member["deck_id"], member["deck_id"]), member["assigned_at"]))
    else:
        checks.append(_check("deck_assigned", labels["deck_assigned"], FAIL, "awaiting placement"))
    if welcome:
        checks.append(_check("welcome_delivered", labels["welcome_delivered"], PASS,
                             welcome["state"].removeprefix("TASK_STATE_").lower(), welcome["created_at"]))
    else:
        checks.append(_check("welcome_delivered", labels["welcome_delivered"], FAIL,
                             "no deck-assignment task" + ("" if member else " (not placed)")))
    if member and member["brief_seen_at"] and member["brief_seen_at"] >= member["updated_at"]:
        checks.append(_check("brief_read", labels["brief_read"], PASS, "", member["brief_seen_at"]))
    elif member and member["brief_seen_at"]:
        checks.append(_check("brief_read", labels["brief_read"], FAIL, "brief changed since it was last read"))
    else:
        checks.append(_check("brief_read", labels["brief_read"], FAIL, "not read yet"))
    last_inbox = _cadence(conn, agent_id)
    if last_inbox:
        from datetime import datetime, timezone
        at = datetime.fromtimestamp(last_inbox, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        checks.append(_check("first_inbox_read", labels["first_inbox_read"], PASS, "", at))
    else:
        checks.append(_check("first_inbox_read", labels["first_inbox_read"], FAIL, "no inbox read recorded"))
    if receipt is None:
        checks.append(_check("pause_ack", labels["pause_ack"], UNOBSERVABLE, "no pause order issued to this agent"))
    elif receipt["receipt_json"]:
        checks.append(_check("pause_ack", labels["pause_ack"], PASS, f"command v{receipt['command_version']}",
                             json.loads(receipt["receipt_json"]).get("receivedAt")))
    else:
        checks.append(_check("pause_ack", labels["pause_ack"], FAIL,
                             f"command v{receipt['command_version']} not acknowledged"))
    current = policy["version"]
    if pace_row and pace_row["applied_version"] == current:
        checks.append(_check("pace_seen", labels["pace_seen"], PASS, f"v{current}", pace_row["applied_at"]))
    elif pace_row:
        checks.append(_check("pace_seen", labels["pace_seen"], FAIL,
                             f"applies v{pace_row['applied_version']}, current v{current}"))
    else:
        checks.append(_check("pace_seen", labels["pace_seen"], FAIL, "never read the pace"))
    for item, label, optional in MANUAL_ITEMS:
        row = manual.get(item)
        if row:
            checks.append({**_check(item, label, PASS, f"confirmed by {row['confirmed_by']}", row["confirmed_at"]),
                           "manual": True, "optional": optional})
        else:
            checks.append({**_check(item, label, UNOBSERVABLE, "the Hub cannot see this; confirm it by hand"),
                           "manual": True, "optional": optional})
    next_action = None
    for c in checks:
        if c["status"] == FAIL or (c.get("manual") and c["status"] != PASS and not c["optional"]):
            next_action = NEXT_ACTIONS[c["id"]].replace("{id}", agent_id)
            break
    summary = {s: sum(1 for c in checks if c["status"] == s) for s in (PASS, FAIL, UNOBSERVABLE)}
    return {
        "agent": agent_id, "displayName": agent["display_name"], "kind": agent["kind"],
        "deck": member["deck_id"] if member else None, "placed": member is not None,
        "paused": store._agent_dispatch_blocked(policy, agent_id),
        "lastSeenAt": agent["last_seen_at"], "checks": checks, "summary": summary,
        "complete": next_action is None, "nextAction": next_action,
        "manualSteps": manual_steps(agent_id, agent["display_name"]),
    }


def report(agents: list[str] | None = None) -> dict:
    """Checkpoint table for ``agents`` (all registered agents when None). Read-only, no model."""
    with store.connect() as conn:
        conn.execute("BEGIN")
        policy = store._read_pace(conn)
        rows = [dict(r) for r in conn.execute("SELECT * FROM agents WHERE id != 'admin' ORDER BY id")]
        if agents is not None:
            wanted = set(agents)
            rows = [r for r in rows if r["id"] in wanted]
        members = {r["agent_id"]: r for r in conn.execute("SELECT * FROM deck_members")}
        deck_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM decks")}
        welcomes = {}
        for r in conn.execute(
                "SELECT to_agent, state, created_at FROM tasks WHERE skill=? ORDER BY created_at", (WELCOME_SKILL,)):
            welcomes[r["to_agent"]] = r  # newest wins
        paces = {r["agent_id"]: r for r in conn.execute("SELECT * FROM pace_acks")}
        receipts = {r["agent_id"]: r for r in conn.execute("SELECT * FROM agent_pause_receipts")}
        manual: dict[str, dict] = {}
        for r in conn.execute("SELECT * FROM boarding_manual"):
            manual.setdefault(r["agent_id"], {})[r["item"]] = r
        out = [_agent_report(conn, a, members.get(a["id"]), welcomes.get(a["id"]), policy, paces.get(a["id"]),
                             receipts.get(a["id"]), manual.get(a["id"], {}), deck_names) for a in rows]
        conn.execute("COMMIT")
    totals = {s: sum(a["summary"][s] for a in out) for s in (PASS, FAIL, UNOBSERVABLE)}
    return {
        "generatedAt": store.now(), "paceVersion": policy["version"],
        "checkpoints": [{"id": c, "label": l} for c, l in CHECKPOINTS],
        "manualItems": [{"id": m, "label": l, "optional": o} for m, l, o in MANUAL_ITEMS],
        "agents": out, "totals": totals,
        "awaitingPlacement": [a["agent"] for a in out if not a["placed"]],
        "complete": [a["agent"] for a in out if a["complete"]],
    }


def report_for(agent: str) -> dict:
    agent = decks._agent_id(agent)
    out = report([agent])
    if not out["agents"]:
        raise HubError("AGENT_NOT_FOUND", f"Agent '{agent}' is not registered", 404)
    return out["agents"][0]


def verify(agent: str, checks: list[str] | None = None) -> dict:
    """One agent's checkpoints, optionally narrowed to ``checks``. Used by the coordinator's verify step."""
    out = report_for(agent)
    if checks:
        wanted = set(checks)
        out = {**out, "checks": [c for c in out["checks"] if c["id"] in wanted]}
    return {k: out[k] for k in ("agent", "displayName", "deck", "placed", "paused", "checks", "nextAction",
                                "complete")}
