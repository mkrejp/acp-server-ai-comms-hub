"""Speed orders and who has received them (HUB_ORDER_RECEIPT=on; default off, then nothing here runs).

An *order* is a pace write made by a person through POST /admin/pace with a ``pace`` level (ringing the same level again
counts). Pause and resume writes, automatic ones included, are not orders. Each order is stored with its own version,
because later pause writes raise the pace version.

An agent has *received* an order when its applied pace version is at least the order's version (``pace_acks``), or its
``agents.last_seen_at`` is later than the order. An ack posted by someone else on the agent's behalf (a relay) cannot be
told apart from the agent's own and counts.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime

from . import pace, store

KEY = "pace_order"


def enabled() -> bool:
    return os.environ.get("HUB_ORDER_RECEIPT", "off").strip().lower() in {"on", "true", "1", "yes"}


def _int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, "")))
    except ValueError:
        return default


def receipt_minutes() -> int:
    return _int("HUB_ORDER_RECEIPT_MINUTES", 5, 1)


def grace_minutes() -> int:
    return _int("HUB_ORDER_WAKE_GRACE_MINUTES", 5, 1)


def record(conn: sqlite3.Connection, doc: dict, by: str) -> None:
    """Called inside the pace write of a person's order."""
    if not enabled():
        return
    value = {"version": doc["version"], "level": pace.base_name(doc), "at": store.now(), "by": by}
    conn.execute(
        "INSERT INTO settings(key, value_json, updated_at, updated_by) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at, "
        "updated_by=excluded.updated_by", (KEY, json.dumps(value), value["at"], by))


def latest(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT value_json FROM settings WHERE key=?", (KEY,)).fetchone()
    try:
        order = json.loads(row["value_json"]) if row else None
    except ValueError:
        return None
    if not isinstance(order, dict):
        return None
    version, level, at = order.get("version"), order.get("level"), order.get("at")
    if type(version) is not int or version < 0 or level not in pace.PRESETS or not isinstance(at, str):
        return None
    try:  # the hub's own format only (fractional seconds, Z)
        datetime.strptime(at, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return None
    return order


def receipt(conn: sqlite3.Connection, agent: str, order: dict) -> str | None:
    """When ``agent`` received the order, or None."""
    row = conn.execute("SELECT applied_version, applied_at FROM pace_acks WHERE agent_id=?", (agent,)).fetchone()
    if row and row["applied_version"] is not None and row["applied_version"] >= order["version"]:
        return row["applied_at"] or order["at"]
    seen = conn.execute("SELECT last_seen_at FROM agents WHERE id=?", (agent,)).fetchone()
    if seen and seen["last_seen_at"] and seen["last_seen_at"] > order["at"]:
        return seen["last_seen_at"]
    return None


def summary(conn: sqlite3.Connection, order: dict | None, holder: str | None) -> dict | None:
    if not order:
        return None
    got = receipt(conn, holder, order) if holder else None
    return {"level": order["level"], "version": order["version"], "at": order["at"], "by": order.get("by"),
            "inChargeConfirmed": bool(got), "inChargeConfirmedAt": got}
