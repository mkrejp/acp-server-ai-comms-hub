"""Route fleetclaude intake to a cloud worker instead of a laptop-bound chat.

Grok bots send development work to ``fleetclaude``. HookClaudius is a dispatcher: it
must not bounce that work back to Marek or to a Claude chat that only runs while his
laptop is open. When a **worker** role is registered, the hub retargets the task there
and the spawner fires that role's Claude Code routine (cloud, idle cost zero).

Classification is cheap and local: skill first, then a short-question heuristic.
Senders override with ``skill=status`` (dispatcher) or ``skill=code`` / ``dev`` (worker).
"""

from __future__ import annotations

import os
import re
from typing import Any

from . import store

# Skills that stay on the dispatcher (HookClaudius). Everything else is work.
DISPATCHER_SKILLS = frozenset({
    "status", "question", "ping", "claude-sync", "dispatch-escalation",
    "deck-assignment", "helm-inbox-check", "helm-wake-relay", "helm-message",
})
WORKER_SKILLS = frozenset({
    "code", "dev", "docs", "review", "runbook", "implement", "pr", "write",
})
# Default map: intake identities → cloud worker. Override with HUB_SPAWN_WORKERS;
# set it empty to disable retargeting.
DEFAULT_WORKERS = "fleetclaude=claude-dev; claude-hook=claude-dev"
# Laptop-bound board tags: never a reason for the dispatcher to wait.
LAPTOP_CLAIM_PREFIXES = ("Claude/marek-chat-", "claude/marek-chat-")

_QUESTION_START = re.compile(
    r"^(who|what|when|where|why|how|is|are|can|does|do|did|has|have|which)\b",
    re.IGNORECASE,
)
_WORK_VERBS = re.compile(
    r"\b(write|implement|review|runbook|commit|fix|patch|refactor|pull request|"
    r"docs?|code|develop|build|migrate|schema)\b",
    re.IGNORECASE,
)


def _entries(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in raw.replace("\n", ";").split(";"):
        key, sep, val = entry.partition("=")
        if sep and key.strip() and val.strip():
            out[key.strip().lower()] = val.strip().lower()
    return out


def workers() -> dict[str, str]:
    """Intake agent → worker role. Empty env disables; unset uses DEFAULT_WORKERS."""
    if "HUB_SPAWN_WORKERS" in os.environ:
        return _entries(os.environ.get("HUB_SPAWN_WORKERS") or "")
    return _entries(DEFAULT_WORKERS)


def message_text(message: dict | None) -> str:
    """Join text parts from an A2A message; ignore non-text parts."""
    if not isinstance(message, dict):
        return ""
    parts = message.get("parts") or []
    bits = [
        p.get("text", "") for p in parts
        if isinstance(p, dict) and isinstance(p.get("text"), str)
    ]
    return " ".join(" ".join(bits).split()).strip()


def classify(skill: str | None, text: str = "") -> str:
    """Return ``dispatcher`` or ``worker``.

    Unknown / missing skill: a short question with no work verbs is dispatcher;
    everything else is worker so real work does not wait on a laptop chat.
    """
    skill_key = (skill or "").strip().lower()
    if skill_key in DISPATCHER_SKILLS:
        return "dispatcher"
    if skill_key in WORKER_SKILLS:
        return "worker"
    stripped = (text or "").strip()
    if (
        stripped
        and len(stripped) <= 160
        and stripped.endswith("?")
        and _QUESTION_START.match(stripped)
        and not _WORK_VERBS.search(stripped)
    ):
        return "dispatcher"
    return "worker"


def resolve_recipient(target: str, skill: str | None, text: str = "") -> tuple[str, str]:
    """Who should own the task: ``(agent_id, dispatcher|worker)``.

    Retargets to the worker only when that agent is already in the hub registry.
    Missing worker → leave the original target (HookClaudius still wakes).
    """
    target_key = (target or "").strip().lower()
    kind = classify(skill, text)
    worker = workers().get(target_key)
    if kind != "worker" or not worker or worker == target_key:
        return target_key, kind
    if store.get_agent(worker) is None:
        return target_key, "worker"
    return worker, "worker"


def first_user_text(task: dict) -> str:
    """Text of the first user message on the task, if any."""
    for msg in task.get("history") or []:
        if isinstance(msg, dict) and msg.get("role") in ("ROLE_USER", "user"):
            return message_text(msg)
    return ""


def apply_retarget(task: dict) -> dict:
    """If a SUBMITTED intake task is work, move it to the cloud worker. Never raises."""
    try:
        hub = (task.get("metadata") or {}).get("hub") or {}
        if (task.get("status") or {}).get("state") not in (store.SUBMITTED, store.WORKING):
            return task
        current = hub.get("to") or ""
        skill = hub.get("skill")
        dest, kind = resolve_recipient(current, skill, first_user_text(task))
        if dest == current or kind != "worker":
            return task
        return store.retarget(task["id"], dest, routed_from=current)
    except Exception:  # pragma: no cover - routing must never break delivery
        return task


def config_summary() -> dict[str, Any]:
    """Safe to log: worker map and whether each worker agent exists."""
    mapping = workers()
    return {
        "workers": mapping,
        "registered": {src: bool(store.get_agent(dst)) for src, dst in mapping.items()},
    }
