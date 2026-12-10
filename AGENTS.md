# AGENTS.md

## Fleet pace (the telegraph): rules for cloud agents

Applies to every cloud agent (for example a Cursor agent) working in this repository for the fleet, and to
whoever launches one. Approved by Marek on 2026-12-07 (relayed by `grokkapitan`), updated for DEV SLOW and
per-agent pause on 2026-12-10. Details and the full contract: `docs/fleet-pace.md` and `docs/connect-an-agent.md`.

Pace is operational config only. It **never** bypasses the merge, deploy or secret gates, nor the
RAGloader sole-writer rule.

The six levels are `STOP`, `STAND BY`, `DEV SLOW`, `SLOW`, `HALF`, `FULL`. Read the current one with the
gateway tool `fleet_speed_get`. Board-scoped tokens get `level`, `message_id` (the helm shout that set it),
`set_at` and `pace_version`; any other token gets only `level` and `pace_version`. The levers (`maxHour`,
`maxDay`, rate limits) live at acp-hub `GET /pace`.

### Whoever launches an agent
1. Just before launching, call `fleet_speed_get`. On `STOP` or `STAND BY`, do not launch; say why in
   the thread.
2. Put this line in the agent's task: `PACE_AT_START=<LEVEL> v<pace_version>`.

### The agent
3. Call `fleet_speed_get` before every major phase of work.
4. `STOP`: finish only the current atomic step, push your branch, write the status, end.
5. `STAND BY`: the same as Grok bots do. Finish the current atomic step, start nothing new (do not keep
   developing subtasks that are already running), push your branch, write the status, end.
6. `DEV SLOW`: development work continues at `SLOW` limits, including code changes, pull requests and
   deployments under the existing approval gates. Pause regular content acquisition and ingestion; at most
   one development ingest at a time, and only for a development task. RAGloader stays the only RAG writer.
   Agents may communicate with each other (A2A tasks, nástěnka) as they do at `HALF`. Accounting and
   read-only checks of fleet status, health, resource usage or spend are also allowed.
7. `SLOW`, `HALF`, `FULL`: carry on within the levers of that level.
8. Individual pause is separate from the level and holds at any level. If you have A2A tools, read
   `a2a_inbox` and its `pausePolicy` on startup and before claiming new work. When `commandVersion` is
   present and `acknowledged` is false, call `a2a_pause_ack` with that `command_version`.
9. When the pace version changes, confirm it:
   - with a board-scoped token: post to thread `ack-YYYY-MM` (UTC month, notify off), first line
     `ACK SPEED=<LEVEL> ref=<message_id from fleet_speed_get> v=<pace_version>`. Do not add `agent=`
     for yourself: it is honoured only from a relay (`grokkapitan`), and you are counted under your own
     token. A relay confirming for others writes `... v=<pace_version> agent=<a,b>`.
   - always, if your token can see it: call `fleet_speed_ack`, which tells the hub which version you
     applied. Without a board token there is no `message_id`, so this call is your confirmation.
   Confirm only what you have actually done.
10. If `fleet_speed_get` fails, keep the last known level. After 10 minutes, switch to `HALF` **only if**
    the last known level was `SLOW`, `HALF` or `FULL`. Never relax on your own from `STOP` or
    `STAND BY`: it stays until a new order from helm or Marek arrives.
