# Fleet Directory / ACL (first implementation slice)

This is deploy-neutral code. Do not enable production enforcement on this slice alone.

- `FLEET_ACL_MODE=off` (default): legacy task behavior remains unchanged. The new internal routes still require their dedicated service authentication and an explicitly bootstrapped directory. `shadow`: logs additive Hub policy decisions without granting new access. `enforce`: requires both old authentication/ownership/scope/state gates and the new policy decision for covered operations.
- Set Hub `FLEET_POLICY_CALLER_TOKEN_HASHES` to a JSON object with independently generated SHA-256 digests, keyed by `helm`, `mcp`, `workload`, `workload-reader`, or `workload-ingester`. Do not reuse a secret across caller IDs. Clients send `X-Fleet-Service` and their own `Authorization: Bearer …`; only backend runtimes hold these bearers. Do not reuse existing gateway, admin, or pace secrets. Keep these endpoints on private service networking if possible.
- A service can check only its listed action namespace; only Helm may list or mutate the directory. All directory calls accept an actor the authenticated backend has verified and inferred. Never forward a public header or user-supplied actor into these endpoints. Service tokens are not principal credentials.
- `POST /internal/v1/authz/check`: `{principal_id,action,scope_type,scope_id}` returns `{allowed,reason,policy_version}`. IDs: `human:google:<verified sub>`, `bot:<legacy agent id>`, or `service:<service name>`. Scope types `fleet` (ID `animarium`), `deck`, `project`, and `resource`. Exact scoped grants apply only to that scope; explicit fleet grants apply cross-scope. No implicit parent resolution or administrative right derives from moving decks. No proposed UI operation or permission bypasses legacy approval gates.
- `POST /internal/v1/crew/list` takes `{principal_id}` and requires fleet-scoped `crew.read` by a human. It returns principals, groups, memberships, grants and a policy version. Only a fleet manager sees up to 100 audit records. No credential returned.
- `POST /internal/v1/crew/commands`: `{principal_id, command, data}` requires fleet-scoped human `crew.manage`. Supports `create_principal {id,display_name}` (creates invited/inactive), `suspend_principal {id}`, `resume_principal {id}` (suspended only), `create_group {id,name,kind:'deck'|'workgroup'}`, `add_member/remove_member {group_id,principal_id}`, `grant_role {subject_type,subject_id,role,scope_type,scope_id}`, and `revoke_grant {grant_id}` (integer). Directory mutations and audit/revision increment are one SQLite transaction. Existing owner or self cannot be suspended. Owner/admin grants are not available from this API. Sensitive grants cannot be assigned to groups.
- Core roles: owner, admin, officer (deck only), operator and approver (human-only), billing_viewer, crew. Workload roles include rag_observer, service_writer (only named RAGloader in geo-servus), rag_release_publisher (only the named release service in geo-servus), catalog_writer, backup_writer, ocr_worker, spend_reporter, deployment_service and pause_relay. See `app/fleet_acl.py` for the precise action maps.

## First-time bootstrap / privileged operator procedure

Use a private maintenance console on the correct Hub volume; stop if the volume or identity cannot be verified. Obtain the Google issuer and subject from an already verified owner identity, not from an email claim or a decoded-but-unverified token. Explicitly record the change approval before acting. These commands do not handle raw credentials:

```sh
python -m app.fleet_acl --verified-google-sub '<verified owner subject>' --display-name '<name>'
# After an authorized Fleet Admin creates an invite record and proof of persistent identity is checked:
python -m app.fleet_acl --verified-google-sub '<verified owner subject>' --activate-verified-principal '<canonical principal ID>'
# Only the already-established owner, only another verified active human:
python -m app.fleet_acl --verified-google-sub '<verified owner subject>' --grant-fleet-admin 'human:google:<verified candidate subject>'
python -m app.fleet_acl --verified-google-sub '<verified owner subject>' --revoke-fleet-admin 'human:google:<verified candidate subject>'
```

The offline console has database authority. Access to it is part of privileged operations and is not delegated to Helm, MCP, or bots. Bootstrap is one-time; there is no email mapping, auto-promote, bot admin, group admin, or last-owner removal. Each successful privileged change produces an audit event and advances policy version. No online admin-grant button until an independently verified recent owner step-up and target-specific confirmation are added.

## Rollout gates / intentionally deferred

1. Back up/restore the SQLite volume in a disposable environment. Populate explicit verified principals and grants from current access lists; do not activate unverified humans or infer privilege from legacy deck labels.
2. Keep `off` until the service credentials, read-only directory preview, and gate matrix are tested together. Then run `shadow`, resolve differences, and use canaries before enforcement. Keep denials for revoked identities outside any rollback that might resurrect legacy access.
3. No app-wide enforce release yet: existing Hub approval REST authenticates legacy agents, whereas a new approver role is human-only. An authenticated human approval transport (including attribution and completion of legacy gate semantics) must be implemented and integration-tested before turning Hub enforcement on where approvals are required. Separate internal admin control credentials still need a scoped downstream migration; mode does not silently replace those paths. Existing public agent cards remain unchanged.
4. Online invitation redemption, credential issuance/rotation/revocation lifecycle, a verified second owner, policy resource-to-deck mapping, per-deck delegated membership admin, production credential imports, and production rollout remain follow-ups; this branch does not claim them.
