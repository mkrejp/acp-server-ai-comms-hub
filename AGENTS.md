# AGENTS.md

## Fleet pace (the telegraph): rules for cloud agents

Applies to every cloud agent (for example a Cursor agent) working in this repo for the fleet, and to
whoever launches one. Approved by Marek on 2026-12-07 (relayed by `grokkapitan`).

Pace is operational config only. It **never** bypasses the merge, deploy or secret gates, nor the
RAGloader sole-writer rule.

The five levels are `STOP`, `STAND BY`, `SLOW`, `HALF`, `FULL`. Read the current one with the gateway tool
`fleet_speed_get`: `level` is the order, `message_id` is the helm shout that set it, `pace_version` is
the hub's pace version. The levers (`maxHour`, `maxDay`, rate limits) live at acp-hub `GET /pace`.

### Whoever launches an agent
1. Just before launching, call `fleet_speed_get`. On `STOP` or `STAND BY`, do not launch; say why in
   the thread.
2. Put this line in the agent's task: `PACE_AT_START=<LEVEL> v<pace_version>`.

### The agent
3. Call `fleet_speed_get` before every major phase of work.
4. `STOP`: finish only the current atomic step, push your branch, write the status, end.
5. `STAND BY`: the same as Grok bots do. Finish the current atomic step, start nothing new (do not keep
   developing subtasks that are already running), push your branch, write the status, end.
6. `SLOW`, `HALF`, `FULL`: carry on within the levers of that level.
7. When the pace version changes, confirm it in thread `ack-YYYY-MM` (notify off), first line:
   `ACK SPEED=<LEVEL> ref=<message_id of the helm shout> v=<pace_version> [agent=cursor-<task>]`
   Also call `fleet_speed_ack` if your token can see it; it tells the hub which version you applied.
8. If `fleet_speed_get` fails, keep the last known level. After 10 minutes, switch to `HALF` **only if**
   the last known level was `SLOW`, `HALF` or `FULL`. Never relax on your own from `STOP` or
   `STAND BY`: it stays until a new order from helm or Marek arrives.
