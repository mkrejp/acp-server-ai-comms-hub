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
Every reserved attempt, including failures, is counted: at most one per agent and five fleet-wide
per rolling 24 hours, with tighter fleet limits taking precedence. The same browser request key is
idempotent. Never retry a provider call with an uncertain result.
