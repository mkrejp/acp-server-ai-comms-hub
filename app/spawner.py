"""Start a Claude run for a role by firing its Claude Code scheduled task (API trigger).

Configuration (all optional; nothing happens unless a role has a route and a token):

    HUB_SPAWN_ENABLED=true
    HUB_SPAWN_ROUTES=claude-ragw=https://api.anthropic.com/v1/claude_code/routines/trig_.../fire
    HUB_SPAWN_TOKEN_CLAUDE_RAGW=<bearer token from the scheduled task's API trigger>
    HUB_SPAWN_AGENTS=claude-ragw=grokkapitan,grokragloader,grokcontent
    HUB_SPAWN_OFFICERS=grokkapitan,claude-firstofficer,cursorofficer,claude-keysmate,groksecwatch
    HUB_SPAWN_MAX_PER_HOUR=6        HUB_SPAWN_MAX_PER_DAY=30
    HUB_SPAWN_ACTIVE_WINDOW_SECONDS=600
    HUB_SPAWN_UNCLAIMED_SECONDS=180
    HUB_SPAWN_ALIASES=fleetclaude=claude-hook
    HUB_SPAWN_WORKERS=fleetclaude=claude-dev,curcoderalpha; claude-hook=claude-dev,curcoderalpha
    HUB_LEASE_STALE_SECONDS=900

ALIASES lets tasks addressed to another agent start a role's run: with the line
above, a task to the shared ``fleetclaude`` identity is spawned as ``claude-hook``
(route, token, senders, pause and caps of claude-hook). Both inboxes count as one
for "a run is already active", so one run serves both.

Entries in ROUTES / AGENTS are separated by ';' or newlines. The fire text carries
only ids ("role=... task=... context=..."): the run's saved prompt decides what to
do, and Claude receives fire text as untrusted data anyway.

No background work: a spawn happens only while handling the request that made
the task ready, so the hub still sleeps when idle.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Any

from . import deck_queue, store

log = logging.getLogger("acp-hub")

BETA_HEADER = "experimental-cc-routine-2026-04-01"
FIRE_URL_RE = re.compile(r"^https://api\.anthropic\.com/v1/claude_code/routines/trig_[A-Za-z0-9]{8,64}/fire$")
TIMEOUT_SECONDS = 20


def _entries(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in raw.replace("\n", ";").split(";"):
        key, sep, val = entry.partition("=")
        if sep and key.strip() and val.strip():
            out[key.strip().lower()] = val.strip()
    return out


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _pace_levers() -> dict:
    """The fleet pace levers set via POST /admin/pace, or {} when none is stored.

    The pace lives in the hub's own SQLite, so reading it is a local call with no
    network cost and the newly rung pace takes effect on the very next task. Each
    lever that is present may only TIGHTEN the matching HUB_SPAWN_* env value: env is
    the ceiling (spawn needs HUB_SPAWN_ENABLED, caps are min(env, pace)), so ringing
    HALF/FULL can never switch spawning on or lift a cap the operator set.
    """
    try:
        doc = store.get_pace()
    except Exception:  # pragma: no cover - a pace read must never break delivery
        return {}
    levers = (doc or {}).get("levers")
    return levers if isinstance(levers, dict) else {}


def _env_on() -> bool:
    return os.environ.get("HUB_SPAWN_ENABLED", "").strip().lower() in {"1", "true", "yes"}


def enabled() -> bool:
    return _env_on() and _pace_levers().get("spawn") is not False


def hold_exempt(task: dict) -> bool:
    """Marek's own task or an order for the officer in charge, at STOP / STAND BY (``store.hold_exempt``)."""
    try:
        return _env_on() and store.hold_exempt(task["id"])
    except Exception:  # an unreadable deck or order must not start a run
        return False


def _pace_int(lever: str, env_name: str, default: int) -> int:
    ceiling = _int_env(env_name, default)
    v = _pace_levers().get(lever)
    if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
        return min(v, ceiling)
    return ceiling


def max_per_hour() -> int:
    return _pace_int("maxHour", "HUB_SPAWN_MAX_PER_HOUR", 6)


def max_per_day() -> int:
    return _pace_int("maxDay", "HUB_SPAWN_MAX_PER_DAY", 30)


def paused_roles() -> set[str]:
    """Agent ids the pace has paused; the hub will not spawn a run for them."""
    paused = _pace_levers().get("pausedAgents")
    return {a.lower() for a in paused} if isinstance(paused, list) else set()


def token_env_name(role: str) -> str:
    return "HUB_SPAWN_TOKEN_" + re.sub(r"[^A-Z0-9]", "_", role.upper())


def routes() -> dict[str, str]:
    """Role -> fire URL, keeping only well-formed Anthropic fire URLs."""
    return {r: u for r, u in _entries(os.environ.get("HUB_SPAWN_ROUTES", "")).items() if FIRE_URL_RE.match(u)}


def aliases() -> dict[str, str]:
    """Target agent -> role whose run serves it. Only aliases onto a routed role count."""
    r = routes()
    return {a: role.lower() for a, role in _entries(os.environ.get("HUB_SPAWN_ALIASES", "")).items() if role.lower() in r and a not in r}


def served_by(role: str) -> list[str]:
    """The role plus every agent aliased onto it."""
    return [role] + sorted(a for a, r in aliases().items() if r == role)


def _own_senders(role: str) -> set[str]:
    raw = _entries(os.environ.get("HUB_SPAWN_AGENTS", "")).get(role, "")
    return {a.strip().lower() for a in raw.replace(" ", ",").split(",") if a.strip()}


def officers() -> set[str]:
    """Senders who may wake every Claude and Cursor role, also one added later (Marek, 18 Dec 2026)."""
    raw = os.environ.get("HUB_SPAWN_OFFICERS", "")
    return {a.strip().lower() for a in re.split(r"[,;\s]+", raw) if a.strip()}


def allowed_senders(role: str) -> set[str]:
    """Who may cause a spawn for ``role``: the role's own list plus the officers."""
    return _role_senders(role) | officers()


def _role_senders(role: str) -> set[str]:
    """The role's own list. An unset worker inherits the intake role's senders."""
    own = _own_senders(role)
    if own:
        return own
    try:
        from . import routing
        inherited: set[str] = set()
        for src, dests in routing.pools().items():
            if role in dests:
                inherited |= _own_senders(src) | _own_senders(aliases().get(src, src))
        return inherited
    except Exception:  # pragma: no cover
        return set()


def config_summary() -> dict:
    """Safe to log: never includes tokens."""
    from . import routing
    r = routes()
    return {
        "enabled": enabled(),
        "officers": sorted(officers()),
        "roles": {role: {"token": bool(os.environ.get(token_env_name(role))), "senders": sorted(allowed_senders(role))} for role in r},
        "aliases": aliases(),
        "workers": routing.workers(),
        "pools": routing.pools(),
        "maxPerHour": max_per_hour(),
        "maxPerDay": max_per_day(),
        "unclaimedSeconds": store.unclaimed_seconds(),
        "leaseStaleSeconds": store.lease_stale_seconds(),
        "pace": (store.get_pace() or {}).get("pace") if callable(getattr(store, "get_pace", None)) else None,
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _post_fire(url: str, token: str, text: str) -> dict:
    """POST the documented /fire request. Raises on HTTP or transport errors."""
    req = urllib.request.Request(
        url,
        data=json.dumps({"text": text}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": BETA_HEADER,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def maybe_spawn(task: dict) -> tuple[dict, str]:
    """Start a run for the task's role if policy allows. Returns (task, outcome).

    outcome: "spawned", "failed", or a skip reason ("disabled", "no_route", "not_ready",
    "sender_not_allowed", "paused", "active", "budget", "no_token"). Never raises.

    Skip reasons that the sender should see (everything except disabled / no_route /
    not_ready) are persisted on ``metadata.hub.delivery``.
    """
    try:
        exempt = hold_exempt(task)
        if not enabled() and not exempt:
            return task, "disabled"
        hub = (task.get("metadata") or {}).get("hub") or {}
        target, sender = hub.get("to"), hub.get("from")
        role = aliases().get(target or "", target)
        url = routes().get(role or "")
        if not url:
            return task, "no_route"
        if (task.get("status") or {}).get("state") != store.SUBMITTED:
            return task, "not_ready"
        if sender not in allowed_senders(role) and not exempt and not deck_queue.vouched(task):
            return _noted(task, "sender_not_allowed")
        if role in paused_roles() or target in paused_roles():
            return _noted(task, "paused")
        token = (os.environ.get(token_env_name(role)) or "").strip()
        if len(token) < 20:
            return _noted(task, "no_token")
        seq, reason = store.reserve_spawn(
            role,
            task["id"],
            sender,
            active_window=_int_env("HUB_SPAWN_ACTIVE_WINDOW_SECONDS", 600),
            startup_window=_int_env("HUB_SPAWN_UNCLAIMED_SECONDS", 180),
            max_per_hour=max_per_hour(),
            max_per_day=max_per_day(),
            also=served_by(role)[1:],
        )
        if seq is None:
            return _noted(task, reason)
        text = f"role={role} task={task['id']} context={task.get('contextId', '')}"
        if target != role:
            text += f" to={target}"
        try:
            body = _post_fire(url, token, text)
            session_url = body.get("claude_code_session_url")
            session_id = body.get("claude_code_session_id")
            ok = isinstance(session_url, str) and session_url.startswith("https://claude.ai/")
            detail = "fired" if ok else "unexpected response"
        except urllib.error.HTTPError as e:
            ok, session_url, session_id, detail = False, None, None, f"http {e.code}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            ok, session_url, session_id, detail = False, None, None, type(e).__name__
        updated = store.finish_spawn(
            seq, task["id"], ok=ok, detail=detail, session_url=session_url if ok else None, session_id=session_id
        )
        event = "spawn." + ("fired" if ok else "failed")
        log.info(json.dumps({"message": f"{event} role={role} task={task['id']} {detail}", "event": event, "role": role, "task": task["id"], "detail": detail}))
        return updated, "spawned" if ok else "failed"
    except Exception:  # pragma: no cover - a spawn problem must never break task delivery
        log.exception("spawn error")
        return task, "error"


def _noted(task: dict, reason: str) -> tuple[dict, str]:
    """Persist a skip/outcome the sender can read on GetTask; never raises."""
    try:
        return store.record_delivery(task["id"], spawn=reason), reason
    except Exception:  # pragma: no cover
        return task, reason
