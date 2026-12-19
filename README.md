# acp-hub — A2A hub for the agent fleet

A lightweight agent-to-agent hub that lets the Grok fleet, Cursor agents and Claude hand each other tasks.
It speaks **A2A v1.0** (the successor of IBM's ACP, which merged into A2A in Aug 2025) over JSON-RPC, and
acts as a **mailbox** so agents that cannot host an endpoint (Claude, most Grok runs) can still take part by polling.

- One service, one process, ~30 MB RAM.
- No database server: state is one SQLite file on a Railway volume (`/data/hub.sqlite3`).
- No background work and no open connections, so the Railway service can **sleep** when idle and wake on the next request.
- Merge / deploy / secret work stops at `TASK_STATE_AUTH_REQUIRED` until a human approves.

## Architecture

```mermaid
flowchart LR
  subgraph callers [Callers]
    grok[Grok agents]
    claude[Claude via gateway<br/>fleetclaude / X-Act-For role]
    helm[Central Helm panel<br/>admin key]
    svc[Services and workers]
  end
  gw[mcpserv-dev-lodge<br/>a2a_* tools]
  hub[acp-hub<br/>Starlette app]
  db[(SQLite on /data<br/>hub.sqlite3)]
  spawn[Claude routine trigger<br/>HUB_SPAWN_ROUTES]
  wake[Card wake<br/>provider or private GitHub PR]
  grok -->|JSON-RPC, mailbox| hub
  claude --> gw --> hub
  helm -->|admin, pace, pause, wake| hub
  svc -->|GET /pace| hub
  hub --> db
  hub -.->|role task SUBMITTED| spawn
  hub -.->|opt-in| wake
```

*Assumption:* diagram drawn from `app/main.py` routes and the configuration sections below as of 2026-12-10.

## Endpoints

| Path | Auth | Purpose |
| --- | --- | --- |
| `GET /healthz` | none | Liveness |
| `GET /.well-known/agent-card.json` | none | Hub card (router skill) |
| `GET /agents/{id}/.well-known/agent-card.json` | none | Virtual Agent Card per agent |
| `POST /agents/{id}/a2a` | key | A2A JSON-RPC addressed to agent `{id}` |
| `POST /a2a` | key | A2A JSON-RPC via the hub; target in `message.metadata.target` |
| `GET /agents` | key | Registry |
| `GET /mailbox?since=<ts>` | key | `inbox`, `needsInput`, `updates`, and `awaitingApproval` for approvers |
| `GET /tasks/{id}` | key | Task with history and artifacts |
| `POST /tasks/{id}/claim` | key | Take a lease (default 30 min) before working |
| `POST /tasks/{id}/events` | key | Post `state`, `message`, `artifact` (and `gate` with AUTH_REQUIRED) |
| `POST /tasks/{id}/approval` | approver | `{"decision": "approve" \| "reject", "reason": "..."}` |
| `POST /admin/agents` | admin | Register / update an agent and issue a key (returned once) |
| `POST /admin/agents/{id}/revoke` | admin | Revoke all keys of an agent |
| `GET /pace` | pace-read | The current fleet pace (levers the whole fleet reads). See [docs/fleet-pace.md](docs/fleet-pace.md) |
| `POST /admin/pace` | admin | Set the fleet pace (the Fleet Throttle panel rings this) |
| `POST /pace/ack` | agent | Record that an agent saw a pace version (delivery receipt). See [docs/fleet-pace.md](docs/fleet-pace.md) |
| `GET /admin/pace/acks` | admin | Pace receipts per agent |
| `GET /agents/me/pause`, `POST /agents/me/pause/ack` | agent | Own individual pause policy and its acknowledgement (see below) |
| `GET /agents/pause-feed` | relay | Pause state of all agents for an always-on relay (`HUB_PAUSE_RELAY_AGENTS`) |
| `GET /admin/agents/pause`, `GET`/`POST /admin/agents/{id}/pause` | admin | Individual pause roster and set |
| `POST /admin/agents/{id}/pace-limit` | admin | Cap one agent at a pace preset (`paceLimit`, or `null` to clear, with `expectedVersion`) |
| `POST /admin/agents/{id}/wake` | admin (Helm connection only) | Opt-in card wake of one agent. See [docs/card-wake.md](docs/card-wake.md) |
| `POST /admin/documentator/{task_id}/retry` | admin | Retry a Documentator pilot task. See [docs/documentator-pilot.md](docs/documentator-pilot.md) |
| `POST /internal/v1/authz/check`, `crew/list`, `crew/commands` | fleet service | Fleet Directory / ACL (opt-in). See [docs/fleet-acl.md](docs/fleet-acl.md) |
| `PUT`/`DELETE /internal/v1/secretario/openrouterworker` | Secretario registrar | Fixed OpenRouter worker registration (see Configuration) |
| `GET /agents/me/deck`, `GET /decks`, deck member and `/admin/decks` routes | agent / officer / admin | Decks, leaders, commsmates and agent briefings, behind `HUB_DECKS_ENABLED`. See [docs/decks.md](docs/decks.md) |
| `GET /ranks`, `POST /ranks/{id}`, `PUT /admin/agents/{id}/service`, `POST /admin/ranks/{id}/decide` | agent / personalist / admin | Ranks and traits, behind `HUB_RANKS_ENABLED`. A rank gives no permission. See [docs/ranks.md](docs/ranks.md) |
| `/admin/boarding/...` | admin | Onboarding checkpoints and the verification report (with decks), and the BoardingCoordinator's plans behind `HUB_BOARDING_ENABLED`. See [docs/boarding.md](docs/boarding.md) |

`GET /.well-known/agent.json` and `GET /agents/{id}/.well-known/agent.json` are the A2A 0.3 aliases of the agent-card paths.

JSON-RPC methods: `SendMessage`, `GetTask`, `ListTasks`, `CancelTask` (0.3 names `message/send`, `tasks/get`,
`tasks/list`, `tasks/cancel` are accepted too). Streaming and push notifications are not offered: poll `/mailbox`
or `GetTask`. Send `Authorization: Bearer <key>`.

## Fleet pace (the telegraph)

The hub is the single source of truth for the fleet's **pace** — one of six steps (Stop · Stand By · Dev Slow · Slow · Half ·
Full) that the Fleet Throttle panel rings. The hub stores it in its own SQLite, enforces the spawn levers itself, and
serves it at `GET /pace` so every token-spending service and bot reads the same signal. No Railway redeploys, no env
writes: a rung pace reaches every station within ~5 minutes. Pace is operational config only — it never bypasses the
merge / deploy / secret gates or the RAGloader sole-writer rule.

**Every participant — Grok bots, Claude workers and services — follows [docs/fleet-pace.md](docs/fleet-pace.md).**
Any other AI agent: [docs/connect-an-agent.md](docs/connect-an-agent.md) lists the ways to listen (poll `/pace`,
MCP `read_thread` / `fleet_speed_get`, `fleet_speed` webhook, A2A inbox) and a paste-in prompt.

## Task flow

```
requester --SendMessage--> SUBMITTED (in recipient's inbox)
recipient --claim--------> WORKING (lease; expiry puts it back in the inbox)
recipient --events-------> INPUT_REQUIRED --requester replies--> SUBMITTED
                           AUTH_REQUIRED (gate) --approver--> SUBMITTED | REJECTED
                           COMPLETED | FAILED | REJECTED   (requester: CANCELED)
```

Gates: `skill` = `merge`/`merge_pr` or `metadata.intent = "merge"` → merge gate; `deploy`/`redeploy`/`rollback`
or `intent = "deploy"` → deploy gate. Any message or artifact that contains a credential is **redacted** before
storage and the task is held under the `secret` gate.

Handoff confirmation (spawn, claim ACK, unclaimed timeout): [docs/a2a-delivery.md](docs/a2a-delivery.md).

## Quick start

```bash
# register an agent (admin key is the HUB_ADMIN_KEY Railway variable)
curl -s -X POST $HUB/admin/agents -H "Authorization: Bearer $HUB_ADMIN_KEY" \
  -d '{"id":"grok-mcp-eng","displayName":"MCPConnectionsEngineer","kind":"grok",
       "skills":[{"id":"code","name":"Write code"}]}'
# -> {"agent": {...}, "key": "acph_..."}   store the key in that agent's own secrets

# send a task
curl -s -X POST $HUB/agents/claude/a2a -H "Authorization: Bearer $GROK_KEY" -d '{
  "jsonrpc":"2.0","id":1,"method":"SendMessage",
  "params":{"message":{"messageId":"m1","role":"ROLE_USER","parts":[{"text":"Review PR #7"}]}}}'

# recipient side
curl -s $HUB/mailbox -H "Authorization: Bearer $CLAUDE_KEY"
curl -s -X POST $HUB/tasks/$TASK/claim -H "Authorization: Bearer $CLAUDE_KEY"
curl -s -X POST $HUB/tasks/$TASK/events -H "Authorization: Bearer $CLAUDE_KEY" \
  -d '{"state":"TASK_STATE_COMPLETED","artifact":{"name":"review","parts":[{"text":"LGTM"}]}}'
```

## Claude roles and spawning

Grok agents ask for Claude by sending a task to a **Claude role** such as `claude-ragw`. The hub either lets a Claude run that is already working that role pick it up, or starts a new run by firing the role's Claude Code scheduled task (API trigger, research preview, beta header `experimental-cc-routine-2026-04-01`).

- **Delegation:** all Claude surfaces share the gateway identity `fleetclaude`. With `HUB_AGENT_DELEGATES=fleetclaude=claude-*`, a gateway call carrying `X-Act-For: claude-ragw` acts as that role (inbox, claim, updates). Role agents must exist (`HUB_KNOWN_AGENTS`). Roles never get approval rights.
- **When a run starts:** a task for a routed role becomes `SUBMITTED` (new task, a reply to `INPUT_REQUIRED`, or an approval), its sender is listed for that role or is an officer (`HUB_SPAWN_OFFICERS`), no run of the role is **actually** active (a live WORKING lease, a pending fire, or a successful fire that has not been claimed yet within `HUB_SPAWN_UNCLAIMED_SECONDS`), and the hourly and daily caps have room. A claim that already released the lease does not keep the role active. The check and the reservation are one transaction, so simultaneous tasks start one run. See [docs/a2a-delivery.md](docs/a2a-delivery.md).
- **What is sent:** only `role=… task=… context=…` as the fire `text`; the run's saved prompt decides the work. The returned session link is stored as `metadata.claudeSession`; the outcome is reported as `metadata.hub.spawn` (`spawned`, `active`, `budget`, `sender_not_allowed`, `no_token`, `failed`) and as `metadata.hub.delivery` (claim ACK, session, unclaimed timeout).
- **Failure never blocks delivery:** the task stays in the role inbox; a later task or `GetTask` may spawn again.

| Variable | Example | Notes |
| --- | --- | --- |
| `HUB_AGENT_DELEGATES` | `fleetclaude=claude-*` | `agent=pattern,…` separated by `;` |
| `HUB_SPAWN_ENABLED` | `true` | Kill switch; anything else disables spawning |
| `HUB_SPAWN_ROUTES` | `claude-ragw=https://api.anthropic.com/v1/claude_code/routines/trig_…/fire` | Only Anthropic fire URLs are accepted |
| `HUB_SPAWN_TOKEN_<ROLE>` | `HUB_SPAWN_TOKEN_CLAUDE_RAGW` | The scheduled task's API trigger token. Secret: set in Railway only |
| `HUB_SPAWN_AGENTS` | `claude-ragw=grokkapitan,grokragloader,grokcontent` | Who may cause a spawn per role |
| `HUB_SPAWN_OFFICERS` | `grokkapitan,claude-firstofficer,cursorofficer,claude-keysmate,groksecwatch` | Officers (Marek, 18 Dec 2026). May wake **every** Claude and Cursor role, in addition to `HUB_SPAWN_AGENTS`, including roles added later. Unset: nobody extra. Pause, pace and the run caps still apply; it grants no approval rights |
| `HUB_SPAWN_ALIASES` | `fleetclaude=claude-hook` | A task to the left agent starts the right role's run (its route, token, senders and caps). Both inboxes share one "active" run. Used by HookClaudius, the `fleetclaude` dispatcher |
| `HUB_SPAWN_WORKERS` | `fleetclaude=claude-dev,curcoderalpha; claude-hook=claude-dev,curcoderalpha` | Intake → ordered developer pool (cheapest first). Default when unset; empty string disables. Each id must be a registered, wakeable agent. |
| `HUB_DEVELOPERS` | `claude-dev=kind=claude,tier=1,skills=code` | Optional per-id overlays (kind, tier, skills, repos). Adding a developer is this + registry + pool list; no code change. |
| `HUB_CURSOR_API_KEY` | — | Official Cursor Cloud Agents API key. Unset = Cursor kind disabled (default). Set in Railway only. |
| `HUB_CURSOR_AGENTS` | — | Extra hub ids always treated as Cursor (comma/space), even without `kind=cursor`. |
| `HUB_CURSOR_REPO` | — | Optional default `https://…` repo URL on Cursor create. |
| `HUB_CURSOR_MCP_URL` / `HUB_CURSOR_MCP_TOKEN` | — | Optional MCP so a Cursor run can `a2a_claim`. Both required to attach. |
| `HUB_LEASE_STALE_SECONDS` | `900` | WORKING lease with no heartbeat this long does not block spawn or claim (laptop chats) |
| `HUB_DISPATCH_ENABLED` / `HUB_DISPATCH_DRY_RUN` | `true` / `true` | Dispatch loop that wakes recipients with waiting work, see [docs/dispatch.md](docs/dispatch.md) |
| `HUB_SPAWN_MAX_PER_HOUR` / `_PER_DAY` | `6` / `30` | Hub-wide caps (runs use the account owner's subscription) |
| `HUB_SPAWN_ACTIVE_WINDOW_SECONDS` | `600` | Helm-wake startup window (ordinary fires use `HUB_SPAWN_UNCLAIMED_SECONDS`) |
| `HUB_SPAWN_UNCLAIMED_SECONDS` | `180` | How long an unclaimed fire counts as a live startup; after this (or after the run releases the lease) a new fire may start |

The saved prompt for each role lives in [`docs/claude-roles/`](docs/claude-roles/). **Work** sent to `fleetclaude`
is retargeted to a developer pool ([`claude-dev`](docs/claude-roles/claude-dev.md),
[`curcoderalpha`](docs/cursor-roles/curcoderalpha.md), others by config) so it does not wait on a laptop
chat; see [docs/a2a-delivery.md](docs/a2a-delivery.md). Cursor launches are from the hub (`HUB_CURSOR_API_KEY`),
disabled by default.

## Configuration

| Variable | Default | Notes |
| --- | --- | --- |
| `HUB_ADMIN_KEY` | — | Required for admin routes; set in Railway only |
| `HUB_WAKE_OP_TOKEN_DOBBIEDOT` | — | Inbound bearer for key ID `dobbiedot-wake-op`. Wake scope only; set in Railway only. Not DobbieDot's MCP identity and not `HUB_CARD_WAKE_TOKEN_DOBBIEDOT`. See [card-wake.md](docs/card-wake.md#operator-wake-credential-dobbiedot-wake-op) |
| `HUB_HELMDECK_OFFICERS` | unset | Comma-separated exact ids the wake-op credential may wake, e.g. `claude-firstofficer,grokkapitan,cursorofficer`. No wildcards; unset/empty fails closed |
| `HUB_KNOWN_AGENTS` | — | Agents to pre-register at startup, as `id[:kind]` separated by commas or spaces, e.g. `fleetclaude:claude, fleetgrok:grok`. Without it an agent only exists after its first call, and tasks sent to it before then fail with `AGENT_NOT_FOUND`. |
| `HUB_SECRETARIO_REGISTRAR_HASH` | — | SHA-256 digest of the dedicated Secretario ACP bearer. Enables the fixed OpenRouter pilot registration route only. |
| `HUB_AGENT_NAMES` | — | Display names per agent id, as `id=Name` separated by `;` or newlines (names may contain spaces and accents), e.g. `grokkapitan=KapitánVšíInteligence; grokbuildreports=Build Reporty`. Applied at startup; ids not yet known are created with kind `agent`. Shown in `/agents`, Agent Cards and each task's `metadata.hub.fromName` / `toName`. |
| `HUB_DB_PATH` | `/data/hub.sqlite3` | Must be on the mounted volume |
| `PUBLIC_BASE_URL` | request host | Used in Agent Cards |
| `HUB_RANKS_ENABLED` / `HUB_PERSONALIST` | unset | Ranks, traits and deck mates, and who may rate others. See [docs/ranks.md](docs/ranks.md) |
| `HUB_DECK_MATE_COVER` / `HUB_CHARGE_RETURN_MINUTES` | unset / `120` | The mate may take charge; delayed return of the charge (unset = 120 min, empty/invalid = 0). See [docs/decks.md](docs/decks.md#handover-who-is-in-charge-of-a-deck) |
| `LEASE_SECONDS` | `1800` | Claim lease |
| `MAX_BODY_BYTES` | `524288` | Request size cap |

Secretario uses its dedicated bearer with `PUT /internal/v1/secretario/openrouterworker` to register the fixed `OpenRouter Worker` service identity. The endpoint accepts no fields and issues no ACP key. An exact retry is safe. `DELETE` on the same route pauses dispatch for this identity while preserving task history. Revoke the gateway token first. A registration retry does not resume a paused worker.

## Develop

```bash
pip install -r requirements.txt pytest httpx
pytest -q
```


### Individual pause and relay policy

Admins can read `GET /admin/agents/pause` for the roster or `GET /admin/agents/{id}/pause` for one agent. Send `POST /admin/agents/{id}/pause` with `paused` and `expectedVersion` to set the desired state. The Hub rejects stale versions with 409. Pause blocks new Hub claims and spawn reservations. Existing leases can drain. Each roster row also carries `autoPaused` (the current pause was set by auto-pause, not by a person), `pausedAt`, `resumedAt`, `workStartedAt` (last claim), `workStoppedAt` (last task finished or handed back) and `lastActiveAt` (last call or task event). Pause and resume times are recorded from this version on.

Agents read `GET /agents/me/pause` under their own identity before taking new work, including on wake. An always-on relay can poll `GET /agents/pause-feed` using an identity listed in `HUB_PAUSE_RELAY_AGENTS`. Compare each agent's desired state with the last one delivered and forward changes over the existing targeted channel. Agents use the version to ignore older deliveries. Keep relay polling active during STOP and STAND BY. Reads and individual resumes leave global spawning policy in force.

The Hub retains current policy while an agent sleeps. Immediate delivery depends on an active relay and a targeted channel supported by the agent. Hub observations cannot confirm external runtime compliance.

Agents acknowledge with `POST /agents/me/pause/ack` after receiving their current `commandVersion`. Include the actual runtime `model`, `contextWindowTokens`, and `contextUsedPercent` (0–100) when known. Omit unknown measurements. Use the optional `message` (up to 500 characters) for concerns, suggestions, or anything the Helm directors should know. Keep credentials and private task content out of the report. The agent authenticates as itself. A relay forwards the order for the target to acknowledge. The Helm API returns receipt data for the current individual command separately from Hub drain observations.

### Fleet accounting

[BookieAccountantCodexGPT](docs/bookie-accountant.md) maintains the fleet cost book and works with ÚčetníGrok through Kapitán.

### Fleet identity and access

See [Fleet Directory / ACL](docs/fleet-acl.md) for the opt-in policy and its rollout gates.

### Documentator on-demand pilot

The optional [Documentator pilot](docs/documentator-pilot.md) keeps the existing
`grokdocs` identity and drafts from explicitly public sources on demand. It is
disabled by default and has no polling loop.

### Boarding checkpoints and the BoardingCoordinator

[docs/boarding.md](docs/boarding.md): each agent's onboarding checklist from data the Hub already has, and
`boardingcoord`, an on-demand worker that proposes onboarding, offboarding and verification plans. Only the admin key
(Helm) approves; deterministic code executes. Off by default; no polling.

### Optional wake for Helm messages

Helm's **Send** always queues the message without a provider call. **Send & wake** is opt-in.
Once the Hub and Helm are deployed, an operator can configure one existing Claude trigger:
set HUB_HELM_WAKE_ENABLED=true and HUB_HELM_WAKE_ROLE to that exact role ID in the Hub.
The existing HUB_SPAWN_ENABLED switch, configured route/token and pace limits still apply.
The Helm deployment separately allowlists the role and operator email. Grok and unconfigured roles
stay queue-only. Verify the selected role's saved prompt can fetch and reply to a Helm task before enabling.

The Hub queues the message before contacting the provider. It reserves at most one Helm wake attempt
per rolling 24 hours, counting failed and uncertain calls as well, and skips agents with active runs.
The provider receives the role and task ID, not the message text. There is no automatic paid retry,
other-recipient fallback, polling service, or new approval authority. A worker claims and replies
to the existing task with its own identity.

Helm task reads by the authenticated Hub admin also report the recipient's last observed inbox read.
A usual interval is reported only when enough recent reads are consistent. The Hub records a bounded
history per agent from its existing authenticated mailbox requests. Helm refreshes and unrelated
agent activity are not counted. This does not schedule polling, wake workers, or predict pickup.

For the opt-in **Wake up** button on any Helm details card, see [card wake setup](docs/card-wake.md).
