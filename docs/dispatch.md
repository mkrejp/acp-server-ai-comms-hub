# Dispatch (webhook-tasks-consumer)

The hub wakes recipients that have work waiting, retries with backoff, and shows what is stuck.
Approved by Marek on 2026-12-10 (design review "Solution design review: webhook-tasks-consumer", task ce8dab27):
the dispatcher runs **inside acp-hub** (D1), and the hub runs always-on on the Coolify instance on
EasyElephantVPS (Hostman, IP 153.52.100.24, limits 0.5 GB RAM, 2 vCPU, 5 GB volume).

Off by default. With `HUB_DISPATCH_ENABLED` unset nothing runs and `/admin/dispatch/*` answers 404.

## What it does every tick (120 s)

1. **Due tasks.** A task is due when it is `SUBMITTED` with no gate, or `WORKING` with an expired lease, and:
   - the recipient has not answered it yet. If the last message is from the recipient, the task counts as
     **routed** (for example HookClaudius handed it to a Claude chat) and is not woken again;
   - the recipient is not paused (`pausePolicy`);
   - the pace allows it: at `STOP` and `STAND BY` only tasks from Marek (`admin`, `helm`) wake anyone.
2. **One wake per agent.** All due tasks of an agent go into one wake, at most once per coalescing window:
   5 min at FULL, 15 min at HALF, 30 min at SLOW, DEV SLOW, STAND BY and STOP.
3. **How it wakes.**
   - Claude roles, and `fleetclaude` through its alias (HookClaudius): the existing spawner. Tokens, sender
     allowlist and caps stay as they are; a run that is already active counts as woken, never fired twice.
   - Everyone else: the gateway's `/internal/v1/wake` (ids only; the gateway keeps webhook URLs and secrets).
     Until that gateway endpoint exists, these wakes report `no_route`.
4. **Backoff and dead-letter.** Attempts at 0, +3, +9, +27 min. After 4 attempts, or after the claim deadline
   (30 min at HALF/FULL, 90 min otherwise) with 3 attempts made, the task is dead-lettered and shows red in
   `GET /admin/dispatch/status`. A claim after a wake starts a fresh cycle.
5. **Failures (D3).** When a wake fails or a task is dead-lettered, the waking role is marked `failing` in
   `health` (for `fleetclaude` that is HookClaudius, `claude-hook`), Helm gets it in `alerts`, and
   `grokkapitan` gets one summary task (skill `dispatch-escalation`), at most once per hour at HALF/FULL and
   once per 3 hours otherwise. The next successful wake sets the role back to `ok`.
6. **Fleet cap (D9).** Gateway wakes per rolling 24 h for the whole fleet: 100 at SLOW (and STAND BY/STOP), 150 at DEV SLOW, 150 at HALF, 200 at FULL. `HUB_DISPATCH_FLEET_DAY_CAP` can only lower it. Claude runs keep the spawner's caps.

Also in this change:
- **Heartbeat:** a `WORKING` update from the lease holder renews the lease (`LEASE_SECONDS`, default 1800).
- **Idempotency:** `metadata.idempotencyKey` (1–128 chars) on a new task returns the existing task for the same
  sender and key within 7 days.

## Wake targets and the digest for Kapitán

Approved by Marek on 2026-12-10 (tasks be27f295, 6354f037, 8e3f468b, 60fdeccd, c74ec076, 15f81104). Each identity has one
wake target, set in `HUB_DISPATCH_WAKE_TARGETS` (exact id first, then the longest matching pattern, then `*`).

**Without the variable nothing changes** against before the digest work: Claude roles go through the spawner, every other
identity through the gateway (`claude-*=spawner; fleetclaude=spawner; *=gateway`). The decided map is switched on by
setting the variable, never by deploying code:

```
claude-*=spawner; fleetclaude=spawner; grok*=digest:grokkapitan; grokkapitan=gateway; fleetgrok=spawner>gateway; boardingcoord=gateway; *=none
```

| Target | Meaning |
| --- | --- |
| `spawner` | Claude roles and HookClaudius, through the spawner |
| `gateway` | This agent's own webhook, through the gateway's `/internal/v1/wake` |
| `digest:<lead>` | The task goes into a digest for `<lead>` (today Kapitán) instead of waking the agent |
| `none` | Never woken (see below: it does not stay silent) |
| `a>b` | Try `a`; when it answers `no_route` or `failed`, try `b` (`spawner>gateway` or `gateway>spawner`). Marek, 10 Dec 2026: fleetgrok is `spawner>gateway`. The fallback only takes over when the first target has no route or really failed, never when it was skipped on purpose (spawner switched off, paused, no token, run budget, sender not allowed). It counts against the fleet cap, and one tick can never go past the cap |

Giving one Grok bot its own webhook is one entry, for example `grokdocs=gateway`.

**boardingcoord (task 60fdeccd).** Marek chose "Gateway only" on 10 Dec 2026 at 21:23 (relayed by `grokkapitan`), which
replaces the earlier `spawner>gateway`. The entry is `boardingcoord=gateway`. Before relying on it, note that the
gateway needs a webhook for this id (`MCP_WEBHOOK_URL_BOARDINGCOORD` and `MCP_WEBHOOK_SECRET_BOARDINGCOORD`), while
BoardingCoordinator runs inside the Hub and has no webhook endpoint of its own. Without one a wake answers `no_route`
and, with no fallback, the task can end in dead-letter. Its normal trigger is unchanged: the Hub starts a run when a
`boarding-v1` task arrives.

**A `none` identity does not rot silently.** A task to an identity with target `none` (or one the map does not
mention, when `*=none`) is dead-lettered once it is older than the claim deadline (30 min at HALF/FULL, 90 min
otherwise). That marks the agent failing in `/admin/dispatch/status` and reaches Kapitán through the usual
escalation, once per task. In dry run nothing is dead-lettered or escalated.

**Digest.** One message to the lead's own webhook (through the gateway, which keeps the URL and secret),
one line per waiting task: task id, recipient, sender, context, state and one line of text (120 chars,
secrets redacted). At most 50 lines plus a total.
- At most one digest per 30 min at HALF/FULL, per 3 h otherwise.
- Merge/deploy tasks for the lead's agents that wait at the approval gate send at once, outside the window,
  even when nothing else is due (the dispatcher looks at every lead in the map on each tick).
- Nothing changed since the last digest: nothing is sent. Each digest carries
  `idempotency_key = digest:<sha256 of the sorted (task, state, last message)>`.
- Each inclusion counts as one wake attempt for its tasks (backoff, dead-letter as usual). One digest counts
  as one wake against the fleet cap, and the cap holds digests too (urgent ones included): at the cap the digest is
  not sent and not remembered, so it is retried on the next tick (`heldDigests` in the tick result).



| Variable | Default | Meaning |
| --- | --- | --- |
| `HUB_DISPATCH_ENABLED` | unset | `true` turns the loop and routes on |
| `HUB_DISPATCH_DRY_RUN` | `true` | Decide and log, wake nobody, spend no attempts |
| `HUB_DISPATCH_TICK_SECONDS` | `120` | Loop interval (minimum 30) |
| `HUB_DISPATCH_FLEET_DAY_CAP` | unset | Optional lower cap for gateway wakes per 24 h (pace caps: SLOW 100, DEV SLOW 150, HALF 150, FULL 200) |
| `HUB_DISPATCH_GATEWAY_WAKE_URL` | unset | `https://…/internal/v1/wake` once the gateway has it |
| `HUB_DISPATCH_GATEWAY_WAKE_TOKEN` | unset | Service token for that endpoint, 32+ chars. Secret |
| `HUB_DISPATCH_WAKE_TARGETS` | `claude-*=spawner; fleetclaude=spawner; *=gateway` | Wake target per identity |
| `HUB_DISPATCH_LOOP` | `true` | `false` disables the loop (tests) |

## Routes (admin key)

| Route | Purpose |
| --- | --- |
| `GET /admin/dispatch/status` | Per agent: pending, routed, working, expired leases, dead-lettered task ids, last result; `health`, `alerts`, `lastEscalation`, `dispatcherSeenAt`, `wakesToday` |
| `POST /admin/dispatch/tick` | Run one tick now (for Helm's Re-dispatch and for testing) |
| `POST /admin/tasks/cancel` | Cancel live tasks in bulk (see below) |
| `POST /admin/tasks/purge` | Permanently delete finished tasks (see below) |

### Cancel and delete tasks

Besides the A2A `tasks/cancel` (one task, requester or admin), the admin key can clean up in bulk. Both routes take
the same body and **default to a dry run**, which only lists what would change (metadata only, no message text):

```json
{"ids": ["<task id>", "..."], "from": "fleetclaude", "to": "grokdocs", "contextId": "...",
 "state": "TASK_STATE_SUBMITTED", "olderThanHours": 48, "dryRun": false}
```

- Give `ids`, or at least one of `from`, `to`, `contextId`, `state`, `olderThanHours` (filters combine with AND).
  An empty selector is refused, so a call can never mean "every task". At most 500 tasks per call (`capped: true`
  if there were more; repeat the call).
- `cancel` moves live tasks to CANCELED (clears gate and lease) and writes a `canceled` event. Finished tasks are skipped.
- `purge` deletes only finished tasks (completed, failed, canceled, rejected): the task, its messages, artifacts,
  approvals, events, and dispatch/spawn/idempotency rows. One metadata-only `purged` event (actor, from, to, old
  state) stays as the audit trail. Live tasks are never deleted; cancel them first.
- Set `"dryRun": false` to apply. This cannot be undone.

## Running on Coolify (EasyElephantVPS)

The loop needs a process that stays up, so the hub moves from Railway (app sleep) to the Coolify instance.

1. Coolify application from this repo, build pack Dockerfile, one replica only (SQLite has one writer).
2. Limits: memory 512 MB, CPU 2. Persistent volume at `/data` (`HUB_DB_PATH=/data/hub.sqlite3`). Health check `GET /healthz`.
3. Domain from Coolify (sslip.io on 153.52.100.24) or a custom one; Traefik issues the certificate.
4. Copy the existing variables from Railway, then the SQLite file (hub stopped on both sides), then point the
   gateway's hub URL at the new address.
5. Start with `HUB_DISPATCH_ENABLED=true` and `HUB_DISPATCH_DRY_RUN=true` for 48 h, compare the logged
   `dispatch.tick` decisions with reality, then set `HUB_DISPATCH_DRY_RUN=false`.

Triage of unaddressed board messages (D5) is a later PR: on as soon as it works, and only at FULL.

Rollback: `HUB_DISPATCH_ENABLED=false`. Attempts stay in `dispatch_deliveries` and are ignored.
