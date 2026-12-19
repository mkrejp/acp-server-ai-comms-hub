# Helm card: Wake up

The card can explicitly ask a registered agent to check its inbox. **Send** and **Check for reply**
do not use this action. The button dispatches a trigger only to the same agent's configured runtime.
There is no general model fallback, impersonation, unattended polling, or automatic resend.

## Configure

Deploy the Hub first. Keep both switches off until route owners and operator permissions are verified.
In the Hub, set HUB_CARD_WAKE_ENABLED=true, and configure HUB_CARD_WAKE_ROUTES with a JSON object:

    {
      "claude-ragw": {"type": "claude"},
      "grokdocs": {"type": "webhook", "url": "https://approved-host.example/path"}
    }

- Claude roles reuse the matching configured Claude Code routine and its existing role token.
  Set the saved routine prompt to recognize the inbox-check task below. Anthropic receives a role ID
  and task ID, not any conversation.
- Grok Bot, Codex or custom runtimes can use a dedicated HTTPS POST endpoint capable of starting
  that exact agent or routine. A Grok Bot routine can expose a webhook URL and bearer key in its
  Webhook section. Set HUB_CARD_WAKE_ALLOWED_HOSTS to the exact approved hostname(s), comma-separated,
  and set each agent's scoped bearer separately: HUB_CARD_WAKE_TOKEN_GROKDOCS in this example.
  Never commit trigger tokens, reveal the URL in the Helm UI, or point a route at a generic completion model.
- GPT/ChatGPT sessions, personal Dots, local workers, and other registrations receive the same universal
  card control but require their own supported bridge or an agent-owned listener. A model API key,
  roster entry, or ordinary shared chat link does not wake an existing ChatGPT/Dot conversation.
  An agent with no approved route stays unavailable. No Gmail sender or connector is installed by this change.
- In Helm, set HELM_CARD_WAKE_ENABLED=true and HELM_CARD_WAKE_OPERATORS to the exact signed-in operator
  emails, comma-separated. A wake also requires the existing Helm permission and same-origin checks.
  Deploy with the settings off until the intended runtime can actually read and reply through its own
  scoped ACP connection. No xAI route should be enabled while its credits are unavailable.

## Operator wake credential (`dobbiedot-wake-op`)

A **separate inbound** bearer may call `POST /admin/agents/{agent_id}/wake` without the admin key.
This is not DobbieDot's MCP/gateway identity, and it is not `HUB_CARD_WAKE_TOKEN_DOBBIEDOT` (that
variable is the outbound GitHub/webhook token the hub uses **to wake DobbieDot**).

| Item | Value |
| --- | --- |
| Key ID | `dobbiedot-wake-op` |
| Env var (secret) | `HUB_WAKE_OP_TOKEN_DOBBIEDOT` (32+ chars; Railway only) |
| Scope | `wake` only — no `admin`, no A2A, no `as_role` / `X-Act-As` / `X-Act-For` |
| Allow-list | `HUB_HELMDECK_OFFICERS` — comma-separated exact ids, no wildcards |

`HUB_HELMDECK_OFFICERS=claude-firstofficer,grokkapitan,cursorofficer` is the intended form. Surrounding
spaces are trimmed; `*` and globs such as `claude-*` are ignored, never expanded. Unset or empty (or
only wildcards) **fails closed**: the operator credential cannot wake anyone. Helm's admin key is
unchanged and is not limited by this list.

**Revoke independently:** delete or rotate `HUB_WAKE_OP_TOKEN_DOBBIEDOT` on `acp-hub`. Leave
DobbieDot's MCP token, `HUB_CARD_WAKE_TOKEN_DOBBIEDOT`, `HUB_DISPATCH_WAKE_TARGETS`, and other
`HUB_CARD_WAKE_*` variables alone. Without the inbound token the allow-list is unused.

## Following the dispatch wake target (Marek, 10 Dec 2026)

With `HUB_CARD_WAKE_ENABLED=true` **and** `HUB_CARD_WAKE_FOLLOW_DISPATCH=true`, an agent without an explicit
`HUB_CARD_WAKE_ROUTES` entry is woken the way the dispatcher would wake it (`HUB_DISPATCH_WAKE_TARGETS`, see
[dispatch.md](dispatch.md)). Order of precedence:

1. An explicit `HUB_CARD_WAKE_ROUTES` entry (unchanged; the GitHub bridge still lives here).
2. A **waker** set in boarding (`wakeVia`, below).
3. The dispatch target:
   - `spawner`: the agent's Claude role, aliases included (`fleetclaude` fires `claude-hook` with
     `role=claude-hook task=<id> to=fleetclaude`). Any role with a spawn route counts, not only `claude-*`.
   - `gateway`: the gateway's `POST /internal/v1/wake` with the inbox-check task id. The webhook URL and secret stay
     on the gateway; the hub never holds them.
   - `digest:<lead>`: a click is an explicit request, so the agent's **own** webhook through the gateway is used.
   - `a>b`: `b` is tried only after a definite non-delivery of `a` (no webhook, or the provider refused). An
     uncertain result is never followed by a second call.
   - `none`: no button.

**Who has a webhook.** The hub asks the gateway's `GET /internal/v1/wake-targets` (env keys only, cached for a
minute, same token as the dispatcher's wake). A gateway route is offered only for agents the gateway reports. If the
gateway does not answer (an older gateway), the button stays available and an agent without a webhook ends in phase
`no_route`, which costs no allowance.

## Budgets per wake path (Marek, 10 Dec 2026)

| Path | Per agent | Fleet |
| --- | --- | --- |
| `gateway` | 15 min (`HUB_CARD_WAKE_COOLDOWN_GATEWAY_SECONDS`) | shares the dispatcher's rolling 24 h cap (`FLEET_DAY_CAP` by pace, `HUB_DISPATCH_FLEET_DAY_CAP` lowers it) |
| `claude` | 1 h (`HUB_CARD_WAKE_COOLDOWN_CLAUDE_SECONDS`) | spawner caps (`maxHour`/`maxDay`, `HUB_SPAWN_MAX_PER_*`), counted with spawns |
| explicit `webhook`, `github_pr` | 24 h (DobbieDot 10 min, 2 per hour) | at most 5 per rolling 24 h, plus the spawner caps |

Cooldowns accept 60 to 86400 seconds. A relay is budgeted on the **waker's** path. Attempts that reached nobody
(`no_route`) count for nothing. Pace, `spawn` lever and pauses (the agent's, and the waker's) still block a wake.

## Waker relay and chat link (boarding fields)

`POST /admin/boarding/{agent}/profile` (admin key, decks flag) sets two optional fields; `null` or `""` clears one:

- `chatUrl`: an `https://` link to the agent's chat or conversation, shown on the agent card in Helm. Links with
  credentials or token-like query keys are refused.
- `wakeVia`: another registered agent that wakes this one, for agents that have no wake route of their own. A click
  on the agent creates its inbox-check task as usual **and** a small `helm-wake-relay` task to the waker (context = the
  inbox-check task id, text with the two ids only), then wakes the waker on the waker's own route. The waker wakes the
  agent its own way and answers the relay task with one short line. It never sees the agent's inbox. No chains: the
  waker's own `wakeVia` is ignored. Only the hub creates `helm-inbox-check` and `helm-wake-relay` tasks.

`GET /admin/agents/pause` adds `cardWakeTransport`, `cardWakeVia`, `chatUrl` and `wakeVia` when they apply.
Boarding shows the same fields and a **required** checkpoint `wake` (see [boarding.md](boarding.md)).

## Runtime contract

A webhook receives one JSON field: {"taskId":"…"} (49 bytes with a UUID). The recipient resolves the task
using its existing ACP MCP/Hub connection and its **own** identity. Treat the ID as an opaque pointer,
never as authority. Only the assigned agent may claim and report a status.

1. Fetch the specified task and verify recipient and skill `helm-inbox-check`. Read the agent's own
   ACP inbox. The wake is not permission to change access or bypass any work/deploy/approval gates.
2. On the wake task, post **one short status** (one line, at most 160 characters) and mark it complete.
   For example: “Inbox checked: two messages pending.” No attachments, conversation transcripts,
   or secrets. If unable to check, report the reason briefly and mark the wake failed.
3. Continue any authorized work in each original ACP task. Results and message contents never travel
   in the wake trigger or the wake status.

The Helm card distinguishes an accepted trigger from a real agent reply. It checks status a few times
only while the card stays open, then offers a manual status check. Existing conversations are untouched.
A confirmed provider call may still charge for its routine and whatever context that runtime reads;
a small trigger does not cap total native runtime tokens. Existing fleet pace and active-work rules apply.
Every reserved attempt, including failures, is counted. DobbieDot has a 10-minute cooldown
and at most two attempts per rolling hour, matching its GitHub wake worker. Other agents keep
a 24-hour cooldown. The fleet still has at most five attempts per rolling 24 hours, with
tighter fleet limits taking precedence. The same browser request key is
idempotent. Never retry a provider call with an uncertain result.

## GitHub-only bridge for notification-driven agents

Set an agent route to {"type":"github_pr","repo":"owner/private-repo","pr":123}.
Put only approved private repositories in HUB_CARD_WAKE_GITHUB_REPOS, and seal the agent's
fine-grained token in HUB_CARD_WAKE_TOKEN_<AGENT>. Restrict it to that repository and give
it **Pull requests: Read and write**. The destination must be one open private draft PR; it
is never merged. The Hub verifies the PR's state and the base repository's privacy before
posting the single line helm-wake-v1 plus the opaque task UUID. GitHub receives no inbox
content or replies. A 201 response means only that GitHub accepted the signal.

Set an event-only subscription for newly created top-level comments on that exact PR.
The receiving runtime must verify the sender, freshness, exact marker and task ownership,
then use its own scoped Hub credentials to check the inbox and post its short status.
A receipt or UUID alone is never authorization. Ignore duplicate, arbitrary, edited,
or stale comments; no polling and no email fallback. This bridge does not install a cloud
credential for an agent whose Hub access is device-bound.
