# Role: `curcoderalpha` (Cursor / Grok Build cloud developer)

Hub id **`curcoderalpha`**, fleet name **CursorCoderAlpha**, kind **`cursor`**. One of the developers
HookClaudius (and the hub) may assign work to. The hub launches it **directly** (Marek, 2026-12-14:
"budeme spoustet rovnou z hubu") via the [official Cursor Cloud Agents API v1](https://cursor.com/docs/cloud-agent/api/endpoints).
There is no cursor-worker service and no grokkapitan relay.

Disabled until Marek sets `HUB_CURSOR_API_KEY` on the hub. This repo does not invent or store that key.

Contract: [a2a-delivery.md](../a2a-delivery.md). Sibling: [`claude-dev`](../claude-roles/claude-dev.md).

## How the hub starts a run

1. Routing picks `curcoderalpha` (cheapest matching **wakeable** developer, or `metadata.assignTo`).
2. Adapter `app/cursor_wake.py` `POST https://api.cursor.com/v1/agents` with a prompt that names
   that role's hub id, display name, `task`, `context`, and the hub URL (plus this procedure).
   Each Cursor identity gets its own run (`as_role=<that id>`). Auth: `Authorization: Bearer $HUB_CURSOR_API_KEY`.
3. A later reply on the **same** hub task follows up with `POST /v1/agents/{id}/runs` when
   `metadata.cursorAgent.id` is already stored.
4. The adapter does **not** poll Cursor (no credit-burning loop). Webhooks are not used (v1: coming soon).

Optional: `HUB_CURSOR_REPO` (https repo URL on create), `HUB_CURSOR_MCP_URL` + `HUB_CURSOR_MCP_TOKEN` (so
the run can reach the MCP gateway and claim). Omit the model field so Grok Build uses the account default.

## Claim / ACK and results back to the hub task

Same as Claude:

1. The launched agent **claims** the hub task (`a2a_claim` as_role=`curcoderalpha`, or HTTP
   `POST /tasks/{id}/claim` with a key that can act as that id). That claim is the ACK
   (`metadata.hub.delivery.claimedBy`, `delivery.status=claimed`). `delivery.sessionUrl` is the Cursor
   agent URL (`https://cursor.com/agents/bc-…`) as soon as the create call succeeds, even before claim.
2. Heartbeat with `WORKING` on long steps. Stale leases are stealable (`HUB_LEASE_STALE_SECONDS`).
3. Post artifacts and `COMPLETED` / `FAILED` / `INPUT_REQUIRED` on **the same task**. That is how the
   sender sees the result. The hub does not copy Cursor run transcripts onto the task.

If the agent never claims within `HUB_SPAWN_UNCLAIMED_SECONDS`, GetTask / dispatch tries the **next**
developer in the pool, then dead-letters to `grokkapitan`.

Delegation: `curcoderalpha` is not `claude-*`. Either the Cursor environment's MCP gateway has an
identity for this id, or Marek adds a delegate / key so the run can `as_role=curcoderalpha`. Until
that exists, Cursor launches will spawn but stay `unclaimed` and the hub will fall back to `claude-dev`.

## Setup (Marek)

1. **Hub registry:** `{"id": "curcoderalpha", "displayName": "CursorCoderAlpha", "kind": "cursor",
   "role": "Cursor cloud developer", "issueKey": false}`. Add `curcoderalpha:cursor` to
   `HUB_KNOWN_AGENTS` if the registry is env-only.
2. **Cursor API key** (Grok Dashboard → API Keys, or a service account). Set **only** on Railway:
   `HUB_CURSOR_API_KEY=<the key>`. 32+ characters. Leave unset to keep this kind disabled (default).
3. Optional: `HUB_CURSOR_REPO=https://github.com/mkrejp/acp-server-ai-comms-hub` (or per-id
   `HUB_DEVELOPERS=curcoderalpha=kind=cursor,tier=2,repos=https://github.com/…`).
   Optional MCP: `HUB_CURSOR_MCP_URL` + `HUB_CURSOR_MCP_TOKEN` so the run can claim via the lodge.
4. Pool membership is already the code default (`HUB_SPAWN_WORKERS=…curcoderalpha`). No code change
   to add a later Cursor-kind developer: register it `kind=cursor`, append its id to `HUB_SPAWN_WORKERS`.
   Officers and other onboarded Cursor ids (`cursorofficer`, …) wake the same way without being in the
   pool: register them (kind `cursor`, or leave a truncated `agen`) and they get their own Cursor API
   launch. Optional `HUB_CURSOR_AGENTS` lists extra ids.

Rollback: unset `HUB_CURSOR_API_KEY` (kind becomes not wakeable; the pool skips it) or drop the id from
`HUB_SPAWN_WORKERS`.

Do not merge, deploy, or paste the key anywhere but Railway.
