"""Small, bounded history of actual authenticated inbox reads; no active polling."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime, timezone
from statistics import median

from . import store

log = logging.getLogger("acp-hub")
SPAN = 7 * 86400
MAX_SAMPLES = 32
SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_check_history (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    samples_json TEXT NOT NULL
)
"""


def init() -> None:
    with store.connect() as conn:
        conn.execute(SCHEMA)


def record(agent: str, *, checked_at: int | None = None) -> None:
    if agent == "admin":
        return  # A Helm operator checking for a reply is not the recipient checking its inbox.
    try:
        with store.tx() as conn:
            ts = int(time.time()) if checked_at is None else checked_at
            row = conn.execute("SELECT samples_json FROM inbox_check_history WHERE agent_id=?", (agent,)).fetchone()
            samples = json.loads(row["samples_json"]) if row else []
            if samples and ts <= samples[-1]:
                return
            samples = [v for v in samples[-(MAX_SAMPLES - 1):] if ts - v <= SPAN]
            samples.append(ts)
            conn.execute(
                """INSERT INTO inbox_check_history(agent_id, samples_json) VALUES (?, ?)
                   ON CONFLICT(agent_id) DO UPDATE SET samples_json=excluded.samples_json""",
                (agent, json.dumps(samples)),
            )
    except (sqlite3.Error, ValueError):
        log.warning("inbox cadence sample not saved")


def summarize(samples: list[int], now: int) -> dict:
    if not samples:
        return {"lastCheckedAt": None, "typicalSeconds": None, "stale": False}
    last = samples[-1]
    result = {
        "lastCheckedAt": datetime.fromtimestamp(last, timezone.utc).isoformat(),
        "typicalSeconds": None,
        "stale": False,
    }
    # Ignore brief manual bursts and inconclusive or irregular intervals.
    recent = [t for t in samples if last - t <= SPAN][-7:]
    if len(recent) < 4 or recent[-1] - recent[0] < 30:
        return result
    gaps = [b - a for a, b in zip(recent, recent[1:])]
    typical = median(gaps)
    matching = sum(1 for gap in gaps if typical * .67 <= gap <= typical * 1.5)
    if typical <= 0 or matching < max(3, len(gaps) - 1):
        return result
    result.update(typicalSeconds=round(typical), stale=now - last > max(120, typical * 3))
    return result


def get(agent: str) -> dict:
    try:
        with store.connect() as conn:
            row = conn.execute("SELECT samples_json FROM inbox_check_history WHERE agent_id=?", (agent,)).fetchone()
        return summarize(json.loads(row["samples_json"]) if row else [], int(time.time()))
    except (sqlite3.Error, ValueError, OverflowError):
        return summarize([], int(time.time()))
