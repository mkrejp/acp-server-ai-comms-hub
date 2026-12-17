"""Fleet identity directory and least-privilege policy for Animarium Hub."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3

from . import store
from .store import HubError

LOG = logging.getLogger(__name__)
FLEET = "animarium"
IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
PRINCIPAL = re.compile(r"(human:google:[A-Za-z0-9_-]{1,128}|(?:bot|service):[a-z][a-z0-9_-]{0,63})\Z")
A2A_WORK = frozenset("a2a.agents a2a.inbox a2a.get a2a.send a2a.claim a2a.update a2a.cancel".split())
CREW = A2A_WORK | frozenset("board.read board.write pace.read pace.ack agents.pause.read agents.pause.ack rag.read deck.read".split())
HELM = frozenset("crew.read crew.manage crew.profile.write pace.read pace.write agents.pause board.read board.write board.notify billing.read billing.write billing.refresh deck.manage".split())
MCP = CREW | {"board.notify", "a2a.approve", "agents.pause.relay", "pace.ack.delegate", "pace.write", "deck.assign", "rank.assign"}
WORKLOAD = frozenset("rag.read rag.ingest rag.console.read rag.audit.read rag.ingest.write rag.ingest.inspect rag.release.read rag.release.apply rag.release.rollback catalog.write geoserver.read geoserver.admin backup.write ocr.run billing.write deploy.execute".split())
READER = frozenset("rag.read rag.console.read rag.audit.read rag.release.read rag.release.apply rag.release.rollback".split())
INGESTER = frozenset("rag.console.read rag.audit.read rag.ingest.write rag.ingest.inspect".split())
ACTIONS = {"helm": HELM, "mcp": MCP, "workload": WORKLOAD, "workload-reader": READER, "workload-ingester": INGESTER}
PERMISSIONS = HELM | MCP | WORKLOAD
ROLES = {
    "owner": PERMISSIONS - {"rag.ingest", "rag.ingest.write", "rag.release.apply", "rag.release.rollback", "deploy.execute", "a2a.approve", "billing.write", "catalog.write", "backup.write", "ocr.run", "agents.pause.relay", "pace.ack.delegate"},
    "admin": CREW | {"crew.read", "crew.manage", "crew.profile.write", "deck.assign", "rank.assign"},
    "officer": CREW | {"crew.profile.write", "deck.assign", "rank.assign"},
    "operator": frozenset({"pace.read", "pace.write", "agents.pause", "board.notify"}),
    "approver": frozenset({"a2a.approve", "a2a.get", "a2a.inbox"}),
    "billing_viewer": frozenset({"billing.read"}),
    "crew": CREW,
    "service_writer": frozenset({"rag.ingest", "rag.ingest.write", "rag.ingest.inspect"}),
    "rag_release_publisher": frozenset({"rag.release.read", "rag.release.apply", "rag.release.rollback"}),
    "rag_observer": frozenset({"rag.console.read", "rag.audit.read", "rag.release.read", "rag.ingest.inspect"}),
    "pause_relay": frozenset({"agents.pause.relay", "pace.ack.delegate"}),
    "catalog_writer": frozenset({"catalog.write"}),
    "backup_writer": frozenset({"backup.write"}),
    "ocr_worker": frozenset({"ocr.run"}),
    "spend_reporter": frozenset({"billing.write"}),
    "deployment_service": frozenset({"deploy.execute"}),
}
SENSITIVE = {"operator", "approver", "billing_viewer", "service_writer", "catalog_writer", "backup_writer", "ocr_worker", "spend_reporter", "deployment_service", "rag_release_publisher", "rag_observer", "pause_relay"}
SERVICE_ROLES = {"service_writer", "catalog_writer", "backup_writer", "ocr_worker", "spend_reporter", "deployment_service", "rag_release_publisher", "pause_relay"}
SCOPES = {"fleet", "deck", "project", "resource"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS fleet_acl_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL
);
INSERT OR IGNORE INTO fleet_acl_state(singleton,version) VALUES(1,1);
CREATE TABLE IF NOT EXISTS fleet_principals (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('human','bot','service')),
    display_name TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('invited','active','suspended')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fleet_groups (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('deck','workgroup'))
);
CREATE TABLE IF NOT EXISTS fleet_memberships (
    group_id TEXT NOT NULL REFERENCES fleet_groups(id),
    principal_id TEXT NOT NULL REFERENCES fleet_principals(id),
    PRIMARY KEY(group_id,principal_id)
);
CREATE TABLE IF NOT EXISTS fleet_grants (
    id INTEGER PRIMARY KEY,
    subject_type TEXT NOT NULL CHECK(subject_type IN ('principal','group')),
    subject_id TEXT NOT NULL, role TEXT NOT NULL,
    scope_type TEXT NOT NULL CHECK(scope_type IN ('fleet','deck','project','resource')), scope_id TEXT NOT NULL,
    UNIQUE(subject_type,subject_id,role,scope_type,scope_id)
);
CREATE INDEX IF NOT EXISTS fleet_grants_subject ON fleet_grants(subject_type,subject_id);
CREATE TABLE IF NOT EXISTS fleet_acl_audit (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, caller TEXT NOT NULL, command TEXT NOT NULL,
    target TEXT NOT NULL, policy_version INTEGER NOT NULL, created_at TEXT NOT NULL
);
"""


def mode() -> str:
    value = os.getenv("FLEET_ACL_MODE", "off").strip().lower()
    if value not in {"off", "shadow", "enforce"}:
        LOG.error("Invalid FLEET_ACL_MODE; failing closed")
        return "enforce"
    return value


def init() -> None:
    with store.connect() as conn:
        conn.executescript(SCHEMA)


def check_service(service: str, bearer: str) -> None:
    try:
        tokens = json.loads(os.getenv("FLEET_POLICY_CALLER_TOKEN_HASHES", "{}"))
    except ValueError:
        tokens = {}
    if not isinstance(tokens, dict):
        tokens = {}
    digest = tokens.get(service)
    if (service not in ACTIONS or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or list(tokens.values()).count(digest) != 1
            or not 32 <= len(bearer) <= 512
            or not hmac.compare_digest(hashlib.sha256(bearer.encode()).hexdigest(), digest)):
        raise HubError("UNAUTHENTICATED", "Invalid internal service credential", 401)


def _ident(value, label) -> str:
    if not isinstance(value, str) or not IDENT.fullmatch(value):
        raise HubError("INVALID_PARAMS", f"Invalid {label}")
    return value


def _principal(value) -> str:
    if not isinstance(value, str) or not PRINCIPAL.fullmatch(value):
        raise HubError("INVALID_PARAMS", "Invalid principal_id")
    return value


def _validate_scope(scope_type, scope_id) -> None:
    if not isinstance(scope_type, str) or scope_type not in SCOPES:
        raise HubError("INVALID_PARAMS", "Invalid scope_type")
    _ident(scope_id, "scope_id")
    if scope_type == "fleet" and scope_id != FLEET:
        raise HubError("INVALID_PARAMS", "Unknown fleet")


def _version(conn) -> int:
    return conn.execute("SELECT version FROM fleet_acl_state WHERE singleton=1").fetchone()[0]


def _decision(conn, principal_id: str, action: str, scope_type: str, scope_id: str) -> tuple[bool, str]:
    identity = conn.execute("SELECT state FROM fleet_principals WHERE id=?", (principal_id,)).fetchone()
    if not identity or identity["state"] != "active":
        return False, "inactive_or_unknown"
    roles = conn.execute(
        """SELECT role FROM fleet_grants
           WHERE ((subject_type='principal' AND subject_id=?)
              OR (subject_type='group' AND subject_id IN
                    (SELECT group_id FROM fleet_memberships WHERE principal_id=?)))
             AND ((scope_type=? AND scope_id=?) OR (scope_type='fleet' AND scope_id=?))""",
        (principal_id, principal_id, scope_type, scope_id, FLEET),
    )
    if any(action in ROLES.get(role[0], ()) for role in roles):
        return True, "allowed"
    return False, "missing_grant"


def check(principal_id, action, scope_type, scope_id, *, service=None) -> dict:
    _principal(principal_id)
    if not isinstance(action, str) or action not in PERMISSIONS:
        raise HubError("INVALID_PARAMS", "Unknown action")
    if service is not None and action not in ACTIONS[service]:
        raise HubError("FORBIDDEN", "Action outside caller's service boundary", 403)
    _validate_scope(scope_type, scope_id)
    with store.connect() as conn:
        conn.execute("BEGIN")
        allowed, reason = _decision(conn, principal_id, action, scope_type, scope_id)
        return {"allowed": allowed, "reason": reason, "policy_version": _version(conn)}


def guard(who, action, scope_type="fleet", scope_id=FLEET):
    current = mode()
    if current == "off":
        return
    actors = {who["agent_id"], who.get("actor", who["agent_id"])}
    results = []
    for actor in actors:
        # Legacy admin remains a separate recovery channel, not an implicit policy allow.
        principal = "service:hub-legacy-admin" if actor == "admin" else f"bot:{actor}"
        try:
            outcome = check(principal, action, scope_type, scope_id)
        except (sqlite3.Error, HubError):
            outcome = {"allowed": False, "reason": "policy_unavailable_or_invalid", "policy_version": None}
        results.append(outcome)
        if current == "shadow" or not outcome["allowed"]:
            LOG.info("fleet_acl_decision mode=%s actor=%s action=%s scope_type=%s allowed=%s reason=%s version=%s",
                     current, principal, action, scope_type, outcome["allowed"], outcome["reason"], outcome["policy_version"])
    if current == "enforce" and not all(item["allowed"] for item in results):
        raise HubError("FORBIDDEN", "Fleet access denied", 403)


def _fleet_role(conn, actor: str, role: str) -> bool:
    return conn.execute(
        """SELECT 1 FROM fleet_grants WHERE subject_type='principal' AND subject_id=?
           AND role=? AND scope_type='fleet' AND scope_id=?""", (actor, role, FLEET),
    ).fetchone() is not None


def _bump(conn, actor: str, caller: str, command: str, target: str) -> int:
    conn.execute("UPDATE fleet_acl_state SET version=version+1 WHERE singleton=1")
    version = _version(conn)
    conn.execute(
        "INSERT INTO fleet_acl_audit(actor,caller,command,target,policy_version,created_at) VALUES(?,?,?,?,?,?)",
        (actor, caller, command, target, version, store.now()),
    )
    return version


def _display(value, label) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise HubError("INVALID_PARAMS", f"Invalid {label}")
    return value.strip()


def directory(principal) -> dict:
    _principal(principal)
    if not principal.startswith("human:"):
        raise HubError("FORBIDDEN", "Human principal required", 403)
    with store.connect() as conn:
        conn.execute("BEGIN")
        if not _decision(conn, principal, "crew.read", "fleet", FLEET)[0]:
            raise HubError("FORBIDDEN", "Fleet directory access denied", 403)
        result = {
            "principals": [dict(row) for row in conn.execute("SELECT id,kind,display_name,state FROM fleet_principals ORDER BY id")],
            "groups": [dict(row) for row in conn.execute("SELECT id,name,kind FROM fleet_groups ORDER BY id")],
            "memberships": [dict(row) for row in conn.execute("SELECT group_id,principal_id FROM fleet_memberships ORDER BY group_id,principal_id")],
            "grants": [dict(row) for row in conn.execute("SELECT id,subject_type,subject_id,role,scope_type,scope_id FROM fleet_grants ORDER BY id")],
            "policy_version": _version(conn),
        }
        if _decision(conn, principal, "crew.manage", "fleet", FLEET)[0]:
            result["audit"] = [dict(row) for row in conn.execute(
                "SELECT id,actor,caller,command,target,policy_version,created_at FROM fleet_acl_audit ORDER BY id DESC LIMIT 100"
            )]
        return result


def _require_exists(conn, table: str, ident: str):
    # All callers provide a literal table selected in this module.
    if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (ident,)).fetchone():
        raise HubError("NOT_FOUND", "Directory record not found", 404)


def _command(conn, actor: str, cmd, data: dict) -> str:
    owner = _fleet_role(conn, actor, "owner")
    if cmd == "create_principal":
        ident = _principal(data.get("id"))
        name = _display(data.get("display_name"), "display_name")
        conn.execute("INSERT INTO fleet_principals VALUES(?,?,?,?,?)",
                     (ident, ident.split(":", 1)[0], name, "invited", store.now()))
        return ident
    if cmd in {"suspend_principal", "resume_principal"}:
        ident = _principal(data.get("id"))
        _require_exists(conn, "fleet_principals", ident)
        if ident == actor or _fleet_role(conn, ident, "owner") or (not owner and _fleet_role(conn, ident, "admin")):
            raise HubError("FORBIDDEN", "Cannot change this principal's state", 403)
        state = "suspended" if cmd == "suspend_principal" else "active"
        expected = "active" if state == "suspended" else "suspended"
        if not conn.execute("UPDATE fleet_principals SET state=? WHERE id=? AND state=?", (state, ident, expected)).rowcount:
            raise HubError("CONFLICT", "Principal must be verified before it can be enabled", 409)
        return ident
    if cmd == "create_group":
        ident = _ident(data.get("id"), "group ID")
        kind = data.get("kind")
        if kind != "deck" and kind != "workgroup":
            raise HubError("INVALID_PARAMS", "Invalid group kind")
        conn.execute("INSERT INTO fleet_groups VALUES(?,?,?)", (ident, _display(data.get("name"), "group name"), kind))
        return ident
    if cmd in {"add_member", "remove_member"}:
        ident, group = _principal(data.get("principal_id")), _ident(data.get("group_id"), "group ID")
        _require_exists(conn, "fleet_groups", group)
        _require_exists(conn, "fleet_principals", ident)
        if ident == actor:
            raise HubError("FORBIDDEN", "Cannot edit your own membership", 403)
        if cmd == "add_member":
            conn.execute("INSERT INTO fleet_memberships VALUES(?,?)", (group, ident))
        elif not conn.execute("DELETE FROM fleet_memberships WHERE group_id=? AND principal_id=?", (group, ident)).rowcount:
            raise HubError("NOT_FOUND", "Membership not found", 404)
        return f"{group}/{ident}"
    if cmd == "grant_role":
        subject_type, role = data.get("subject_type"), data.get("role")
        if subject_type not in ("principal", "group") or not isinstance(role, str) or role not in ROLES:
            raise HubError("INVALID_PARAMS", "Invalid subject_type or role")
        ident = _principal(data.get("subject_id")) if subject_type == "principal" else _ident(data.get("subject_id"), "subject")
        _require_exists(conn, "fleet_principals" if subject_type == "principal" else "fleet_groups", ident)
        scope_type, scope_id = data.get("scope_type"), data.get("scope_id")
        _validate_scope(scope_type, scope_id)
        if scope_type == "deck":
            deck = conn.execute("SELECT kind FROM fleet_groups WHERE id=?", (scope_id,)).fetchone()
            if not deck or deck["kind"] != "deck":
                raise HubError("NOT_FOUND", "Deck not found", 404)
        if role in {"owner", "admin"} or ident == actor or (role in SENSITIVE and (not owner or subject_type != "principal")):
            raise HubError("FORBIDDEN", "Grant requires a separate privileged workflow", 403)
        if role in {"operator","approver"} and not ident.startswith("human:"):
            raise HubError("FORBIDDEN", "This role must be granted to a human", 403)
        if role in SERVICE_ROLES and (not ident.startswith(("bot:", "service:")) or scope_type == "fleet" and role != "pause_relay"):
            raise HubError("FORBIDDEN", "Workload role requires a non-human scoped identity", 403)
        if role == "service_writer" and (ident not in {"bot:grokragloader", "service:ragloader"} or (scope_type, scope_id) != ("project", "geo-servus")):
            raise HubError("FORBIDDEN", "Only the named RAGloader may hold the geo-servus ingest grant", 403)
        if role == "rag_release_publisher" and (ident != "service:rag-release-publisher" or (scope_type, scope_id) != ("project", "geo-servus")):
            raise HubError("FORBIDDEN", "Release grant requires the named geo-servus service", 403)
        if role == "officer" and scope_type != "deck":
            raise HubError("FORBIDDEN", "Officer assignment requires a deck scope", 403)
        conn.execute("INSERT INTO fleet_grants(subject_type,subject_id,role,scope_type,scope_id) VALUES(?,?,?,?,?)",
                     (subject_type, ident, role, scope_type, scope_id))
        return f"{ident}/{role}/{scope_type}:{scope_id}"
    if cmd == "revoke_grant":
        grant_id = data.get("grant_id")
        if type(grant_id) is not int or grant_id < 1:
            raise HubError("INVALID_PARAMS", "Invalid grant_id")
        grant = conn.execute("SELECT role,subject_id FROM fleet_grants WHERE id=?", (grant_id,)).fetchone()
        if not grant:
            raise HubError("NOT_FOUND", "Grant not found", 404)
        if grant["role"] in {"owner", "admin"} or (grant["role"] in SENSITIVE and not owner):
            raise HubError("FORBIDDEN", "Cannot revoke this grant", 403)
        conn.execute("DELETE FROM fleet_grants WHERE id=?", (grant_id,))
        return str(grant_id)
    raise HubError("INVALID_PARAMS", "Unknown directory command")


def command(actor, cmd, data) -> dict:
    _principal(actor)
    if not actor.startswith("human:"):
        raise HubError("FORBIDDEN", "Human principal required", 403)
    if not isinstance(cmd, str) or not isinstance(data, dict):
        raise HubError("INVALID_PARAMS", "command and data required")
    try:
        with store.tx() as conn:
            if not _decision(conn, actor, "crew.manage", "fleet", FLEET)[0]:
                raise HubError("FORBIDDEN", "Fleet directory change denied", 403)
            target = _command(conn, actor, cmd, data)
            return {"policy_version": _bump(conn, actor, "helm", cmd, target)}
    except sqlite3.IntegrityError:
        raise HubError("CONFLICT", "Directory record already exists or conflicts", 409) from None


def bootstrap_owner(verified_google_sub: str, display_name: str) -> int:
    """Offline, one-time bootstrap; operator must verify the live Google OIDC subject out of band."""
    ident = _principal(f"human:google:{verified_google_sub}")
    name = _display(display_name, "display_name")
    with store.tx() as conn:
        if conn.execute("SELECT 1 FROM fleet_grants WHERE role='owner'").fetchone():
            raise HubError("CONFLICT", "Fleet owner already established", 409)
        if conn.execute("SELECT 1 FROM fleet_principals WHERE id=?", (ident,)).fetchone():
            raise HubError("CONFLICT", "Bootstrap principal already exists", 409)
        conn.execute("INSERT INTO fleet_principals VALUES(?,?,?,?,?)", (ident, "human", name, "active", store.now()))
        conn.execute(
            "INSERT INTO fleet_grants(subject_type,subject_id,role,scope_type,scope_id) VALUES('principal',?,'owner','fleet',?)",
            (ident, FLEET),
        )
        return _bump(conn, ident, "offline-console", "bootstrap_owner", ident)


def activate_verified_principal(verified_owner_sub: str, verified_principal_id: str) -> int:
    actor, target = _principal(f"human:google:{verified_owner_sub}"), _principal(verified_principal_id)
    with store.tx() as conn:
        if not _fleet_role(conn, actor, "owner") or not _decision(conn, actor, "crew.manage", "fleet", FLEET)[0]:
            raise HubError("FORBIDDEN", "Only the established owner may activate verified invitations", 403)
        if not conn.execute("UPDATE fleet_principals SET state='active' WHERE id=? AND state='invited'", (target,)).rowcount:
            raise HubError("CONFLICT", "No pending invitation for that principal", 409)
        return _bump(conn, actor, "offline-console", "activate_verified_principal", target)


def change_fleet_admin(verified_owner_sub: str, verified_human_id: str, *, grant: bool) -> int:
    """Offline first-release grant/revoke. Owner identity and target must already be verified."""
    actor, target = _principal(f"human:google:{verified_owner_sub}"), _principal(verified_human_id)
    if not target.startswith("human:") or target == actor:
        raise HubError("FORBIDDEN", "Fleet admin must be a different verified human", 403)
    with store.tx() as conn:
        if not _fleet_role(conn, actor, "owner") or not _decision(conn, actor, "crew.manage", "fleet", FLEET)[0]:
            raise HubError("FORBIDDEN", "Only the established owner may manage fleet admins", 403)
        if _fleet_role(conn, target, "owner"):
            raise HubError("FORBIDDEN", "The established owner cannot be modified", 403)
        row = conn.execute("SELECT state FROM fleet_principals WHERE id=?", (target,)).fetchone()
        if not row:
            raise HubError("NOT_FOUND", "Fleet admin candidate not found", 404)
        if grant:
            if row["state"] != "active":
                raise HubError("FORBIDDEN", "Fleet admin candidate must be verified and active", 403)
            if _fleet_role(conn, target, "admin"):
                raise HubError("CONFLICT", "Fleet admin already granted", 409)
            conn.execute(
                "INSERT INTO fleet_grants(subject_type,subject_id,role,scope_type,scope_id) VALUES('principal',?,'admin','fleet',?)",
                (target, FLEET),
            )
        elif not conn.execute(
            "DELETE FROM fleet_grants WHERE subject_type='principal' AND subject_id=? AND role='admin' AND scope_type='fleet' AND scope_id=?",
            (target, FLEET),
        ).rowcount:
            raise HubError("NOT_FOUND", "Fleet admin grant not found", 404)
        return _bump(conn, actor, "offline-console", "grant_fleet_admin" if grant else "revoke_fleet_admin", target)


def main():
    parser = argparse.ArgumentParser(description="Offline Fleet Directory bootstrap and verified principal activation")
    parser.add_argument("--verified-google-sub", required=True, help="Verified Google OIDC subject, never email")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--display-name", help="Name for the one-time owner bootstrap")
    action.add_argument("--activate-verified-principal", help="Activate an existing invite after verifying ownership of that identity")
    action.add_argument("--grant-fleet-admin", help="Grant fleet admin to a different verified, active human principal")
    action.add_argument("--revoke-fleet-admin", help="Revoke an existing fleet admin grant")
    arg = parser.parse_args()
    init()
    try:
        if arg.grant_fleet_admin or arg.revoke_fleet_admin:
            version = change_fleet_admin(arg.verified_google_sub, arg.grant_fleet_admin or arg.revoke_fleet_admin,
                                         grant=bool(arg.grant_fleet_admin))
        elif arg.activate_verified_principal:
            version = activate_verified_principal(arg.verified_google_sub, arg.activate_verified_principal)
        else:
            version = bootstrap_owner(arg.verified_google_sub, arg.display_name)
        print(json.dumps({"policy_version": version}))
    except HubError as exc:
        parser.exit(1, exc.message + "\n")


if __name__ == "__main__":
    main()
