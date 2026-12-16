"""Optional per-agent profile set during boarding: a link to the agent's chat and who wakes it.

Approved by Marek on 2026-12-10 (claude-sync): Helm shows the chat link on the agent card, and an agent
that has no wake route of its own can name the agent that wakes it (``wakeVia``). Helm's Wake up then asks
that waker, through the waker's own route, to wake the agent. Values are links and agent ids only: never a
token, key or webhook URL (those stay in the gateway's environment).
"""
from __future__ import annotations

import re
import unicodedata
import urllib.parse
import uuid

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


# API field -> column. chatUrl is the web chat; the other links are optional ways to open the agent's own chat.
LINK_FIELDS = {"chatUrl": "chat_url", "chatDesktop": "chat_desktop", "chatAndroid": "chat_android",
               "chatIphone": "chat_iphone"}
CHAT_FIELDS = {**LINK_FIELDS, "chatOther": "chat_other"}
EXTRA_COLUMNS = ("chat_desktop", "chat_android", "chat_iphone", "chat_other")  # added to old tables, nullable
MAX_OTHER = 200
# App links: exact patterns only (anything else, javascript:, data:, intent:, file:, unknown schemes, is refused).
APP_LINK = re.compile(r"(?i:grokbot)://(?i:app)/v1/agent\?id=([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
                      r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})")
URL_LOOKING = (
    re.compile(r"://"),
    re.compile(r"(?i)\bwww\."),
    re.compile(r"(?i)(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{1,30}:[^\s\d]"),  # scheme:something (javascript:x, mailto:x)
    re.compile(r"(?i)\b[a-z0-9][a-z0-9-]*(\.[a-z0-9-]+)*\.(com|net|org|ai|io|app|dev|cz|sk|eu|me|co|uk|de|us|ly|gg|"
               r"xyz|page|link|chat|so|sh|to|tv|info)\b"),
)


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)
        migrate(conn)


def migrate(conn) -> None:
    """Add the new nullable columns to an existing table (no data is touched; the previous version still runs on it)."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")}
    for col in EXTRA_COLUMNS:
        if have and col not in have:
            conn.execute(f"ALTER TABLE agent_profile ADD COLUMN {col} TEXT")


def _table(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_profile'").fetchone() is not None


def _view(row) -> dict:
    keys = set(row.keys()) if row is not None else set()
    out = {f: (row[c] if c in keys else None) if row is not None else None for f, c in CHAT_FIELDS.items()}
    out["wakeVia"] = row["wake_via"] if row is not None else None
    return out


def get(agent_id: str) -> dict:
    with store.connect() as conn:
        return get_in(conn, agent_id)


def get_in(conn, agent_id: str) -> dict:
    """``get`` on an open connection (inside a transaction)."""
    full = full_in(conn, agent_id)
    return {"chatUrl": full["chatUrl"], "wakeVia": full["wakeVia"]}


def full_in(conn, agent_id: str) -> dict:
    """Every chat field and wakeVia (None when empty)."""
    row = conn.execute("SELECT * FROM agent_profile WHERE agent_id=?", (agent_id,)).fetchone() if _table(conn) else None
    return _view(row)


def all_in(conn) -> dict[str, dict]:
    if not _table(conn):
        return {}
    return {r["agent_id"]: _view(r) for r in conn.execute("SELECT * FROM agent_profile")}


def all_profiles() -> dict[str, dict]:
    with store.connect() as conn:
        return all_in(conn)


def wake_via(agent_id: str) -> str | None:
    return get(agent_id)["wakeVia"]


def _check_url(value, field: str = "chatUrl") -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > MAX_URL or any(ch.isspace() for ch in value):
        raise store.HubError("INVALID_PARAMS", f"{field} must be an https link without spaces")
    try:
        p = urllib.parse.urlsplit(value)
    except ValueError:
        raise store.HubError("INVALID_PARAMS", f"{field} must be an https link") from None
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise store.HubError("INVALID_PARAMS", f"{field} must be an https link without credentials")
    if any(SECRETISH.search(k) for k, _ in urllib.parse.parse_qsl(p.query, keep_blank_values=True)):
        raise store.HubError("INVALID_PARAMS", f"{field} must not carry a token or key")
    return value


def check_app_link(value) -> str | None:
    """The approved app link in its normal form (scheme and host lower case, uuid lower case), or None."""
    if not isinstance(value, str) or not value.isascii():
        return None
    m = APP_LINK.fullmatch(value)
    if not m:
        return None
    try:
        return f"grokbot://app/v1/agent?id={uuid.UUID(m.group(1))}"
    except ValueError:  # pragma: no cover - the pattern already fits
        return None


def check_other(value, field: str = "chatOther") -> str | None:
    """Plain text for the card: at most 200 characters, one line, never a link, never a secret."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise store.HubError("INVALID_PARAMS", f"{field} must be text")
    text = value.strip()
    if len(text) > MAX_OTHER:
        raise store.HubError("INVALID_PARAMS", f"{field} must be at most {MAX_OTHER} characters")
    if any(unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp") for ch in text):
        raise store.HubError("INVALID_PARAMS", f"{field} must be one line without control characters")
    if any(p.search(text) for p in URL_LOOKING):
        raise store.HubError("INVALID_PARAMS", f"{field} is plain text and must not contain or look like a link")
    from . import gates
    if gates._redact_str(text)[1] or SECRETISH_TEXT.search(text):
        raise store.HubError("INVALID_PARAMS", f"{field} must not contain a secret")
    return text or None


SECRETISH_TEXT = re.compile(r"(?i)\b(token|secret|password|passwd|api[_-]?key)\b\s*[:=]")


def check_field(field: str, value, *, agent: bool = False) -> str | None:
    """One chat field. The admin may use any https link (as before) or an approved app link; an agent's https link
    must also pass the chat-link checks (host allow-list and more). Errors name the field."""
    if field == "chatOther":
        return check_other(value, field)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise store.HubError("INVALID_PARAMS", f"{field} must be a link or null")
    if field != "chatUrl" and (app := check_app_link(value)):
        return app
    if field != "chatUrl" and not value.lower().startswith("https://"):
        raise store.HubError("INVALID_PARAMS", f"{field} must be an https link or an approved app link")
    link = _check_url(value, field)
    if agent and link:
        from . import chat_link
        try:
            link = chat_link.check_link(link)
        except ValueError as e:
            raise store.HubError("INVALID_PARAMS", f"{field}: {e}") from None
    return link


def set_chat_fields_in(conn, agent_id: str, values: dict, actor: str) -> None:
    """Store already checked chat fields ({API field: value or None}); everything else on the row is left as it is."""
    conn.execute(SCHEMA)
    migrate(conn)
    ts = store.now()
    conn.execute("INSERT OR IGNORE INTO agent_profile(agent_id, updated_by, updated_at) VALUES (?,?,?)",
                 (agent_id, actor, ts))
    for field, value in values.items():
        conn.execute(f"UPDATE agent_profile SET {CHAT_FIELDS[field]}=? WHERE agent_id=?", (value, agent_id))
    conn.execute("UPDATE agent_profile SET updated_by=?, updated_at=? WHERE agent_id=?", (actor, ts, agent_id))


def set_chat_url_in(conn, agent_id: str, url: str, actor: str) -> None:
    set_chat_fields_in(conn, agent_id, {"chatUrl": url}, actor)


def set_profile(agent_id: str, fields: dict, actor: str) -> dict:
    """Set the chat fields and/or wakeVia (null or "" clears one). Fields not given stay as they are."""
    allowed = set(CHAT_FIELDS) | {"wakeVia"}
    if not isinstance(fields, dict) or not fields or set(fields) - allowed:
        bad = sorted(set(fields) - allowed) if isinstance(fields, dict) else []
        raise store.HubError("INVALID_PARAMS", "Send " + ", ".join(sorted(allowed))
                             + (f" (unknown: {', '.join(map(str, bad))})" if bad else ""))
    checked = {f: check_field(f, fields[f]) for f in CHAT_FIELDS if f in fields}
    with store.tx() as conn:
        if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone():
            raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
        conn.execute(SCHEMA)
        migrate(conn)
        cur = full_in(conn, agent_id)
        via = cur["wakeVia"]
        if "wakeVia" in fields:
            via = fields["wakeVia"] or None
            if via is not None:
                if (not isinstance(via, str) or not AGENT_ID.fullmatch(via) or via in ("admin", "hub")
                        or via == agent_id):
                    raise store.HubError("INVALID_PARAMS", "wakeVia must be another registered agent id")
                if not conn.execute("SELECT 1 FROM agents WHERE id=?", (via,)).fetchone():
                    raise store.HubError("AGENT_NOT_FOUND", "wakeVia agent is not registered", 404)
        conn.execute("INSERT OR IGNORE INTO agent_profile(agent_id, updated_by, updated_at) VALUES (?,?,?)",
                     (agent_id, actor, store.now()))
        for field, value in checked.items():
            conn.execute(f"UPDATE agent_profile SET {CHAT_FIELDS[field]}=? WHERE agent_id=?", (value, agent_id))
        conn.execute("UPDATE agent_profile SET wake_via=?, updated_by=?, updated_at=? WHERE agent_id=?",
                     (via, actor, store.now(), agent_id))
        if checked:  # what the admin touches is his from now on: an agent's answer never replaces it
            from . import chat_link
            chat_link.admin_touched(conn, agent_id, set(checked))
        out = full_in(conn, agent_id)
    return {"agent": agent_id, **out}
