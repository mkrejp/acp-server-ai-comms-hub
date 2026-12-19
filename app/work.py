"""What a task cost: working time, tokens and who worked on it. Nothing new is stored except reported tokens.

Time comes from the hub's own event log: it runs from a claim until the agent finishes, asks, or loses the task. A silence
longer than the heartbeat limit (``HUB_LEASE_STALE_SECONDS``, 15 min) counts only up to that limit, so a chat left open
overnight is not eight hours of work. Tokens are what the agent reports (``usage`` on an update, since its last report);
the hub cannot see them. ``tokensReported`` is false when nobody did.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from . import store
from .store import HubError

HISTORY = 40
MAX_TOKENS = 1_000_000_000
LOST = {"deck.returned", "deck.moved", "deck.fed", "retargeted", "standin", "canceled"}
LABEL = {"deck.fed": "handed out", "deck.returned": "back to the queue", "deck.moved": "moved to another deck",
         "retargeted": "readdressed", "standin": "stand-in"}
SHOWN = {"created", "claimed", "canceled", "approval", *LABEL}


def usage(value: Any) -> dict | None:
    """Checked ``usage`` of one update: whole numbers of tokens since the agent's last report, and the model."""
    if value is None:
        return None
    if not isinstance(value, dict) or not value or set(value) - {"inputTokens", "outputTokens", "model"}:
        raise HubError("INVALID_PARAMS", "usage takes inputTokens, outputTokens and model")
    out: dict[str, Any] = {}
    for key in ("inputTokens", "outputTokens"):
        n = value.get(key, 0)
        if type(n) is not int or not 0 <= n <= MAX_TOKENS:
            raise HubError("INVALID_PARAMS", f"usage.{key} must be a whole number of tokens")
        out[key] = n
    model = value.get("model")
    if model is not None:
        if not isinstance(model, str) or not 0 < len(model) <= 120 or not model.isprintable():
            raise HubError("INVALID_PARAMS", "usage.model must be a short name")
        out["model"] = model
    return out


def _at(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def of(conn, task_id: str, now: datetime | None = None, *, history: bool = True) -> dict:
    now = now or datetime.now(timezone.utc)
    cap = store.lease_stale_seconds() or 10 ** 9
    agents: dict[str, dict] = {}
    log: list[dict] = []
    worker, since = None, None
    tokens_in = tokens_out = 0
    models: list[str] = []
    reported = False

    def person(name: str) -> dict:
        return agents.setdefault(name, {"agent": name, "seconds": 0.0, "inputTokens": 0, "outputTokens": 0})

    def run_until(at: datetime) -> None:
        if worker and since:
            person(worker)["seconds"] += max(0.0, min((at - since).total_seconds(), cap))

    state = None
    for e in conn.execute("SELECT actor, type, payload_json, created_at FROM events WHERE task_id=? ORDER BY created_at, rowid",
                          (task_id,)):
        at, data = _at(e["created_at"]), json.loads(e["payload_json"] or "{}")
        run_until(at)
        since = at
        if e["type"] == "claimed":
            worker = e["actor"]
        elif e["type"] in LOST:
            worker = None
        elif e["type"] == "update":
            if data.get("state") != store.WORKING:
                worker = None
            elif worker is None and data.get("state") != state:
                worker = e["actor"]  # started without a claim
            use = data.get("usage")
            if isinstance(use, dict):
                reported = True
                who = person(e["actor"])
                who["inputTokens"] += use.get("inputTokens", 0)
                who["outputTokens"] += use.get("outputTokens", 0)
                tokens_in += use.get("inputTokens", 0)
                tokens_out += use.get("outputTokens", 0)
                if use.get("model") and use["model"] not in models:
                    models.append(use["model"])
        if e["type"] in SHOWN or (e["type"] == "update" and data.get("state") != state):
            what = LABEL.get(e["type"]) or ((data.get("state") or "").removeprefix("TASK_STATE_").lower().replace("_", " ")
                                            if e["type"] == "update" else e["type"])
            log.append({"at": e["created_at"], "by": e["actor"], "what": what, **({"to": data["to"]} if data.get("to") else {})})
        state = data.get("state") or (store.WORKING if e["type"] == "claimed" else state)
    run_until(now)
    people = [{**a, "seconds": round(a["seconds"])} for a in agents.values()]
    return {"seconds": sum(a["seconds"] for a in people), "inputTokens": tokens_in, "outputTokens": tokens_out,
            "tokensReported": reported, "models": models, "workedBy": people, **({"history": log[-HISTORY:]} if history else {})}


def total(conn, task_ids: list[str], now: datetime | None = None) -> dict:
    """Sums for a batch or a deck."""
    out = {"seconds": 0, "inputTokens": 0, "outputTokens": 0, "tasksWithTokens": 0}
    for task_id in task_ids:
        w = of(conn, task_id, now, history=False)
        for key in ("seconds", "inputTokens", "outputTokens"):
            out[key] += w[key]
        out["tasksWithTokens"] += int(w["tokensReported"])
    return out
