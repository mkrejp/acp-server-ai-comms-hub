"""Fleet pace: the one runtime control the whole fleet reads.

The hub is the single source of truth. The Fleet Throttle panel sets the pace
with ``POST /admin/pace`` (admin key); every token-spending service reads it with
``GET /pace`` and applies the levers it cares about, falling back to its own env
defaults when the hub is unreachable or a lever is absent. Nothing here is a
secret, and nothing here bypasses the merge / deploy / secret gates or the
RAGloader sole-writer rule — pace is operational config only.

The five named paces mirror the panel's telegraph (see the panel README). A
levers dict that matches a preset exactly is reported under that name; anything
else is ``custom``.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("acp-hub")

# lever name -> (type, bounds/choices). Order is the wire order.
QUERY_CHOICES = ("novita", "fastembed")
FIGURE_CHOICES = ("off", "novita")

# STOP keeps ``spawn`` off; its caps only serve Marek's own tasks and the orders for the officer in charge
# (``store.hold_exempt``). Levers with ``spawn`` switched off by hand are "custom" and start nothing at all.
PRESETS: dict[str, dict[str, Any]] = {
    "stop":    {"spawn": False, "maxHour": 5,  "maxDay": 10,  "ingest": 0, "query": "novita",    "rerank": False, "chat": False, "figure": "off",    "rateTokenPerMin": 20,  "rateGlobalPerMin": 60},
    "standby": {"spawn": True,  "maxHour": 8,  "maxDay": 20,  "ingest": 1, "query": "novita",    "rerank": False, "chat": False, "figure": "off",    "rateTokenPerMin": 30,  "rateGlobalPerMin": 120},
    "dev_slow":{"devOnly": True, "spawn": True,  "maxHour": 20, "maxDay": 50,  "ingest": 1, "query": "novita",    "rerank": False, "chat": False, "figure": "off",    "rateTokenPerMin": 45,  "rateGlobalPerMin": 200},
    "slow":    {"spawn": True,  "maxHour": 10, "maxDay": 25,  "ingest": 1, "query": "novita",    "rerank": False, "chat": False, "figure": "off",    "rateTokenPerMin": 45,  "rateGlobalPerMin": 200},
    "half":    {"spawn": True,  "maxHour": 25, "maxDay": 100, "ingest": 1, "query": "novita",    "rerank": True,  "chat": False, "figure": "off",    "rateTokenPerMin": 60,  "rateGlobalPerMin": 300},
    "full":    {"spawn": True,  "maxHour": 50, "maxDay": 200, "ingest": 2, "query": "fastembed", "rerank": True,  "chat": True,  "figure": "novita", "rateTokenPerMin": 120, "rateGlobalPerMin": 600},
}
DEFAULT_PACE = "half"
# Run caps (maxHour, maxDay) before Marek raised them on 18 Dec 2026; see ``raise_old_caps``.
_OLD_CAPS = {"stop": (0, 0), "standby": (1, 4), "dev_slow": (2, 10), "slow": (2, 10), "half": (6, 30), "full": (12, 80)}

_INT_LEVERS = {"maxHour": (0, 240), "maxDay": (0, 2000), "ingest": (0, 8),
               "rateTokenPerMin": (0, 100000), "rateGlobalPerMin": (0, 1000000)}
_BOOL_LEVERS = ("spawn", "rerank", "chat", "devOnly")
_LEVER_KEYS = set(_INT_LEVERS) | set(_BOOL_LEVERS) | {"query", "figure", "pausedAgents"}
MAX_PAUSED = 64


class PaceError(ValueError):
    """Bad pace request; the message is fixed, safe text."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _valid_agent_id(v: Any) -> bool:
    return isinstance(v, str) and 0 < len(v) <= 64 and all(c.isalnum() or c in "-_" for c in v)


def normalize_levers(raw: Any) -> dict[str, Any]:
    """Return a complete, type-checked levers dict (preset defaults fill any gaps)."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PaceError("levers must be an object")
    unknown = set(raw) - _LEVER_KEYS
    if unknown:
        raise PaceError("unknown levers: " + ", ".join(sorted(unknown))[:120])
    out = dict(PRESETS[DEFAULT_PACE])
    for k in _BOOL_LEVERS:
        if k in raw:
            if not isinstance(raw[k], bool):
                raise PaceError(f"{k} must be true or false")
            out[k] = raw[k]
    for k, (lo, hi) in _INT_LEVERS.items():
        if k in raw:
            v = raw[k]
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise PaceError(f"{k} must be an integer in {lo}..{hi}")
            out[k] = v
    if "query" in raw:
        if raw["query"] not in QUERY_CHOICES:
            raise PaceError("query must be one of " + ", ".join(QUERY_CHOICES))
        out["query"] = raw["query"]
    if "figure" in raw:
        if raw["figure"] not in FIGURE_CHOICES:
            raise PaceError("figure must be one of " + ", ".join(FIGURE_CHOICES))
        out["figure"] = raw["figure"]
    paused = raw.get("pausedAgents", [])
    if not isinstance(paused, list) or len(paused) > MAX_PAUSED or not all(_valid_agent_id(a) for a in paused):
        raise PaceError(f"pausedAgents must be a list of up to {MAX_PAUSED} agent ids")
    out["pausedAgents"] = sorted({a.lower() for a in paused})
    return out


def name_for(levers: dict[str, Any]) -> str:
    """The preset name whose levers match exactly, else 'custom'. pausedAgents must be empty to match."""
    if levers.get("pausedAgents"):
        return "custom"
    core = {k: v for k, v in levers.items() if k != "pausedAgents"}
    for name, preset in PRESETS.items():
        if core == preset:
            return name
    return "custom"


def base_name(policy: dict[str, Any]) -> str:
    """The speed the captain ordered. ``policy["pace"]`` reads "custom" while any agent is paused, so a rule that
    depends on the speed (who may be woken at STOP or STAND BY, windows, caps) must use this name instead."""
    levers = policy.get("levers")
    if not isinstance(levers, dict):
        return policy.get("pace") or DEFAULT_PACE
    return name_for({**levers, "pausedAgents": []})


def raise_old_caps(levers: dict[str, Any]) -> dict[str, Any] | None:
    """The same order with today's run caps when ``levers`` is a preset with its caps from before 18 Dec 2026.

    The store keeps the numbers of the last order, so without this the running speed would keep its old caps and
    read "custom" until someone rings it again. None when nothing has to change (hand-tuned levers stay as set)."""
    core = {k: v for k, v in levers.items() if k != "pausedAgents"}
    for name, (hour, day) in _OLD_CAPS.items():
        if core == {**PRESETS[name], "maxHour": hour, "maxDay": day}:
            return {**levers, "maxHour": PRESETS[name]["maxHour"], "maxDay": PRESETS[name]["maxDay"]}
    return None


def base_given(levers_in: Any) -> set[str]:
    """Lever names the caller explicitly sent."""
    return set(levers_in) if isinstance(levers_in, dict) else set()


def validate(body: Any, *, by: str, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a stored pace document from a POST body. Accepts {pace} or {levers} or both.

    ``previous`` is the currently stored pace doc. Ringing never silently wipes what the
    caller did not mention: ``pausedAgents`` is carried over unless the body sets it, and a
    levers-only body is a PATCH on the previous levers (not a reset to the Half defaults).
    """
    if not isinstance(body, dict):
        raise PaceError("body must be a JSON object")
    pace = body.get("pace")
    levers_in = body.get("levers")
    prev_levers = (previous or {}).get("levers")
    prev_levers = prev_levers if isinstance(prev_levers, dict) else None
    if pace is not None:
        if not isinstance(pace, str) or pace not in PRESETS:
            raise PaceError("pace must be one of " + ", ".join(PRESETS) + " (or omit it and send levers)")
        base = dict(PRESETS[pace])
        # a pace plus explicit levers = that preset overridden by the given levers
        if isinstance(levers_in, dict):
            base.update({k: v for k, v in levers_in.items() if k in _LEVER_KEYS})
        if prev_levers is not None and "pausedAgents" not in base_given(levers_in):
            base["pausedAgents"] = prev_levers.get("pausedAgents", [])
        levers = normalize_levers(base)
    else:
        if prev_levers is not None and isinstance(levers_in, dict):
            levers_in = {**prev_levers, **levers_in}
        levers = normalize_levers(levers_in)
    note = body.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > 280):
        raise PaceError("note must be a string up to 280 chars")
    return {
        "pace": name_for(levers),
        "levers": levers,
        "setBy": by,
        "setAt": _now(),
        "note": (note.strip() if isinstance(note, str) else None) or None,
    }


def default_doc() -> dict[str, Any]:
    """The pace shown before anyone has set one: the documented default, no author."""
    return {"pace": DEFAULT_PACE, "levers": normalize_levers(dict(PRESETS[DEFAULT_PACE])),
            "setBy": None, "setAt": None, "note": "default (no pace set yet)", "version": 0}


def current(stored: dict[str, Any] | None) -> dict[str, Any]:
    """What GET /pace returns: the stored pace, or the default when none is set."""
    if not stored or not isinstance(stored.get("levers"), dict):
        return default_doc()
    # recompute the name defensively in case presets changed since it was stored
    version = stored.get("version")
    version = version if isinstance(version, int) and not isinstance(version, bool) and version >= 0 else 0
    return {**stored, "pace": name_for(stored["levers"]), "version": version}


def audit(doc: dict[str, Any]) -> None:
    """Best-effort: record the pace change to a GitHub file for a durable, auditable trail.

    Enabled only when PACE_AUDIT_REPO (owner/repo), PACE_AUDIT_TOKEN and optional
    PACE_AUDIT_PATH / PACE_AUDIT_BRANCH are set. Never raises and never blocks the
    pace change — the live source of truth is the hub store, not GitHub.
    """
    repo = (os.environ.get("PACE_AUDIT_REPO") or "").strip()
    token = (os.environ.get("PACE_AUDIT_TOKEN") or "").strip()
    if not repo or not token or "/" not in repo:
        return
    path = (os.environ.get("PACE_AUDIT_PATH") or "fleet/pace.json").strip().lstrip("/")
    branch = (os.environ.get("PACE_AUDIT_BRANCH") or "main").strip()
    api = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "User-Agent": "acp-hub-pace/1", "X-GitHub-Api-Version": "2022-11-28"}
    try:
        import base64

        sha = None
        get = urllib.request.Request(f"{api}?ref={branch}", headers=headers, method="GET")
        try:
            with urllib.request.urlopen(get, timeout=4) as r:  # noqa: S310 (api.github.com only)
                sha = json.loads(r.read() or "{}").get("sha")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        payload: dict[str, Any] = {
            "message": f"fleet pace → {doc['pace']} by {doc.get('setBy') or 'admin'}",
            "content": base64.b64encode(json.dumps(doc, indent=2).encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha
        put = urllib.request.Request(api, data=json.dumps(payload).encode("utf-8"), headers=headers, method="PUT")
        with urllib.request.urlopen(put, timeout=4) as r:  # noqa: S310
            r.read()
        log.info(json.dumps({"event": "pace.audited", "repo": repo, "path": path, "pace": doc["pace"]}))
    except Exception:  # pragma: no cover - audit is best-effort only
        log.warning(json.dumps({"event": "pace.audit_failed", "repo": repo, "path": path}))
