"""One optional, targeted wake for an authenticated Helm message."""
from __future__ import annotations

import logging
import os
import urllib.error
from dataclasses import dataclass

from . import spawner, store

log = logging.getLogger("acp-hub")
SKILL = "helm-message"
ACTOR = "system:helm-wake"  # not a valid external agent ID


@dataclass(frozen=True)
class Wake:
    seq: int
    task_id: str
    role: str


def prepare(task: dict) -> tuple[dict, Wake | None]:
    tid = task["id"]
    hub = task["metadata"]["hub"]
    role = hub["to"]
    if task["metadata"].get("helmWakeRequested") is not True:
        return task, None
    if task["status"]["state"] != store.SUBMITTED:
        return store.set_helm_wake(tid, "held"), None
    selected = os.getenv("HUB_HELM_WAKE_ROLE", "").strip()
    if os.getenv("HUB_HELM_WAKE_ENABLED") != "true":
        return store.set_helm_wake(tid, "disabled"), None
    if role != selected or not role.startswith("claude-") or role not in spawner.routes():
        return store.set_helm_wake(tid, "no_route"), None
    if len(os.getenv(spawner.token_env_name(role), "").strip()) < 20:
        return store.set_helm_wake(tid, "no_route"), None
    if not spawner.enabled():
        return store.set_helm_wake(tid, "paused"), None
    seq, reason = store.reserve_spawn(
        role, tid, ACTOR, active_window=spawner._int_env("HUB_SPAWN_ACTIVE_WINDOW_SECONDS", 600),
        max_per_hour=spawner.max_per_hour(), max_per_day=spawner.max_per_day(), helm_wake=True,
    )
    if seq is None:
        if reason == "duplicate":
            return store.get_task(tid, "admin", admin=True), None
        return store.set_helm_wake(tid, "paused" if reason == "disabled" else reason), None
    return store.get_task(tid, "admin", admin=True), Wake(seq, tid, role)


def send(wake: Wake) -> None:
    try:
        # Recheck at the outbound boundary: approval, cancellation, pause or STOP
        # can arrive after reservation but before the background call starts.
        result = store.begin_helm_wake(wake.seq, wake.task_id, wake.role)
        if result == "duplicate":
            return
        if (result != "go" or not spawner.enabled() or os.getenv("HUB_HELM_WAKE_ENABLED") != "true"
                or os.getenv("HUB_HELM_WAKE_ROLE", "").strip() != wake.role):
            store.finish_spawn(wake.seq, wake.task_id, ok=False, detail="stopped before send",
                               session_url=None, session_id=None, helm_status="held")
            return
        url = spawner.routes().get(wake.role)
        token = os.getenv(spawner.token_env_name(wake.role), "").strip()
        if not url or len(token) < 20:
            store.finish_spawn(wake.seq, wake.task_id, ok=False, detail="route unavailable",
                               session_url=None, session_id=None, helm_status="no_route")
            return
        try:
            # No message content goes to the trigger. The agent fetches its own Hub task.
            body = spawner._post_fire(url, token, f"role={wake.role} task={wake.task_id}")
            session_url = body.get("claude_code_session_url") if isinstance(body, dict) else None
            session_id = body.get("claude_code_session_id") if isinstance(body, dict) else None
            ok = isinstance(session_url, str) and session_url.startswith("https://claude.ai/")
            status = "sent" if ok else "unconfirmed"
        except urllib.error.HTTPError as error:
            ok, session_url, session_id = False, None, None
            status = "rejected" if error.code in {400, 401, 403, 404, 422, 429} else "unconfirmed"
        except (OSError, ValueError):
            ok, session_url, session_id, status = False, None, None, "unconfirmed"
        # /fire has no guaranteed idempotency; never retry an uncertain paid request.
        store.finish_spawn(wake.seq, wake.task_id, ok=ok, detail=status,
                           session_url=session_url if ok else None, session_id=session_id, helm_status=status)
    except Exception:
        log.error("helm wake could not be reconciled task=%s", wake.task_id)
