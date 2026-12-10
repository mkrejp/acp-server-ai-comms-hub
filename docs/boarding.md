# Boarding: checkpoints and the BoardingCoordinator

Two additive pieces on top of [decks](decks.md). Both are off by default.

| Piece | Flag | What it adds |
| --- | --- | --- |
| Boarding checkpoints | `HUB_DECKS_ENABLED=true` (same flag as decks) | Manual confirmations, welcome resend and the pass/fail/unobservable verification report on top of the checklist in [decks.md](decks.md). No model. |
| BoardingCoordinator (`boardingcoord`) | `HUB_BOARDING_ENABLED=true` plus the `HUB_BOARDING_LLM_*` variables | On-demand plans for onboarding, offboarding and verification. A human approves in Helm; code executes. |

With the flags unset every route below answers `404`, `boardingcoord` is not registered, and nothing else changes.
The tables (`boarding_manual`, `boarding_plans`, `boarding_attempts`) are created either way with
`CREATE TABLE IF NOT EXISTS`. Nothing polls, schedules or starts a thread.

## Checkpoints

The checklist itself is in [decks.md](decks.md#onboarding-checkpoints) (`GET /admin/boarding`,
`GET /admin/boarding/{agent}`; ids `registered`, `key`, `deck`, `welcome`, `brief`, `inbox`, `pace`, `pause`,
`gateway`, `webhook`, and since 10 Dec 2026 the **required** `wake`). This PR adds:

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /admin/boarding/verify[?agents=a,b]` | admin key | The verification report: every check as `pass` / `fail` / `unobservable` (`done` and `na` pass, `pending` and `attention` fail, `manual` is unobservable), the next human-readable action, totals and `awaitingPlacement`. No model. |
| `POST /admin/boarding/{agent}/manual` | admin key | `{item: "gateway" \| "webhook", confirmed: bool}`: a human confirms what the Hub cannot see. The checkpoint then shows `done` with who and when. Stored in `boarding_manual`. |
| `POST /admin/boarding/{agent}/welcome` | admin key | Queue the welcome task again, for example for agents placed by the initial layout. |
| `POST /admin/boarding/{agent}/profile` | admin key | Optional fields `{chatUrl?, wakeVia?}`: a link to the agent's chat (shown on its Helm card) and the agent that wakes it. See [card-wake.md](card-wake.md#waker-relay-and-chat-link-boarding-fields). |

The fixed paths `verify`, `status`, `requests` and `plans` are matched before `/admin/boarding/{agent}`, so an agent
with one of those ids cannot be read through that one route (use `GET /admin/boarding` or `/verify?agents=`).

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
| Model calls | at most 3 per request; `HUB_BOARDING_HOUR_CAP` per rolling hour (default 6, hard max 30) and `HUB_BOARDING_DAY_CAP` per rolling 24 h (default 10, hard max 30; invalid = 0), counted at reservation. Pace still gates it: Stop and a paused agent block it, and Stand By's tighter `maxHour` / `maxDay` (below Dev Slow's 2 / 10) still bound it. At Dev Slow and above the coordinator's own caps decide, because its calls are cheap compared with the Claude runs the pace levers are sized for. `GET /admin/boarding/status` reports `hourLimit`, `dayLimit` and `nextSlotAt` |
| Output | 1600 tokens (a thinking model spends part of this on reasoning), JSON-schema response format, temperature 0 |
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
3. With decks already on, `GET /admin/boarding/verify` and the confirmations work at once (no new flag).
4. For the coordinator: provision a dedicated provider key with a provider-side spend limit. Set
   `HUB_BOARDING_LLM_KEY`, `HUB_BOARDING_LLM_BASE_URL`, `HUB_BOARDING_LLM_MODEL`, `HUB_BOARDING_DAY_CAP=1`, then
   `HUB_BOARDING_ENABLED=true` (one variable change at a time).
5. Canary: ask for a verification of one agent from Helm. Check the attempt row, then a small onboarding plan.
6. Add `HUB_BOARDING_SENDERS` only after the Helm canary, one officer at a time.

Rollback: unset `HUB_BOARDING_ENABLED`. Plans and attempts stay in the volume and are ignored.

## Wake path checkpoint (required)

Approved by Marek on 2026-12-10. Checkpoint `wake` is part of `ready`:

| Status | When |
| --- | --- |
| `done` | Helm's Wake up can reach the agent: an explicit card route, a waker (`wakeVia`), or its dispatch target (Claude role route, or a gateway webhook the gateway reports). Also `done` when `HUB_DISPATCH_WAKE_TARGETS` has the exact entry `<id>=none`: deliberately not wakeable. |
| `manual` | Only a gateway route, and the gateway did not say whether the agent has a webhook. |
| `pending` | No wake path. Next action: give it one of the above. |

`webhook` is now `done` on its own when the gateway reports the agent's webhook. The boarding report also carries
`chatUrl` and `wakeVia`.
