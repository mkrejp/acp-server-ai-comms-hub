"""Approval gates and secret redaction.

Gated work (merge, deploy, secrets) never reaches a worker until a human with
the approvals:decide scope approves it.
"""

from __future__ import annotations

import copy
import re
from typing import Any

MERGE_SKILLS = {"merge", "merge_pr"}
DEPLOY_SKILLS = {"deploy", "redeploy", "rollback"}

SECRET_PATTERNS = [
    re.compile(p)
    for p in (
        r"acph_[A-Za-z0-9_\-]{20,}",  # this hub's own keys
        r"gh[pousr]_[A-Za-z0-9]{30,}",  # GitHub tokens
        r"github_pat_[A-Za-z0-9_]{30,}",
        r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{20,}",  # OpenAI / Anthropic style
        r"xai-[A-Za-z0-9]{20,}",  # xAI
        r"AKIA[0-9A-Z]{16}",  # AWS access key id
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
        # same line only: "token: <value>", not "...your own token:\n<next sentence>"
        r"(?i)\b(?:password|passwd|secret|api[_-]?key|token)[ \t]*[:=][ \t]*['\"]?[^\s'\"]{8,}",
        r"(?i)postgres(?:ql)?://[^\s:@/]+:[^\s@/]+@",  # DSN with password
    )
]

REDACTED = "[REDACTED by acp-hub]"


def _redact_str(s: str) -> tuple[str, bool]:
    found = False
    for p in SECRET_PATTERNS:
        s, n = p.subn(REDACTED, s)
        found = found or n > 0
    return s, found


def _redact_any(v: Any) -> tuple[Any, bool]:
    if isinstance(v, str):
        return _redact_str(v)
    if isinstance(v, list):
        found = False
        out = []
        for x in v:
            y, f = _redact_any(x)
            out.append(y)
            found = found or f
        return out, found
    if isinstance(v, dict):
        found = False
        out = {}
        for k, x in v.items():
            y, f = _redact_any(x)
            out[k] = y
            found = found or f
        return out, found
    return v, False


def redact_message(message: dict | None) -> tuple[dict | None, bool]:
    """Return a copy with secrets in parts and metadata replaced, and whether any were found."""
    if not message:
        return message, False
    m = copy.deepcopy(message)
    parts, f1 = _redact_any(m.get("parts") or [])
    meta, f2 = _redact_any(m.get("metadata") or {})
    m["parts"], m["metadata"] = parts, meta
    return m, (f1 or f2)


def detect_gate(skill: str | None, metadata: dict | None) -> str | None:
    intent = str((metadata or {}).get("intent") or "").strip().lower()
    skill = (skill or "").strip().lower()  # MERGE needs the same approval as merge
    if skill in MERGE_SKILLS or intent == "merge":
        return "merge"
    if skill in DEPLOY_SKILLS or intent == "deploy":
        return "deploy"
    return None
