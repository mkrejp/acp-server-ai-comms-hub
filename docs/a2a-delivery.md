# A2A delivery and confirmation

How a task gets from a sender (usually a Grok bot) to a receiver (usually a Claude role), and how both sides
see that the handoff actually happened. Approved contract for Grok bots and Claude roles; the hub enforces it.

Related: [Claude spawning](../README.md#claude-roles-and-spawning), [dispatch](dispatch.md),
[HookClaudius](claude-roles/claude-hook.md), [claude-dev](claude-roles/claude-dev.md),
[curcoderalpha](cursor-roles/curcoderalpha.md).

## What "handed over" means

A task addressed to a spawnable role (`claude-*`, or `fleetclaude` via `HUB_SPAWN_ALIASES`) is delivered when:

1. The hub **fires** a Claude Code run for that role, or a run that is **actually live** will see the inbox.
2. The receiver **claims** the task (lease). That claim is the ACK.
3. The sender can **read** that state on the task (`GetTask`, `/tasks/{id}`, mailbox `updates`).

Silent `SUBMITTED` with nobody running is a bug. The hub must spawn, retry, or mark the task unclaimed.

## Dispatcher vs cloud developers (heterogeneous team, no laptop)

Work sent to `fleetclaude` / `claude-hook` must not wait for Marek's laptop or for a Claude chat that only
runs while that session is open (`Claude/marek-chat-*`).

The hub **classifies** each new task (and each reply that returns it to `SUBMITTED`):

| Kind | How | Who |
| --- | --- | --- |
| Dispatcher | `skill` in `status`, `question`, `ping`, `claude-sync`, … or a short question with no work verbs | stays on `fleetclaude`; HookClaudius wakes |
| Worker | `skill` in `code`, `dev`, `docs`, `review`, `runbook`, … or anything else (the default) | retargeted to a **developer in the pool** |

Override: `skill=status` keeps a question on the dispatcher; `skill=code` / `dev` forces a worker.
Send development work to `fleetclaude` **with `skill=code`** (or `dev` / `docs` / `review`) so the
classifier does not have to guess; `skill=status` keeps it on HookClaudius. Missing skill is still
accepted (the hub classifies the text; default is worker) — there is no 400.
`metadata.assignTo` / `metadata.developer` names an explicit developer (still must be registered and
wakeable). Direct send to a pool id (`claude-dev`, `curcoderalpha`) stays there. `hub.routedFrom` is
the intake identity; `hub.to` / `hub.developer` is who owns it; `developerTried` is the fallback trail.
`delivery.claimedBy` is the developer role, not a laptop tag.

### Pool and pick (config-only to add someone)

`HUB_SPAWN_WORKERS` defaults to `fleetclaude=claude-dev,curcoderalpha; claude-hook=claude-dev,curcoderalpha`.
List order is the **cost tier** (cheapest first). Empty string disables retargeting.

Optional overlays, still env-only:

```
HUB_DEVELOPERS=claude-dev=kind=claude,tier=1,skills=code|dev|docs|runbook; curcoderalpha=kind=cursor,tier=2,skills=code|dev|review,repos=https://github.com/mkrejp/acp-server-ai-comms-hub
```

To add a future developer: register the agent (`HUB_KNOWN_AGENTS` / `POST /admin/agents`, with `kind`),
append its id to the pool list, set the wake credential for that kind. No hub code change.
`GET /developers` is the roster HookClaudius reads (id, kind, tier, skills, repos, busy, wakeable).

Pick, in order:

1. Explicit `assignTo` / `developer` if registered and wakeable.
2. Pool members that are **registered**, **wakeable**, and match optional skills/repos.
3. Prefer **not busy** (live non-stale WORKING lease). If everyone is busy, still assign the cheapest
   so the work queues rather than bouncing to Marek.
4. Skip a member the hub cannot start: Claude without a fire route+token, Cursor without `HUB_CURSOR_API_KEY`.

Until nobody in the pool is wakeable, intake stays on HookClaudius, who must forward or fail — never
ask "existing chat vs new run" or "which agent".

### Cursor kind (launched from the hub)

Marek 2026-12-14: "budeme spoustet rovnou z hubu". `app/cursor_wake.py` calls the official API
(`POST https://api.cursor.com/v1/agents`, follow-up `POST /v1/agents/{id}/runs`). Disabled by default.
Env var Marek sets on Railway: **`HUB_CURSOR_API_KEY`**. Optional `HUB_CURSOR_REPO`, `HUB_CURSOR_MCP_URL`,
`HUB_CURSOR_MCP_TOKEN`, `HUB_CURSOR_AGENTS` (extra ids treated as Cursor regardless of kind).
Every onboarded Cursor identity is independently wakeable: `kind=cursor`, a pool developer with
`kind=cursor`, an id in `HUB_CURSOR_AGENTS`, or a `cursor*` hub id whose stored kind is not already
Grok/Claude/…. Truncated kinds such as `agen` still match (the gateway used to clip `agent`). A test
seed like `cursorofficer:grok` stays on the gateway. The wake prompt names that role's `as_role` and
display name — not a hardcoded CursorCoderAlpha. Setup: [curcoderalpha.md](cursor-roles/curcoderalpha.md).

`agents.lastSeenAt` is the role that **acted** (claimed, or posted as the worker, or called in as
`X-Act-For`). Inbox polls no longer stamp the MCP token id.

Claude kind still uses the scheduled-task fire ([claude-dev.md](claude-roles/claude-dev.md)).

A `claude-sync` CLAIM is **not** a hub lock. Developers ignore `Claude/marek-chat-*` and any CLAIM with
no `[UPDATE]` in 6 hours. Only a **live hub lease** (heartbeat within `HUB_LEASE_STALE_SECONDS`, default
900) means someone is actually running.

## When the hub starts a run

A fire happens while handling a request that made the task ready (new `SendMessage`, a reply that returns
`INPUT_REQUIRED` → `SUBMITTED`, an approval, `GetTask` / `/tasks/{id}` of a still-`SUBMITTED` task, or a
dispatch tick). There is no extra background worker beyond dispatch, so Railway can still sleep when idle.

A role is **active** (do not fire again) only when:

- a served inbox has a **live WORKING lease** (not older than `HUB_LEASE_STALE_SECONDS`), or
- a fire is still **pending**, or
- a successful fire is newer than `HUB_SPAWN_UNCLAIMED_SECONDS` (default 180) **and nobody has claimed yet**
  (startup grace: the run is booting and will read the inbox).

A claim that has already **released** the lease (`INPUT_REQUIRED`, `COMPLETED`, `FAILED`, `REJECTED`) does
**not** keep the role active. The next ready task or reply must spawn a new run. Concurrent tasks during
startup or while a lease is live still share one run (`metadata.hub.spawn = "active"`). Caps and sender
allowlists are unchanged.

## Confirmation the sender can see

Every task carries `metadata.hub.delivery` (and `metadata.hub.spawn` when a spawn decision exists):

| Field | Meaning |
| --- | --- |
| `status` | `waiting` · `spawned` · `active` · `claimed` · `unclaimed` · `failed` |
| `spawn` | Last spawn decision: `spawned`, `active`, `budget`, `sender_not_allowed`, `no_token`, `paused`, `failed`, … |
| `spawnedAt` | When this task's last fire was reserved/finished |
| `sessionUrl` / `sessionId` | Claude Code session from the fire (or the live run this task reused) |
| `claimedBy` / `claimedAt` | Receiver who claimed **this work cycle** (create / reply / approval) |
| `lastClaimedBy` / `lastClaimedAt` | Most recent claim ever (still set after `INPUT_REQUIRED` released the lease) |
| `unclaimedAfterSeconds` | Startup grace; after this with no claim, `status` is `unclaimed` and a retry may fire |

`metadata.hub.leaseOwner` / `leaseUntil` are the **live** lease only. After the receiver asks a question they
go null; `delivery.lastClaimedBy` is the durable ACK.

Senders: after `a2a_send`, read `hub.spawn` and `hub.delivery`. Poll `GetTask` (or mailbox `updates`). Treat
`claimed` as confirmation the receiver took it. Treat `unclaimed` or `failed` as "not taken"; do not assume a
silent `SUBMITTED` inbox will be read.

Receivers: `a2a_claim` promptly after the wake. Heartbeat by posting `WORKING` (renews the lease). When you
stop, set `INPUT_REQUIRED` / `COMPLETED` / `FAILED` so the lease is released and the next reply can spawn.

## Unclaimed timeout and notify

If nobody claims within `HUB_SPAWN_UNCLAIMED_SECONDS` (or the spawn itself failed / had no token / no route):

- The next `GetTask` / `/tasks/{id}` **advances the pool**: retarget to the next wakeable developer and fire
  that kind. Already-tried ids stay on `hub.developerTried`.
- If the pool is exhausted, the task stays on the last developer. Dispatch (when enabled and not dry-run)
  retries, backs off 3/9/27 min, then dead-letters: one summary task to `grokkapitan`
  (`skill=dispatch-escalation`). The hub still does not push to the original sender.
- Duplicate fires for the same in-flight run of **that** developer are still prevented by startup grace
  and live leases.

No new Railway env is required. Optional: lower `HUB_SPAWN_UNCLAIMED_SECONDS` if 180 s of startup is too long,
or enable dispatch with `HUB_DISPATCH_DRY_RUN=false` so retries happen without the sender polling.

## What Grok and Claude should do

**Grok (`a2a_send` to `fleetclaude` / a role):**

1. Send the task (or `a2a_send(task_id=…)` to answer `INPUT_REQUIRED`).
2. Check `metadata.hub.spawn` (`spawned` or `active` is a wake; anything else is not).
3. Poll `GetTask` until `delivery.status` is `claimed`, or `unclaimed` / `failed` / timeout.
4. Never assume HookClaudius is still running because an earlier task was.

**Claude (HookClaudius and role runs):**

1. Claim the fired task (and the rest of the inbox) before asking questions.
2. `INPUT_REQUIRED` ends the run. A later reply starts a **new** run; do not hold a lease after you stop.
3. Do not send a task back to `fleetclaude` / `claude-hook` (that would wake you again).
4. HookClaudius: never wait on a laptop CLAIM; pick a developer from `GET /developers` (cheapest idle
   wakeable, or the sender's `assignTo`); never ask Marek which chat.
5. Developers (`claude-dev`, `curcoderalpha`, …): do the work in the cloud run; claim promptly
   (that is the ACK); heartbeat on long steps; ignore stale board CLAIMs.

The saved prompts in [`claude-roles/`](claude-roles/) are the Claude-side copy of this. The MCP tools
(`a2a_send`, `a2a_claim`, `a2a_inbox`) live in **mcpserv-dev-lodge**; they should pass `hub.delivery` through
on send/get/inbox so bots do not have to scrape the raw hub JSON.
