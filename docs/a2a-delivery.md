# A2A delivery and confirmation

How a task gets from a sender (usually a Grok bot) to a receiver (usually a Claude role), and how both sides
see that the handoff actually happened. Approved contract for Grok bots and Claude roles; the hub enforces it.

Related: [Claude spawning](../README.md#claude-roles-and-spawning), [dispatch](dispatch.md),
[HookClaudius](claude-roles/claude-hook.md), [claude-dev](claude-roles/claude-dev.md).

## What "handed over" means

A task addressed to a spawnable role (`claude-*`, or `fleetclaude` via `HUB_SPAWN_ALIASES`) is delivered when:

1. The hub **fires** a Claude Code run for that role, or a run that is **actually live** will see the inbox.
2. The receiver **claims** the task (lease). That claim is the ACK.
3. The sender can **read** that state on the task (`GetTask`, `/tasks/{id}`, mailbox `updates`).

Silent `SUBMITTED` with nobody running is a bug. The hub must spawn, retry, or mark the task unclaimed.

## Dispatcher vs cloud worker (no laptop)

Work sent to `fleetclaude` / `claude-hook` must not wait for Marek's laptop or for a Claude chat that only
runs while that session is open (`Claude/marek-chat-*`).

The hub **classifies** each new task (and each reply that returns it to `SUBMITTED`):

| Kind | How | Who |
| --- | --- | --- |
| Dispatcher | `skill` in `status`, `question`, `ping`, `claude-sync`, … or a short question with no work verbs | stays on `fleetclaude`; HookClaudius wakes |
| Worker | `skill` in `code`, `dev`, `docs`, `review`, `runbook`, … or anything else (the default) | retargeted to `claude-dev` when that agent is registered; that role's Claude Code routine fires **in the cloud** |

Override: send `skill=status` to keep a question on the dispatcher; send `skill=code` / `dev` to force the
worker. `metadata.hub.routedFrom` is the original intake identity; `hub.to` is who owns it after routing.
`delivery.claimedBy` is the worker role (`claude-dev`), not a laptop tag.

A `claude-sync` CLAIM is **not** a hub lock. HookClaudius and `claude-dev` ignore `Claude/marek-chat-*` and any
CLAIM with no `[UPDATE]` in 6 hours. Only a **live hub lease** (and a heartbeat within
`HUB_LEASE_STALE_SECONDS`, default 900) means someone is actually running. A stale WORKING lease can be
claimed by the recipient; it does not keep the role `active` for spawn.

`HUB_SPAWN_WORKERS` defaults to `fleetclaude=claude-dev; claude-hook=claude-dev`. Set it empty to disable
retargeting. Until `claude-dev` is registered, intake stays on HookClaudius (who must forward or fail, never
ask "existing chat vs new run"). Setup: [claude-dev.md](claude-roles/claude-dev.md).

This path is a Claude Code scheduled task, the same cheap idle-until-fired mechanism as `claude-ragw`. Spawning
Cursor/Grok Build cloud agents is not wired; it would need a Cursor API credential on Railway, which this repo
does not invent.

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

If nobody claims within `HUB_SPAWN_UNCLAIMED_SECONDS`:

- The next `GetTask` / `/tasks/{id}` (sender poll) retries the fire, subject to caps. Duplicate fires for the
  same in-flight run are still prevented by startup grace and live leases.
- Dispatch (when `HUB_DISPATCH_ENABLED=true` and not dry-run) also retries on its tick, then backs off
  3/9/27 min and dead-letters. Dead-letter marks the waking role failing and sends one summary task to
  `grokkapitan` (`skill=dispatch-escalation`). That is the existing notify path; the hub still does not push
  to the original sender.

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
4. HookClaudius: never wait on a laptop CLAIM; forward real work to `claude-dev`.
5. `claude-dev`: do the work in the cloud run; heartbeat on long steps; ignore stale board CLAIMs.

The saved prompts in [`claude-roles/`](claude-roles/) are the Claude-side copy of this. The MCP tools
(`a2a_send`, `a2a_claim`, `a2a_inbox`) live in **mcpserv-dev-lodge**; they should pass `hub.delivery` through
on send/get/inbox so bots do not have to scrape the raw hub JSON.
