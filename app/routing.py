"""Route fleetclaude intake to a pool of cloud developers.

Grok bots send development work to ``fleetclaude``. HookClaudius is a dispatcher: it
must not bounce that work back to Marek or to a Claude chat that only runs while his
laptop is open. The hub picks a **registered, wakeable** developer from an ordered
pool (cost tier = list order), then the matching adapter fires that developer
(Claude Code routine, or Cursor Cloud Agents API). Future developers are added by
registry + env only; this module has no per-id branches.

Classification is cheap and local: skill first, then a short-question heuristic.
Senders override with ``skill=status`` (dispatcher) or ``skill=code`` / ``dev`` (worker),
and may name a developer with ``metadata.assignTo`` / ``metadata.developer``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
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
# Intake → ordered developer pool (cheapest first). Override with HUB_SPAWN_WORKERS;
# set it empty to disable retargeting. Values are comma-separated hub agent ids.
DEFAULT_WORKERS = (
    "fleetclaude=claude-dev,curcoderalpha; claude-hook=claude-dev,curcoderalpha"
)
# Laptop-bound board tags: never a reason for the dispatcher to wait.
LAPTOP_CLAIM_PREFIXES = ("Claude/marek-chat-", "claude/marek-chat-")
# Spawn outcomes that mean "this developer did not take it" — try the next one.
ADVANCE_SPAWNS = frozenset({"failed", "no_token", "no_route", "error"})

_QUESTION_START = re.compile(
    r"^(who|what|when|where|why|how|is|are|can|does|do|did|has|have|which)\b",
    re.IGNORECASE,
)
_WORK_VERBS = re.compile(
    r"\b(write|implement|review|runbook|commit|fix|patch|refactor|pull request|"
    r"docs?|code|develop|build|migrate|schema)\b",
    re.IGNORECASE,
)
_AGENT_ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_REPO = re.compile(r"github\.com/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)", re.IGNORECASE)


@dataclass(frozen=True)
class Developer:
    """One registered (or configured) developer in the heterogeneous pool."""

    agent_id: str
    kind: str
    tier: int
    skills: tuple[str, ...]
    repos: tuple[str, ...]


def _entries(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in raw.replace("\n", ";").split(";"):
        key, sep, val = entry.partition("=")
        if sep and key.strip() and val.strip():
            out[key.strip().lower()] = val.strip().lower()
    return out


def _ids(raw: str) -> list[str]:
    """Comma/space-separated agent ids, order preserved, duplicates dropped."""
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.replace(" ", ",").split(","):
        ident = part.strip().lower()
        if ident and _AGENT_ID.match(ident) and ident not in seen:
            seen.add(ident)
            out.append(ident)
    return out


def pools() -> dict[str, list[str]]:
    """Intake agent → ordered developer ids. Empty env disables; unset uses DEFAULT_WORKERS."""
    raw = os.environ.get("HUB_SPAWN_WORKERS") if "HUB_SPAWN_WORKERS" in os.environ else DEFAULT_WORKERS
    return {src: _ids(dest) for src, dest in _entries(raw or "").items() if _ids(dest)}


def workers() -> dict[str, str]:
    """Intake agent → first-choice worker (compat with the single-dest map)."""
    return {src: dests[0] for src, dests in pools().items() if dests}


def all_pool_ids() -> list[str]:
    """Unique developer ids across every intake pool, first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for dests in pools().values():
        for ident in dests:
            if ident not in seen:
                seen.add(ident)
                out.append(ident)
    overlays = _developer_overlays()
    for ident in overlays:
        if ident not in seen:
            seen.add(ident)
            out.append(ident)
    return out


def _developer_overlays() -> dict[str, dict[str, str]]:
    """Parse ``HUB_DEVELOPERS``: ``id=kind=cursor,tier=2,skills=code|dev,repos=url``.

    Adding a developer is this plus registry / ``HUB_SPAWN_WORKERS`` — no code change.
    """
    raw = os.environ.get("HUB_DEVELOPERS") or ""
    out: dict[str, dict[str, str]] = {}
    for entry in raw.replace("\n", ";").split(";"):
        ident, sep, rest = entry.partition("=")
        ident = ident.strip().lower()
        if not sep or not _AGENT_ID.match(ident):
            continue
        fields: dict[str, str] = {}
        for part in rest.split(","):
            key, eq, val = part.partition("=")
            if eq and key.strip():
                fields[key.strip().lower()] = val.strip()
        out[ident] = fields
    return out


def _split_list(raw: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in raw.replace(",", "|").split("|") if p.strip())


def developer_spec(agent_id: str) -> Developer | None:
    """Capabilities/kind/tier for one pool member. Unknown id → None."""
    ident = (agent_id or "").strip().lower()
    if not ident:
        return None
    pool_index = {aid: i for i, aid in enumerate(all_pool_ids())}
    if ident not in pool_index and ident not in _developer_overlays():
        return None
    overlay = _developer_overlays().get(ident, {})
    agent = store.get_agent(ident)
    kind = (overlay.get("kind") or (agent or {}).get("kind") or "agent").strip().lower()[:16]
    try:
        tier = int(overlay["tier"]) if overlay.get("tier") not in (None, "") else pool_index.get(ident, 99)
    except ValueError:
        tier = pool_index.get(ident, 99)
    skills_raw = overlay.get("skills")
    if skills_raw:
        skills = _split_list(skills_raw.lower())
    else:
        skills = tuple(str(s).lower() for s in (agent or {}).get("skills") or [] if s)
    repos = _split_list(overlay.get("repos") or "")
    return Developer(ident, kind or "agent", max(0, tier), skills, repos)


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


_NOT_CURSOR_KINDS = frozenset({"grok", "claude", "chatgpt", "codex", "gemini", "service"})


def extra_cursor_agents() -> set[str]:
    """Ids in ``HUB_CURSOR_AGENTS`` (comma/space), always treated as Cursor regardless of kind."""
    raw = os.environ.get("HUB_CURSOR_AGENTS", "")
    return {p.strip().lower() for p in re.split(r"[,;\s]+", raw) if p.strip() and _AGENT_ID.match(p.strip().lower())}


def is_cursor_agent(agent_id: str) -> bool:
    """True for an onboarded Cursor identity that the hub should launch via the Cursor API.

    ``kind=cursor`` always qualifies. Ids that start with ``cursor`` also qualify unless the
    registry already gave them a non-Cursor kind (tests seed ``cursorofficer:grok``). Truncated
    kinds such as ``agen`` still match. Extra ids: ``HUB_CURSOR_AGENTS``.
    """
    ident = (agent_id or "").strip().lower()
    if not ident or not _AGENT_ID.match(ident):
        return False
    if ident in extra_cursor_agents():
        return True
    spec = developer_spec(ident)
    if spec and spec.kind == "cursor":
        return True
    agent = store.get_agent(ident)
    kind = (agent.get("kind") or "") if agent else ""
    if kind == "cursor":
        return True
    return ident.startswith("cursor") and kind not in _NOT_CURSOR_KINDS


def wake_kind(agent_id: str) -> str:
    """How the hub starts this agent: ``cursor`` or ``spawner``."""
    if is_cursor_agent(agent_id):
        return "cursor"
    return "spawner"


def wakeable(agent_id: str) -> bool:
    """True when the hub can actually start this developer right now."""
    if store.get_agent(agent_id) is None:
        return False
    if wake_kind(agent_id) == "cursor":
        from . import cursor_wake
        return cursor_wake.enabled()
    from . import spawner
    role = spawner.aliases().get(agent_id, agent_id)
    token = (os.environ.get(spawner.token_env_name(role)) or "").strip()
    return bool(spawner.routes().get(role) and len(token) >= 20)


def _task_repos(text: str, explicit: str | None) -> list[str]:
    found: list[str] = []
    if explicit:
        found.append(explicit.strip().lower())
    for match in _REPO.findall(text or ""):
        found.append(match.lower())
    return found


def _matches_repo(spec: Developer, task_repos: list[str]) -> bool:
    if not spec.repos or not task_repos:
        return True
    needles = [r.lower() for r in spec.repos]
    for named in task_repos:
        if any(n in named or named in n for n in needles):
            return True
    return False


def _matches_skill(spec: Developer, skill: str | None) -> bool:
    if not spec.skills or not (skill or "").strip():
        return True
    return (skill or "").strip().lower() in spec.skills


def pick(
    pool: list[str],
    *,
    skill: str | None,
    text: str = "",
    assign_to: str | None = None,
    repo: str | None = None,
    skip: list[str] | None = None,
) -> str | None:
    """Choose a developer from ``pool``. Explicit target first; else cheapest idle wakeable.

    ``skip`` is already-tried ids (unclaimed / failed spawn). Busy developers are
    deprioritised, not excluded, so work still lands if everyone is occupied.
    """
    skip_set = {s.lower() for s in (skip or [])}
    task_repos = _task_repos(text, repo)
    assign = (assign_to or "").strip().lower()
    if assign and assign not in skip_set and store.get_agent(assign) and wakeable(assign):
        # Explicit target from the sender or HookClaudius wins over cheapest-first.
        return assign

    eligible: list[tuple[bool, int, int, str]] = []
    for index, ident in enumerate(pool):
        if ident in skip_set or ident == assign:
            continue
        if not wakeable(ident):
            continue
        spec = developer_spec(ident) or Developer(ident, "agent", index, (), ())
        if not _matches_skill(spec, skill):
            continue
        if not _matches_repo(spec, task_repos):
            continue
        busy = store.developer_busy(ident)
        eligible.append((busy, spec.tier, index, ident))
    if not eligible:
        return None
    eligible.sort()
    return eligible[0][3]


def resolve_recipient(
    target: str,
    skill: str | None,
    text: str = "",
    *,
    assign_to: str | None = None,
    repo: str | None = None,
    skip: list[str] | None = None,
) -> tuple[str, str]:
    """Who should own the task: ``(agent_id, dispatcher|worker)``.

    Direct send to a pool member stays there. Intake work is retargeted only when
    at least one developer is registered and wakeable. Missing pool → original target.
    """
    target_key = (target or "").strip().lower()
    kind = classify(skill, text)
    pool_ids = all_pool_ids()
    if target_key in pool_ids:
        return target_key, "worker"
    if kind != "worker":
        return target_key, kind
    pool = pools().get(target_key) or []
    if not pool and not (assign_to or "").strip():
        return target_key, kind
    chosen = pick(pool, skill=skill, text=text, assign_to=assign_to, repo=repo, skip=skip)
    if not chosen:
        return target_key, "worker"
    return chosen, "worker"


def first_user_text(task: dict) -> str:
    """Text of the first user message on the task, if any."""
    for msg in task.get("history") or []:
        if isinstance(msg, dict) and msg.get("role") in ("ROLE_USER", "user"):
            return message_text(msg)
    return ""


def _assign_from(task: dict, hub: dict[str, Any]) -> str | None:
    meta = task.get("metadata") or {}
    for key in ("assignTo", "developer"):
        val = meta.get(key) or hub.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return None


def _tried_from(task: dict, hub: dict[str, Any]) -> list[str]:
    meta = task.get("metadata") or {}
    raw = meta.get("developerTried") or hub.get("developerTried") or []
    if isinstance(raw, list):
        return [str(x).lower() for x in raw if x]
    return []


def should_advance(task: dict) -> bool:
    """True when the current developer failed to take the task (spawn fail or unclaimed)."""
    hub = (task.get("metadata") or {}).get("hub") or {}
    delivery = hub.get("delivery") if isinstance(hub.get("delivery"), dict) else {}
    spawn = delivery.get("spawn") or hub.get("spawn")
    if spawn in ADVANCE_SPAWNS:
        return True
    return delivery.get("status") == "unclaimed"


def apply_retarget(task: dict) -> dict:
    """Move a SUBMITTED/stale-WORKING work task onto a developer. Never raises.

    First assignment: intake → cheapest matching wakeable developer. Fallback: after
    unclaimed timeout or a failed spawn, try the next developer in the pool. Exhausted
    pool stays put so dispatch can dead-letter to grokkapitan.
    """
    try:
        hub = (task.get("metadata") or {}).get("hub") or {}
        if (task.get("status") or {}).get("state") not in (store.SUBMITTED, store.WORKING):
            return task
        current = hub.get("to") or ""
        skill = hub.get("skill")
        text = first_user_text(task)
        assign = _assign_from(task, hub)
        repo = (task.get("metadata") or {}).get("repo")
        repo_s = repo.strip() if isinstance(repo, str) else None
        intake = hub.get("routedFrom") or current
        pool = pools().get(intake) or pools().get(current) or []
        tried = _tried_from(task, hub)
        on_developer = current in all_pool_ids() and current != intake

        if on_developer and should_advance(task):
            skip = list(dict.fromkeys(tried + [current]))
            nxt = pick(pool or all_pool_ids(), skill=skill, text=text, assign_to=None,
                       repo=repo_s, skip=skip)
            if not nxt or nxt == current:
                return task
            return store.retarget(task["id"], nxt, routed_from=intake or current, tried=skip)

        dest, kind = resolve_recipient(
            current, skill, text, assign_to=assign, repo=repo_s, skip=tried or None,
        )
        if dest == current or kind != "worker":
            return task
        return store.retarget(task["id"], dest, routed_from=current, tried=tried)
    except Exception:  # pragma: no cover - routing must never break delivery
        return task


def roster() -> list[dict[str, Any]]:
    """Public developer list for HookClaudius (no secrets)."""
    rows: list[dict[str, Any]] = []
    for ident in all_pool_ids():
        spec = developer_spec(ident) or Developer(ident, "agent", 99, (), ())
        registered = store.get_agent(ident) is not None
        can_wake = wakeable(ident)
        rows.append({
            "id": ident,
            "kind": spec.kind,
            "tier": spec.tier,
            "skills": list(spec.skills),
            "repos": list(spec.repos),
            "registered": registered,
            "wakeable": can_wake,
            "busy": store.developer_busy(ident) if registered else False,
            "wake": wake_kind(ident) if can_wake else "none",
        })
    return rows


def config_summary() -> dict[str, Any]:
    """Safe to log: pool map and whether each developer is registered/wakeable."""
    mapping = pools()
    return {
        "workers": workers(),
        "pools": mapping,
        "developers": roster(),
        "cursorEnabled": _cursor_enabled(),
    }


def _cursor_enabled() -> bool:
    """Lazy so routing can load before cursor_wake."""
    try:
        from . import cursor_wake
        return cursor_wake.enabled()
    except Exception:  # pragma: no cover
        return False
