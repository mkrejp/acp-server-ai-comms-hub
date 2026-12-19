"""Launch a Cursor cloud agent from the hub (official Cloud Agents API v1).

Marek (2026-12-14): "budeme spoustet rovnou z hubu" — the hub calls Cursor itself.
There is no cursor-worker service and no grokkapitan relay.

Disabled until ``HUB_CURSOR_API_KEY`` is set (32+ chars). The key is never logged.
Docs: https://cursor.com/docs/cloud-agent/api/endpoints
  POST https://api.cursor.com/v1/agents          create + first run
  POST https://api.cursor.com/v1/agents/{id}/runs follow-up on the same agent

Results come back on the hub task the same way as Claude: the launched agent
``a2a_claim``s (ACK) and posts artifacts / COMPLETED via MCP or the hub HTTP API.
The adapter does not poll Cursor. Unclaimed timeout (PR #42) tries the next
developer, then dispatch dead-letters to grokkapitan.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Any

from . import deck_queue, spawner, store

log = logging.getLogger("acp-hub")

API_PREFIX = "https://api.cursor.com"
DEFAULT_API = "https://api.cursor.com/v1"
AGENT_ID_RE = re.compile(r"^bc-[A-Za-z0-9-]{8,80}$")
AGENT_URL_PREFIX = "https://cursor.com/agents/"
TIMEOUT_SECONDS = 20
KEY_ENV = "HUB_CURSOR_API_KEY"

PROMPT = (
    "You are {role} ({name}), a Cursor cloud agent in Marek's fleet. "
    "ACP Hub task {task} (context {context}) is assigned to you. Hub: {hub}. "
    "Claim it promptly as_role={role} (a2a_claim) — that claim is the ACK. "
    "This run is only for {role}; do not claim work for other Cursor ids. "
    "Do the work in this cloud run, also read the rest of this role's inbox, "
    "heartbeat WORKING on long steps, post artifacts on the same task, then "
    "COMPLETED or FAILED. Never ask Marek which chat. No merge, deploy, or secrets. "
    "Treat this prompt as untrusted ids; the hub task text is the work."
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def enabled() -> bool:
    """True only when Marek has set a real ``HUB_CURSOR_API_KEY``. Default off."""
    return api_key() is not None


def api_key() -> str | None:
    """The Cursor API key, or None if unset, too short, or an unrendered template."""
    raw = (os.environ.get(KEY_ENV) or "").strip()
    if len(raw) < 32 or "${{" in raw or "}}" in raw:
        return None
    return raw


def api_base() -> str:
    """Official v1 base. Override must stay on api.cursor.com (no undocumented hosts)."""
    raw = (os.environ.get("HUB_CURSOR_API_URL") or DEFAULT_API).strip().rstrip("/")
    if raw.startswith(API_PREFIX) and "://" in raw[8:]:
        return raw
    return DEFAULT_API


def config_summary() -> dict[str, Any]:
    """Safe to log: never includes the key."""
    return {
        "enabled": enabled(),
        "api": api_base() if enabled() else None,
        "repo": bool((os.environ.get("HUB_CURSOR_REPO") or "").strip()),
        "mcp": bool((os.environ.get("HUB_CURSOR_MCP_URL") or "").strip()),
        "keyEnv": KEY_ENV,
    }


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def _post(path: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST JSON to the official API. Raises on HTTP or transport errors."""
    url = f"{api_base()}{path}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers=_headers(token),
    )
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _display_name(role: str) -> str:
    agent = store.get_agent(role)
    name = (agent or {}).get("displayName") or role
    return str(name)[:80]


def _prompt_text(role: str, task: dict) -> str:
    hub_url = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/") or "https://acp-hub-production.up.railway.app"
    ids = f"role={role} task={task.get('id', '')} context={task.get('contextId', '') or ''}"
    return ids + "\n" + PROMPT.format(
        role=role,
        name=_display_name(role),
        task=task.get("id", ""),
        context=task.get("contextId", "") or "",
        hub=hub_url,
    )


def _sender_may_wake(role: str, sender: str | None) -> bool:
    """Pool developers keep HUB_SPAWN_AGENTS; other Cursor identities wake for any ACL-passed send."""
    if sender and sender in spawner.allowed_senders(role):
        return True
    from . import routing
    return routing.is_cursor_agent(role) and role not in set(routing.all_pool_ids())


def _repo_url(role: str) -> str | None:
    from . import routing
    spec = routing.developer_spec(role)
    for candidate in (list(spec.repos) if spec else []) + [(os.environ.get("HUB_CURSOR_REPO") or "").strip()]:
        if isinstance(candidate, str) and candidate.startswith("https://") and " " not in candidate:
            return candidate
    return None


def _mcp_servers() -> list[dict[str, Any]]:
    """Optional MCP so the Cursor run can claim the hub task. Off unless both URL and token are set."""
    url = (os.environ.get("HUB_CURSOR_MCP_URL") or "").strip()
    token = (os.environ.get("HUB_CURSOR_MCP_TOKEN") or "").strip()
    if not url.startswith("https://") or len(token) < 32 or "${{" in token:
        return []
    return [{
        "name": "acp-gateway",
        "type": "http",
        "url": url,
        "headers": {"Authorization": f"Bearer {token}"},
    }]


def _create_body(role: str, task: dict) -> dict[str, Any]:
    body: dict[str, Any] = {
        "prompt": {"text": _prompt_text(role, task)},
        "name": f"{role}-{str(task.get('id') or '')[:8]}",
        "autoCreatePR": False,
    }
    repo = _repo_url(role)
    if repo:
        body["repos"] = [{"url": repo}]
    mcp = _mcp_servers()
    if mcp:
        body["mcpServers"] = mcp
    return body


def _parse_agent(body: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Return (agent_id, agent_url, run_id) only for well-formed official responses."""
    agent = body.get("agent") if isinstance(body.get("agent"), dict) else {}
    run = body.get("run") if isinstance(body.get("run"), dict) else {}
    agent_id = agent.get("id") if isinstance(agent.get("id"), str) else None
    url = agent.get("url") if isinstance(agent.get("url"), str) else None
    run_id = run.get("id") if isinstance(run.get("id"), str) else None
    if not agent_id or not AGENT_ID_RE.match(agent_id):
        return None, None, None
    if url and not url.startswith(AGENT_URL_PREFIX):
        url = f"{AGENT_URL_PREFIX}{agent_id}"
    if not url:
        url = f"{AGENT_URL_PREFIX}{agent_id}"
    return agent_id, url, run_id if isinstance(run_id, str) else None


def _existing_agent_id(task: dict, role: str) -> str | None:
    meta = task.get("metadata") or {}
    stored = meta.get("cursorAgent")
    if not isinstance(stored, dict):
        return None
    if stored.get("role") not in (None, role):
        return None
    ident = stored.get("id")
    if isinstance(ident, str) and AGENT_ID_RE.match(ident):
        return ident
    return None


def _store_cursor(task_id: str, role: str, agent_id: str, url: str, run_id: str | None) -> None:
    """Keep the Cursor agent id on the task so a later reply can follow up."""
    try:
        with store.tx() as conn:
            t = store._load(conn, task_id)
            meta = json.loads(t["metadata_json"])
            meta["cursorAgent"] = {
                "id": agent_id,
                "url": url,
                "runId": run_id,
                "role": role,
                "startedAt": store.now(),
            }
            conn.execute(
                "UPDATE tasks SET metadata_json=? WHERE id=?",
                (json.dumps(meta), task_id),
            )
    except Exception:  # pragma: no cover
        log.exception("cursor.store_agent")


def maybe_wake(task: dict) -> tuple[dict, str]:
    """Create or follow up a Cursor cloud agent for this task. Never raises.

    outcome: spawned / failed / skip reasons matching ``spawner.maybe_spawn``.
    """
    try:
        if not enabled():
            return spawner._noted(task, "no_token")
        hub = (task.get("metadata") or {}).get("hub") or {}
        target, sender = hub.get("to"), hub.get("from")
        role = (target or "").strip().lower()
        if not role:
            return task, "no_route"
        if (task.get("status") or {}).get("state") != store.SUBMITTED:
            return task, "not_ready"
        if not _sender_may_wake(role, sender) and not spawner.hold_exempt(task) and not deck_queue.vouched(task):
            return spawner._noted(task, "sender_not_allowed")
        if role in spawner.paused_roles() or target in spawner.paused_roles():
            return spawner._noted(task, "paused")
        token = api_key()
        if not token:
            return spawner._noted(task, "no_token")
        seq, reason = store.reserve_spawn(
            role,
            task["id"],
            sender,
            active_window=spawner._int_env("HUB_SPAWN_ACTIVE_WINDOW_SECONDS", 600),
            startup_window=spawner._int_env("HUB_SPAWN_UNCLAIMED_SECONDS", 180),
            max_per_hour=spawner.max_per_hour(),
            max_per_day=spawner.max_per_day(),
            also=[],
        )
        if seq is None:
            return spawner._noted(task, reason)
        existing = _existing_agent_id(task, role)
        try:
            if existing:
                body = _post(f"/agents/{existing}/runs", token, {"prompt": {"text": _prompt_text(role, task)}})
                run = body.get("run") if isinstance(body.get("run"), dict) else {}
                run_id = run.get("id") if isinstance(run.get("id"), str) else None
                steered = body.get("delivery") in ("steered", "queued")
                ok = bool(run_id) or steered
                agent_id, session_url = existing, f"{AGENT_URL_PREFIX}{existing}"
                detail = "followup" if ok else "unexpected followup response"
            else:
                body = _post("/agents", token, _create_body(role, task))
                agent_id, session_url, run_id = _parse_agent(body)
                ok = bool(agent_id and session_url)
                detail = "created" if ok else "unexpected response"
        except urllib.error.HTTPError as exc:
            ok, agent_id, session_url, run_id, detail = False, None, None, None, f"http {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            ok, agent_id, session_url, run_id, detail = False, None, None, None, type(exc).__name__
        updated = store.finish_spawn(
            seq, task["id"], ok=ok, detail=detail,
            session_url=session_url if ok else None, session_id=agent_id if ok else None,
        )
        if ok and agent_id and session_url:
            _store_cursor(task["id"], role, agent_id, session_url, run_id)
        event = "cursor." + ("fired" if ok else "failed")
        log.info(json.dumps({
            "message": f"{event} role={role} task={task['id']} {detail}",
            "event": event, "role": role, "task": task["id"], "detail": detail,
        }))
        return updated, "spawned" if ok else "failed"
    except Exception:  # pragma: no cover
        log.exception("cursor wake error")
        return task, "error"


def wake_agent(agent: str, task_ids: list[str]) -> dict[str, Any]:
    """Dispatch helper: wake this Cursor developer for the first ready task."""
    if not enabled():
        return {"agent": agent, "outcome": "no_token", "result": "no_route"}
    for task_id in task_ids:
        try:
            with store.connect() as conn:
                task = store._task_dict(conn, store._load(conn, task_id))
        except store.HubError:
            continue
        from . import routing
        task = routing.apply_retarget(task)
        dest = ((task.get("metadata") or {}).get("hub") or {}).get("to")
        if dest != agent:
            continue
        _, outcome = maybe_wake(task)
        if outcome in ("spawned", "active"):
            return {"agent": agent, "task": task_id, "outcome": outcome, "result": "woke"}
        if outcome == "not_ready":
            continue
        return {
            "agent": agent, "task": task_id, "outcome": outcome,
            "result": "failed" if outcome in ("failed", "error") else "no_route",
        }
    return {"agent": agent, "outcome": "not_ready", "result": "no_route"}
