"""File and data links on a task: where the data for the work is. The hub passes orders, never the data itself.

``metadata.files`` (``a2a_send`` ``files``, batch items) is a list of links: ``{"ref": ..., "name"?: ..., "note"?: ...}`` or
just the ref. A ref is ``hold:<sha256>`` (a file in the Ship's Hold), or an ``https://`` / ``sftp://`` address elsewhere.
A link that carries its own access (a password, a signature) is refused: it would be readable in the task and on the board.

``metadata.toolkit`` is optional and usually absent: what a special task needs beyond the agent's normal tools.
``{"tools": [...], "plugins": [...], "connect": [{"kind": "mcp|acp|a2a|api", "name": ..., "url"?: ..., "note"?: ...}]}``
A connection is a wish, not a permission. It is ``cleared`` only when its host is on Marek's list
(``HUB_CONNECT_ALLOWED_HOSTS``); any other is shown to the agent as "ask Marek first", so a task can never steer an agent
to an unknown server by itself. Access keys never travel in a task.
"""

from __future__ import annotations

import ipaddress
import os
import re
from typing import Any
from urllib.parse import SplitResult, parse_qsl, urlsplit

from . import gates
from .store import HubError

MAX_FILES = 20
HOLD_RE = re.compile(r"^hold:[0-9a-f]{64}$")
SIGNED = re.compile(r"(signature|token(?![a-z])|secret|password|passwd|credential|api[-_]?key|^sig$|^key$|^auth(orization)?$|^access$|^jwt$)", re.I)
OPAQUE = re.compile(r"^(Bearer |eyJ[\w-]+\.)", re.I)  # a value that is an access pass whatever its name is
WEBHOOK = re.compile(r"^(hooks\.slack\.com/|(\w+\.)?discord(app)?\.com/api/(v\d+/)?webhooks/|api\.telegram\.org/(file/)?bot)", re.I)


def _carries_access(url: SplitResult) -> bool:
    if url.password is not None or (url.scheme == "https" and url.username) or WEBHOOK.match(f"{url.hostname}{url.path}"):
        return True
    pairs = parse_qsl(url.query, keep_blank_values=True) + parse_qsl(url.fragment, keep_blank_values=True)
    return any(SIGNED.search(k) or OPAQUE.match(v) for k, v in pairs)


def _inside(host: str) -> bool:
    """Addresses that mean something else on every machine, or a server's own inside."""
    host = host.lower().rstrip(".")
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        if re.fullmatch(r"\d+|0x[0-9a-f]*", host.rpartition(".")[2]):  # 127.1, 0x7f.1: an IP address written in disguise
            return True
        return "." not in host or host.endswith((".localhost", ".local", ".internal"))


def _bad(n: int, why: str) -> HubError:
    return HubError("INVALID_PARAMS", f"files[{n}]: {why}")


def _text(value: Any, n: int, label: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise _bad(n, f"{label} must be one line of at most {limit} characters")
    return value.strip()


def clean(value: Any) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_FILES:
        raise HubError("INVALID_PARAMS", f"files must be a list of at most {MAX_FILES} links")
    out = []
    for n, item in enumerate(value, 1):
        item = {"ref": item} if isinstance(item, str) else item
        if not isinstance(item, dict) or set(item) - {"ref", "name", "note"}:
            raise _bad(n, "give ref, and if you like name and note")
        ref = _text(item.get("ref"), n, "ref", 2000)
        if not HOLD_RE.match(ref):
            try:
                url = urlsplit(ref)
                host, _ = url.hostname, url.port
            except ValueError:
                raise _bad(n, "not a valid address") from None
            if url.scheme not in ("https", "sftp") or not host or any(c.isspace() for c in ref):
                raise _bad(n, "ref must be hold:<sha256>, https://... or sftp://...")
            if _inside(host):
                raise _bad(n, "that address only works inside one machine or network")
            if _carries_access(url):
                raise _bad(n, "the link carries its own access; put the file in the Ship's Hold and link that")
        row = {"ref": ref, "name": _text(item.get("name"), n, "name", 200), "note": _text(item.get("note"), n, "note", 300)}
        if gates.redact_message({"parts": [{"text": " ".join(row.values())}]})[1]:
            raise _bad(n, "appears to contain a credential; remove it")
        out.append({k: v for k, v in row.items() if v})
    return out


def as_text(files: list[dict]) -> str:
    """The same links for the reader of the message: every agent sees them, whatever tool it uses."""
    return "Soubory a data:\n" + "\n".join(
        "- " + (f"{f['name']}: " if f.get("name") else "") + f["ref"] + (f" ({f['note']})" if f.get("note") else "") for f in files)


# --- toolkit: tools, plugins and outside connections for special tasks ---------------------------------

KINDS = ("mcp", "acp", "a2a", "api")
NAME_RE = re.compile(r"^[\w][\w .:@/+-]{0,79}$")


def allowed_hosts() -> set[str]:
    raw = os.environ.get("HUB_CONNECT_ALLOWED_HOSTS", "")
    return {h.strip().lower() for h in re.split(r"[,;\s]+", raw) if h.strip()}


def _names(value: Any, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 20 or any(not isinstance(v, str) or not NAME_RE.match(v) for v in value):
        raise HubError("INVALID_PARAMS", f"toolkit.{label} must be a list of at most 20 short names")
    return list(dict.fromkeys(value))


def toolkit(value: Any) -> dict:
    """The checked section, or {} when there is nothing special to bring."""
    if value is None or value == {}:
        return {}
    if not isinstance(value, dict) or set(value) - {"tools", "plugins", "connect"}:
        raise HubError("INVALID_PARAMS", "toolkit takes tools, plugins and connect")
    wanted = value.get("connect") or []
    if not isinstance(wanted, list) or len(wanted) > 10:
        raise HubError("INVALID_PARAMS", "toolkit.connect must be a list of at most 10 connections")
    connect = []
    for n, item in enumerate(wanted, 1):
        where = f"toolkit.connect[{n}]"
        if not isinstance(item, dict) or set(item) - {"kind", "name", "url", "note"} or item.get("kind") not in KINDS \
                or not isinstance(item.get("name"), str) or not NAME_RE.match(item["name"]):
            raise HubError("INVALID_PARAMS", f"{where}: give kind ({', '.join(KINDS)}) and name, and if you like url and note")
        row = {"kind": item["kind"], "name": item["name"]}
        if item.get("url"):
            link = clean([{"ref": item["url"], "note": item.get("note")}])[0]
            if not link["ref"].startswith("https://"):
                raise HubError("INVALID_PARAMS", f"{where}: url must start with https://")
            row["url"] = link["ref"]
        elif item.get("note"):
            row["note"] = clean([{"ref": "https://note.invalid", "note": item["note"]}])[0].get("note", "")
        if item.get("url") and item.get("note"):
            row["note"] = link["note"]
        row["cleared"] = bool(row.get("url")) and (urlsplit(row["url"]).hostname or "").lower() in allowed_hosts()
        connect.append(row)
    out = {"tools": _names(value.get("tools"), "tools"), "plugins": _names(value.get("plugins"), "plugins"), "connect": connect}
    return {k: v for k, v in out.items() if v}


def toolkit_text(kit: dict) -> str:
    lines = ["Výbava pro tuto úlohu:"]
    if kit.get("tools"):
        lines.append("- Nástroje: " + ", ".join(kit["tools"]))
    if kit.get("plugins"):
        lines.append("- Pluginy: " + ", ".join(kit["plugins"]))
    for x in kit.get("connect", []):
        lines.append(f"- Připojit {x['kind'].upper()} {x['name']}" + (f" ({x['url']})" if x.get("url") else "")
                     + (f": {x['note']}" if x.get("note") else "")
                     + ("" if x["cleared"] else ". NENÍ schváleno: připoj jen to, co už máš povolené, jinak se zeptej Marka."))
    return "\n".join(lines)


def extras(files: list[dict], kit: dict) -> tuple[list[dict], dict]:
    """(message parts, metadata) for what a task brings along; both empty for an ordinary task."""
    parts = ([{"text": as_text(files)}] if files else []) + ([{"text": toolkit_text(kit)}] if kit else [])
    return parts, {**({"files": files} if files else {}), **({"toolkit": kit} if kit else {})}
