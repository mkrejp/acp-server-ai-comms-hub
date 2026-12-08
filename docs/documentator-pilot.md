# Documentator on-demand pilot (grokdocs)

One short-lived worker on the existing ACP Hub, no extra Railway service or paid polling. Only a new
A2A task explicitly opting in can wake it. It keeps the existing crew identity, reads the current
Helm pace and individual pause, drafts from supplied text, writes a review-only Hub artifact, and exits.
It has no repo, deploy, publish, network tools, RAG write or approval permissions.

## Set up a canary

1. Deploy with the pilot off. Take a normal volume backup first. Schema changes are additive.
2. Provision a **dedicated** xAI project/key allowed to use `grok-4.20-0309-non-reasoning` and set a
   provider-side spend limit. Set the key as sealed `HUB_DOCUMENTATOR_XAI_KEY` in Railway. Do not copy
   an existing shared billing credential. Verify rates and model availability before turning it on.
3. Set `HUB_DOCUMENTATOR_SENDERS` to an exact allowlist of approved A2A identities. Start with one.
   For the first canary, set `HUB_DOCUMENTATOR_DAY_CAP=1` and `HUB_DOCUMENTATOR_ENABLED=true`. The pilot refuses to run when fleet ACL mode is shadow or enforce;
   integrate a service principal and repeat the canary before using those modes.
4. Send a small non-sensitive example to `POST /agents/grokdocs/a2a` with that identity's A2A credential:
   use `SendMessage`, ordinary text parts and `message.metadata: {"skill":"docs-pilot-v1","publicSource":true}`.
   From MCP Dev Lodge, use `a2a_send` with `to=grokdocs` and `skill=docs-pilot-v1`, putting
   `[public-source]` on the first line of the text followed by a newline and the public content.
   The marker is an explicit opt-in; it is stripped before inference. Read back with `a2a_get`.
   The sender must already be authorized to disclose the source to xAI. Do not use board content, private
   material, or credentials. Read `GET /tasks/{id}` as the sender to verify the review-only artifact.
5. Check the attempt log and provider usage. Try another task while individually paused and verify
   no inference. Do not change global pace for this canary. Disable the pilot by removing
   `HUB_DOCUMENTATOR_ENABLED` or setting it to false. Leave existing fleet credentials and roles alone.

## Context and failure recovery

The [versioned role brief](../app/role_briefs/documentator-v1.txt) and bounded original message are
the only context. Each attempt checkpoints the model, brief/source hashes, result and returned usage
in the Hub volume. Restarting cannot reset the budget. The draft and completed state commit together.
A crash before that commit can require a second inference and both attempts count. After the lease
expires, an admin can explicitly call `POST /admin/documentator/{task_id}/retry` for eligible work.
An unattended failure leaves the task available to the normal mailbox workflow. There is no auto retry
or queue sweeper. Follow-up conversations are not sent to the model; create a new explicitly scoped
task if the source changes.

Limits: one concurrent pilot run, at most five reserved attempts per rolling 24 hours, at most two
per task, 8,000 UTF-8 bytes of source and 800 generated tokens per call. Helm hourly/daily pace
limits can only lower the pilot ceiling. Failed and interrupted reservations count. This is a hard
application call cap, not a provider-side currency limit. Reconcile returned token usage with Bookie's
cost book separately. Before running another role, confirm the canary and recovery, then decide
whether queue-driven retries are worth the additional complexity.
