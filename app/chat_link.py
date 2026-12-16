"""One task per agent asking for the link that opens the agent's own chat (Marek, 16 Dec 2026).

Off unless ``HUB_CHAT_LINK_TASKS=on``. The task is from ``hub``, skill ``chat-link``, and it is deliberately cheap:
it is inserted directly (no spawn, no Helm wake, no handover hook) and every place that wakes, retries, escalates,
moves or counts waiting work skips the skill (dispatch candidates and status, auto-pause evidence, stand-ins, the
spawn path). The agent answers when it next works: completes the task with ``artifact_url`` = the link, or with a text
starting ``NO CHAT`` (or rejects it).

The link is stored by the hub, inside the completing call, only when the caller is the task's real recipient (not
the admin) and the link passes ``agent_profile._check_url`` plus the host allow-list below. A link the admin set is
never overwritten. Each agent is asked at most once automatically (the ``chat_link_asks`` row is the memory, so a
restart or a cancelled task never asks again); the admin can ask again explicitly.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import uuid

from . import agent_profile, store

SKILL = "chat-link"
CONTEXT = "chat-link"
DEFAULT_HOSTS = ("claude.ai", "chatgpt.com", "grok.com", "x.ai", "cursor.com", "gemini.google.com",
                 "aistudio.google.com")
HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+\Z")
MAX_REJECTS = 3  # a link that fails the check this many times ends the task; the admin can ask again
REDIRECT_KEYS = frozenset({
    "redirect", "redirect_uri", "redirect_url", "redirecturl", "redirecturi", "return", "returnto", "return_to",
    "return_url", "returnurl", "next", "continue", "url", "u", "goto", "dest", "destination", "callback",
    "callback_url", "back", "target", "rurl", "forward", "r", "link", "out", "to", "ref_url", "service"})
NO_CHAT = re.compile(r"\s*no\s+chat\b", re.I)
SCHEMA = """CREATE TABLE IF NOT EXISTS chat_link_asks (
    agent_id    TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL,
    asked_at    TEXT NOT NULL,
    asked_by    TEXT NOT NULL,
    answer      TEXT,
    answered_at TEXT,
    link        TEXT,
    rejects     INTEGER NOT NULL DEFAULT 0
)"""


def is_system(skill, sender) -> bool:
    """The skill counts only on a task the hub itself created (the recorded sender, not text an agent can set)."""
    return skill == SKILL and sender == "hub"


def reserved(skill) -> bool:
    return isinstance(skill, str) and skill.strip().lower() == SKILL


def enabled() -> bool:
    return os.environ.get("HUB_CHAT_LINK_TASKS", "").strip().lower() == "on"


def init() -> None:
    with store.connect() as conn:
        conn.execute(SCHEMA)


def _ensure(conn) -> None:
    conn.execute(SCHEMA)


def hosts() -> tuple[str, ...]:
    raw = os.environ.get("HUB_CHAT_LINK_HOSTS")
    if raw is None or not raw.strip():
        return DEFAULT_HOSTS
    items = (h.strip().lower() for h in raw.split(","))
    return tuple(h for h in items if HOST_RE.fullmatch(h))  # a bad entry is dropped; nothing valid = nothing accepted


# --- the link check ----------------------------------------------------------------------------

def check_link(value) -> str:
    """The link, or ValueError with a short reason (Czech, shown to the agent on the task)."""
    try:
        link = agent_profile._check_url(value)
    except store.HubError as e:
        raise ValueError(e.message if hasattr(e, "message") else str(e)) from None
    if not link:
        raise ValueError("odkaz chybí")
    if not link.isascii() or "\\" in link or any(ord(ch) < 33 for ch in link):
        raise ValueError("odkaz smí obsahovat jen běžné ASCII znaky (bez zpětných lomítek)")
    p = urllib.parse.urlsplit(link)
    try:
        port = p.port
    except ValueError:
        raise ValueError("neplatný port") from None
    if port not in (None, 443):
        raise ValueError("odkaz nesmí mít jiný port než 443")
    host = (p.hostname or "").lower()
    if host.endswith(".") or ".." in host or not HOST_RE.fullmatch(host) or host.replace(".", "").isdigit():
        raise ValueError("neplatný název serveru")
    if "@" in p.netloc or "%" in p.netloc:
        raise ValueError("odkaz nesmí obsahovat přihlašovací údaje ani kódovaný server")
    if not any(host == h or host.endswith("." + h) for h in hosts()):
        raise ValueError("server není na seznamu povolených: " + ", ".join(hosts()))
    for part in (p.query, p.fragment):
        for k, v in urllib.parse.parse_qsl(part, keep_blank_values=True):
            if k.strip().lower() in REDIRECT_KEYS:
                raise ValueError("odkaz nesmí obsahovat přesměrování (parametr " + k[:30] + ")")
            if agent_profile.SECRETISH.search(k):
                raise ValueError("odkaz nesmí obsahovat token ani klíč")
            if re.search(r"(?i)^\s*(https?:|//)", urllib.parse.unquote(v)):
                raise ValueError("odkaz nesmí obsahovat jiný odkaz v parametrech")
    if re.search(r"(?i)(https?|%68%74%74%70)(:|%3a)(//|%2f%2f)", p.path):
        raise ValueError("odkaz nesmí obsahovat jiný odkaz v cestě")
    return link


# --- who is asked ------------------------------------------------------------------------------

def ineligible(conn, agent) -> str | None:
    """Why this agent is never asked automatically, or None. (A paused agent is only delayed: see ``paused``.)"""
    from . import spawner
    agent_id = agent["id"]
    if agent_id in ("admin", "hub") or agent_id != agent_id.lower():
        return "role or system identity"
    if agent["kind"] == "service":
        return "service"
    try:
        if agent_id in spawner.aliases():
            return "shared identity (alias of another agent)"
    except Exception:  # pragma: no cover - a broken alias list must not block the sweep
        pass
    return None


def _paused(conn) -> set[str]:
    return set(store._read_pace(conn)["levers"].get("pausedAgents") or [])


def _text() -> str:
    return ("Marek chce na kartě tvého agenta v Helmu ikonu, která otevře tvůj vlastní chat. "
            "Pošli odkaz (https), který otevře TVŮJ vlastní chat nebo automatizaci pro Marka. "
            "Odpověz dokončením tohoto úkolu (a2a_update, state=completed) s artifact_url = odkaz. "
            "Pokud takový chat nemáš: dokonči úkol textem začínajícím NO CHAT (nebo ho odmítni, state=rejected). "
            "Nehádej a nevymýšlej adresy: pošli jen odkaz, který opravdu znáš a který otevře tvůj vlastní chat. "
            "Odkaz nesmí obsahovat token, klíč ani heslo. Povolené servery: " + ", ".join(hosts()) + ". "
            "Tento úkol tě neprobouzí; vyřiď ho, až budeš příště pracovat.")


def _create(conn, agent: str, by: str) -> str:
    from . import dispatch
    ts = store.now()
    task_id = dispatch.post_escalation(conn, _text(), {"chatLink": {"system": True}}, ts, to=agent, skill=SKILL,
                                       context=CONTEXT, sender="hub")
    if not task_id:  # pragma: no cover - agent checked by the caller
        raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
    # Never earlier than the registration: with a clock that stepped back, the sweep would ask again on every tick.
    created = conn.execute("SELECT created_at FROM agents WHERE id=?", (agent,)).fetchone()["created_at"]
    conn.execute(
        """INSERT INTO chat_link_asks(agent_id, task_id, asked_at, asked_by) VALUES (?,?,?,?)
           ON CONFLICT(agent_id) DO UPDATE SET task_id=excluded.task_id, asked_at=excluded.asked_at,
             asked_by=excluded.asked_by, answer=NULL, answered_at=NULL, link=NULL, rejects=0""",
        (agent, task_id, max(ts, created), by))
    return task_id


def sweep(conn=None) -> list[str]:
    """Ask every eligible agent that was never asked. Idempotent and cheap; paused agents wait for the resume."""
    if not enabled():
        return []
    if conn is None:
        with store.tx() as c:
            return sweep(c)
    _ensure(conn)
    paused = _paused(conn)
    made = []
    rows = conn.execute(
        """SELECT a.* FROM agents a WHERE NOT EXISTS
             (SELECT 1 FROM chat_link_asks k WHERE k.agent_id=a.id AND k.asked_at >= a.created_at)
           ORDER BY a.id""").fetchall()  # a row older than the agent is from a deleted one: asked once more
    for agent in rows:
        if ineligible(conn, agent) or agent["id"] in paused or agent_profile.get_in(conn, agent["id"])["chatUrl"]:
            continue
        made.append(_create(conn, agent["id"], "hub"))
    return made


def guard_sweep(conn=None) -> None:
    """Hook for registration, resume and the dispatcher tick: never breaks its caller."""
    if not enabled():
        return
    try:
        sweep(conn)
    except Exception:  # pragma: no cover
        pass


def ask(agent_id: str, by: str = "admin") -> dict:
    """The explicit admin call: ask again (only when no task is open and no link is set)."""
    if not enabled():
        raise store.HubError("CONFLICT", "HUB_CHAT_LINK_TASKS is off", 409)
    with store.tx() as conn:
        _ensure(conn)
        if agent_id in ("admin", "hub") or not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone():
            raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
        if agent_profile.get_in(conn, agent_id)["chatUrl"]:
            raise store.HubError("CONFLICT", "The agent already has a chat link", 409)
        row = conn.execute("SELECT task_id FROM chat_link_asks WHERE agent_id=?", (agent_id,)).fetchone()
        if row:
            t = conn.execute("SELECT state FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
            if t and t["state"] not in store.TERMINAL:
                return {"agent": agent_id, "task": row["task_id"], "created": False}
        return {"agent": agent_id, "task": _create(conn, agent_id, by), "created": True}


# --- the answer --------------------------------------------------------------------------------

def _link_part(artifact) -> tuple[list[str], bool]:
    """(urls in the artifact's parts, whether anything else sits in it)."""
    urls, other = [], False
    for part in (artifact or {}).get("parts") or []:
        if isinstance(part, dict) and set(part) == {"url"} and isinstance(part["url"], str):
            urls.append(part["url"])
        elif not (isinstance(part, dict) and set(part) == {"text"} and isinstance(part["text"], str)):
            other = True  # text parts (the gateway adds artifact_text) are fine; anything else is not
    return urls, other


def _text_of(message) -> str:
    return " ".join(p["text"] for p in (message or {}).get("parts") or []
                    if isinstance(p, dict) and isinstance(p.get("text"), str))


def judge(conn, t, caller: str, admin: bool, state, message, artifact) -> dict | None:
    """Called inside ``store.post_event`` for a chat-link task, before its state is written.

    Only the real recipient (not the admin) completing or rejecting the task counts. Returns None to let the call go
    on unchanged, or ``{"state", "artifact", "note"}``: the link was refused, the task asks for a corrected one
    (no wake, no loop: after MAX_REJECTS the task fails)."""
    if not is_system(t["skill"], t["from_agent"]) or admin or caller != t["to_agent"] or state not in (store.COMPLETED, store.REJECTED):
        return None
    _ensure(conn)
    ts, agent = store.now(), t["to_agent"]
    row = conn.execute("SELECT task_id, rejects FROM chat_link_asks WHERE agent_id=?", (agent,)).fetchone()
    if not row or row["task_id"] != t["id"]:
        return None  # an older task: nothing to record
    if state == store.REJECTED or (not artifact and NO_CHAT.match(_text_of(message))):
        conn.execute("UPDATE chat_link_asks SET answer='none', answered_at=?, link=NULL WHERE agent_id=?", (ts, agent))
        return None
    urls, other = _link_part(artifact)
    try:
        if NO_CHAT.match(_text_of(message)):
            raise ValueError("nejednoznačná odpověď: buď odkaz, nebo NO CHAT")
        if len(urls) != 1 or other:
            raise ValueError("chybí odkaz: pošli právě jeden artifact_url" if not urls else
                             "pošli právě jeden artifact_url (text je povolen, jiné části ne)")
        link = check_link(urls[0])
    except ValueError as e:
        try:
            n = max(0, int(row["rejects"])) + 1
        except (TypeError, ValueError):  # a damaged value counts as 0
            n = 1
        conn.execute("UPDATE chat_link_asks SET rejects=? WHERE agent_id=?", (n, agent))
        if n >= MAX_REJECTS:
            return {"state": store.FAILED, "artifact": None,
                    "note": f"Odkaz nebyl uložen: {e}. Úkol končí; admin se může zeptat znovu."}
        return {"state": store.INPUT_REQUIRED, "artifact": None,
                "note": f"Odkaz nebyl uložen: {e}. Pošli opravený odkaz (dokonči úkol znovu s artifact_url), "
                        f"nebo NO CHAT. Pokus {n} z {MAX_REJECTS}."}
    current = agent_profile.get_in(conn, agent)["chatUrl"]
    mine = conn.execute("SELECT 1 FROM chat_link_asks WHERE agent_id=? AND link=?", (agent, current)).fetchone()
    if current and not mine:
        conn.execute("UPDATE chat_link_asks SET answer='link', answered_at=? WHERE agent_id=?", (ts, agent))
        return {"state": None, "artifact": None,
                "note": "Odkaz nebyl přepsán: u agenta už je odkaz nastavený adminem."}
    agent_profile.set_chat_url_in(conn, agent, link, agent)
    conn.execute("UPDATE chat_link_asks SET answer='link', answered_at=?, link=? WHERE agent_id=?", (ts, link, agent))
    return None


# --- status for boarding and Helm -----------------------------------------------------------------

def status_map(conn=None) -> dict[str, str]:
    """agent -> done | noChat | waiting | unanswered | notAsked. Empty when the switch is off."""
    if not enabled():
        return {}
    if conn is None:
        with store.connect() as c:
            return status_map(c)
    _ensure(conn)
    links = {r["agent_id"] for r in conn.execute("SELECT agent_id FROM agent_profile WHERE chat_url!=''")} \
        if agent_profile._table(conn) else set()
    asks = {r["agent_id"]: r for r in conn.execute(
        """SELECT k.agent_id, k.answer, t.state FROM chat_link_asks k LEFT JOIN tasks t ON t.id=k.task_id
             JOIN agents g ON g.id=k.agent_id WHERE k.asked_at >= g.created_at""")}
    out = {}
    for r in conn.execute("SELECT id FROM agents WHERE id != 'admin'"):
        a = r["id"]
        if a in links:
            out[a] = "done"
        elif a in asks:
            row = asks[a]
            out[a] = ("noChat" if row["answer"] == "none" else
                      "waiting" if row["state"] and row["state"] not in store.TERMINAL else "unanswered")
        else:
            out[a] = "notAsked"
    return out


def step_info(agent_id: str, conn) -> tuple[str, str, str | None]:
    """(status, human detail, time) for the boarding checklist."""
    st = status_map(conn).get(agent_id, "notAsked")
    if st == "done":
        row = conn.execute("SELECT updated_by, updated_at FROM agent_profile WHERE agent_id=?", (agent_id,)).fetchone()
        by = row["updated_by"] if row else ""
        return st, "Set by the agent itself" if by == agent_id else f"Set by {by or 'admin'}", row["updated_at"] if row else None
    row = conn.execute("SELECT task_id, asked_at, answered_at FROM chat_link_asks WHERE agent_id=?",
                       (agent_id,)).fetchone()
    if st == "noChat":
        return st, "The agent answered NO CHAT", row["answered_at"]
    if st == "waiting":
        return st, f"Waiting for the agent's answer (task {row['task_id']})", row["asked_at"]
    if st == "unanswered":
        return st, "The task ended without a link; ask again: POST /admin/boarding/{id}/chat-link", row["asked_at"]
    agent = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    why = ineligible(conn, agent) if agent else None
    if why:
        return "skipped", f"Not asked: {why}", None
    return "waiting", "Not asked yet (task is created when the agent is not paused)", None


def exclude_sql(alias: str = "") -> str:
    """SQL fragment keeping the hub's chat-link tasks out of any count of waiting work (same text as inlined)."""
    col = f"{alias}." if alias else ""
    return f"NOT (COALESCE({col}skill,'')='{SKILL}' AND {col}from_agent='hub')"
