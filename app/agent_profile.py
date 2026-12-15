"""Per-agent boarding profile: chat link, waker, summary, and mate-facing contact card.

Approved by Marek on 2026-12-10 (claude-sync) for chatUrl/wakeVia. Extended 2026-12-15 with
``summary`` (one longer sentence) and ``contact`` (JSON ids/skills/howto for other agents).
Values are links, ids and public text only: never a token, key or webhook secret.
"""
from __future__ import annotations

import json
import re
import urllib.parse

from . import store

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_profile (
    agent_id      TEXT PRIMARY KEY,
    chat_url      TEXT,
    wake_via      TEXT,
    summary       TEXT,
    contact_json  TEXT NOT NULL DEFAULT '{}',
    updated_by    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
"""
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{1,63}\Z")
MAX_URL = 2048
MAX_SUMMARY = 400
MAX_CONTACT_BYTES = 4096
MAX_HOWTO = 500
MAX_NOTES = 500
MAX_SKILL = 64
MAX_SKILLS = 32
MAX_ID_KEY = 64
MAX_ID_VALUE = 128
MAX_ALIASES = 16
CONTACT_KEYS = frozenset({"ids", "skills", "howto", "notes"})
# A chat link must not carry credentials: reject query keys that look like them.
SECRETISH = re.compile(r"(token|key|secret|password|passwd|auth|sig|signature|code)", re.I)
TOKENISH = re.compile(r"\b(crsr_|mcpg_|acph_|gwo_|gwr_|sk-|ghp_|github_pat_)[A-Za-z0-9._-]{8,}", re.I)
PROFILE_FIELDS = frozenset({"chatUrl", "wakeVia", "summary", "contact"})


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_profile)")}
        if "summary" not in cols:
            conn.execute("ALTER TABLE agent_profile ADD COLUMN summary TEXT")
        if "contact_json" not in cols:
            conn.execute("ALTER TABLE agent_profile ADD COLUMN contact_json TEXT NOT NULL DEFAULT '{}'")


def _table(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_profile'").fetchone() is not None


def _empty() -> dict:
    return {"chatUrl": None, "wakeVia": None, "summary": None, "contact": {}}


def _row_dict(row) -> dict:
    if row is None:
        return _empty()
    try:
        contact = json.loads(row["contact_json"] if "contact_json" in row.keys() else "{}")
    except (TypeError, ValueError, KeyError):
        contact = {}
    if not isinstance(contact, dict):
        contact = {}
    summary = None
    try:
        summary = row["summary"]
    except (IndexError, KeyError):
        summary = None
    return {
        "chatUrl": row["chat_url"],
        "wakeVia": row["wake_via"],
        "summary": summary,
        "contact": contact,
    }


def get(agent_id: str) -> dict:
    with store.connect() as conn:
        if not _table(conn):
            return _empty()
        row = conn.execute(
            "SELECT chat_url, wake_via, summary, contact_json FROM agent_profile WHERE agent_id=?",
            (agent_id,),
        ).fetchone()
    return _row_dict(row)


def all_profiles() -> dict[str, dict]:
    with store.connect() as conn:
        if not _table(conn):
            return {}
        rows = conn.execute(
            "SELECT agent_id, chat_url, wake_via, summary, contact_json FROM agent_profile"
        ).fetchall()
    return {r["agent_id"]: _row_dict(r) for r in rows}


def wake_via(agent_id: str) -> str | None:
    return get(agent_id)["wakeVia"]


def contact_ready(profile: dict | None) -> bool:
    """True when summary, chatUrl and a usable contact card are present."""
    if not isinstance(profile, dict):
        return False
    summary = profile.get("summary")
    chat = profile.get("chatUrl")
    contact = profile.get("contact") or {}
    if not isinstance(summary, str) or not summary.strip():
        return False
    if not isinstance(chat, str) or not chat.startswith("https://"):
        return False
    if not isinstance(contact, dict):
        return False
    ids = contact.get("ids")
    skills = contact.get("skills")
    howto = contact.get("howto")
    has_ids = isinstance(ids, dict) and bool(ids)
    has_skills = isinstance(skills, list) and bool(skills)
    has_howto = isinstance(howto, str) and bool(howto.strip())
    return has_ids or has_skills or has_howto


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


def _check_summary(value) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise store.HubError("INVALID_PARAMS", "summary must be a string")
    text = " ".join(value.split())
    if not text:
        return None
    if len(text) > MAX_SUMMARY:
        raise store.HubError("INVALID_PARAMS", f"summary must be at most {MAX_SUMMARY} characters")
    if TOKENISH.search(text):
        raise store.HubError("INVALID_PARAMS", "summary must not contain a token or key")
    return text


def _check_public_string(value: str, *, field: str, limit: int) -> str:
    if TOKENISH.search(value):
        raise store.HubError("INVALID_PARAMS", f"{field} must not contain a token or key")
    if "://" in value:
        try:
            p = urllib.parse.urlsplit(value)
        except ValueError:
            raise store.HubError("INVALID_PARAMS", f"{field} has an invalid URL") from None
        if p.scheme and p.scheme != "https":
            raise store.HubError("INVALID_PARAMS", f"{field} URLs must be https")
        if p.username or p.password or any(
            SECRETISH.search(k) for k, _ in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        ):
            raise store.HubError("INVALID_PARAMS", f"{field} must not carry credentials")
    if len(value) > limit:
        raise store.HubError("INVALID_PARAMS", f"{field} must be at most {limit} characters")
    return value


def _check_contact(value) -> dict:
    if value is None or value == "" or value == {}:
        return {}
    if not isinstance(value, dict):
        raise store.HubError("INVALID_PARAMS", "contact must be a JSON object")
    unknown = set(value) - CONTACT_KEYS
    if unknown:
        raise store.HubError("INVALID_PARAMS", f"contact has unknown keys: {sorted(unknown)}")
    out: dict = {}
    if "ids" in value:
        ids = value["ids"]
        if ids is None:
            out["ids"] = {}
        elif not isinstance(ids, dict):
            raise store.HubError("INVALID_PARAMS", "contact.ids must be an object")
        else:
            cleaned: dict = {}
            for key, raw in ids.items():
                if not isinstance(key, str) or not key or len(key) > MAX_ID_KEY or not re.fullmatch(
                    r"[A-Za-z][A-Za-z0-9_-]*", key
                ):
                    raise store.HubError("INVALID_PARAMS", "contact.ids keys must be short identifiers")
                if isinstance(raw, list):
                    if key != "aliases" and len(raw) > MAX_ALIASES:
                        raise store.HubError("INVALID_PARAMS", "contact.ids list is too long")
                    items = []
                    for item in raw[:MAX_ALIASES]:
                        if not isinstance(item, str) or not item.strip():
                            raise store.HubError("INVALID_PARAMS", "contact.ids list values must be strings")
                        items.append(_check_public_string(item.strip(), field=f"contact.ids.{key}", limit=MAX_ID_VALUE))
                    cleaned[key] = items
                elif isinstance(raw, str):
                    cleaned[key] = _check_public_string(raw.strip(), field=f"contact.ids.{key}", limit=MAX_ID_VALUE)
                else:
                    raise store.HubError("INVALID_PARAMS", "contact.ids values must be strings or string lists")
            out["ids"] = cleaned
    if "skills" in value:
        skills = value["skills"]
        if skills is None:
            out["skills"] = []
        elif not isinstance(skills, list) or len(skills) > MAX_SKILLS:
            raise store.HubError("INVALID_PARAMS", f"contact.skills must be a list of at most {MAX_SKILLS}")
        else:
            cleaned_skills = []
            for skill in skills:
                if not isinstance(skill, str) or not skill.strip() or len(skill) > MAX_SKILL:
                    raise store.HubError("INVALID_PARAMS", "contact.skills entries must be short strings")
                cleaned_skills.append(skill.strip())
            out["skills"] = cleaned_skills
    if "howto" in value:
        howto = value["howto"]
        if howto is None or howto == "":
            out["howto"] = ""
        elif not isinstance(howto, str):
            raise store.HubError("INVALID_PARAMS", "contact.howto must be a string")
        else:
            out["howto"] = _check_public_string(" ".join(howto.split()), field="contact.howto", limit=MAX_HOWTO)
    if "notes" in value:
        notes = value["notes"]
        if notes is None or notes == "":
            out["notes"] = ""
        elif not isinstance(notes, str):
            raise store.HubError("INVALID_PARAMS", "contact.notes must be a string")
        else:
            out["notes"] = _check_public_string(" ".join(notes.split()), field="contact.notes", limit=MAX_NOTES)
    encoded = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_CONTACT_BYTES:
        raise store.HubError("INVALID_PARAMS", "contact is too large")
    return out


def set_profile(agent_id: str, fields: dict, actor: str) -> dict:
    """Set chatUrl, wakeVia, summary and/or contact. Fields not given stay as they are."""
    if not isinstance(fields, dict) or not fields or set(fields) - PROFILE_FIELDS:
        raise store.HubError("INVALID_PARAMS", "Send chatUrl, wakeVia, summary and/or contact")
    with store.tx() as conn:
        if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone():
            raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
        row = conn.execute(
            "SELECT chat_url, wake_via, summary, contact_json FROM agent_profile WHERE agent_id=?",
            (agent_id,),
        ).fetchone()
        chat = row["chat_url"] if row else None
        via = row["wake_via"] if row else None
        summary = row["summary"] if row else None
        try:
            contact = json.loads(row["contact_json"]) if row else {}
        except (TypeError, ValueError):
            contact = {}
        if not isinstance(contact, dict):
            contact = {}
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
        if "summary" in fields:
            summary = _check_summary(fields["summary"])
        if "contact" in fields:
            contact = _check_contact(fields["contact"])
        contact_json = json.dumps(contact, ensure_ascii=False, separators=(",", ":"))
        conn.execute(
            """INSERT INTO agent_profile(agent_id, chat_url, wake_via, summary, contact_json, updated_by, updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(agent_id) DO UPDATE SET chat_url=excluded.chat_url, wake_via=excluded.wake_via,
                 summary=excluded.summary, contact_json=excluded.contact_json,
                 updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
            (agent_id, chat, via, summary, contact_json, actor, store.now()),
        )
        # Keep A2A agent card description/skills aligned with the mate-facing card.
        if summary is not None:
            conn.execute("UPDATE agents SET description=? WHERE id=?", (summary, agent_id))
        elif "summary" in fields and summary is None:
            conn.execute("UPDATE agents SET description='' WHERE id=?", (agent_id,))
        if "contact" in fields and "skills" in contact:
            conn.execute(
                "UPDATE agents SET skills_json=? WHERE id=?",
                (json.dumps(contact.get("skills") or []), agent_id),
            )
    return {"agent": agent_id, "chatUrl": chat, "wakeVia": via, "summary": summary, "contact": contact}
