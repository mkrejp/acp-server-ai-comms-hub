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

The schema sent to the provider is deliberately flat (see Limits): a step is one object whose only required property
is `op`, and every other field is an optional string (`checks` is an array of check ids). The model may therefore pad a
step with fields that do not belong to its op. Before validation, a field is dropped only when its value is `null`,
an empty string or an empty list **and** the field is optional for, or foreign to, that op. A required field is never dropped, and any
non-empty foreign field still rejects the whole plan. The vocabulary stays closed and all-or-nothing.
Fields with one harmless value are filled in when missing or null: `role` and `context` on `register_agent` (empty), `checks` on `verify` (`[]`, all checks) and `owner` on `manual_step` (`human`). Ids, decks, names and kinds are never guessed.
A rejected plan logs `boarding.invalid_plan … reason=…`; the reason names only fields from this vocabulary, never model text.

An unknown op, an unexpected or missing field, an id that is not lowercase, `admin`/`boardingcoord`/`hub` as a
subject, more than 20 steps, or any credential-looking text rejects the **whole** plan. Nothing runs.

**Plans.** Stored in `boarding_plans` with `status` `proposed | approved | rejected | executed | failed | expired`,
`plan_sha256`, `proposed_at`, `expires_at` (24 h, applied lazily on read), `decided_by` and `results_json`.
A plan with only `verify` / `manual_step` steps is stored as `executed` straight away (`decided_by: readonly`).
A reply with no steps (a question) stores no plan.

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /admin/boarding/status` | admin key | Readiness reasons, model name, day cap and use, busy, pending plans, last 10 attempts, `fallbackModel` and `fallbackIgnored` (names of the fallback variables that are missing or invalid, never values). |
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
| Concurrency | one run at a time |
| Model calls | at most 3 per request; `HUB_BOARDING_HOUR_CAP` per rolling hour (default 6, hard max 30) and `HUB_BOARDING_DAY_CAP` per rolling 24 h (default 10, hard max 30; invalid = 0), counted at reservation. Pace still gates it: Stop and a paused agent block it, and Stand By's tighter `maxHour` / `maxDay` (below Dev Slow's 2 / 10) still bound it. At Dev Slow and above the coordinator's own caps decide, because its calls are cheap compared with the Claude runs the pace levers are sized for. `GET /admin/boarding/status` reports `hourLimit`, `dayLimit` and `nextSlotAt` |
| Fallback provider | optional, enabled only when `HUB_BOARDING_LLM_FALLBACK_MODEL`, `HUB_BOARDING_LLM_FALLBACK_BASE_URL` (same https rules as the primary) and `HUB_BOARDING_LLM_FALLBACK_KEY` are **all** set; a partial set is ignored and `GET /admin/boarding/status` lists the missing names in `fallbackIgnored`. Used at most once per attempt, only after the primary raised a provider error, returned unparsable JSON or returned a plan that fails validation. Never used when the primary's output tripped the secret check (discarded as before). **One attempt can therefore make up to two provider calls.** The attempt still counts once against the hour, day and per-request caps, so the real call count can be up to twice the cap. With nothing set there is exactly one call, as before |
| Lease | one run at a time (300 s lease). A call normally ends within about 125 s (slow DNS or trickled headers can exceed it; a result that arrives after the lease is discarded); the fallback call starts only if the lease is still ours, pace still allows the run, and at least 135 s of the lease remain |
| Output | 8192 tokens per call (a thinking model spends part of this on reasoning; Gemini's own endpoint is also sent `reasoning_effort: low`), JSON-schema response format (flat schema derived from the vocabulary: no `anyOf`, null or union types, `additionalProperties`, `maxItems` or `strict`, because Gemini's OpenAI-compatible endpoint is not proven to accept them; the Hub validates the reply itself), temperature 0 |
| Pace and pause | no run while pace `spawn` is false, `maxHour`/`maxDay` is 0, or `boardingcoord` is paused / stop / standby |
| Failure | no automatic retry. Provider errors and invalid output leave the request in `INPUT_REQUIRED` with the reason; the requester can reply to try again within the per-request limit. |
| Checkpoints | every attempt in `boarding_attempts`: prompt hash, brief hash, model, outcome, token usage. When a fallback call was made, `model` is the model of the last call (the one that decided the outcome) and `usage` sums the tokens of both calls and adds `calls: 2` and `provider` (`primary` or `fallback`) |
| Secrets | a request with credential-like text is redacted and gated (`AUTH_REQUIRED`, `secret`) and never reaches the model; model output with one is discarded |

The role brief is [`app/role_briefs/boarding-coordinator-v1.txt`](../app/role_briefs/boarding-coordinator-v1.txt);
its SHA-256 is stored with every attempt. Change the brief by adding `-v2`, not by editing v1.

Pick the cheapest non-reasoning model on the provider that supports JSON-schema output. Prices are not hardcoded:
reconcile `usage` with Bookie's cost book.

### Reading a provider failure

The log line `boarding.provider_error` carries only tokens extracted by strict patterns, never the provider's message,
body, prompt, headers or key (error bodies can echo the request). It names the provider (`provider=primary` or
`fallback`), `kind`, `status` and `code`, and when the provider sent them:

| Token | Meaning | What to do |
| --- | --- | --- |
| `reason=API_KEY_INVALID` (or any `API_KEY_*`), `hint=api_key_rejected` | Gemini answers an invalid, expired or restricted key with HTTP 400 `INVALID_ARGUMENT`, which looks like a bad request. | Check the key variable (`HUB_BOARDING_LLM_KEY` or `..._FALLBACK_KEY`): that it is the current key, has no stray whitespace, is allowed for the Generative Language API and is not restricted by IP or referrer. Replace it in Railway if in doubt. Do not change the schema. |
| `violation=<path>`, `field=<name>`, `path=<path>` | The provider rejected part of the request body, usually the response schema. | The path says where. Report it with the Hub version; the fallback provider (if set) keeps requests working meanwhile. |
| `status` and `code` only | The provider gave no usable detail. | Check `..._BASE_URL` (it must be the OpenAI-compatible root, `/chat/completions` is appended) and the model name; look at the provider's own console. A `5xx`, `429` or `URLError` is the provider or the network. |
| `kind=JSONDecodeError`, `issue=finish_reason=length` | The reply was unparsable or cut off. | The output limit (`MAX_OUTPUT_TOKENS`) was reached, usually by reasoning. Ask for a smaller plan, use a non-thinking model, or the fallback. |

Do not turn on body logging. If you need the provider's text, reproduce the call from your own machine with a throwaway key.

## Rollout

1. Snapshot the `acp-hub-data` volume.
2. Merge with every flag unset. Check `/healthz`, `/pace` and the existing suite.
3. With decks already on, `GET /admin/boarding/verify` and the confirmations work at once (no new flag).
4. For the coordinator: provision a dedicated provider key with a provider-side spend limit. Set
   `HUB_BOARDING_LLM_KEY`, `HUB_BOARDING_LLM_BASE_URL`, `HUB_BOARDING_LLM_MODEL`, `HUB_BOARDING_DAY_CAP=1`, then
   `HUB_BOARDING_ENABLED=true` (one variable change at a time).
   Optionally add a second provider as a fallback: `HUB_BOARDING_LLM_FALLBACK_MODEL`,
   `HUB_BOARDING_LLM_FALLBACK_BASE_URL`, `HUB_BOARDING_LLM_FALLBACK_KEY` (a separate key with its own spend limit),
   all three or none. Check `fallbackModel` in `GET /admin/boarding/status`; `fallbackIgnored` must be empty.
5. Canary: ask for a verification of one agent from Helm. Check the attempt row, then a small onboarding plan.
6. Add `HUB_BOARDING_SENDERS` only after the Helm canary, one officer at a time.

Rollback: unset `HUB_BOARDING_ENABLED` (or just the three fallback variables to return to one call per attempt). Plans and attempts stay in the volume and are ignored.

## Wake path checkpoint (required)

Approved by Marek on 2026-12-10. Checkpoint `wake` is part of `ready`:

| Status | When |
| --- | --- |
| `done` | Helm's Wake up can reach the agent: an explicit card route, a waker (`wakeVia`), or its dispatch target (Claude role route, or a gateway webhook the gateway reports). Also `done` when `HUB_DISPATCH_WAKE_TARGETS` has the exact entry `<id>=none`: deliberately not wakeable. |
| `manual` | Only a gateway route, and the gateway did not say whether the agent has a webhook. |
| `pending` | No wake path. Next action: give it one of the above. |

`webhook` is now `done` on its own when the gateway reports the agent's webhook. The boarding report also carries
`chatUrl` and `wakeVia`.

## Chat-link tasks (`HUB_CHAT_LINK_TASKS=on`)

Off by default (unset = nothing changes: no table use, no field, no checklist item). When on, the hub asks each
registered agent once, with a task from `hub`, skill `chat-link` and a short Czech text, for the https link that opens
the agent's own chat for Marek. Agents are asked at registration, at startup, on resume of a paused agent and on the
dispatcher tick. Never asked automatically: agents that already have `chatUrl`, kind `service`, ids with capitals,
`admin`/`hub`, aliases (`HUB_SPAWN_ALIASES`), agents that were asked before (a cancelled task or a restart does not
ask again), and paused agents until they are resumed. `POST /admin/boarding/{id}/chat-link` (admin key) asks again.

The agent answers by completing the task with `artifact_url` = the link; for no chat, complete with a text starting
`NO CHAT`, or reject the task. The hub stores the link in `agent_profile.chat_url` (`updated_by` = the agent) only when
the caller is the task's real recipient, not the admin. The link must pass the profile check plus a host allow-list
(exact host or subdomain of claude.ai, chatgpt.com, grok.com, x.ai, cursor.com, gemini.google.com,
aistudio.google.com; `HUB_CHAT_LINK_HOSTS`, comma separated, replaces it) and have no port other than 443, trailing dot,
non-ASCII or encoded host, userinfo, redirect parameter, nested link or token-like parameter. A refused link is not
stored: the task goes to `INPUT_REQUIRED` with the reason as a hub message; after 3 refusals it fails. A link the admin
set is never overwritten.

The task is cheap: it is never woken, retried, dead-lettered or escalated, is not counted by auto-pause, is never moved
to a stand-in, never starts a Claude/Cursor run and does not wake Helm. It is created also at STOP and STAND BY.
Boarding gets a non-blocking item `chatlink` (not part of `ready`), and `chatLinkStatus` (`done`, `noChat`, `waiting`,
`unanswered`, `notAsked`) appears next to `chatUrl` in boarding and in `/admin/agents/pause`.

### Five ways to open the chat (version 2 of the ask)

The profile now has `chatUrl` (web, as before) and `chatDesktop`, `chatAndroid`, `chatIphone` (an https link or an
approved app link) and `chatOther` (plain text, up to 200 characters, one line, never a link or a secret). They come
back flat beside `chatUrl` in `/admin/boarding` (null when empty) and in `/admin/agents/pause` (only when set, like
`chatUrl`), and `POST /admin/boarding/{id}/profile` takes them (null or "" clears, unsent fields stay, errors name the
field). The only approved app link is `grokbot://app/v1/agent?id=<uuid>` (scheme, host and uuid are normalised; nothing
may follow); patterns are added in `agent_profile.APP_LINK`. `javascript:`, `data:`, `intent:`, `file:` and unknown
schemes are refused for the admin too.

An agent answers the chat-link task through `a2a_update`: web in `artifact_url`, the rest as one JSON object in a text
part, also in a ```json fence: `{"web","desktop","android","iphone","other"}` (unknown keys refused, a missing key = not
supported; web in both places must be equal). Free text that is not JSON is a note. `NO CHAT` still means nothing works.
All or nothing: one bad field stores nothing and the task names every bad field (3 refusals fail the task).

Per field the admin's value is never overwritten or cleared by an agent. An agent's own earlier values are replaced by
its next answer (a field left out is cleared) and an admin edit of a field makes it his. `chatLinkStatus` is `done`
when at least one field is set.

The ask row has a `version` (2 now). On the first start with this version every eligible agent asked with the older
text (also those with NO CHAT, a web link or an admin-set link) gets exactly one new task and the old open one is closed
by the hub as replaced (cancelled, nobody woken), all in one transaction, never again by itself. An answer to the old
task that wins the race is kept, one that loses gets "task is already CANCELED" and the agent answers the new task.
`POST /admin/boarding/{id}/chat-link` is no longer refused when a link is set.

Migration: the two tables only gain nullable/defaulted columns (`agent_profile.chat_desktop/android/iphone/other`,
`chat_link_asks.fields/version`) on start; no data changes. The previous version starts and runs on the migrated
database (it ignores the new columns); a row it creates has version 1 and is asked once more after the upgrade.
