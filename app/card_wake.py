"""Owner-initiated wake controls. Never generate a reply on another agent's behalf."""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import spawner, store

log = logging.getLogger("acp-hub")
SKILL = "helm-inbox-check"
MAX_REPLY = 160
FLEET_DAILY_CAP = 5
DOBBIEDOT = "dobbiedot"
DOBBIEDOT_HOURLY_CAP = 2  # Match the GitHub-triggered worker's existing hourly run limit.
ROUTE_KEY = re.compile(r"[a-z][a-z0-9-]{1,63}")
HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}")
DEDUP = re.compile(r"[0-9a-f]{64}")
GITHUB_REPO = re.compile(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9_.-]{0,99}")
GITHUB_ROOT = "https://api.github.com/repos/"
SCHEMA = """
CREATE TABLE IF NOT EXISTS card_wakes (
    seq INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
    request_key TEXT NOT NULL UNIQUE,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    transport TEXT NOT NULL,
    created_at TEXT NOT NULL,
    phase TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS card_wakes_recent ON card_wakes(created_at);
"""
INBOX_INSTRUCTION = (
    "Check your ACP Hub inbox. Reply here with a single short status (max 160 characters), "
    "such as 'Inbox checked: 2 messages pending.' Handle existing tasks in their original threads. "
    "This check is not approval for any work."
)


@dataclass(frozen=True)
class Wake:
    seq: int
    task_id: str
    agent_id: str
    transport: str


@dataclass(frozen=True)
class Route:
    transport: str
    url: str
    token: str


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def _token_name(agent: str) -> str:
    return "HUB_CARD_WAKE_TOKEN_" + agent.upper().replace("-", "_")


def routes() -> dict[str, Route]:
    """Static operator-owned routes only. Never accept a URL or token in a click."""
    if os.getenv("HUB_CARD_WAKE_ENABLED") != "true":
        return {}
    raw = os.getenv("HUB_CARD_WAKE_ROUTES", "{}")
    try:
        specs = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(specs, dict):
        return {}
    allowed = {h.strip().lower() for h in os.getenv("HUB_CARD_WAKE_ALLOWED_HOSTS", "").split(",") if h.strip()}
    gh_repos = {name.strip().lower() for name in os.getenv("HUB_CARD_WAKE_GITHUB_REPOS", "").split(",")
                if name.strip()}
    claude = spawner.routes()
    found = {}
    for agent, item in specs.items():
        if not ROUTE_KEY.fullmatch(agent) or not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "claude" and agent.startswith("claude-") and agent in claude:
            token = os.getenv(spawner.token_env_name(agent), "").strip()
            if len(token) >= 20:
                found[agent] = Route(kind, claude[agent], token)
        if kind == "github_pr":
            repo, pr = item.get("repo"), item.get("pr")
            token = os.getenv(_token_name(agent), "").strip()
            if isinstance(repo, str):
                repo = repo.lower()
                if (repo in gh_repos and GITHUB_REPO.fullmatch(repo) and type(pr) is int and 0 < pr < 10**9
                        and len(token) >= 20 and not any(ch.isspace() for ch in token)):
                    found[agent] = Route(kind, GITHUB_ROOT + repo + "/pulls/" + str(pr), token)
        if kind != "webhook":
            continue
        url = item.get("url")
        token = os.getenv(_token_name(agent), "").strip()
        if not isinstance(url, str) or len(url) > 2048 or len(token) < 20 or any(ch.isspace() for ch in url + token):
            continue
        try:
            p = urllib.parse.urlsplit(url)
            host = p.hostname or ""
            if (p.scheme == "https" and p.port in (None, 443) and p.path.startswith("/") and p.path != "/"
                    and not (p.username or p.password or p.fragment)
                    and HOST.fullmatch(host) and host in allowed):
                found[agent] = Route(kind, url, token)
        except ValueError:
            continue
    return found


def cooldown_seconds(agent: str) -> int:
    return 600 if agent == DOBBIEDOT else 86400


def _available_again(conn, agent: str, now: str) -> str | None:
    cooldown = cooldown_seconds(agent)
    window = 3600 if agent == DOBBIEDOT else cooldown
    count = DOBBIEDOT_HOURLY_CAP if agent == DOBBIEDOT else 1
    recent = conn.execute(
        """SELECT created_at FROM card_wakes
           WHERE agent_id=? AND created_at>=? ORDER BY created_at DESC LIMIT ?""",
        (agent, _shift_timestamp(now, -window), count),
    ).fetchall()
    if not recent:
        return None
    again = _shift_timestamp(recent[0]["created_at"], cooldown)
    if agent == DOBBIEDOT and len(recent) == DOBBIEDOT_HOURLY_CAP:
        again = max(again, _shift_timestamp(recent[-1]["created_at"], 3600))
    return again if again > now else None


def _shift_timestamp(timestamp: str, seconds: int) -> str:
    value = datetime.fromisoformat(timestamp.replace("Z", "+00:00")) + timedelta(seconds=seconds)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def cooldown_status(agents: set[str]) -> dict[str, str | None]:
    if not agents:
        return {}
    with store.connect() as conn:
        ts = store.now()
        return {agent: _available_again(conn, agent, ts) for agent in agents}


def _write_phase(conn, wake: Wake, phase: str) -> None:
    conn.execute("UPDATE card_wakes SET phase=? WHERE seq=?", (phase, wake.seq))
    store._write_helm_wake(conn, wake.task_id, phase)


def prepare(agent: str, request_key: str) -> tuple[dict, Wake | None]:
    if not isinstance(request_key, str) or not DEDUP.fullmatch(request_key):
        raise store.HubError("INVALID_PARAMS", "Invalid wake request ID")
    route = routes().get(agent)
    with store.tx() as conn:
        existing = conn.execute("SELECT agent_id, task_id FROM card_wakes WHERE request_key=?", (request_key,)).fetchone()
        if existing:
            if existing["agent_id"] != agent:
                raise store.HubError("WAKE_KEY_CONFLICT", "Wake request does not match recipient", 409)
            return store._task_dict(conn, store._load(conn, existing["task_id"])), None
        if not route:
            raise store.HubError("WAKE_NOT_CONFIGURED", "No approved wake route", 409)
        if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent,)).fetchone():
            raise store.HubError("AGENT_NOT_FOUND", "Agent is not registered", 404)
        policy = store._read_pace(conn)
        levers = policy["levers"]
        if (not levers["spawn"] or store._agent_dispatch_blocked(policy, agent)
                or (route.transport == "claude" and not spawner.enabled())):
            raise store.HubError("WAKE_PAUSED", "Current pace blocks waking", 409)
        ts = store.now()
        if conn.execute(
            "SELECT 1 FROM tasks WHERE to_agent=? AND state=? AND lease_until >= ? LIMIT 1",
            (agent, store.WORKING, ts),
        ).fetchone():
            raise store.HubError("WAKE_ACTIVE", "Agent already has an active task", 409)
        if _available_again(conn, agent, ts):
            raise store.HubError("WAKE_BUDGET", "Agent wake allowance used", 429)
        for seconds, ceiling in (
            (3600, min(levers["maxHour"], spawner._int_env("HUB_SPAWN_MAX_PER_HOUR", 6))),
            (86400, min(levers["maxDay"], spawner._int_env("HUB_SPAWN_MAX_PER_DAY", 30))),
        ):
            since = store._ago(seconds)
            attempts = conn.execute("SELECT COUNT(*) FROM card_wakes WHERE created_at>=?", (since,)).fetchone()[0]
            other = conn.execute(
                "SELECT COUNT(*) FROM spawns WHERE status IN ('pending','ok') AND created_at>=?", (since,)
            ).fetchone()[0]
            if (seconds == 86400 and attempts >= FLEET_DAILY_CAP) or attempts + other >= ceiling:
                raise store.HubError("WAKE_BUDGET", "Fleet wake allowance used", 429)
        task_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO tasks(id,context_id,from_agent,to_agent,skill,state,metadata_json,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (task_id, task_id, "admin", agent, SKILL, store.SUBMITTED,
             json.dumps({"helmWake": {"phase": "pending", "at": ts}, "helmWakeTransport": route.transport}), ts, ts),
        )
        store._insert_message(conn, task_id, "admin", store.ROLE_USER, {"parts": [{"text": INBOX_INSTRUCTION}]})
        seq = conn.execute(
            """INSERT INTO card_wakes(task_id,request_key,agent_id,transport,created_at,phase)
               VALUES (?,?,?,?,?,'pending')""",
            (task_id, request_key, agent, route.transport, ts),
        ).lastrowid
        store._event(conn, task_id, "hub", "card_wake_reserved", {"agent": agent, "transport": route.transport})
        return store._task_dict(conn, store._load(conn, task_id)), Wake(seq, task_id, agent, route.transport)


def _begin(wake: Wake) -> Route | None:
    with store.tx() as conn:
        row = conn.execute("SELECT phase FROM card_wakes WHERE seq=? AND task_id=?", (wake.seq, wake.task_id)).fetchone()
        if not row or row["phase"] != "pending":
            return None
        t = store._load(conn, wake.task_id)
        policy = store._read_pace(conn)
        route = routes().get(wake.agent_id)
        levers = policy["levers"]
        if (t["state"] != store.SUBMITTED or not levers["spawn"] or min(levers["maxHour"], levers["maxDay"]) <= 0
                or store._agent_dispatch_blocked(policy, wake.agent_id)
                or not route or route.transport != wake.transport
                or (route.transport == "claude" and not spawner.enabled())):
            _write_phase(conn, wake, "held")
            return None
        conn.execute("UPDATE card_wakes SET phase='dispatching' WHERE seq=?", (wake.seq,))
        return route


def _post_webhook(route: Route, task_id: str) -> bool:
    request = urllib.request.Request(
        route.url, method="POST",
        data=json.dumps({"taskId": task_id}, separators=(",", ":")).encode(),
        headers={"Authorization": "Bearer " + route.token, "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(spawner._NoRedirect())
    with opener.open(request, timeout=12) as response:
        return 200 <= response.status < 300


class GitHubWakeDestinationRejected(Exception):
    """The configured PR is no longer a safe signal destination."""


def _post_github(route: Route, task_id: str) -> bool:
    # Do not log the response, credentials, or GitHub content. A repo that has
    # become public (or a PR that has closed/merged) must not receive signals.
    repo, _, pr_text = route.url.removeprefix(GITHUB_ROOT).partition("/pulls/")
    if not route.url.startswith(GITHUB_ROOT) or not GITHUB_REPO.fullmatch(repo) or not pr_text.isdecimal():
        raise GitHubWakeDestinationRejected
    headers = {
        "Authorization": "Bearer " + route.token, "Accept": "application/vnd.github+json",
        "Content-Type": "application/json", "X-GitHub-Api-Version": "2026-03-10",
        "User-Agent": "Animarium-Helm-Wake",
    }
    opener = urllib.request.build_opener(spawner._NoRedirect())
    read_req = urllib.request.Request(route.url, method="GET", headers=headers)
    with opener.open(read_req, timeout=8) as response:
        payload = json.loads(response.read(256 * 1024))
    if not isinstance(payload, dict):
        raise GitHubWakeDestinationRejected
    base = payload.get("base") or {}
    repo_data = base.get("repo") if isinstance(base, dict) else None
    if (payload.get("state") != "open" or payload.get("draft") is not True
            or payload.get("number") != int(pr_text) or not isinstance(repo_data, dict)
            or repo_data.get("private") is not True or str(repo_data.get("full_name", "")).lower() != repo):
        raise GitHubWakeDestinationRejected
    comment_url = GITHUB_ROOT + repo + "/issues/" + pr_text + "/comments"
    comment_req = urllib.request.Request(
        comment_url, method="POST", headers=headers,
        data=json.dumps({"body": "helm-wake-v1 " + task_id}, separators=(",", ":")).encode(),
    )
    with opener.open(comment_req, timeout=12) as response:
        return response.status == 201


def send(wake: Wake) -> None:
    try:
        route = _begin(wake)
        if route is None:
            return
        try:
            if route.transport == "claude":
                result = spawner._post_fire(route.url, route.token, f"role={wake.agent_id} task={wake.task_id}")
                url = result.get("claude_code_session_url") if isinstance(result, dict) else None
                accepted = isinstance(url, str) and url.startswith("https://claude.ai/")
            elif route.transport == "github_pr":
                accepted = _post_github(route, wake.task_id)
            else:
                accepted = _post_webhook(route, wake.task_id)
            phase = "sent" if accepted else "unconfirmed"
        except GitHubWakeDestinationRejected:
            phase = "rejected"
        except urllib.error.HTTPError as error:
            phase = "rejected" if error.code in {400, 401, 403, 404, 422, 429} else "unconfirmed"
        except (OSError, ValueError):
            phase = "unconfirmed"
        with store.tx() as conn:
            _write_phase(conn, wake, phase)
            store._event(conn, wake.task_id, "hub", "card_wake_outcome", {"phase": phase})
    except Exception:
        log.error("card wake could not be reconciled task=%s", wake.task_id)
