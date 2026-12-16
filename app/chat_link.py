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

Version 2 (17 Dec 2026): five optional ways to open the chat (web, desktop, android, iphone, other). The ask row has
a ``version``; an agent asked with an older text is asked once more (the old open task is closed as replaced, nothing
is woken) and never again by itself. ``fields`` records which values an agent itself stored, so the admin's values
are never overwritten or cleared by an agent.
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
    rejects     INTEGER NOT NULL DEFAULT 0,
    fields      TEXT,
    version     INTEGER NOT NULL DEFAULT 1
)"""
VERSION = 2  # the version of the ask (text and fields); an older row is asked once more
KEYS = {"web": "chatUrl", "desktop": "chatDesktop", "android": "chatAndroid", "iphone": "chatIphone",
        "other": "chatOther"}


def is_system(skill, sender) -> bool:
    """The skill counts only on a task the hub itself created (the recorded sender, not text an agent can set)."""
    return skill == SKILL and sender == "hub"


def reserved(skill) -> bool:
    return isinstance(skill, str) and skill.strip().lower() == SKILL


def enabled() -> bool:
    return os.environ.get("HUB_CHAT_LINK_TASKS", "").strip().lower() == "on"


def init() -> None:
    with store.connect() as conn:
        _ensure(conn)


def _ensure(conn) -> None:
    """The table, and on an older one the two added columns (existing rows and values are untouched)."""
    conn.execute(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(chat_link_asks)")}
    if "fields" not in have:
        conn.execute("ALTER TABLE chat_link_asks ADD COLUMN fields TEXT")
    if "version" not in have:
        conn.execute("ALTER TABLE chat_link_asks ADD COLUMN version INTEGER NOT NULL DEFAULT 1")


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
    return ("Marek chce na kartě tvého agenta v Helmu ikony, které otevřou tvůj vlastní chat. "
            "Pošli jen to, co skutečně otevře TVŮJ vlastní chat nebo automatizaci pro Marka. Nehádej, nevymýšlej "
            "adresy a nepiš token, klíč ani heslo. Pět položek, každá volitelná: web (https odkaz), desktop, android, "
            "iphone (https odkaz, nebo odkaz aplikace přesně ve tvaru grokbot://app/v1/agent?id=<uuid>), other "
            "(prostý text, nejvýš 200 znaků, bez odkazu, např. kde chat najít). Stejný odkaz smíš uvést pro víc "
            "platforem. Odpověz dokončením úkolu (a2a_update, state=completed): web dej do artifact_url a ostatní "
            'jako JSON v jedné textové části, např. {"web":"https://<server>/<tvůj-chat>","desktop":"<odkaz>",'
            '"android":"<odkaz>","iphone":"<odkaz>","other":"<text>"}; co nepodporuješ, vynech. Jedna chybná položka '
            "= nic se neuloží a odpověď řekne každou chybu. Když nic nefunguje, dokonči textem NO CHAT (nebo úkol "
            "odmítni). Povolené servery pro https: " + ", ".join(hosts()) + ". Tento úkol tě neprobouzí; vyřiď ho, "
            "až budeš příště pracovat.")


def _close_replaced(conn, task_id: str, new_id: str, ts: str) -> None:
    """The hub closes an older open chat-link task of its own as replaced. Nobody is woken."""
    t = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not t or t["state"] in store.TERMINAL or not is_system(t["skill"], t["from_agent"]):
        return
    conn.execute("UPDATE tasks SET state=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                 (store.CANCELED, ts, task_id))
    store._insert_message(conn, task_id, "hub", store.ROLE_USER, {
        "messageId": str(uuid.uuid4()), "role": store.ROLE_USER,
        "parts": [{"text": f"Nahrazeno novým úkolem {new_id}: tenhle už nevyřizuj."}]})
    store._event(conn, task_id, "hub", "canceled", {"replacedBy": new_id})


def _create(conn, agent: str, by: str) -> str:
    from . import dispatch
    ts = store.now()
    task_id = dispatch.post_escalation(conn, _text(), {"chatLink": {"system": True, "version": VERSION}}, ts,
                                       to=agent, skill=SKILL, context=CONTEXT, sender="hub")
    if not task_id:  # pragma: no cover - agent checked by the caller
        raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
    # Never earlier than the registration: with a clock that stepped back, the sweep would ask again on every tick.
    created = conn.execute("SELECT created_at FROM agents WHERE id=?", (agent,)).fetchone()["created_at"]
    old = conn.execute("SELECT task_id, asked_at FROM chat_link_asks WHERE agent_id=?", (agent,)).fetchone()
    if old:
        if old["asked_at"] < created:  # left behind by an agent that was deleted: nothing of it carries over
            conn.execute("DELETE FROM chat_link_asks WHERE agent_id=?", (agent,))
        else:
            _close_replaced(conn, old["task_id"], task_id, ts)
    conn.execute(
        """INSERT INTO chat_link_asks(agent_id, task_id, asked_at, asked_by, version) VALUES (?,?,?,?,?)
           ON CONFLICT(agent_id) DO UPDATE SET task_id=excluded.task_id, asked_at=excluded.asked_at,
             asked_by=excluded.asked_by, answer=NULL, answered_at=NULL, rejects=0, version=excluded.version""",
        (agent, task_id, max(ts, created), by, VERSION))
    return task_id


def sweep(conn=None) -> list[str]:
    """Ask every eligible agent not asked with the current text. Idempotent and cheap; paused agents wait for resume.

    One transaction: the old task is closed, the new one made and the row moved to the new version together, so a
    restart in the middle leaves either all of it or none, and an answer to the old task is serialised with it."""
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
             (SELECT 1 FROM chat_link_asks k WHERE k.agent_id=a.id AND k.asked_at >= a.created_at AND k.version >= ?)
           ORDER BY a.id""", (VERSION,)).fetchall()  # older text, or a row of a deleted agent: asked once more
    for agent in rows:
        if ineligible(conn, agent) or agent["id"] in paused:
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
    """The explicit admin call: ask again (a new task only when none is open). Values the admin set stay his."""
    if not enabled():
        raise store.HubError("CONFLICT", "HUB_CHAT_LINK_TASKS is off", 409)
    with store.tx() as conn:
        _ensure(conn)
        if agent_id in ("admin", "hub") or not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone():
            raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
        row = conn.execute("SELECT task_id FROM chat_link_asks WHERE agent_id=?", (agent_id,)).fetchone()
        if row:
            t = conn.execute("SELECT state FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
            if t and t["state"] not in store.TERMINAL:
                return {"agent": agent_id, "task": row["task_id"], "created": False}
        return {"agent": agent_id, "task": _create(conn, agent_id, by), "created": True}


# --- the answer --------------------------------------------------------------------------------

def _parts(artifact) -> tuple[list[str], list[str], bool]:
    """(urls, texts, whether any other kind of part sits in the artifact)."""
    urls, texts, other = [], [], False
    for part in (artifact or {}).get("parts") or []:
        if isinstance(part, dict) and set(part) == {"url"} and isinstance(part["url"], str):
            urls.append(part["url"])
        elif isinstance(part, dict) and set(part) == {"text"} and isinstance(part["text"], str):
            texts.append(part["text"])
        else:
            other = True
    return urls, texts, other


def _message_texts(message) -> list[str]:
    return [p["text"] for p in (message or {}).get("parts") or []
            if isinstance(p, dict) and isinstance(p.get("text"), str)]


def _json_object(text: str):
    """The JSON object in a text part (bare or in a ```json fence), else None: other text is only a note."""
    t = text.strip()
    m = re.fullmatch(r"```(?:json)?[ \t]*\n?(.*?)\n?[ \t]*```", t, re.S | re.I)
    if m:
        t = m.group(1).strip()
    if not t.startswith("{"):
        return None
    try:
        value = json.loads(t)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def check_value(key: str, value) -> str:
    """One answer field checked as an agent's (ValueError with the reason)."""
    if not isinstance(value, str):
        raise ValueError("musí být text nebo null")
    if key == "other":
        try:
            out = agent_profile.check_other(value)
        except store.HubError as e:
            raise ValueError(e.message) from None
        if not out:
            raise ValueError("prázdný text")
        return out
    if key != "web" and (app := agent_profile.check_app_link(value)):
        return app
    if not value.strip().lower().startswith("https://"):
        raise ValueError("jen https odkaz" if key == "web" else "jen https odkaz nebo schválený odkaz aplikace")
    return check_link(value.strip())


def parse_answer(message, artifact) -> tuple[dict, dict, bool]:
    """(fields {API field: checked value}, errors {key: reason}, no_chat). Nothing is stored here."""
    urls, art_texts, other = _parts(artifact)
    msg_texts = _message_texts(message)
    errors: dict[str, str] = {}
    objs = [o for o in (_json_object(t) for t in art_texts + msg_texts) if o is not None]
    if len(objs) > 1:
        errors["json"] = "pošli jen jeden JSON objekt"
    if other:
        errors["artifact"] = "artefakt smí mít jen části url a text"
    if len(urls) > 1:
        errors["web"] = "víc než jeden artifact_url"
    given: dict[str, object] = {}
    if urls and "web" not in errors:
        given["web"] = urls[0]
    if len(objs) == 1:
        for key, value in objs[0].items():
            if key not in KEYS:
                errors[str(key)[:40]] = "neznámý klíč (povoleno: " + ", ".join(KEYS) + ")"
            elif value in (None, ""):
                continue  # missing or null = not supported
            elif key == "web" and "web" in given and given["web"] != value:
                errors["web"] = "artifact_url a web v JSON se liší"
            else:
                given[key] = value
    fields: dict[str, str] = {}
    for key, value in given.items():
        if key in errors:
            continue
        try:
            fields[KEYS[key]] = check_value(key, value)
        except ValueError as e:
            errors[key] = str(e)
    no_chat = any(NO_CHAT.match(t) for t in msg_texts + art_texts)
    if no_chat and (given or errors):
        errors["NO CHAT"] = "nejednoznačná odpověď: buď položky, nebo NO CHAT"
    if not given and not errors and not no_chat:
        errors["odpověď"] = "chybí položky (web, desktop, android, iphone, other) i NO CHAT"
    return fields, errors, no_chat and not given and not errors


def _own(row) -> dict:
    """What the agent itself stored ({API field: value}); an old row only knew the web link."""
    try:
        rec = json.loads(row["fields"]) if row["fields"] else None
    except ValueError:
        rec = None
    if not isinstance(rec, dict):
        rec = {"chatUrl": row["link"]} if row["link"] else {}
    return {k: v for k, v in rec.items() if k in agent_profile.CHAT_FIELDS and isinstance(v, str)}


def judge(conn, t, caller: str, admin: bool, state, message, artifact) -> dict | None:
    """Called inside ``store.post_event`` for a chat-link task, before its state is written.

    Only the real recipient (not the admin) completing or rejecting the task counts, and only on the agent's current
    task. All or nothing: a bad field means nothing is stored and the task names every bad field (no wake, no loop:
    after MAX_REJECTS it fails). Per field, a value the admin set is never overwritten or cleared; an agent's own
    earlier values are replaced by the new answer (a field left out is cleared)."""
    if (not is_system(t["skill"], t["from_agent"]) or admin or caller != t["to_agent"]
            or state not in (store.COMPLETED, store.REJECTED)):
        return None
    _ensure(conn)
    ts, agent = store.now(), t["to_agent"]
    row = conn.execute("SELECT * FROM chat_link_asks WHERE agent_id=?", (agent,)).fetchone()
    if not row or row["task_id"] != t["id"]:
        return None  # an older task: nothing to record
    if state == store.REJECTED:
        conn.execute("UPDATE chat_link_asks SET answer='none', answered_at=? WHERE agent_id=?", (ts, agent))
        return None
    fields, errors, no_chat = parse_answer(message, artifact)
    if errors:
        try:
            n = max(0, int(row["rejects"])) + 1
        except (TypeError, ValueError):  # a damaged value counts as 0
            n = 1
        conn.execute("UPDATE chat_link_asks SET rejects=? WHERE agent_id=?", (n, agent))
        why = "; ".join(f"{k}: {v}" for k, v in errors.items())
        if n >= MAX_REJECTS:
            return {"state": store.FAILED, "artifact": None,
                    "note": f"Nic nebylo uloženo. Chyby: {why}. Úkol končí; admin se může zeptat znovu."}
        return {"state": store.INPUT_REQUIRED, "artifact": None,
                "note": f"Nic nebylo uloženo. Chyby: {why}. Pošli opravenou odpověď (dokonči úkol znovu), "
                        f"nebo NO CHAT. Pokus {n} z {MAX_REJECTS}."}
    if no_chat:
        conn.execute("UPDATE chat_link_asks SET answer='none', answered_at=? WHERE agent_id=?", (ts, agent))
        return None
    cur, rec = agent_profile.full_in(conn, agent), _own(row)
    change, skipped = {}, []
    for field in agent_profile.CHAT_FIELDS:
        mine = cur[field] is None or rec.get(field) == cur[field]
        given = fields.get(field)
        if not mine:  # the admin's value: untouched, whatever the agent says
            if given is not None and given != cur[field]:
                skipped.append(field)
            continue
        if given != cur[field]:
            change[field] = given
        if given is None:
            rec.pop(field, None)
        else:
            rec[field] = given
    if change:
        agent_profile.set_chat_fields_in(conn, agent, change, agent)
    after = {**cur, **change}
    conn.execute("UPDATE chat_link_asks SET answer=?, answered_at=?, fields=?, link=? WHERE agent_id=?",
                 ("link" if any(after[f] for f in agent_profile.CHAT_FIELDS) else "none", ts, json.dumps(rec),
                  rec.get("chatUrl"), agent))
    if skipped:
        return {"state": None, "artifact": None,
                "note": "Nepřepsáno, hodnotu nastavil admin: " + ", ".join(skipped) + "."}
    return None


def admin_touched(conn, agent_id: str, fields: set[str]) -> None:
    """The admin set or cleared these fields: they are his now, so an agent's record of them is dropped."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_link_asks'").fetchone():
        return
    _ensure(conn)
    row = conn.execute("SELECT * FROM chat_link_asks WHERE agent_id=?", (agent_id,)).fetchone()
    if not row:
        return
    rec = _own(row)
    for f in fields:
        rec.pop(f, None)
    conn.execute("UPDATE chat_link_asks SET fields=?, link=? WHERE agent_id=?",
                 (json.dumps(rec), rec.get("chatUrl"), agent_id))


# --- status for boarding and Helm -----------------------------------------------------------------

def status_map(conn=None) -> dict[str, str]:
    """agent -> done | noChat | waiting | unanswered | notAsked. Empty when the switch is off.

    done = at least one chat field is set (by the agent or the admin)."""
    if not enabled():
        return {}
    if conn is None:
        with store.connect() as c:
            return status_map(c)
    _ensure(conn)
    links = {a for a, prof in agent_profile.all_in(conn).items()
             if any(prof[f] for f in agent_profile.CHAT_FIELDS)}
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
