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
     allowlist and caps stay as they are; a run that is **actually** active (live lease, or an unclaimed fire
     still inside `HUB_SPAWN_UNCLAIMED_SECONDS`) counts as woken, never fired twice. A run that already released
     its lease is not active: the next tick may fire again. See [a2a-delivery.md](a2a-delivery.md).
   - Everyone else: the gateway's `/internal/v1/wake` (ids only; the gateway keeps webhook URLs and secrets).
     Until that gateway endpoint exists, these wakes report `no_route`.
   The speed is the one the captain ordered, also while agents are paused (`/pace` then shows `custom`).
   **On hold, the clock stops:** at `STOP` and `STAND BY` waiting tasks use up no attempts and are not given up. When the
   fleet moves again they start over, including tasks that were dead-lettered during the hold.
4. **Backoff and dead-letter.** Attempts at 0, +3, +9, +27 min. After 4 attempts, or after the claim deadline
   (30 min at HALF/FULL, 90 min otherwise) with 3 attempts made, the task is dead-lettered and shows red in
   `GET /admin/dispatch/status`. A claim after a wake starts a fresh cycle.
   **The run cap costs no attempt.** When the spawner answers `budget` (`maxHour` / `maxDay` used up), nobody was
   tried: the attempt count stays, the hub asks again every 3 min until a slot frees, and the task is not
   dead-lettered for it. If it is still held past the claim deadline, Kapitán is told once per task through the usual
   escalation, and `GET /admin/dispatch/status` counts it in the agent's `heldByCap` (part of `pending`).
5. **Failures (D3).** When a wake fails or a task is dead-lettered, the waking role is marked `failing` in
   `health` (for `fleetclaude` that is HookClaudius, `claude-hook`), Helm gets it in `alerts`, and
   `grokkapitan` gets one summary task (skill `dispatch-escalation`), at most once per hour at HALF/FULL and
   once per 3 hours otherwise. The next successful wake sets the role back to `ok`.
6. **Fleet cap (D9).** Gateway wakes per rolling 24 h for the whole fleet: 100 at SLOW (and STAND BY/STOP), 150 at DEV SLOW, 150 at HALF, 200 at FULL. `HUB_DISPATCH_FLEET_DAY_CAP` can only lower it. Claude runs keep the spawner's caps.

Also in this change:
- **Heartbeat:** a `WORKING` update from the lease holder renews the lease (`LEASE_SECONDS`, default 1800).
- **Idempotency:** `metadata.idempotencyKey` (1–128 chars) on a new task returns the existing task for the same
  sender and key within 7 days.

## Covering an outage (stand-ins and escalation)

For the day every Grok agent runs out of credits at once. Both settings are **off by default**; with neither
variable set nothing behaves differently. Switching them on is a variable change, never a deploy.

| Variable | Example | Meaning |
| --- | --- | --- |
| `HUB_ESCALATE_TO` | `grokkapitan,claude-hook` | Ordered ids. The dispatcher's escalation summary goes to the first one that is registered and not paused. Unset: `grokkapitan` only. If nobody qualifies it still goes to `grokkapitan`, and `GET /admin/dispatch/status` shows `escalation.fallback: true` with the reason. |
| `HUB_STANDINS` | `grokdocs=claude-dev,curcoderalpha; grokcontent=claude-dev` | `agent=standin1,standin2;...` |

**Procedure.**
1. Set `HUB_STANDINS` (and `HUB_ESCALATE_TO`) and restart the hub. Check `GET /admin/dispatch/status`: `standins.map`,
   `standins.ignored` (entries that were refused, with the reason) and `escalation.target`.
2. Pause the agents that are out of credits, one by one (`POST /admin/agents/{id}/pause`). Only an **individual pause**
   (`pausedAgents`) triggers a hand-over; the global pace and per-agent pace limits do not.
3. Tasks for a paused agent now go to its first stand-in that is registered and not paused. That happens when the
   task is created, when the agent is paused (tasks already waiting move at once), and on every dispatch tick (not
   in dry run; there it is only logged). `standins.active` shows who covers whom, `standins.movedLast24h` how many moved.

**What moves.** `SUBMITTED` tasks with no gate, no live lease, where the paused agent has not answered yet. The task
keeps its id: it is re-addressed, never copied, so exactly one agent owns it. The requester sees it in its mailbox
updates and in the `standin` event, `metadata.standin` holds `for`, `originalTarget`, `to` and `at`, and the requester
can still read and reply on the same task id. The paused agent can no longer claim it. Wake attempts and dead-letter
state are reset, and the stand-in is woken through the usual path (spawner, Cursor adapter or gateway; budgets and
sender allowlists unchanged). With `FLEET_ACL_MODE=enforce` a stand-in is used only if the original sender may
send to it directly; otherwise the next one is tried, or the task waits. A stand-in that the hub cannot wake simply polls its inbox.

**What never moves.** Claimed or `WORKING` tasks, `INPUT_REQUIRED`, `AUTH_REQUIRED` (gated) and finished tasks; tasks
the agent has already answered; tasks that were moved once (no chains: a stand-in's own stand-ins are not followed,
and a task is never moved back); anything addressed to `grokragloader` or with skill `rag-write` (RAGloader is the
only RAG writer; such an entry is refused when the setting is read and listed under `ignored`). A self-reference
(`a=a`) is ignored. If no stand-in is available the task simply waits as before.

**Automatic pause and resume (`HUB_AUTOPAUSE`).** The Grok agents share one credit quota. When it runs out, gateway
wakes still answer 200 but nobody claims anything. Off by default; `off`, `dry` or `on`. `dry` computes and logs everything but never pauses or resumes anyone: it changes no pause, sends no escalation, and keeps its own bookkeeping under a separate settings key (`autopause_dry`) that never affects the pause policy or a later `on`.
It runs in the dispatch tick, after that tick's wakes were recorded.

| Variable | Default | Meaning |
| --- | --- | --- |
| `HUB_AUTOPAUSE` | `off` | `off`, `dry` or `on` (dry mode simulates the pauses, the group rule, the caps and the reset in its own books, so it predicts the real run; it logs would-pause once per agent and would-resume once per reset) |
| `HUB_AUTOPAUSE_AGENTS` | unset | Explicit ids. No wildcards, never `admin` or a Claude role (`claude-*`, `fleetclaude`); refused entries are in `ignored`. `grokragloader` may be listed: pausing only makes its tasks wait, it has no stand-in |
| `HUB_AUTOPAUSE_WAKES` / `_MINUTES` | `2` / `30` | Unanswered successful gateway wakes, and the first one at least this old |
| `HUB_AUTOPAUSE_GROUP_MIN` | `2` | This many silent listed agents within 3 h pause every listed agent that did no work in those 3 h (`0` = off) |
| `HUB_AUTOPAUSE_RESUME` | unset | `wed 18:30 Europe/Prague` (every week; daylight saving follows the zone) or an ISO datetime with offset (once) |

- **Silent** means: at least `WAKES` successful wakes for waiting tasks, the first at least `MINUTES` old, and since the
  first one no claim, update, message or task created by the agent. Reading the inbox is not work. Failed wakes
  (`failed`, `no_route`) are delivery problems and do not count. An agent with a live lease, or that worked in the last
  60 minutes, is never paused. Already dead-lettered tasks of a paused agent can move to a stand-in like any waiting task.
- **Told to wait is not silent.** At STOP and STAND BY, and for an agent whose own pace limit is stop or standby,
  nothing is detected (no pause, no dry plan) and silence is counted only from the moment the hold ends. At DEV SLOW
  only development work counts (tasks with a work skill: code, dev, docs, review, runbook, implement, pr, write), and
  only wakes after the oldest such waiting task: content, ingestion and accounting work is meant to wait there
  (`docs/fleet-pace.md`).
- **Starting clean.** Switching to `on` (from `off` or `dry`), changing the agent list or reset time, or a gap of more
  than 6 hours between ticks starts a clean period: wakes that went unanswered before do not count, fresh silence is needed.
- **Timing** (development task created at minute 0, one tick every 2 minutes; measured in the tests): paused at about minute 30 at
  SLOW, DEV SLOW, HALF and FULL; without auto-pause the task is dead-lettered at 90 (SLOW, DEV SLOW), 60 (HALF) and
  44 (FULL).
- **The pause** is the manual one (`store.set_agent_pause`: version check, history, audit, stand-in sweep) with actor
  `autopause`. If the policy changed meanwhile (stale version) it looks again and never overwrites a human decision.
  The record per agent (when, why, evidence, period) is one settings row, shown in `GET /admin/dispatch/status` under
  `autopause` with the mode, `nextResumeAt`, `paused`, `candidates`, `capped` and `ignored`.
- **Without a valid `HUB_AUTOPAUSE_RESUME`** (missing, malformed, unknown zone, one-off in the past) auto-pause stays
  off and status says why, so nobody can stay paused forever.
- **Resume.** At the first tick, startup, mailbox or pause-policy request, or status call after the reset moment, agents
  whose current pause is still the automatic one are resumed; a missed moment (the hub slept) is caught up. A manual
  pause, also one placed over an automatic one, is never touched, and a human can resume earlier by hand.
  Listed agents then get a clean start: silence from before the reset never counts. If one is silent again it is
  paused again until the next reset, at most twice per reset period; after that it is left alone and shown under `capped`.
- **Signs of life.** An agent that called the hub in the last `HUB_AUTOPAUSE_MINUTES` (any authenticated call, also reading
  its inbox or confirming the speed) is not paused: without credit it could not call at all. After a speed order only wakes
  sent since the order count (needs `HUB_ORDER_RECEIPT=on`), so wakes left unanswered at DEV SLOW do not pause anyone
  minutes after the speed goes up.
- **Escalation.** One task per event (not per agent) goes to the first available escalation target: who was paused, the
  evidence, who covers, when they resume. The resume gets the same. Set `HUB_ESCALATE_TO` to something other than an agent
  that is itself auto-paused.
- **Turning it off:** `HUB_AUTOPAUSE=off` and restart. Agents already paused automatically are still resumed at the reset moment stored with their record, in every mode and even when `HUB_AUTOPAUSE_RESUME` is later cleared or broken (a changed reset time may resume them earlier, never later); `GET /admin/dispatch/status` lists them under `autopause.paused` with `resumeAt` in every mode. A pause or resume made by hand is honoured in the real books in every mode, so a later resume never undoes a human pause.

**Switching back.** Resume the agents (`POST /admin/agents/{id}/pause` with `paused: false`). Only tasks created
afterwards go to them; tasks that were handed over stay with the stand-in. Unset `HUB_STANDINS` / `HUB_ESCALATE_TO`
and restart to return to the old behaviour completely.

## Wake targets and the digest for Kapitán

Approved by Marek on 2026-12-10 (tasks be27f295, 6354f037, 8e3f468b, 60fdeccd, c74ec076, 15f81104). Each identity has one
wake target, set in `HUB_DISPATCH_WAKE_TARGETS` (exact id first, then the longest matching pattern, then `*`).

**Without the variable nothing changes** against before the digest work: Claude roles go through the spawner, every other
identity through the gateway (`claude-*=spawner; fleetclaude=spawner; curcoderalpha=cursor; *=gateway`). Cursor
identities (`kind=cursor`, `HUB_CURSOR_AGENTS`, or a `cursor*` id that is not already a Grok/Claude kind) go through
the Cursor adapter even when the map still says `*=gateway`. The decided map is switched on by
setting the variable, never by deploying code:

```
claude-*=spawner; fleetclaude=spawner; grokklicnik=gateway; grok*=digest:grokkapitan; grokkapitan=gateway; fleetgrok=spawner>gateway; boardingcoord=spawner>gateway; *=none
```

| Target | Meaning |
| --- | --- |
| `spawner` | Claude roles and HookClaudius, through the spawner |
| `cursor` | Cursor Cloud Agents API (`HUB_CURSOR_API_KEY`). Also selected by `kind_of` for onboarded Cursor ids |
| `gateway` | This agent's own webhook, through the gateway's `/internal/v1/wake` |
| `digest:<lead>` | The task goes into a digest for `<lead>` (today Kapitán) instead of waking the agent |
| `none` | Never woken (see below: it does not stay silent) |
| `a>b` | Try `a`; when it answers `no_route` or `failed`, try `b` (`spawner>gateway` or `gateway>spawner`). Marek, 10 Dec 2026: fleetgrok and boardingcoord are `spawner>gateway`. The fallback only takes over when the first target has no route or really failed, never when it was skipped on purpose (spawner switched off, paused, no token, run budget, sender not allowed). It counts against the fleet cap, and one tick can never go past the cap |

Giving one Grok bot its own webhook is one exact-id entry, for example `grokdocs=gateway` or `grokklicnik=gateway`. Exact id beats `grok*=digest:grokkapitan`; without that entry the bot is only listed in Kapitán's digest and is never woken itself. A gateway webhook on the lodge (`MCP_WEBHOOK_URL_<ID>`) is also required: `INPUT_REQUIRED` is not a dispatcher candidate, so the other party is woken by the lodge `a2a_update` webhook, not by a `dispatch_wake` tick.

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
| `HUB_ESCALATE_TO` | unset | Ordered escalation targets, see "Covering an outage" |
| `HUB_STANDINS` | unset | Stand-ins for individually paused agents, see "Covering an outage" |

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

### One wake after an order (`HUB_ORDER_RECEIPT=on`)

The gateway sends a `fleet_speed` webhook to every hooked agent as soon as Helm posts. For `gateway`-target agents that
are hooked (`card_wake.gateway_hooked()`; unknown means today's timing) the dispatcher holds its own first wake, for tasks that already existed when the order was rung (later ones were not announced by the webhook), for
`HUB_ORDER_WAKE_GRACE_MINUTES` (default 5) after an order. An agent that was active since the order counts as woken
(one attempt, `woken by the fleet_speed order`) and the normal claim deadline runs; otherwise it is woken as today once the
grace ends. Claude spawner, Cursor adapter and agents without a webhook keep today's timing, and no task is lost or
dead-lettered by the hold. `GET /admin/dispatch/status` gains `order` (latest order, receipt minutes, and per swift deck
who is in charge, whether it confirmed, and when the charge moved, the repeat and the escalation happened).

### The officer's minimal watch at STOP and STAND BY (`HUB_ORDER_RECEIPT=on`)

At those levels the dispatcher still wakes only Marek's own tasks, plus exactly one more kind: a task whose recorded sender
is `hub` (not text or metadata an agent can set) with skill `handover` or `speed-order`, addressed to the agent in charge of
a swift deck or being offered the charge, and never to a paused agent (a pause is the explicit full stop). Every other task
stays held for him too. The wake goes through the normal path (the gateway's `/internal/v1/wake` is not blocked by the
pace; Claude spawner/Cursor only if the pace levers allow runs). `HUB_HOLD_WAKES_PER_DAY` (default 6) caps these wakes for the
whole fleet in a rolling 24 h. The escalation task has another skill, so it wakes nobody at those levels. Without the switch
nothing changes at STOP and STAND BY.
