"""Optional per-agent profile set during boarding: a link to the agent's chat and who wakes it.

Approved by Marek on 2026-12-10 (claude-sync): Helm shows the chat link on the agent card, and an agent
that has no wake route of its own can name the agent that wakes it (``wakeVia``). Helm's Wake up then asks
that waker, through the waker's own route, to wake the agent. Values are links and agent ids only: never a
token, key or webhook URL (those stay in the gateway's environment).
"""
from __future__ import annotations

import re
import urllib.parse

from . import store

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_profile (
    agent_id    TEXT PRIMARY KEY,
    chat_url    TEXT,
    wake_via    TEXT,
    updated_by  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{1,63}\Z")
MAX_URL = 2048
# A chat link must not carry credentials: reject query keys that look like them.
SECRETISH = re.compile(r"(token|key|secret|password|passwd|auth|sig|signature|code)", re.I)


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def _table(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_profile'").fetchone() is not None


def get(agent_id: str) -> dict:
    with store.connect() as conn:
        if not _table(conn):
            return {"chatUrl": None, "wakeVia": None}
        row = conn.execute("SELECT chat_url, wake_via FROM agent_profile WHERE agent_id=?", (agent_id,)).fetchone()
    return {"chatUrl": row["chat_url"] if row else None, "wakeVia": row["wake_via"] if row else None}


def get_in(conn, agent_id: str) -> dict:
    """``get`` on an open connection (inside a transaction)."""
    row = conn.execute("SELECT chat_url, wake_via FROM agent_profile WHERE agent_id=?", (agent_id,)).fetchone() \
        if _table(conn) else None
    return {"chatUrl": row["chat_url"] if row else None, "wakeVia": row["wake_via"] if row else None}


def set_chat_url_in(conn, agent_id: str, url: str, actor: str) -> None:
    """Store a link already checked by the caller; wakeVia is left as it is."""
    conn.execute(SCHEMA)
    conn.execute(
        """INSERT INTO agent_profile(agent_id, chat_url, wake_via, updated_by, updated_at) VALUES (?,?,NULL,?,?)
           ON CONFLICT(agent_id) DO UPDATE SET chat_url=excluded.chat_url, updated_by=excluded.updated_by,
             updated_at=excluded.updated_at""",
        (agent_id, url, actor, store.now()))


def all_profiles() -> dict[str, dict]:
    with store.connect() as conn:
        if not _table(conn):
            return {}
        rows = conn.execute("SELECT agent_id, chat_url, wake_via FROM agent_profile").fetchall()
    return {r["agent_id"]: {"chatUrl": r["chat_url"], "wakeVia": r["wake_via"]} for r in rows}


def wake_via(agent_id: str) -> str | None:
    return get(agent_id)["wakeVia"]


def _check_url(value) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > MAX_URL or any(ch.isspace() for ch in value):
        raise store.HubError("INVALID_PARAMS", "chatUrl must be an https link without spaces")
    try:
        p = urllib.parse.urlsplit(value)
    except ValueError:
        raise store.HubError("INVALID_PARAMS", "chatUrl must be an https link") from None
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise store.HubError("INVALID_PARAMS", "chatUrl must be an https link without credentials")
    if any(SECRETISH.search(k) for k, _ in urllib.parse.parse_qsl(p.query, keep_blank_values=True)):
        raise store.HubError("INVALID_PARAMS", "chatUrl must not carry a token or key")
    return value


def set_profile(agent_id: str, fields: dict, actor: str) -> dict:
    """Set chatUrl and/or wakeVia (null or "" clears one). Fields not given stay as they are."""
    if not isinstance(fields, dict) or not fields or set(fields) - {"chatUrl", "wakeVia"}:
        raise store.HubError("INVALID_PARAMS", "Send chatUrl and/or wakeVia")
    with store.tx() as conn:
        if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone():
            raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
        row = conn.execute("SELECT chat_url, wake_via FROM agent_profile WHERE agent_id=?", (agent_id,)).fetchone()
        chat = row["chat_url"] if row else None
        via = row["wake_via"] if row else None
        if "chatUrl" in fields:
            chat = _check_url(fields["chatUrl"])
        if "wakeVia" in fields:
            via = fields["wakeVia"] or None
            if via is not None:
                if (not isinstance(via, str) or not AGENT_ID.fullmatch(via) or via in ("admin", "hub")
                        or via == agent_id):
                    raise store.HubError("INVALID_PARAMS", "wakeVia must be another registered agent id")
                if not conn.execute("SELECT 1 FROM agents WHERE id=?", (via,)).fetchone():
                    raise store.HubError("AGENT_NOT_FOUND", "wakeVia agent is not registered", 404)
        conn.execute(
            """INSERT INTO agent_profile(agent_id, chat_url, wake_via, updated_by, updated_at) VALUES (?,?,?,?,?)
               ON CONFLICT(agent_id) DO UPDATE SET chat_url=excluded.chat_url, wake_via=excluded.wake_via,
                 updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
            (agent_id, chat, via, actor, store.now()),
        )
    return {"agent": agent_id, "chatUrl": chat, "wakeVia": via}
