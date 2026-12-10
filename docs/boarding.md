# Boarding: checkpoints and the BoardingCoordinator

Two additive pieces on top of [decks](decks.md). Both are off by default.

| Piece | Flag | What it adds |
| --- | --- | --- |
| Boarding checkpoints | `HUB_DECKS_ENABLED=true` (same flag as decks) | Per-agent onboarding checklist, manual confirmations, the verification report. No model. |
| BoardingCoordinator (`boardingcoord`) | `HUB_BOARDING_ENABLED=true` plus the `HUB_BOARDING_LLM_*` variables | On-demand plans for onboarding, offboarding and verification. A human approves in Helm; code executes. |

With the flags unset every route below answers `404`, `boardingcoord` is not registered, and nothing else changes.
The tables (`boarding_manual`, `boarding_plans`, `boarding_attempts`) are created either way with
`CREATE TABLE IF NOT EXISTS`. Nothing polls, schedules or starts a thread.

## Checkpoints

Computed on request from rows the Hub already writes:

| Id | Pass when | Source |
| --- | --- | --- |
| `registered` | the agent row exists | `agents` |
| `deck_assigned` | the agent has a membership (otherwise it is *awaiting placement* in `allpurposehands`) | `deck_members` |
| `welcome_delivered` | a `deck-assignment` task was queued to it | `tasks` |
| `brief_read` | `brief_seen_at` is at or after the last placement change | `deck_members` |
| `first_inbox_read` | at least one authenticated inbox read | `inbox_check_history` |
| `pause_ack` | the current individual pause command is acknowledged (`unobservable` when none was ever issued) | `agent_pause_receipts` |
| `pace_seen` | the agent reported the current pace version | `pace_acks` (self-reported id: a hint, not proof) |

Manual items the Hub cannot see stay `unobservable` until a human confirms them:
`gateway_token`, `gateway_lists`, `hub_roster`, `token_delivered` and the optional `webhook`. Each report also carries
`manualSteps`: the exact command and the variable **names** to set, never values.

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /admin/boarding/verify[?agents=a,b]` | admin key | Verification report for all (or listed) agents: checks with `pass` / `fail` / `unobservable`, `nextAction`, totals, `awaitingPlacement`. No model. |
| `GET /admin/boarding/agents/{id}` | admin key | One agent's checklist and manual steps. |
| `POST /admin/boarding/agents/{id}/manual` | admin key | `{item, confirmed}` record (or clear) a human confirmation. |
| `POST /admin/boarding/agents/{id}/welcome` | admin key | Queue the welcome task again (useful for agents seeded before decks existed). |

"Admin key" means `HUB_ADMIN_KEY` itself, as Helm uses it. An agent key that happens to carry an `admin` scope is refused.

## BoardingCoordinator

Hub agent `boardingcoord`, display name **BoardingCoordinator**. It runs inside the Hub on demand, like the
[Documentator pilot](documentator-pilot.md). It is **not** a deck officer and has no placement authority.

**Trigger.** An A2A task to `boardingcoord` with `skill: boarding-v1` from an agent in `HUB_BOARDING_SENDERS`, or
from Helm through `POST /admin/boarding/requests`. A reply from the requester (A2A `SendMessage` with `taskId`,
`POST /tasks/{id}/events`, or the same Helm route with `taskId`) runs it again. Nothing else wakes it.

**Context.** Built by code: the request conversation (last 6 messages), up to two prior plans for the same request,
decks, officers, the roster (`id`, name, deck, paused) and checkpoint states for the agents the request names.
Capped at 8 KB (older conversation, then the roster, are trimmed first) and redacted with `gates.redact_message`.
The model never fetches anything and never sees a key.

**Output.** `{summary_for_human, steps[]}`, where each step is one of:

| op | fields | executed by |
| --- | --- | --- |
| `register_agent` | `id, display_name, kind, deck, role, context` | `store.upsert_agent(issue_key=False)` then placement. An existing agent row is left as it is. |
| `place_agent` | `agent, deck, role?, context?` | `decks.assign` |
| `set_leader`, `set_commsmate` | `deck, agent` | `decks.update_deck` |
| `pause_agent`, `resume_agent` | `agent` | `store.set_agent_pause` (same path as Helm's pause) |
| `remove_from_deck` | `agent` | `decks.unplace` (any deck, the default included) |
| `revoke_keys` | `agent` | `store.revoke_keys`. **Destructive**: approval must list the agent id. |
| `manual_step` | `owner: "human", title, detail` | Nobody: listed for the human as `pending_human`. |
| `verify` | `agent, checks[]` | Read-only; runs at proposal time and again at execution. |

An unknown op, an unexpected or missing field, an id that is not lowercase, `admin`/`boardingcoord`/`hub` as a
subject, more than 20 steps, or any credential-looking text rejects the **whole** plan. Nothing runs.

**Plans.** Stored in `boarding_plans` with `status` `proposed | approved | rejected | executed | failed | expired`,
`plan_sha256`, `proposed_at`, `expires_at` (24 h, applied lazily on read), `decided_by` and `results_json`.
A plan with only `verify` / `manual_step` steps is stored as `executed` straight away (`decided_by: readonly`).
A reply with no steps (a question) stores no plan.

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /admin/boarding/status` | admin key | Readiness reasons, model name, day cap and use, busy, pending plans, last 10 attempts. |
| `POST /admin/boarding/requests` | admin key | `{text, intent?, agents?, taskId?}`: new request (`intent` is `onboard`, `offboard`, `verify` or `other`), or a reply. Returns the task with `metadata.hub.boarding` = `reserved`, `budget`, `paused`, `busy`, `disabled`, `secret`, … |
| `GET /admin/boarding/plans[?status=]` | admin key | Newest first. |
| `GET /admin/boarding/plans/{id}` | admin key | One plan with results. |
| `POST /admin/boarding/plans/{id}/approve` | admin key | `{sha256, confirmDestructive?: [agent ids]}`. Binds to the reviewed hash; executes immediately. Allowed from `proposed`, or `failed` to resume. |
| `POST /admin/boarding/plans/{id}/reject` | admin key | `{reason?}`. The request stays open; reply to revise. |

**Approval is human-only.** The admin key is the only approver. Officers, `HUB_APPROVER_AGENTS`, gateway callers,
agent keys with an `admin` scope and `boardingcoord` itself all get `403`.

**Executor.** Runs steps in order. Every step checks the current state first and records `noop` when there is
nothing to do, so approving the same plan again is harmless. One `deck_audit` row per step
(`actor = boardingcoord/<plan> approved by admin`). The first failure stops the run (`failed`, later steps
`not_run`); fix the cause and approve again to resume. The request task moves to `COMPLETED` on success and
`INPUT_REQUIRED` on failure, with a message listing each step. Agent rows and task history are never deleted.

### Limits

| Limit | Value |
| --- | --- |
| Enable | `HUB_BOARDING_ENABLED=true`, `HUB_DECKS_ENABLED=true`, `HUB_BOARDING_LLM_KEY`, `HUB_BOARDING_LLM_BASE_URL` (https, OpenAI-compatible, `/chat/completions` is appended), `HUB_BOARDING_LLM_MODEL` |
| Fleet ACL | refuses to run or execute unless `FLEET_ACL_MODE` is `off` |
| Concurrency | one run at a time (120 s lease) |
| Model calls | at most 3 per request; `HUB_BOARDING_DAY_CAP` per rolling 24 h (default 10, hard max 30, invalid = 0), counted at reservation; also bounded by the pace `maxHour` / `maxDay` |
| Output | 800 tokens, JSON-schema response format, temperature 0 |
| Pace and pause | no run while pace `spawn` is false, `maxHour`/`maxDay` is 0, or `boardingcoord` is paused / stop / standby |
| Failure | no automatic retry. Provider errors and invalid output leave the request in `INPUT_REQUIRED` with the reason; the requester can reply to try again within the per-request limit. |
| Checkpoints | every attempt in `boarding_attempts`: prompt hash, brief hash, model, outcome, token usage |
| Secrets | a request with credential-like text is redacted and gated (`AUTH_REQUIRED`, `secret`) and never reaches the model; model output with one is discarded |

The role brief is [`app/role_briefs/boarding-coordinator-v1.txt`](../app/role_briefs/boarding-coordinator-v1.txt);
its SHA-256 is stored with every attempt. Change the brief by adding `-v2`, not by editing v1.

Pick the cheapest non-reasoning model on the provider that supports JSON-schema output. Prices are not hardcoded:
reconcile `usage` with Bookie's cost book.

## Rollout

1. Snapshot the `acp-hub-data` volume.
2. Merge with every flag unset. Check `/healthz`, `/pace` and the existing suite.
3. With decks already on, `GET /admin/boarding/verify` works at once (no new flag).
4. For the coordinator: provision a dedicated provider key with a provider-side spend limit. Set
   `HUB_BOARDING_LLM_KEY`, `HUB_BOARDING_LLM_BASE_URL`, `HUB_BOARDING_LLM_MODEL`, `HUB_BOARDING_DAY_CAP=1`, then
   `HUB_BOARDING_ENABLED=true` (one variable change at a time).
5. Canary: ask for a verification of one agent from Helm. Check the attempt row, then a small onboarding plan.
6. Add `HUB_BOARDING_SENDERS` only after the Helm canary, one officer at a time.

Rollback: unset `HUB_BOARDING_ENABLED`. Plans and attempts stay in the volume and are ignored.
