"""Owner-initiated wake controls. Never generate a reply on another agent's behalf."""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from . import agent_profile, dispatch, pace, spawner, store

log = logging.getLogger("acp-hub")
SKILL = "helm-inbox-check"
RELAY_SKILL = "helm-wake-relay"  # to the agent that wakes another one (agent_profile.wakeVia)
MAX_REPLY = 160
FLEET_DAILY_CAP = 5
DOBBIEDOT = "dobbiedot"
DOBBIEDOT_HOURLY_CAP = 2  # Match the GitHub-triggered worker's existing hourly run limit.
# Inbound operator credential for POST /admin/agents/{id}/wake. Distinct from DobbieDot's MCP
# identity and from HUB_CARD_WAKE_TOKEN_DOBBIEDOT (outbound GitHub/webhook token used to wake DobbieDot).
WAKE_OP_AGENT = "dobbiedot-wake-op"
WAKE_OP_TOKEN_ENV = "HUB_WAKE_OP_TOKEN_DOBBIEDOT"
WAKE_SCOPE = "wake"
HELMDECK_OFFICERS_ENV = "HUB_HELMDECK_OFFICERS"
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
RELAY_INSTRUCTION = (
    "Helm asks you to wake {agent}: it should check its ACP Hub inbox (inbox-check task {task}). "
    "Wake it the way you were set up to, sending ids only. Reply here with one short status (max 160 characters). "
    "This is not approval for any work."
)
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
    relay_task_id: str = ""


@dataclass(frozen=True)
class Route:
    transport: str  # claude | gateway | webhook | github_pr
    url: str
    token: str
    role: str = ""  # claude: the Claude role whose run serves this agent (an alias such as fleetclaude -> claude-hook)
    fallback: "Route | None" = None  # dispatch "a>b": tried only after a definite non-delivery of the first
    source: str = "explicit"  # explicit (HUB_CARD_WAKE_ROUTES) | dispatch (HUB_DISPATCH_WAKE_TARGETS) | via
    inner: "Route | None" = None  # via: the waker's own route; role is then the waker's id

    @property
    def path(self) -> str:
        """The wake path that pays: for a relay, the waker's transport."""
        return self.inner.transport if self.transport == "via" and self.inner else self.transport


# Per wake path budgets (Marek, 10 Dec 2026, claude-sync #79). A gateway webhook costs almost nothing, so it gets a
# short per-agent cooldown and shares the dispatcher's daily fleet cap. A Claude run is paid: spawner caps plus a
# per-role cooldown. Explicit webhook and GitHub routes keep the original 24 h cooldown and FLEET_DAILY_CAP.
GATEWAY_COOLDOWN_DEFAULT = 900
CLAUDE_COOLDOWN_DEFAULT = 3600
FOLLOW_DISPATCH = "HUB_CARD_WAKE_FOLLOW_DISPATCH"
HOOKED_TTL = 60
_hooked_cache: dict = {"url": None, "at": 0.0, "keys": None}
_UNSET = object()


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def _token_name(agent: str) -> str:
    return "HUB_CARD_WAKE_TOKEN_" + agent.upper().replace("-", "_")


def helmdeck_officers() -> frozenset[str]:
    """Exact officer ids from ``HUB_HELMDECK_OFFICERS``.

    Comma-separated, case-insensitive, surrounding whitespace ignored. Wildcards
    (``*`` or a glob such as ``claude-*``) are dropped, never expanded. Unset,
    empty, or only-wildcard values yield an empty set so the operator credential
    fails closed.
    """
    raw = os.getenv(HELMDECK_OFFICERS_ENV, "")
    allowed: set[str] = set()
    for part in raw.split(","):
        agent = part.strip().lower()
        if not agent or agent == "admin" or agent == WAKE_OP_AGENT:
            continue
        if "*" in agent or not ROUTE_KEY.fullmatch(agent):
            continue
        allowed.add(agent)
    return frozenset(allowed)


def operator_may_wake(agent: str) -> bool:
    """True only when ``agent`` is an exact helm-deck officer id."""
    officers = helmdeck_officers()
    if not officers:
        return False
    return isinstance(agent, str) and agent.strip().lower() in officers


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


def env_key(agent: str) -> str:
    """claude-ragw -> CLAUDE_RAGW, the suffix of the gateway's MCP_WEBHOOK_URL_<KEY>."""
    return re.sub(r"[^A-Z0-9]", "_", agent.upper())


def gateway_hooked() -> frozenset[str] | None:
    """Env keys of the identities that have a webhook on the gateway, or None when unknown.

    Read from the gateway's GET /internal/v1/wake-targets (keys only, never URLs) with the dispatcher's wake
    token, cached for a minute. None (gateway not configured, an older gateway, or an error) means the hub cannot
    tell: the button then stays available and an agent without a webhook answers no_route.
    """
    target = dispatch._gateway_target()
    if not target or not target[0].endswith("/wake"):
        return None
    url, token = target
    now = time.monotonic()
    if _hooked_cache["url"] == url and now - _hooked_cache["at"] < HOOKED_TTL:
        return _hooked_cache["keys"]
    keys = None
    request = urllib.request.Request(url + "-targets", method="GET", headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.build_opener(spawner._NoRedirect()).open(request, timeout=3) as response:
            data = json.loads(response.read(65536)) if response.status == 200 else None
        raw = data.get("keys") if isinstance(data, dict) else None
        if isinstance(raw, list) and all(isinstance(k, str) for k in raw):
            keys = frozenset(raw)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        keys = None
    _hooked_cache.update(url=url, at=now, keys=keys)
    return keys


def _dispatch_option(kind: str, agent: str, hooked) -> Route | None:
    """One dispatch wake target as a card route, or None when it is not configured for this agent."""
    if kind.startswith("digest:"):
        kind = "gateway"  # A click is an explicit request: wake the agent itself, not its lead's digest.
    if kind == "spawner":
        claude = spawner.routes()
        role = agent if agent in claude else spawner.aliases().get(agent)
        if not role:
            return None
        token = os.getenv(spawner.token_env_name(role), "").strip()
        return Route("claude", claude[role], token, role=role, source="dispatch") if len(token) >= 20 else None
    if kind == "gateway":
        target = dispatch._gateway_target()
        if not target or (hooked is not None and env_key(agent) not in hooked):
            return None
        return Route("gateway", target[0], target[1], source="dispatch")
    return None


def _own_route(agent: str, hooked) -> Route | None:
    """The agent's own route: explicit, else its dispatch wake target. Never a relay (no chains)."""
    explicit = routes().get(agent)
    if explicit:
        return explicit
    options = [o for o in (_dispatch_option(k.strip(), agent, hooked) for k in dispatch._target_raw(agent).split(">"))
               if o is not None]
    if not options:
        return None
    return replace(options[0], fallback=options[1]) if len(options) > 1 else options[0]


def resolve(agent: str, *, require_enabled: bool = True, hooked=_UNSET) -> Route | None:
    """The route Helm's Wake up uses for this agent.

    An explicit HUB_CARD_WAKE_ROUTES entry wins, then a waker set in boarding (agent_profile.wakeVia: the waker
    gets a relay task through its own route). Otherwise, with HUB_CARD_WAKE_FOLLOW_DISPATCH=true, the agent's
    dispatch wake target (HUB_DISPATCH_WAKE_TARGETS) decides: spawner (aliases included), gateway, digest:<lead>
    (the agent's own webhook), and a>b with b as fallback. require_enabled=False answers "is there a wake path at
    all" for boarding, whatever the button's switches say.
    """
    explicit = routes().get(agent)
    if explicit:
        return explicit
    enabled = os.getenv("HUB_CARD_WAKE_ENABLED") == "true"
    if require_enabled and not enabled:
        return None
    if hooked is _UNSET:
        hooked = gateway_hooked()
    via = agent_profile.wake_via(agent)
    if via:
        # Set in boarding: this agent is woken by another one. Use the waker's own route; no chains.
        inner = _own_route(via, hooked)
        return Route("via", "", "", role=via, source="via", inner=inner) if inner else None
    if require_enabled and os.getenv(FOLLOW_DISPATCH) != "true":
        return None
    own = _own_route(agent, hooked)
    return own if own and own.source == "dispatch" else None


def _env_seconds(name: str, default: int) -> int:
    try:
        return max(60, min(86400, int(os.getenv(name, "") or default)))
    except ValueError:
        return default


def cooldown_seconds(agent: str, transport: str | None = None) -> int:
    if agent == DOBBIEDOT:
        return 600
    if transport is None:
        route = resolve(agent)
        transport = route.path if route else ""
    if transport == "gateway":
        return _env_seconds("HUB_CARD_WAKE_COOLDOWN_GATEWAY_SECONDS", GATEWAY_COOLDOWN_DEFAULT)
    if transport == "claude":
        return _env_seconds("HUB_CARD_WAKE_COOLDOWN_CLAUDE_SECONDS", CLAUDE_COOLDOWN_DEFAULT)
    return 86400


def _available_again(conn, agent: str, now: str, transport: str | None = None) -> str | None:
    cooldown = cooldown_seconds(agent, transport)
    window = 3600 if agent == DOBBIEDOT else cooldown
    count = DOBBIEDOT_HOURLY_CAP if agent == DOBBIEDOT else 1
    recent = conn.execute(
        """SELECT created_at FROM card_wakes
           WHERE agent_id=? AND created_at>=? AND phase!='no_route' ORDER BY created_at DESC LIMIT ?""",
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


def cooldown_status(agents: dict[str, str]) -> dict[str, str | None]:
    """agent -> transport in, agent -> next allowed time (or None) out."""
    if not agents:
        return {}
    with store.connect() as conn:
        ts = store.now()
        return {agent: _available_again(conn, agent, ts, transport) for agent, transport in agents.items()}


def _budget_ok(conn, transport: str, policy: dict) -> bool:
    """The fleet-wide budget of one wake path. Attempts that reached nobody (no_route) do not count."""
    levers = policy["levers"]
    if transport == "gateway":
        since = store._ago(86400)
        used = conn.execute(
            "SELECT COUNT(*) FROM card_wakes WHERE transport='gateway' AND phase!='no_route' AND created_at>=?",
            (since,)).fetchone()[0]
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_wakes'").fetchone():
            used += conn.execute(
                "SELECT COUNT(*) FROM dispatch_wakes WHERE result IN ('woke','failed') AND created_at>=?",
                (since,)).fetchone()[0]
        return used < dispatch._fleet_day_cap(pace.base_name(policy))
    for seconds, ceiling in (
        (3600, min(levers["maxHour"], spawner._int_env("HUB_SPAWN_MAX_PER_HOUR", 6))),
        (86400, min(levers["maxDay"], spawner._int_env("HUB_SPAWN_MAX_PER_DAY", 30))),
    ):
        since = store._ago(seconds)
        if transport == "claude":
            attempts = conn.execute(
                "SELECT COUNT(*) FROM card_wakes WHERE transport='claude' AND phase!='no_route' AND created_at>=?",
                (since,)).fetchone()[0]
        else:
            attempts = conn.execute(
                "SELECT COUNT(*) FROM card_wakes WHERE transport!='gateway' AND created_at>=?", (since,)).fetchone()[0]
        other = conn.execute(
            "SELECT COUNT(*) FROM spawns WHERE status IN ('pending','ok') AND created_at>=?", (since,)
        ).fetchone()[0]
        if transport != "claude" and seconds == 86400 and attempts >= FLEET_DAILY_CAP:
            return False
        if attempts + other >= ceiling:
            return False
    return True


def _write_phase(conn, wake: Wake, phase: str) -> None:
    conn.execute("UPDATE card_wakes SET phase=? WHERE seq=?", (phase, wake.seq))
    store._write_helm_wake(conn, wake.task_id, phase)


def prepare(agent: str, request_key: str) -> tuple[dict, Wake | None]:
    if not isinstance(request_key, str) or not DEDUP.fullmatch(request_key):
        raise store.HubError("INVALID_PARAMS", "Invalid wake request ID")
    route = resolve(agent)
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
                or (route.transport == "via" and store._agent_dispatch_blocked(policy, route.role))
                or (route.path == "claude" and not spawner.enabled())):
            raise store.HubError("WAKE_PAUSED", "Current pace blocks waking", 409)
        ts = store.now()
        if conn.execute(
            "SELECT 1 FROM tasks WHERE to_agent=? AND state=? AND lease_until >= ? LIMIT 1",
            (agent, store.WORKING, ts),
        ).fetchone():
            raise store.HubError("WAKE_ACTIVE", "Agent already has an active task", 409)
        if _available_again(conn, agent, ts, route.path):
            raise store.HubError("WAKE_BUDGET", "Agent wake allowance used", 429)
        if not _budget_ok(conn, route.path, policy):
            raise store.HubError("WAKE_BUDGET", "Fleet wake allowance used", 429)
        task_id = str(uuid.uuid4())
        meta = {"helmWake": {"phase": "pending", "at": ts}, "helmWakeTransport": route.path}
        if route.transport == "via":
            meta["helmWakeVia"] = route.role
        conn.execute(
            """INSERT INTO tasks(id,context_id,from_agent,to_agent,skill,state,metadata_json,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (task_id, task_id, "admin", agent, SKILL, store.SUBMITTED, json.dumps(meta), ts, ts),
        )
        store._insert_message(conn, task_id, "admin", store.ROLE_USER, {"parts": [{"text": INBOX_INSTRUCTION}]})
        relay_id = ""
        if route.transport == "via":
            # The waker gets its own small task with ids only; it never sees the agent's inbox.
            relay_id = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO tasks(id,context_id,from_agent,to_agent,skill,state,metadata_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (relay_id, task_id, "admin", route.role, RELAY_SKILL, store.SUBMITTED,
                 json.dumps({"helmWakeRelay": {"for": agent, "taskId": task_id}}), ts, ts),
            )
            store._insert_message(conn, relay_id, "admin", store.ROLE_USER, {"parts": [{"text": RELAY_INSTRUCTION.format(
                agent=agent, task=task_id)}]})
        seq = conn.execute(
            """INSERT INTO card_wakes(task_id,request_key,agent_id,transport,created_at,phase)
               VALUES (?,?,?,?,?,'pending')""",
            (task_id, request_key, agent, route.path, ts),
        ).lastrowid
        store._event(conn, task_id, "hub", "card_wake_reserved",
                     {"agent": agent, "transport": route.path, **({"via": route.role} if relay_id else {})})
        return store._task_dict(conn, store._load(conn, task_id)), Wake(seq, task_id, agent, route.transport, relay_id)


def _begin(wake: Wake) -> Route | None:
    with store.tx() as conn:
        row = conn.execute("SELECT phase FROM card_wakes WHERE seq=? AND task_id=?", (wake.seq, wake.task_id)).fetchone()
        if not row or row["phase"] != "pending":
            return None
        t = store._load(conn, wake.task_id)
        policy = store._read_pace(conn)
        route = resolve(wake.agent_id)
        levers = policy["levers"]
        if (t["state"] != store.SUBMITTED or not levers["spawn"] or min(levers["maxHour"], levers["maxDay"]) <= 0
                or store._agent_dispatch_blocked(policy, wake.agent_id)
                or not route or route.transport != wake.transport
                or (route.transport == "via" and store._agent_dispatch_blocked(policy, route.role))
                or (route.path == "claude" and not spawner.enabled())):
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


def _deliver(route: Route, wake: Wake) -> str:
    """One provider call; returns the phase. Never retried: /fire and webhooks have no idempotency."""
    if route.transport == "via":
        # Wake the waker on its own route, pointing it at its relay task.
        if not route.inner or not wake.relay_task_id:
            return "no_route"
        return _deliver(route.inner, Wake(wake.seq, wake.relay_task_id, route.role, route.inner.transport))
    try:
        if route.transport == "claude":
            role = route.role or wake.agent_id
            text = f"role={role} task={wake.task_id}" + (f" to={wake.agent_id}" if role != wake.agent_id else "")
            result = spawner._post_fire(route.url, route.token, text)
            url = result.get("claude_code_session_url") if isinstance(result, dict) else None
            accepted = isinstance(url, str) and url.startswith("https://claude.ai/")
        elif route.transport == "gateway":
            # The gateway holds the agent's webhook; it answers no_route (404) when there is none.
            outcome = dispatch.wake_via_gateway(wake.agent_id, [wake.task_id], 1)
            return {"woke": "sent", "no_route": "no_route"}.get(outcome, "unconfirmed")
        elif route.transport == "github_pr":
            accepted = _post_github(route, wake.task_id)
        else:
            accepted = _post_webhook(route, wake.task_id)
        return "sent" if accepted else "unconfirmed"
    except GitHubWakeDestinationRejected:
        return "rejected"
    except urllib.error.HTTPError as error:
        return "rejected" if error.code in {400, 401, 403, 404, 422, 429} else "unconfirmed"
    except (OSError, ValueError):
        return "unconfirmed"


def _fallback_allowed(wake: Wake, route: Route) -> bool:
    with store.tx() as conn:
        policy = store._read_pace(conn)
        if (not policy["levers"]["spawn"] or store._agent_dispatch_blocked(policy, wake.agent_id)
                or (route.transport == "claude" and not spawner.enabled())):
            return False
        return _budget_ok(conn, route.transport, policy)


def send(wake: Wake) -> None:
    try:
        route = _begin(wake)
        if route is None:
            return
        phase, via = _deliver(route, wake), route.path
        # Fall back only after a definite non-delivery (no webhook, or the provider refused), never after an
        # uncertain one, so the agent cannot be woken twice.
        if phase in ("no_route", "rejected") and route.fallback and _fallback_allowed(wake, route.fallback):
            phase, via = _deliver(route.fallback, wake), route.fallback.transport
        elif (phase in ("no_route", "rejected") and route.transport == "via" and route.inner and route.inner.fallback
              and _fallback_allowed(wake, route.inner.fallback)):
            fb = route.inner.fallback
            phase, via = _deliver(fb, Wake(wake.seq, wake.relay_task_id, route.role, fb.transport)), fb.transport
        with store.tx() as conn:
            _write_phase(conn, wake, phase)
            store._event(conn, wake.task_id, "hub", "card_wake_outcome", {"phase": phase, "via": via})
    except Exception:
        log.error("card wake could not be reconciled task=%s", wake.task_id)
