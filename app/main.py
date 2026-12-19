"""acp-hub: a lightweight A2A v1.0 hub and mailbox for an agent fleet.

Single process, single SQLite file, no background work, so the Railway
service can sleep when idle.
"""

from __future__ import annotations

import fnmatch
import hmac
import json
import logging
import os
import sys
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from starlette.concurrency import run_in_threadpool

from starlette.background import BackgroundTask

from . import agent_profile, autopause, boarding, boarding_coord, card_wake, chat_link, cursor_wake, deck_queue, decks, dispatch, documentator, fleet_acl, fleet_config, gates, helm_wake, inbox_cadence, links, orders, pace, ranks, routing, spawner, standins, store, work
from .store import HubError

VERSION = "0.2.0"
SECRETARIO_WORKER_ID = "openrouterworker"
SECRETARIO_WORKER_NAME = "OpenRouter Worker"
BOOKIE_AGENT_ID = "bookieaccountantcodexgpt"
BOOKIE_DISPLAY_NAME = "BookieAccountantCodexGPT"
log = logging.getLogger("acp-hub")
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))
if not log.handlers:
    _h = logging.StreamHandler(sys.stdout)  # stdout, so Railway does not tag it as an error
    _h.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_h)
    log.propagate = False

LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", "1800"))
MAX_BODY = int(os.environ.get("MAX_BODY_BYTES", str(512 * 1024)))

# A2A JSON-RPC error codes (spec section 5.4 / 9.5)
RPC_CODES = {
    "TASK_NOT_FOUND": -32001,
    "TASK_NOT_CANCELABLE": -32002,
    "UNSUPPORTED_OPERATION": -32004,
    "INVALID_PARAMS": -32602,
}


def _log(event: str, **kw) -> None:
    # Railway displays a JSON log line's "message" field; keep event for filtering.
    details = " ".join(f"{k}={v}" for k, v in kw.items() if v is not None)
    log.info(json.dumps({"message": f"{event} {details}".strip(), "event": event, **kw}, ensure_ascii=False))


# --- helpers -----------------------------------------------------------------

def _base_url(request: Request) -> str:
    env = os.environ.get("PUBLIC_BASE_URL")
    if env:
        return env.rstrip("/")
    return str(request.base_url).rstrip("/")


def _admin_key() -> str | None:
    """The admin key, or None if unset, too short, or an unrendered template like ${{...}}."""
    return _strong_env_key("HUB_ADMIN_KEY")


def _strong_env_key(name: str) -> str | None:
    k = (os.environ.get(name) or "").strip()
    if len(k) < 32 or "${{" in k or "}}" in k:
        return None
    return k


def _approver_agents() -> set[str]:
    raw = os.environ.get("HUB_APPROVER_AGENTS", "")
    return {a.strip() for a in raw.replace(",", " ").split() if a.strip()}


def _valid_agent_id(agent_id: str) -> bool:
    return 0 < len(agent_id) <= 64 and all(c.isalnum() or c in "-_" for c in agent_id)


def _known_agents() -> tuple[list[tuple[str, str]], list[str]]:
    """Parse HUB_KNOWN_AGENTS ("fleetclaude:claude, fleetgrok:grok") into (id, kind) pairs.

    Returns (roster, rejected entries). Ids are lower-cased to match gateway X-Act-As ids.
    """
    raw = os.environ.get("HUB_KNOWN_AGENTS", "")
    roster, bad = [], []
    for entry in raw.replace(",", " ").split():
        agent_id, _, kind = entry.partition(":")
        agent_id, kind = agent_id.strip().lower(), (kind.strip().lower() or "agent")[:16]
        if not _valid_agent_id(agent_id) or agent_id == "admin" or not _valid_agent_id(kind):
            bad.append(entry)
            continue
        roster.append((agent_id, kind))
    return roster, bad


def _agent_names() -> tuple[dict[str, str], list[str]]:
    """Parse HUB_AGENT_NAMES ("grokkapitan=KapitánVšíInteligence; grokbuildreports=Build Reporty").

    Entries are separated by ';' or newlines, so names may contain spaces and accents.
    Returns ({id: name}, rejected entries).
    """
    raw = os.environ.get("HUB_AGENT_NAMES", "")
    names: dict[str, str] = {}
    bad: list[str] = []
    for entry in raw.replace("\n", ";").split(";"):
        if not entry.strip():
            continue
        agent_id, sep, name = entry.partition("=")
        agent_id, name = agent_id.strip().lower(), " ".join(name.split())
        if (
            not sep
            or not _valid_agent_id(agent_id)
            or agent_id == "admin"
            or not 0 < len(name) <= 80
            or any(ord(c) < 32 for c in name)
        ):
            bad.append(entry.strip()[:80])
            continue
        names[agent_id] = name
    return names, bad


def _delegates() -> dict[str, list[str]]:
    """Parse HUB_AGENT_DELEGATES ("fleetclaude=claude-*; other=role-a,role-b")."""
    out: dict[str, list[str]] = {}
    for entry in os.environ.get("HUB_AGENT_DELEGATES", "").replace("\n", ";").split(";"):
        agent, sep, pats = entry.partition("=")
        if sep and agent.strip():
            out[agent.strip().lower()] = [p.strip().lower() for p in pats.replace(" ", ",").split(",") if p.strip()]
    return out


def _may_delegate(agent_id: str, role: str) -> bool:
    if not _valid_agent_id(role) or role in ("admin", agent_id):
        return False
    if role == BOOKIE_AGENT_ID:
        return agent_id == "codex"
    return any(fnmatch.fnmatchcase(role, p) for p in _delegates().get(agent_id, []))


def _caller(request: Request) -> dict:
    auth = request.headers.get("authorization", "")
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    if not key:
        raise HubError("UNAUTHENTICATED", "Missing bearer key", 401)
    admin_key = _admin_key()
    if admin_key and hmac.compare_digest(key, admin_key):
        return {"agent_id": "admin", "scopes": set(store.ALL_SCOPES)}
    gateway_key = _strong_env_key("HUB_GATEWAY_KEY")
    if gateway_key and hmac.compare_digest(key, gateway_key):
        # The MCP gateway authenticated the caller already; it names them here.
        agent_id = (request.headers.get("x-act-as") or "").strip().lower()
        if not _valid_agent_id(agent_id) or agent_id == "admin":
            raise HubError("UNAUTHENTICATED", "Gateway call without a valid X-Act-As", 401)
        kind = (request.headers.get("x-agent-kind") or "agent").strip().lower()[:16]
        store.ensure_agent(agent_id, kind if _valid_agent_id(kind) else "agent")
        role = (request.headers.get("x-act-for") or "").strip().lower()
        if role:
            # A shared identity (e.g. fleetclaude) working as one of its roles (claude-ragw).
            if not _may_delegate(agent_id, role):
                raise HubError("FORBIDDEN", f"{agent_id} may not act for {role}", 403)
            if not store.get_agent(role):
                raise HubError("AGENT_NOT_FOUND", f"Unknown role agent '{role}'", 404)
            who = {"agent_id": role, "scopes": set(store.DEFAULT_SCOPES), "via": "gateway", "actor": agent_id}
            store.touch_last_seen(role)
            return who
        scopes = set(store.DEFAULT_SCOPES)
        if agent_id in _approver_agents():
            scopes.add("approvals:decide")
        store.touch_last_seen(agent_id)
        return {"agent_id": agent_id, "scopes": scopes, "via": "gateway"}
    wake_op = _wake_op_caller(request, key)
    if wake_op:
        return wake_op
    who = store.authenticate(key)
    if not who:
        raise HubError("UNAUTHENTICATED", "Invalid or revoked key", 401)
    return who


def _wake_op_caller(request: Request, key: str) -> dict | None:
    """Authenticate the inbound ``dobbiedot-wake-op`` bearer. Wake scope only.

    Distinct from DobbieDot's MCP/gateway identity and from the outbound
    ``HUB_CARD_WAKE_TOKEN_DOBBIEDOT`` used to wake DobbieDot itself. Impersonation
    headers are refused so this credential cannot ``as_role`` or ``X-Act-As``.
    """
    token = _strong_env_key(card_wake.WAKE_OP_TOKEN_ENV)
    if not token or not hmac.compare_digest(key, token):
        return None
    act_as = (request.headers.get("x-act-as") or "").strip()
    act_for = (request.headers.get("x-act-for") or "").strip()
    if act_as or act_for:
        raise HubError("FORBIDDEN", "Wake operator credential cannot impersonate", 403)
    path = request.url.path.rstrip("/")
    if request.method != "POST" or not path.startswith("/admin/agents/") or not path.endswith("/wake"):
        raise HubError("FORBIDDEN", "Wake operator credential is wake-only", 403)
    return {"agent_id": card_wake.WAKE_OP_AGENT, "scopes": {card_wake.WAKE_SCOPE}}


def _require(who: dict, scope: str) -> None:
    if scope not in who["scopes"] and "admin" not in who["scopes"]:
        raise HubError("FORBIDDEN", f"Missing scope {scope}", 403)


async def _json(request: Request) -> dict:
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HubError("PAYLOAD_TOO_LARGE", f"Body over {MAX_BODY} bytes", 413)
    if not body:
        return {}
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise HubError("PARSE_ERROR", "Body is not valid JSON")
    if not isinstance(data, dict):
        raise HubError("INVALID_PARAMS", "Body must be a JSON object")
    return data


def _err(e: HubError) -> JSONResponse:
    return JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=e.status)


def endpoint(fn):
    async def wrapped(request: Request):
        try:
            return await fn(request)
        except HubError as e:
            return _err(e)
        except Exception:  # pragma: no cover
            log.exception("unhandled")
            return JSONResponse({"error": {"code": "INTERNAL", "message": "Internal error"}}, status_code=500)

    return wrapped


def _fleet_service(request: Request) -> str:
    caller = request.headers.get("x-fleet-service", "")
    auth = request.headers.get("authorization", "")
    fleet_acl.check_service(caller, auth[7:] if auth[:7].lower() == "bearer " else "")
    return caller


@endpoint
async def fleet_check(request: Request):
    caller = _fleet_service(request)
    data = await _json(request)
    outcome = await run_in_threadpool(
        fleet_acl.check, data.get("principal_id"), data.get("action"),
        data.get("scope_type"), data.get("scope_id"), service=caller,
    )
    return JSONResponse(outcome, headers={"Cache-Control": "no-store"})


@endpoint
async def fleet_directory(request: Request):
    if _fleet_service(request) != "helm":
        raise HubError("FORBIDDEN", "Directory is restricted to Helm", 403)
    data = await _json(request)
    outcome = await run_in_threadpool(fleet_acl.directory, data.get("principal_id"))
    return JSONResponse(outcome, headers={"Cache-Control": "no-store"})


@endpoint
async def fleet_command(request: Request):
    if _fleet_service(request) != "helm":
        raise HubError("FORBIDDEN", "Directory is restricted to Helm", 403)
    data = await _json(request)
    outcome = await run_in_threadpool(fleet_acl.command, data.get("principal_id"), data.get("command"), data.get("data"))
    return JSONResponse(outcome, headers={"Cache-Control": "no-store"})


# --- agent cards -------------------------------------------------------------

def _interfaces(url: str) -> list[dict]:
    return [
        {"url": url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
        {"url": url, "protocolBinding": "JSONRPC", "protocolVersion": "0.3"},
    ]


def _card(base: str, *, name: str, description: str, a2a_url: str, skills: list, direct_url: str | None = None) -> dict:
    interfaces = _interfaces(a2a_url)
    if direct_url:
        interfaces = [{"url": direct_url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}] + interfaces
    return {
        "name": name,
        "description": description,
        "version": VERSION,
        "supportedInterfaces": interfaces,
        # 0.3 compatibility fields
        "protocolVersion": "0.3.0",
        "url": interfaces[0]["url"],
        "preferredTransport": "JSONRPC",
        "provider": {"organization": "mkrejp agent fleet", "url": base},
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "securitySchemes": {
            "bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer", "description": "Per-agent acp-hub key"}}
        },
        "security": [{"bearer": []}],
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": [
            {
                "id": s.get("id"),
                "name": s.get("name", s.get("id")),
                "description": s.get("description", ""),
                "tags": s.get("tags", []),
            }
            for s in skills
            if isinstance(s, dict) and s.get("id")
        ],
    }


@endpoint
async def hub_card(request: Request):
    base = _base_url(request)
    return JSONResponse(
        _card(
            base,
            name="acp-hub",
            description="A2A hub and mailbox for the Grok, Cursor and Claude fleet. "
            "Send a message with metadata.target = <agent id> to route it.",
            a2a_url=f"{base}/a2a",
            skills=[
                {
                    "id": "route",
                    "name": "Route task",
                    "description": "Deliver a task to the agent named in message.metadata.target.",
                    "tags": ["router", "mailbox"],
                }
            ],
        )
    )


@endpoint
async def agent_card(request: Request):
    agent = store.get_agent(request.path_params["agent_id"])
    if not agent:
        raise HubError("AGENT_NOT_FOUND", "Unknown agent", 404)
    base = _base_url(request)
    return JSONResponse(
        _card(
            base,
            name=agent["displayName"],
            description=agent["description"] or f"{agent['kind']} agent in the fleet",
            a2a_url=f"{base}/agents/{agent['id']}/a2a",
            skills=agent["skills"],
            direct_url=agent["directUrl"],
        )
    )


@endpoint
async def agents_list(request: Request):
    who = _caller(request)
    _require(who, "agents:read")
    fleet_acl.guard(who, "a2a.agents")
    return JSONResponse({"agents": store.list_agents()})


@endpoint
async def developers_list(request: Request):
    """Ordered developer pool for HookClaudius. No secrets."""
    who = _caller(request)
    _require(who, "agents:read")
    fleet_acl.guard(who, "a2a.agents")
    return JSONResponse({"developers": routing.roster(), "cursor": cursor_wake.config_summary()})


# --- JSON-RPC ------------------------------------------------------------------

METHOD_ALIASES = {
    "message/send": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "tasks/list": "ListTasks",
    "tasks/cancel": "CancelTask",
    "tasks/resubscribe": "SubscribeToTask",
}


def _rpc_error(rid, code: int, message: str, reason: str | None = None) -> JSONResponse:
    err = {"code": code, "message": message}
    if reason:
        err["data"] = {"reason": reason}
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": err})


def _wake_task(task: dict) -> tuple[dict, str]:
    """Fire the adapter that matches the recipient's kind (Claude routine or Cursor API)."""
    dest = ((task.get("metadata") or {}).get("hub") or {}).get("to") or ""
    if routing.wake_kind(dest) == "cursor":
        return cursor_wake.maybe_wake(task)
    return spawner.maybe_spawn(task)


async def _with_spawn(task: dict) -> dict:
    """Start a cloud run for the task's developer when policy allows; report the outcome."""
    if task["metadata"]["hub"]["skill"] in (helm_wake.SKILL, card_wake.SKILL, card_wake.RELAY_SKILL) or (
            task["metadata"]["hub"]["skill"] == "chat-link" and task["metadata"]["hub"]["from"] == "hub") or (
            deck_queue.is_ref(task["metadata"]["hub"]["to"])):
        return task  # Helm messages never use ordinary auto-spawn, including later updates.
    task = await run_in_threadpool(routing.apply_retarget, task)
    previous = (task.get("metadata") or {}).get("hub", {}).get("spawn")
    task, outcome = await run_in_threadpool(_wake_task, task)
    if outcome not in ("disabled", "no_route", "not_ready"):
        # A later GetTask that only reuses a live run must not hide a fire this task already got.
        if not (outcome == "active" and previous in ("spawned", "failed")):
            task.setdefault("metadata", {}).setdefault("hub", {})["spawn"] = outcome
        _log("spawn.outcome", task=task.get("id"), outcome=outcome)
    return task


def _send_message(who: dict, params: dict, target: str | None) -> dict:
    _require(who, "tasks:send")
    message = params.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("parts"), list):
        raise HubError("INVALID_PARAMS", "params.message with a parts list is required")
    meta = {**(params.get("metadata") or {}), **(message.get("metadata") or {})}
    message, secret = gates.redact_message(message)
    caller = who["agent_id"]
    admin = "admin" in who["scopes"]

    if message.get("taskId"):  # continue an existing task
        fleet_acl.guard(who, "a2a.send", "resource", f"a2a:{message['taskId']}")
        task = store.post_event(message["taskId"], caller, admin=admin, message=message, secret_found=secret)
        _log("task.reply", task=task["id"], by=caller, secret=secret)
        return task

    target = target or meta.get("target")
    if not target:
        raise HubError("INVALID_PARAMS", "No target agent: use /agents/{id}/a2a or metadata.target")
    fleet_acl.guard(who, "a2a.send", "resource", f"agent:{target}")
    skill = meta.get("skill")
    if skill in (card_wake.SKILL, card_wake.RELAY_SKILL):
        raise HubError("FORBIDDEN", "Inbox check tasks can only be created by Helm's wake control", 403)
    # These are server-owned fields; ignore attempts to forge a wake outcome.
    requested_wake = meta.pop("helmWakeRequested", False)
    meta.pop("helmWake", None)
    if skill == helm_wake.SKILL:
        if caller != "admin" or not admin:
            raise HubError("FORBIDDEN", "Helm message delivery requires the registered Helm connection", 403)
        if type(requested_wake) is not bool:
            raise HubError("INVALID_PARAMS", "helmWakeRequested must be boolean")
        meta["helmWakeRequested"] = requested_wake
        meta["helmWake"] = {"phase": "requested" if requested_wake else "queued", "at": store.now()}
    idem = meta.pop("idempotencyKey", None)
    if idem is not None and (not isinstance(idem, str) or not 0 < len(idem) <= 128):
        raise HubError("INVALID_PARAMS", "idempotencyKey must be a string of 1-128 chars")
    if idem:
        existing = dispatch.find_idempotent(caller, idem)
        if existing:
            _log("task.idempotent", task=existing, by=caller)
            return store.get_task(existing, caller, admin)
    parts, brought = [], {}
    if deck_queue.enabled():  # off: files and toolkit stay plain metadata, as before
        parts, brought = links.extras(links.clean(meta.pop("files", None)), links.toolkit(meta.pop("toolkit", None)))
    if brought:
        meta.update(brought)
        message = {**message, "parts": [*message["parts"], *parts]}
    gate = "secret" if secret else gates.detect_gate(skill, meta)
    assign = meta.get("assignTo") or meta.get("developer")
    assign_s = assign.strip().lower() if isinstance(assign, str) else None
    repo = meta.get("repo")
    repo_s = repo.strip() if isinstance(repo, str) else None
    queued = deck_queue.enabled() and deck_queue.is_ref(target)
    dest, kind = (target, "deck") if queued else routing.resolve_recipient(
        target, skill, routing.message_text(message), assign_to=assign_s, repo=repo_s,
    )
    if dest != target:
        meta["routedFrom"] = target
        meta["route"] = kind
        meta["developer"] = dest
        _log("task.retarget", frm=target, to=dest, skill=skill or "-")
        target = dest
    task = store.create_task(
        caller,
        target,
        message,
        context_id=message.get("contextId"),
        skill=skill,
        gate=gate,
        metadata={k: v for k, v in meta.items() if k not in ("target",)},
    )
    if idem:
        dispatch.remember_idempotent(caller, idem, task["id"])
    if queued:  # the deck's rules pick the agent, at once when they allow it
        _log("task.created", task=task["id"], frm=caller, to=target, gate=gate, route=kind)
        try:
            deck_queue.feed(only=target[len(deck_queue.PREFIX):])
            task = store.get_task(task["id"], caller, admin)
        except Exception as e:  # the order is safe in the queue; the next tick hands it out
            _log("deck.feed_failed", task=task["id"], kind=type(e).__name__)
        return task
    try:  # HUB_STANDINS: the agent is paused, a stand-in takes the task
        covered = standins.cover(task["id"])
    except Exception as e:  # the task exists: failing here would make the sender create it twice
        covered = None
        _log("standins.failed", task=task["id"], kind=type(e).__name__)
    if covered:
        _log("task.standin", task=task["id"], frm=target, to=covered["metadata"]["hub"]["to"])
        task, target = covered, covered["metadata"]["hub"]["to"]
    _log("task.created", task=task["id"], frm=caller, to=target, gate=gate, route=kind)
    return task


async def _boarding_kick(task: dict, caller: str, admin: bool):
    """Reserve one coordinator run for a boarding-v1 task (new or answered). Returns (task, background)."""
    if not boarding_coord.configured():
        return task, None
    try:
        job, disposition = await run_in_threadpool(boarding_coord.reserve, task["id"])
    except Exception:
        _log("boarding.reserve_failed", task=task["id"])
        job, disposition = None, "internal_error"
    if job:
        task = await run_in_threadpool(store.get_task, task["id"], caller, admin)
    task["metadata"]["hub"]["boarding"] = disposition
    _log("boarding.reserve", task=task["id"], outcome=disposition)
    return task, BackgroundTask(boarding_coord.run, job) if job else None


async def _rpc(request: Request, target: str | None):
    try:
        body = await _json(request)
    except HubError as e:
        return _rpc_error(None, -32700, e.message)
    rid = body.get("id")
    if body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        return _rpc_error(rid, -32600, "Invalid JSON-RPC request")
    method = METHOD_ALIASES.get(body["method"], body["method"])
    legacy = body["method"] in METHOD_ALIASES
    params = body.get("params") or {}
    background = None
    try:
        who = _caller(request)
        caller, admin = who["agent_id"], "admin" in who["scopes"]
        if method == "SendMessage":
            deck_context = getattr(request.state, "deck_context", None)
            msg = params.get("message")
            if deck_context and isinstance(msg, dict) and not msg.get("taskId") and not msg.get("contextId"):
                msg["contextId"] = deck_context  # a send to a deck lands in the deck's task context
            task = await _with_spawn(_send_message(who, params, target))
            if task["metadata"]["hub"]["skill"] == helm_wake.SKILL and not params["message"].get("taskId"):
                try:
                    task, wake = await run_in_threadpool(helm_wake.prepare, task)
                    if wake:
                        background = BackgroundTask(helm_wake.send, wake)
                except Exception:
                    _log("helm_wake.prepare_failed", task=task["id"])
            if (task["metadata"]["hub"]["skill"] == documentator.SKILL
                    and not params["message"].get("taskId") and documentator.configured()):
                try:
                    job, disposition = await run_in_threadpool(documentator.reserve, task["id"])
                    if job:
                        background = BackgroundTask(documentator.run, job)
                        task = store.get_task(task["id"], caller, admin)
                except Exception:
                    _log("documentator.reserve_failed", task=task["id"])
                    disposition = "internal_error"
                task["metadata"]["hub"]["documentator"] = disposition
            if task["metadata"]["hub"]["skill"] == boarding_coord.SKILL and task["metadata"]["hub"]["to"] == boarding_coord.ROLE:
                task, kicked = await _boarding_kick(task, caller, admin)
                background = kicked or background
            result = {**task, "kind": "task"} if legacy else {"task": task}
        elif method == "GetTask":
            fleet_acl.guard(who, "a2a.get", "resource", f"a2a:{params.get('id', '')}")
            result = store.get_task(params.get("id", ""), caller, admin, params.get("historyLength"))
            result = await _with_spawn(result)
        elif method == "ListTasks":
            fleet_acl.guard(who, "a2a.get")
            result = store.list_tasks(
                caller,
                admin,
                agent=target,
                context_id=params.get("contextId"),
                state=params.get("status"),
                page_size=params.get("pageSize", 50),
                page_token=params.get("pageToken"),
                history_length=params.get("historyLength", 0),
            )
        elif method == "CancelTask":
            fleet_acl.guard(who, "a2a.cancel", "resource", f"a2a:{params.get('id', '')}")
            result = store.cancel(params.get("id", ""), caller, admin)
        elif method in ("SendStreamingMessage", "SubscribeToTask") or "PushNotificationConfig" in method:
            return _rpc_error(rid, -32004, "Not supported by this hub; poll GetTask or /mailbox", "UNSUPPORTED_OPERATION")
        else:
            return _rpc_error(rid, -32601, f"Method not found: {body['method']}")
    except HubError as e:
        if e.status == 401:
            return JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=401)
        code = RPC_CODES.get(e.code, -32603 if e.status >= 500 else -32600)
        return _rpc_error(rid, code, e.message, e.code)
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result}, background=background)


async def rpc_hub(request: Request):
    return await _rpc(request, None)


async def rpc_agent(request: Request):
    agent_id = request.path_params["agent_id"]
    if agent_id.lower().startswith("deck:"):  # virtual recipient: the deck's commsmate, else its leader
        try:
            if deck_queue.enabled():
                agent_id = await run_in_threadpool(deck_queue.target, agent_id)
                deck_id = agent_id[len(deck_queue.PREFIX):]
            else:
                agent_id, deck_id = await run_in_threadpool(decks.route_target, agent_id)
        except HubError as e:
            return JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=e.status)
        _log("deck.routed", deck=deck_id, to=agent_id)
        request.state.deck_context = decks.team(deck_id)["taskContext"]
    if not deck_queue.is_ref(agent_id) and not store.get_agent(agent_id):
        known = ", ".join(a["id"] for a in store.list_agents()) or "none"
        return JSONResponse(
            {"error": {"code": "AGENT_NOT_FOUND", "message": f"Unknown agent '{agent_id}'. Known agents: {known}"}},
            status_code=404,
        )
    return await _rpc(request, agent_id)


# --- mailbox REST ---------------------------------------------------------------

async def _catch_up() -> None:
    """Credit reset day passed while the hub slept? Resume on the first request (cheap, throttled, never fails)."""
    try:
        await run_in_threadpool(autopause.catch_up, None, False)
    except Exception:
        _log("autopause.catchup_failed")


@endpoint
async def mailbox(request: Request):
    who = _caller(request)
    _require(who, "tasks:receive")
    fleet_acl.guard(who, "a2a.inbox")
    can_approve = "approvals:decide" in who["scopes"] or "admin" in who["scopes"]
    if can_approve and fleet_acl.mode() == "enforce":
        try:
            fleet_acl.guard(who, "a2a.approve")
        except HubError:
            can_approve = False
    await _catch_up()
    inbox = await run_in_threadpool(
        store.mailbox, who["agent_id"], can_approve=can_approve, since=request.query_params.get("since")
    )
    await run_in_threadpool(inbox_cadence.record, who["agent_id"])
    return JSONResponse(inbox)


@endpoint
async def claim(request: Request):
    who = _caller(request)
    _require(who, "tasks:receive")
    fleet_acl.guard(who, "a2a.claim", "resource", f"a2a:{request.path_params['task_id']}")
    data = await _json(request)
    lease = int(data.get("leaseSeconds") or LEASE_SECONDS)
    lease = max(60, min(lease, 6 * 3600))
    task = store.claim(request.path_params["task_id"], who["agent_id"], lease)
    _log("task.claimed", task=task["id"], by=who["agent_id"], actor=who.get("actor"))
    return JSONResponse(task)


@endpoint
async def events(request: Request):
    who = _caller(request)
    fleet_acl.guard(who, "a2a.update", "resource", f"a2a:{request.path_params['task_id']}")
    data = await _json(request)
    message, s1 = gates.redact_message(data.get("message"))
    artifact = data.get("artifact")
    s2 = False
    if artifact:
        artifact, s2 = gates.redact_message(artifact)
    task = store.post_event(
        request.path_params["task_id"],
        who["agent_id"],
        admin="admin" in who["scopes"],
        state=data.get("state"),
        message=message,
        artifact=artifact,
        gate=data.get("gate"),
        secret_found=s1 or s2,
        usage=work.usage(data.get("usage")),
    )
    task = await _with_spawn(task)
    _log("task.event", task=task["id"], by=who["agent_id"], state=task["status"]["state"])
    background = None
    if (task["metadata"]["hub"]["skill"] == boarding_coord.SKILL and task["metadata"]["hub"]["to"] == boarding_coord.ROLE
            and message and task["status"]["state"] == store.SUBMITTED):
        task, background = await _boarding_kick(task, who["agent_id"], "admin" in who["scopes"])
    return JSONResponse(task, background=background)


@endpoint
async def task_get(request: Request):
    who = _caller(request)
    fleet_acl.guard(who, "a2a.get", "resource", f"a2a:{request.path_params['task_id']}")
    admin = "admin" in who["scopes"]
    task = await run_in_threadpool(store.get_task, request.path_params["task_id"], who["agent_id"], admin)
    task = await _with_spawn(task)
    hub = task["metadata"]["hub"]
    if admin and hub["skill"] == helm_wake.SKILL:
        task["inboxCadence"] = await run_in_threadpool(inbox_cadence.get, hub["to"])
    return JSONResponse(task)


@endpoint
async def approval(request: Request):
    who = _caller(request)
    _require(who, "approvals:decide")
    fleet_acl.guard(who, "a2a.approve", "resource", f"a2a:{request.path_params['task_id']}")
    data = await _json(request)
    separation_actor = who.get("actor", who["agent_id"]) if fleet_acl.mode() == "enforce" else None
    task = store.decide(request.path_params["task_id"], who["agent_id"], data.get("decision", ""), data.get("reason"),
                        separation_actor=separation_actor)
    task = await _with_spawn(task)
    _log("task.approval", task=task["id"], by=who["agent_id"], decision=data.get("decision"))
    return JSONResponse(task)


@endpoint
async def documentator_retry(request: Request):
    who = _caller(request)
    _require(who, "admin")
    task_id = request.path_params["task_id"]
    job, disposition = await run_in_threadpool(documentator.reserve, task_id)
    return JSONResponse({"taskId": task_id, "documentator": disposition},
                        status_code=202 if job else 409,
                        background=BackgroundTask(documentator.run, job) if job else None)


# --- admin ------------------------------------------------------------------------

@endpoint
async def admin_upsert_agent(request: Request):
    who = _caller(request)
    _require(who, "admin")
    data = await _json(request)
    agent_id = (data.get("id") or "").strip()
    if not agent_id or not all(c.isalnum() or c in "-_" for c in agent_id) or len(agent_id) > 64:
        raise HubError("INVALID_PARAMS", "id must be 1-64 chars of letters, digits, - or _")
    deck_id = data.get("deck")
    if deck_id is not None:
        decks.require_enabled()
        await run_in_threadpool(decks.require_deck, deck_id)
    out = store.upsert_agent(
        agent_id,
        data.get("displayName") or agent_id,
        kind=data.get("kind", "agent"),
        description=data.get("description", ""),
        skills=data.get("skills") or [],
        direct_url=data.get("directUrl"),
        scopes=data.get("scopes"),
        issue_key=data.get("issueKey", True),
    )
    _log("agent.upserted", agent=agent_id, key_issued=bool(out["key"]))
    if deck_id is not None:
        out["deck"] = await run_in_threadpool(
            decks.assign, deck_id, agent_id, data.get("role"), data.get("context"), "admin")
        _log("deck.assigned", agent=agent_id, deck=deck_id, by="admin")
    return JSONResponse(out)


@endpoint
async def admin_revoke(request: Request):
    who = _caller(request)
    _require(who, "admin")
    n = store.revoke_keys(request.path_params["agent_id"])
    _log("agent.keys_revoked", agent=request.path_params["agent_id"], count=n)
    return JSONResponse({"revoked": n})


@endpoint
async def secretario_worker(request: Request):
    """Provision or pause the fixed pilot identity using a dedicated bearer."""
    digest = os.environ.get("HUB_SECRETARIO_REGISTRAR_HASH", "")
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise HubError("NOT_FOUND", "Route unavailable", 404)
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(store.hash_key(bearer), digest):
        raise HubError("UNAUTHENTICATED", "Invalid registrar credential", 401)
    if await _json(request):
        raise HubError("INVALID_PARAMS", "The pilot operation does not accept a payload")

    if request.method == "PUT":
        store.register_secretario_worker(SECRETARIO_WORKER_ID, SECRETARIO_WORKER_NAME)
        _log("secretario.worker_registered", agent=SECRETARIO_WORKER_ID)
    elif store.get_agent(SECRETARIO_WORKER_ID) is not None:
        version = pace.current(store.get_pace())["version"]
        saved = store.set_agent_pause(SECRETARIO_WORKER_ID, True, version, "secretario")
        if saved["version"] != version:
            await run_in_threadpool(pace.audit, saved)
        _log("secretario.worker_paused", agent=SECRETARIO_WORKER_ID)
    return Response(status_code=204)



# --- decks ---------------------------------------------------------------------------

def _deck_actor(who: dict) -> str:
    return f"{who['actor']}>{who['agent_id']}" if who.get("actor") else who["agent_id"]


def _deck_editor(who: dict) -> bool:
    """Whether the caller may place agents: the admin key, or a listed officer. Returns is_officer."""
    if who["agent_id"] == "admin":
        return False
    _require(who, "agents:read")
    if not decks.is_officer(who["agent_id"]):
        raise HubError("FORBIDDEN", "Only deck officers may place agents", 403)
    fleet_acl.guard(who, "deck.assign")
    return True


@endpoint
async def deck_mine(request: Request):
    decks.require_enabled()
    who = _caller(request)
    _require(who, "agents:read")
    if who["agent_id"] == "admin":
        raise HubError("INVALID_PARAMS", "Use an agent key: the admin key has no deck")
    fleet_acl.guard(who, "deck.read")
    mine = await run_in_threadpool(decks.mine, who["agent_id"])
    if request.url.path.endswith("/decks"):  # list form; an agent is in one deck today
        mine = {"version": mine["version"], "agent": mine["agent"], "decks": [mine] if mine["placed"] else []}
    return JSONResponse(mine, headers={"Cache-Control": "no-store"})


@endpoint
async def deck_roster(request: Request):
    decks.require_enabled()
    who = _caller(request)
    _require(who, "agents:read")
    if who["agent_id"] != "admin":
        fleet_acl.guard(who, "deck.read")
    return JSONResponse(await run_in_threadpool(decks.roster), headers={"Cache-Control": "no-store"})


@endpoint
async def deck_member_set(request: Request):
    decks.require_enabled()
    who = _caller(request)
    officer = _deck_editor(who)
    data = await _json(request)
    welcome = data.get("welcome", True)
    if not isinstance(welcome, bool) or (officer and not welcome):
        raise HubError("INVALID_PARAMS", "welcome must be true or false, and only the admin may turn it off")
    out = await run_in_threadpool(
        decks.assign, request.path_params["deck_id"], data.get("agent"), data.get("role"), data.get("context"),
        _deck_actor(who), officer=officer, welcome=welcome)
    _log("deck.assigned", agent=out["agent"], deck=out["deck"], by=_deck_actor(who))
    return JSONResponse(out)


@endpoint
async def deck_member_remove(request: Request):
    decks.require_enabled()
    who = _caller(request)
    officer = _deck_editor(who)
    out = await run_in_threadpool(
        decks.remove, request.path_params["deck_id"], request.path_params["agent_id"], _deck_actor(who),
        officer=officer)
    _log("deck.removed", agent=out["agent"], deck=request.path_params["deck_id"], by=_deck_actor(who))
    return JSONResponse(out)


def _deck_admin(request: Request) -> dict:
    decks.require_enabled()
    who = _caller(request)
    if who["agent_id"] != "admin":
        raise HubError("FORBIDDEN", "Admin key required", 403)
    return who


@endpoint
async def admin_decks(request: Request):
    _deck_admin(request)
    if request.method == "POST":
        data = await _json(request)
        out = await run_in_threadpool(decks.create_deck, data.get("name"), data.get("charter"), "admin")
        _log("deck.created", deck=out["id"])
        return JSONResponse(out, status_code=201)
    return JSONResponse(await run_in_threadpool(decks.admin_view), headers={"Cache-Control": "no-store"})


@endpoint
async def admin_deck(request: Request):
    _deck_admin(request)
    deck_id = request.path_params["deck_id"]
    if request.method == "DELETE":
        out = await run_in_threadpool(decks.delete_deck, deck_id, "admin")
        _log("deck.deleted", deck=deck_id, moved=out["moved"])
        return JSONResponse(out)
    out = await run_in_threadpool(decks.update_deck, deck_id, await _json(request), "admin")
    _log("deck.updated", deck=deck_id)
    return JSONResponse(out)


@endpoint
async def admin_deck_officers(request: Request):
    _deck_admin(request)
    data = await _json(request)
    out = await run_in_threadpool(decks.set_officers, data.get("agents"), "admin")
    _log("deck.officers", officers=",".join(out))
    return JSONResponse({"officers": out})


# --- deck queues --------------------------------------------------------------------

def _queue_caller(request: Request, scope: str) -> str:
    deck_queue.require_enabled()
    who = _caller(request)
    if who["agent_id"] != "admin":
        _require(who, scope)
        fleet_acl.guard(who, "a2a.send" if scope == "tasks:send" else "deck.read")
    return who["agent_id"]


@endpoint
async def deck_queue_one(request: Request):
    """GET: the queue with its rules, orders and batches. PATCH: change the rules (the deck's lead, or an officer)."""
    deck_id = request.path_params["deck_id"]
    if request.method == "PATCH":
        who = _queue_caller(request, "tasks:send")
        deck_queue.require_role(who, deck_id, "officer", "lead")
        out = await run_in_threadpool(deck_queue.set_policy, deck_id, await _json(request), who)
        _log("deck.queue_policy", deck=deck_id, by=who)
        return JSONResponse(out)
    who = _queue_caller(request, "agents:read")
    deck_queue.require_role(who, deck_id, "officer", "lead", "member")
    return JSONResponse(await run_in_threadpool(deck_queue.view, deck_id), headers={"Cache-Control": "no-store"})


@endpoint
async def deck_queue_bulk(request: Request):
    who = _queue_caller(request, "tasks:send")
    out = await run_in_threadpool(deck_queue.bulk, request.path_params["deck_id"], who, await _json(request))
    _log("deck.batch", deck=out["deck"], batch=out["id"], orders=out["total"], by=who)
    return JSONResponse(out, status_code=200 if out.get("repeated") else 201)


@endpoint
async def deck_queue_take(request: Request):
    who = _queue_caller(request, "tasks:receive")
    data = await _json(request)
    lease = data.get("leaseSeconds", LEASE_SECONDS)
    if type(lease) is not int:
        raise HubError("INVALID_PARAMS", "leaseSeconds must be a whole number")
    tasks = await run_in_threadpool(deck_queue.take, request.path_params["deck_id"], who, data.get("count", 1),
                                    max(60, min(lease, 6 * 3600)))
    _log("deck.taken", deck=request.path_params["deck_id"], by=who, orders=len(tasks))
    return JSONResponse({"tasks": tasks})


@endpoint
async def deck_queue_dispatch(request: Request):
    who = _queue_caller(request, "tasks:send")
    out = await run_in_threadpool(deck_queue.dispatch_orders, request.path_params["deck_id"], who, await _json(request))
    _log("deck.dispatched", deck=request.path_params["deck_id"], by=who, to=out["to"], orders=len(out["moved"]))
    return JSONResponse(out)


@endpoint
async def deck_batch(request: Request):
    who = _queue_caller(request, "tasks:send" if request.method == "DELETE" else "agents:read")
    run = deck_queue.cancel_batch if request.method == "DELETE" else deck_queue.batch_view
    return JSONResponse(await run_in_threadpool(run, request.path_params["batch_id"], who), headers={"Cache-Control": "no-store"})


@endpoint
async def schema_get(request: Request):
    """The JSON formats of orders, batches, queue rules and the fleet config. No secrets, no key needed."""
    return JSONResponse(fleet_config.schema(request.path_params["name"]))


@endpoint
async def fleet_export(request: Request):
    _deck_admin(request)
    deck_queue.require_enabled()
    return JSONResponse(await run_in_threadpool(fleet_config.export), headers={"Cache-Control": "no-store"})


@endpoint
async def fleet_import(request: Request):
    _deck_admin(request)
    deck_queue.require_enabled()
    out = await run_in_threadpool(fleet_config.load, await _json(request), "admin")
    _log("fleet.import", applied=out["applied"], changes=len(out["changes"]))
    return JSONResponse(out)


# --- ranks ------------------------------------------------------------------------

@endpoint
async def ranks_overview(request: Request):
    ranks.require_enabled()
    who = _caller(request)
    _require(who, "agents:read")
    admin = who["agent_id"] == "admin"
    if not admin:
        fleet_acl.guard(who, "deck.read")
    return JSONResponse(await run_in_threadpool(lambda: ranks.overview(admin=admin)),
                        headers={"Cache-Control": "no-store"})


@endpoint
async def rank_rate(request: Request):
    """A personalist's rating: applied for the lower ranks, a proposal for the senior ones."""
    ranks.require_enabled()
    who = _caller(request)
    _require(who, "agents:read")
    if who["agent_id"] not in ranks.personalists():
        raise HubError("FORBIDDEN", "Only the personalist may rate agents", 403)
    fleet_acl.guard(who, "rank.assign")
    data = await _json(request)
    out = await run_in_threadpool(
        lambda: ranks.rate(request.path_params["agent_id"], data, who["agent_id"], _deck_actor(who),
                           selves={who["agent_id"], who.get("actor") or who["agent_id"]}))
    _log("rank.rated", agent=out["agent"], status=out["status"], by=_deck_actor(who))
    return JSONResponse(out)


@endpoint
async def admin_rank_set(request: Request):
    ranks.require_enabled()
    _helm_admin(request)
    out = await run_in_threadpool(ranks.set_service, request.path_params["agent_id"], await _json(request), "admin")
    _log("rank.set", agent=out["agent"])
    return JSONResponse(out)


@endpoint
async def admin_rank_decide(request: Request):
    ranks.require_enabled()
    _helm_admin(request)
    out = await run_in_threadpool(ranks.decide, request.path_params["agent_id"], await _json(request), "admin")
    _log("rank.decided", agent=out["agent"], approved=out["approved"])
    return JSONResponse(out)


# --- boarding ---------------------------------------------------------------------

@endpoint
async def admin_boarding(request: Request):
    _deck_admin(request)
    agent_id = request.path_params.get("agent_id")
    return JSONResponse(await run_in_threadpool(boarding.report, agent_id), headers={"Cache-Control": "no-store"})


def _helm_admin(request: Request) -> dict:
    """The admin key itself (Helm's connection). Agent keys with an admin scope do not count."""
    who = _caller(request)
    if who["agent_id"] != "admin" or "admin" not in who["scopes"]:
        raise HubError("FORBIDDEN", "Admin key required", 403)
    return who


@endpoint
async def admin_boarding_verify(request: Request):
    """Per-agent onboarding checkpoints (pass / fail / unobservable) and the next action. No model."""
    decks.require_enabled()
    _helm_admin(request)
    raw = request.query_params.get("agents") or request.query_params.get("agent")
    agents = [a.strip().lower() for a in raw.split(",") if a.strip()][:200] if raw else None
    return JSONResponse(await run_in_threadpool(boarding.verify_report, agents), headers={"Cache-Control": "no-store"})


@endpoint
async def admin_boarding_manual(request: Request):
    decks.require_enabled()
    _helm_admin(request)
    data = await _json(request)
    out = await run_in_threadpool(boarding.confirm_manual, request.path_params["agent_id"], data.get("item"),
                                  data.get("confirmed"), "admin")
    _log("boarding.manual", agent=out["agent"], item=data.get("item"), confirmed=data.get("confirmed"))
    return JSONResponse(out)


@endpoint
async def admin_boarding_profile(request: Request):
    """Optional boarding fields: chatUrl, chatDesktop, chatAndroid, chatIphone, chatOther and wakeVia."""
    decks.require_enabled()
    _helm_admin(request)
    data = await _json(request)
    out = await run_in_threadpool(agent_profile.set_profile, request.path_params["agent_id"], data, "admin")
    _log("boarding.profile", agent=out["agent"], fields=sorted(data), wakeVia=out["wakeVia"])
    return JSONResponse(out)


@endpoint
async def admin_boarding_chat_link(request: Request):
    """Ask an agent for its chat link again (explicit admin call; the automatic task is created only once)."""
    decks.require_enabled()
    _helm_admin(request)
    out = await run_in_threadpool(chat_link.ask, request.path_params["agent_id"], "admin")
    _log("boarding.chat_link", agent=out["agent"], created=out["created"])
    return JSONResponse(out)


@endpoint
async def admin_boarding_welcome(request: Request):
    decks.require_enabled()
    _helm_admin(request)
    out = await run_in_threadpool(boarding.resend_welcome, request.path_params["agent_id"])
    _log("boarding.welcome", agent=out["agent"])
    return JSONResponse(out)


@endpoint
async def admin_dispatch_status(request: Request):
    who = _caller(request)
    _require(who, "admin")
    if not dispatch.enabled():
        raise HubError("NOT_FOUND", "Dispatch is not enabled", 404)
    await _catch_up()
    return JSONResponse(await run_in_threadpool(dispatch.status))


async def _admin_bulk(request: Request, fn):
    who = _caller(request)
    _require(who, "admin")
    data = await _json(request)
    dry = data.pop("dryRun", True)
    if not isinstance(dry, bool):
        raise HubError("INVALID_PARAMS", "dryRun must be true or false")
    return JSONResponse(await run_in_threadpool(fn, data, who["agent_id"], dry))


@endpoint
async def admin_tasks_cancel(request: Request):
    """Admin: cancel live tasks by ids or filter. Body: {ids|from|to|contextId|state|olderThanHours, dryRun}."""
    return await _admin_bulk(request, store.admin_cancel_many)


@endpoint
async def admin_tasks_purge(request: Request):
    """Admin: permanently delete finished tasks by ids or filter. Same body; dryRun defaults to true."""
    return await _admin_bulk(request, store.admin_purge_many)


@endpoint
async def admin_dispatch_tick(request: Request):
    who = _caller(request)
    _require(who, "admin")
    if not dispatch.enabled():
        raise HubError("NOT_FOUND", "Dispatch is not enabled", 404)
    return JSONResponse(await run_in_threadpool(dispatch.tick))


@endpoint
async def admin_boarding_status(request: Request):
    boarding_coord.require_enabled()
    _helm_admin(request)
    return JSONResponse(await run_in_threadpool(boarding_coord.status), headers={"Cache-Control": "no-store"})


@endpoint
async def admin_boarding_request(request: Request):
    """Helm's Messages box and buttons: ask the coordinator (new request, or a reply with taskId)."""
    boarding_coord.require_enabled()
    _helm_admin(request)
    data = await _json(request)
    task = await run_in_threadpool(boarding_coord.submit_request, data.get("text"), data.get("intent"),
                                   data.get("agents"), data.get("taskId"))
    _log("boarding.request", task=task["id"], gate=task["metadata"]["hub"]["gate"])
    background = None
    if task["status"]["state"] == store.SUBMITTED:
        task, background = await _boarding_kick(task, "admin", True)
    if "boarding" not in task["metadata"]["hub"]:
        task["metadata"]["hub"]["boarding"] = ("secret" if task["metadata"]["hub"]["gate"] == "secret"
                                               else "disabled" if not boarding_coord.configured() else "not_ready")
    return JSONResponse(task, status_code=202, background=background)


@endpoint
async def admin_boarding_plans(request: Request):
    boarding_coord.require_enabled()
    _helm_admin(request)
    out = await run_in_threadpool(boarding_coord.list_plans, request.query_params.get("status") or None)
    return JSONResponse({"plans": out}, headers={"Cache-Control": "no-store"})


@endpoint
async def admin_boarding_plan(request: Request):
    boarding_coord.require_enabled()
    _helm_admin(request)
    return JSONResponse(await run_in_threadpool(boarding_coord.get_plan, request.path_params["plan_id"]),
                        headers={"Cache-Control": "no-store"})


@endpoint
async def admin_boarding_decide(request: Request):
    """Approve or reject a plan. Human-only: the admin key, never an agent, officer or the coordinator."""
    boarding_coord.require_enabled()
    _helm_admin(request)
    data = await _json(request)
    plan_id, decision = request.path_params["plan_id"], request.path_params["decision"]
    if decision == "approve":
        out = await run_in_threadpool(boarding_coord.approve, plan_id, data.get("sha256"),
                                      data.get("confirmDestructive"), "admin")
    elif decision == "reject":
        out = await run_in_threadpool(boarding_coord.reject, plan_id, data.get("reason"), "admin")
    else:
        raise HubError("NOT_FOUND", "Unknown decision", 404)
    _log("boarding.decision", plan=plan_id, decision=decision, status=out["status"])
    return JSONResponse(out)


# --- fleet pace -------------------------------------------------------------------

def _pace_reader_ok(request: Request) -> bool:
    """A GET /pace caller: the admin key, the gateway key, or HUB_PACE_READ_KEY.

    Pace is operational config, not a secret, but reads still take a key so the
    current fleet config is not world-readable. Pollers set HUB_PACE_READ_KEY.
    """
    auth = request.headers.get("authorization", "")
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    if not key:
        return False
    for env_name in ("HUB_ADMIN_KEY", "HUB_GATEWAY_KEY", "HUB_PACE_READ_KEY"):
        candidate = _strong_env_key(env_name)
        if candidate and hmac.compare_digest(key, candidate):
            return True
    return False


def _int_or_none(v) -> int | None:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


@endpoint
async def pace_get(request: Request):
    """Current pace. Optional headers make the read count as a delivery receipt:
    ``X-Agent-Id`` (self-reported) and ``X-Pace-Version`` (the version it now applies).
    ``ETag``/``If-None-Match`` let pollers skip the body while nothing changed."""
    if not _pace_reader_ok(request):
        raise HubError("UNAUTHENTICATED", "Missing or invalid key", 401)
    doc = pace.current(store.get_pace())
    doc["globalPace"] = pace.name_for({**doc["levers"], "pausedAgents": []})
    agent = (request.headers.get("x-agent-id") or "").strip().lower()
    if pace._valid_agent_id(agent):
        applied = _int_or_none(request.headers.get("x-pace-version"))
        if applied is not None and applied > doc["version"]:
            applied = None  # a version from the future is not a receipt
        store.record_pace_seen(agent, applied)
    etag = f'"{doc["version"]}"'
    if request.headers.get("if-none-match", "").strip() == etag:
        return Response(status_code=304, headers={"ETag": etag})
    return JSONResponse(doc, headers={"ETag": etag})


@endpoint
async def pace_ack(request: Request):
    """POST {agent, version}: an agent (or the captain on its behalf) confirms it applies ``version``."""
    if not _pace_reader_ok(request):
        raise HubError("UNAUTHENTICATED", "Missing or invalid key", 401)
    data = await _json(request)
    agent = data.get("agent")
    agent = agent.strip().lower() if isinstance(agent, str) else ""
    version = data.get("version")
    if not pace._valid_agent_id(agent):
        raise HubError("INVALID_PARAMS", "agent must be 1-64 chars of letters, digits, - or _")
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise HubError("INVALID_PARAMS", "version must be a non-negative integer")
    current = pace.current(store.get_pace())
    if version > current["version"]:
        raise HubError("INVALID_PARAMS", "version is newer than the current pace")
    if not store.record_pace_seen(agent, version):
        raise HubError("RATE_LIMITED", "too many distinct agents recorded", 429)
    return JSONResponse({"ok": True, "agent": agent, "version": version, "current": current["version"]})


@endpoint
async def admin_pace_acks(request: Request):
    """Who is on which pace version. Ids are self-reported: a delivery hint, not proof."""
    who = _caller(request)
    _require(who, "admin")
    doc = pace.current(store.get_pace())
    out = []
    for r in store.list_pace_acks():
        on_current = r["applied_version"] == doc["version"]
        latency = None
        if on_current and r["applied_at"] and doc.get("setAt"):
            from datetime import datetime
            fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
            try:
                latency = round((datetime.strptime(r["applied_at"], fmt) - datetime.strptime(doc["setAt"], fmt)).total_seconds(), 1)
            except ValueError:
                latency = None
        out.append({"agent": r["agent_id"], "appliedVersion": r["applied_version"], "appliedAt": r["applied_at"],
                    "lastSeenAt": r["last_seen_at"], "onCurrent": on_current, "latencySeconds": latency})
    return JSONResponse({"version": doc["version"], "pace": doc["pace"], "setAt": doc.get("setAt"), "agents": out})


@endpoint
async def admin_set_pace(request: Request):
    who = _caller(request)
    _require(who, "admin")
    data = await _json(request)
    try:
        is_order = isinstance(data, dict) and isinstance(data.get("pace"), str)  # a level, not a lever patch
        saved = store.update_pace(
            lambda previous: pace.validate(data, by=who["agent_id"], previous=previous), who["agent_id"],
            within=(lambda conn, doc: orders.record(conn, doc, who["agent_id"])) if is_order else None,
        )
    except pace.PaceError as e:
        raise HubError("INVALID_PARAMS", str(e))
    _log("pace.set", pace=saved["pace"], by=who["agent_id"])
    await _cover_waiting()
    await run_in_threadpool(pace.audit, saved)  # best-effort GitHub audit, never raises
    return JSONResponse(saved)


def _pause_policy_response(request: Request, snapshot: dict, *, conditional: bool = True) -> Response:
    etag = f'"{snapshot["version"]}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-store"}
    if conditional and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return JSONResponse({
        "version": snapshot["version"],
        "globalPace": snapshot["globalPace"],
        "spawningAllowedByPace": snapshot["spawningAllowedByPace"],
        "agents": [{key: row[key] for key in ("agent", "paused", "commandVersion", "paceLimit")} for row in snapshot["agents"]],
    }, headers=headers)


@endpoint
async def own_pause_policy(request: Request):
    who = _caller(request)
    caller = who["agent_id"]
    fleet_acl.guard(who, "agents.pause.read", "resource", f"agent:{caller}")
    await _catch_up()
    snapshot = await run_in_threadpool(store.agent_pause_snapshot, caller)
    return _pause_policy_response(request, snapshot)


@endpoint
async def own_pause_ack(request: Request):
    who = _caller(request)
    caller = who["agent_id"]
    fleet_acl.guard(who, "agents.pause.ack", "resource", f"agent:{caller}")
    body = await _json(request)
    version = body.get("commandVersion")
    model, window = body.get("model"), body.get("contextWindowTokens")
    usage, message = body.get("contextUsedPercent"), body.get("message")
    if type(version) is not int or version < 1:
        raise HubError("INVALID_PARAMS", "commandVersion must be a positive integer")
    if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 120):
        raise HubError("INVALID_PARAMS", "model must be 1–120 characters")
    if window is not None and (type(window) is not int or not 1 <= window <= 100_000_000):
        raise HubError("INVALID_PARAMS", "contextWindowTokens must be a positive token count")
    if usage is not None and (type(usage) not in (int, float) or not 0 <= usage <= 100):
        raise HubError("INVALID_PARAMS", "contextUsedPercent must be between 0 and 100")
    if message is not None and (not isinstance(message, str) or len(message) > 500):
        raise HubError("INVALID_PARAMS", "message must be at most 500 characters")
    safe, _ = gates.redact_message({"metadata": {"model": model, "message": message}})
    receipt = await run_in_threadpool(store.acknowledge_agent_pause, caller, version, {
        **safe["metadata"], "contextWindowTokens": window, "contextUsedPercent": usage,
    })
    return JSONResponse(receipt, headers={"Cache-Control": "no-store"})


@endpoint
async def relay_pause_policy(request: Request):
    who = _caller(request)
    relays = os.environ.get("HUB_PAUSE_RELAY_AGENTS", "").replace(",", " ").split()
    if who["agent_id"] not in relays and "admin" not in who["scopes"]:
        raise HubError("FORBIDDEN", "Pause relay access required", 403)
    fleet_acl.guard(who, "agents.pause.relay")
    snapshot = await run_in_threadpool(store.agent_pause_snapshot)
    # Roster changes do not increment the pace version.
    return _pause_policy_response(request, snapshot, conditional=False)


@endpoint
async def admin_card_wake(request: Request):
    who = _caller(request)
    agent = request.path_params["agent_id"]
    if who["agent_id"] == card_wake.WAKE_OP_AGENT:
        _require(who, card_wake.WAKE_SCOPE)
        if not card_wake.helmdeck_officers():
            raise HubError("FORBIDDEN", "Wake operator allow-list is empty", 403)
        if not card_wake.operator_may_wake(agent):
            raise HubError("FORBIDDEN", "Wake operator cannot target this agent", 403)
    elif who["agent_id"] == "admin":
        _require(who, "admin")
        fleet_acl.guard(who, "a2a.send", "resource", f"agent:{agent}")
    else:
        raise HubError("FORBIDDEN", "Wake requires the Helm connection", 403)
    body = await _json(request)
    task, wake = await run_in_threadpool(card_wake.prepare, agent, body.get("requestKey"))
    return JSONResponse(task, status_code=202 if wake else 200, headers={"Cache-Control": "no-store"},
                        background=BackgroundTask(card_wake.send, wake) if wake else None)


@endpoint
async def admin_agent_pause_status(request: Request):
    _require(_caller(request), "admin")
    snapshot = await run_in_threadpool(store.agent_pause_snapshot, request.path_params.get("agent_id"))
    def wake_routes():
        hooked = card_wake.gateway_hooked()
        return {a["agent"]: r for a in snapshot["agents"] if (r := card_wake.resolve(a["agent"], hooked=hooked))}

    configured = await run_in_threadpool(wake_routes)
    wake_cooldowns = await run_in_threadpool(card_wake.cooldown_status, {a: r.path for a, r in configured.items()})
    profiles = await run_in_threadpool(agent_profile.all_profiles)
    chat_states = await run_in_threadpool(chat_link.status_map)  # {} unless HUB_CHAT_LINK_TASKS=on
    for agent in snapshot["agents"]:
        agent_id = agent["agent"]
        for field, value in profiles.get(agent_id, {}).items():
            if value:
                agent[field] = value  # chatUrl, the other chat fields and wakeVia: only when set in boarding
        if chat_states:
            agent["chatLinkStatus"] = chat_states.get(agent_id, "notAsked")
        if agent_id in configured:
            route = configured[agent_id]
            agent["cardWakeAvailable"] = True
            agent["cardWakeTransport"] = route.path
            if route.transport == "via":
                agent["cardWakeVia"] = route.role
            agent["cardWakeCooldownSeconds"] = card_wake.cooldown_seconds(agent_id, route.path)
            agent["cardWakeAvailableAt"] = wake_cooldowns[agent_id]

    if documentator.configured():
        for agent in snapshot["agents"]:
            if agent["agent"] == documentator.ROLE:
                agent["onDemand"] = True
    snapshot["chatOptions"] = True  # this hub takes chatDesktop, chatAndroid, chatIphone and chatOther
    return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})


async def _cover_waiting() -> None:
    """After a pause: waiting tasks of covered agents go to their stand-ins. Never fails the pause itself."""
    try:
        moved = await run_in_threadpool(standins.sweep)
        if moved:
            _log("standins.moved", count=len(moved))
    except Exception:
        _log("standins.failed")


@endpoint
async def admin_agent_pause(request: Request):
    who = _caller(request)
    _require(who, "admin")
    data = await _json(request)
    agent = request.path_params["agent_id"]
    paused, version = data.get("paused"), data.get("expectedVersion")
    if not _valid_agent_id(agent) or type(paused) is not bool or type(version) is not int or version < 0:
        raise HubError("INVALID_PARAMS", "Valid agent, paused and expectedVersion are required")
    try:
        saved = store.set_agent_pause(agent, paused, version, who["agent_id"])
    except pace.PaceError as e:
        raise HubError("INVALID_PARAMS", str(e))
    _log("agent.pause", agent=agent, paused=paused, version=saved["version"], by=who["agent_id"])
    if paused:
        await _cover_waiting()
    if saved["version"] != version:
        await run_in_threadpool(pace.audit, saved)
    return JSONResponse(saved)


@endpoint
async def admin_agent_pace_limit(request: Request):
    who = _caller(request)
    _require(who, "admin")
    body = await _json(request)
    agent = request.path_params["agent_id"]
    limit, version = body.get("paceLimit"), body.get("expectedVersion")
    if (not _valid_agent_id(agent) or "paceLimit" not in body or type(version) is not int or version < 0
            or (limit is not None and (not isinstance(limit, str) or limit not in pace.PRESETS))):
        raise HubError("INVALID_PARAMS", "Valid agent, paceLimit and expectedVersion are required")
    saved = store.set_agent_pace_limit(agent, limit, version, who["agent_id"])
    _log("agent.pace_limit", agent=agent, paceLimit=limit, version=saved["version"], by=who["agent_id"])
    return JSONResponse(await run_in_threadpool(store.agent_pause_snapshot, agent))


async def healthz(request: Request):
    return JSONResponse({"ok": True, "version": VERSION})


@asynccontextmanager
async def lifespan(app):
    store.init()
    inbox_cadence.init()
    card_wake.init()
    agent_profile.init()
    chat_link.init()
    fleet_acl.init()
    decks.init()
    deck_queue.init()
    ranks.init()
    boarding.init()
    dispatch.init()
    boarding_coord.init()
    documentator.init()
    roster, bad = _known_agents()
    if not any(agent == BOOKIE_AGENT_ID for agent, _ in roster):
        roster.append((BOOKIE_AGENT_ID, "codex"))
    if bad:
        log.warning(json.dumps({"event": "warning", "msg": "HUB_KNOWN_AGENTS entries ignored", "entries": bad}))
    if roster:
        created = store.seed_agents(roster)
        _log("agents.seeded", known=[a for a, _ in roster], created=created)
    names, bad_names = _agent_names()
    names.setdefault(BOOKIE_AGENT_ID, BOOKIE_DISPLAY_NAME)
    if bad_names:
        log.warning(json.dumps({"event": "warning", "msg": "HUB_AGENT_NAMES entries ignored", "entries": bad_names}))
    if names:
        counts = store.set_display_names(names)
        _log("agents.named", count=len(names), **counts)
    if not _admin_key():
        log.warning(
            json.dumps({"event": "warning", "msg": "HUB_ADMIN_KEY unset or weak (<32 chars); admin routes disabled"})
        )
    if spawner.enabled() or spawner.routes():
        _log("spawner", **spawner.config_summary())
        _log("routing", **routing.config_summary())
        _log("cursor", **cursor_wake.config_summary())
    try:
        autopause.catch_up()
    except Exception:
        _log("autopause.catchup_failed")
    store._chat_link()  # agents not asked yet (no-op unless HUB_CHAT_LINK_TASKS=on)
    _log("startup", version=VERSION, db=os.environ.get("HUB_DB_PATH", "/data/hub.sqlite3"))
    loop_task = None
    if dispatch.enabled() and os.environ.get("HUB_DISPATCH_LOOP", "true").lower() != "false":
        import asyncio
        loop_task = asyncio.create_task(dispatch.run_forever())
        _log("dispatch", dryRun=dispatch.dry_run(), tickSeconds=dispatch.tick_seconds())
    yield
    if loop_task:
        loop_task.cancel()


routes = [
    Route("/healthz", healthz),
    Route("/internal/v1/authz/check", fleet_check, methods=["POST"]),
    Route("/internal/v1/crew/list", fleet_directory, methods=["POST"]),
    Route("/internal/v1/crew/commands", fleet_command, methods=["POST"]),
    Route("/.well-known/agent-card.json", hub_card),
    Route("/.well-known/agent.json", hub_card),  # 0.3 path
    Route("/a2a", rpc_hub, methods=["POST"]),
    Route("/agents", agents_list),
    Route("/developers", developers_list),
    Route("/agents/{agent_id}/.well-known/agent-card.json", agent_card),
    Route("/agents/{agent_id}/.well-known/agent.json", agent_card),
    Route("/agents/{agent_id}/a2a", rpc_agent, methods=["POST"]),
    Route("/mailbox", mailbox),
    Route("/tasks/{task_id}", task_get),
    Route("/admin/documentator/{task_id}/retry", documentator_retry, methods=["POST"]),
    Route("/tasks/{task_id}/claim", claim, methods=["POST"]),
    Route("/tasks/{task_id}/events", events, methods=["POST"]),
    Route("/tasks/{task_id}/approval", approval, methods=["POST"]),
    Route("/admin/agents", admin_upsert_agent, methods=["POST"]),
    Route("/internal/v1/secretario/openrouterworker", secretario_worker, methods=["PUT", "DELETE"]),
    Route("/admin/agents/{agent_id}/revoke", admin_revoke, methods=["POST"]),
    Route("/agents/me/deck", deck_mine),
    Route("/agents/me/decks", deck_mine),
    Route("/decks", deck_roster),
    Route("/schemas/{name}", schema_get),
    Route("/admin/fleet/export", fleet_export),
    Route("/admin/fleet/import", fleet_import, methods=["POST"]),
    Route("/decks/{deck_id}/queue", deck_queue_one, methods=["GET", "PATCH"]),
    Route("/decks/batches/{batch_id}", deck_batch, methods=["GET", "DELETE"]),
    Route("/decks/{deck_id}/queue/bulk", deck_queue_bulk, methods=["POST"]),
    Route("/decks/{deck_id}/queue/take", deck_queue_take, methods=["POST"]),
    Route("/decks/{deck_id}/queue/dispatch", deck_queue_dispatch, methods=["POST"]),
    Route("/decks/{deck_id}/members", deck_member_set, methods=["POST"]),
    Route("/decks/{deck_id}/members/{agent_id}", deck_member_remove, methods=["DELETE"]),
    Route("/ranks", ranks_overview),
    Route("/ranks/{agent_id}", rank_rate, methods=["POST"]),
    Route("/admin/agents/{agent_id}/service", admin_rank_set, methods=["PUT"]),
    Route("/admin/ranks/{agent_id}/decide", admin_rank_decide, methods=["POST"]),
    # Fixed paths first: they would otherwise match /admin/boarding/{agent_id}.
    Route("/admin/boarding", admin_boarding),
    Route("/admin/boarding/verify", admin_boarding_verify),
    Route("/admin/boarding/status", admin_boarding_status),
    Route("/admin/dispatch/status", admin_dispatch_status),
    Route("/admin/dispatch/tick", admin_dispatch_tick, methods=["POST"]),
    Route("/admin/tasks/cancel", admin_tasks_cancel, methods=["POST"]),
    Route("/admin/tasks/purge", admin_tasks_purge, methods=["POST"]),
    Route("/admin/boarding/requests", admin_boarding_request, methods=["POST"]),
    Route("/admin/boarding/plans", admin_boarding_plans),
    Route("/admin/boarding/plans/{plan_id}", admin_boarding_plan),
    Route("/admin/boarding/plans/{plan_id}/{decision}", admin_boarding_decide, methods=["POST"]),
    Route("/admin/boarding/{agent_id}", admin_boarding),
    Route("/admin/boarding/{agent_id}/manual", admin_boarding_manual, methods=["POST"]),
    Route("/admin/boarding/{agent_id}/profile", admin_boarding_profile, methods=["POST"]),
    Route("/admin/boarding/{agent_id}/chat-link", admin_boarding_chat_link, methods=["POST"]),
    Route("/admin/boarding/{agent_id}/welcome", admin_boarding_welcome, methods=["POST"]),
    Route("/admin/decks", admin_decks, methods=["GET", "POST"]),
    Route("/admin/decks/officers", admin_deck_officers, methods=["PUT"]),
    Route("/admin/decks/{deck_id}", admin_deck, methods=["PATCH", "DELETE"]),
    Route("/agents/me/pause", own_pause_policy),
    Route("/agents/me/pause/ack", own_pause_ack, methods=["POST"]),
    Route("/agents/pause-feed", relay_pause_policy),
    Route("/admin/agents/pause", admin_agent_pause_status),
    Route("/admin/agents/{agent_id}/wake", admin_card_wake, methods=["POST"]),
    Route("/admin/agents/{agent_id}/pause", admin_agent_pause_status),
    Route("/admin/agents/{agent_id}/pause", admin_agent_pause, methods=["POST"]),
    Route("/admin/agents/{agent_id}/pace-limit", admin_agent_pace_limit, methods=["POST"]),
    Route("/pace", pace_get),
    Route("/pace/ack", pace_ack, methods=["POST"]),
    Route("/admin/pace", admin_set_pace, methods=["POST"]),
    Route("/admin/pace/acks", admin_pace_acks),
]

app = Starlette(routes=routes, lifespan=lifespan)
