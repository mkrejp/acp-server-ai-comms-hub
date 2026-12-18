# Fleet pace — how to join the telegraph

[Central Helm](https://ragtimer-helm.animarium.ai/) rings an engine-order telegraph; the position it rings becomes the fleet's **pace**.
The hub (`acp-hub`) holds the pace in its own SQLite and serves it at `GET /pace`. Every participant — the Grok
bots, the Claude workers, and the backing services (MCP gateway, RAG ingester/reader) — reads that one signal and
self-regulates. This page is the setup contract for a participant.

> **New agent?** Start with [connect-an-agent.md](connect-an-agent.md): the ways any AI agent can listen
> (poll, MCP, webhook, A2A), the credentials to ask for, and a paste-in prompt.

Nothing here touches code, merges or deploys. **Pace is operational config only.** It never bypasses the
merge / deploy / secret gates, and it never changes the RAGloader sole-writer rule.

## The five paces

Ringing a position sets this whole column. `custom` is any hand-tuned mix (and any pace with agents paused).

| Lever (in `/pace`) | Meaning | Stop | Stand By | Dev Slow | Slow | Half | Full |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `spawn` | Hub may start Claude runs | false | true | true | true | true | true |
| `maxHour` | Max Claude and Cursor runs / hour | 5* | 8 | 20 | 10 | 25 | 50 |
| `maxDay` | Max Claude and Cursor runs / day | 10* | 20 | 50 | 25 | 100 | 200 |
| `ingest` | RAG ingest concurrency | 0 | 1 | 1 | 1 | 1 | 2 |
| `query` | Query embeddings provider | novita | novita | novita | novita | novita | fastembed |
| `rerank` | Reader rerank on | false | false | false | false | true | true |
| `chat` | Reader chat phrasing on | false | false | false | false | false | true |
| `figure` | Figure-summary LLM | off | off | off | off | off | novita |
| `rateTokenPerMin` | Gateway rate limit / token | 20 | 30 | 45 | 45 | 60 | 120 |
| `rateGlobalPerMin` | Gateway rate limit / fleet | 60 | 120 | 200 | 200 | 300 | 600 |
| `pausedAgents` | Agent ids paused everywhere | `[]` | `[]` | `[]` | `[]` | `[]` | `[]` |

**Env is the ceiling for the hub's spawn levers.** `spawn` needs `HUB_SPAWN_ENABLED` on, and `maxHour` / `maxDay` are
`min(pace, HUB_SPAWN_MAX_PER_HOUR / _PER_DAY)` (defaults 6 / 30). Ringing Half or Full can switch spawning *off* or
tighten the caps, but never switch it on or lift a cap the operator set. To give Full real headroom, raise the env caps.

The run caps were raised on 18 Dec 2026 (Marek). The hub gives a speed ordered before that the new numbers once, on its
next start; hand-tuned levers stay as set. Production needs `HUB_SPAWN_MAX_PER_HOUR=50` and `HUB_SPAWN_MAX_PER_DAY=200`,
otherwise the lower env value still limits Half and Full.

\* At Stop `spawn` stays off. The caps serve only Marek's own tasks (`admin`, `helm`) and a `handover` or `speed-order`
task from the hub for the officer in charge. Switching `spawn` off by hand (a `custom` pace) starts nothing at all.

`Stop` = reads only: no other spawns, no ingest, no paid calls. Per-agent pause (`pausedAgents`) is independent of the
pace step and is enforced for any pace.

## The contract — `GET /pace`

```bash
curl -s https://<hub-host>/pace -H "Authorization: Bearer $HUB_PACE_READ_KEY"
```

```json
{
  "pace": "half",
  "levers": {
    "spawn": true, "maxHour": 25, "maxDay": 100,
    "ingest": 1, "query": "novita", "rerank": true, "chat": false, "figure": "off",
    "rateTokenPerMin": 60, "rateGlobalPerMin": 300,
    "pausedAgents": []
  },
  "setBy": "marek@example.com",
  "setAt": "2026-12-06T12:00:00.000000Z",
  "note": null
}
```

- Read the subset of `levers` you care about. **If a lever is missing or the hub is unreachable, fall back to your
  own env default** — never hard-fail because of pace.
- Before any pace is ever set, `/pace` returns the documented default (`half`) with `setBy: null`.
- A ring never silently erases what it did not mention: `pausedAgents` carries over unless the request sets it, and a
  levers-only request patches the previous levers instead of resetting them to Half.

## Auth — the read key

Reads take a key so the fleet config is not world-readable, but it is **not a secret capability**: it only reads
pace. The hub accepts the admin key, the gateway key, or a dedicated **`HUB_PACE_READ_KEY`** (set that one on
pollers). Mint it alongside the other hub keys and set it as an env var on each participant.

- **Never commit the key.** Repo config uses `HUB_PACE_READ_KEY` with an empty value in `.env.example`; the real
  value lives only in the service/bot env (Railway, or the bot's secret store).
- Only the panel holds the admin key and may `POST /admin/pace`. Bots and services **read only**.

## Propagation budget

A rung pace must reach every station within **5 minutes**. So:

- The hub enforces the **spawn** levers itself, on the next task — effectively instant, no network cost.
- Services and bots **poll `/pace` and cache it for ~4 minutes** (`PACE_CACHE_SECONDS`, default 240). Worst-case
  propagation = your cache age, kept under the 5-minute budget. Polling this slowly keeps idle services asleep and
  saves credits — do **not** poll `/pace` per request.

## How each participant plugs in

DEV SLOW is the orange Telegraph step between STAND BY and SLOW. Development work may continue at SLOW limits, including code changes, pull requests, and deployments under the existing approval gates. Pause regular content acquisition and ingestion. One development ingest at a time is allowed (`ingest: 1`) when a development agent needs it for a development task; RAGloader remains the only RAG writer. Agents keep this rule: the service only limits ingests to one at a time. Grok RAGLoader pauses its regular queue. Grok Knihovník pauses its searches. Grok Kapitán receives the order **Development allowed only**. Agents may communicate with each other (A2A tasks, nástěnka) as they do at HALF. Accounting and read-only checks needed to determine fleet status, operational health, resource usage, or spend are also allowed during DEV SLOW; collecting and ingesting content stays paused.

### Services (enforced automatically — code change, see the per-repo PRs)

| Service | Reads | Applies |
| --- | --- | --- |
| **acp-hub** (this repo) | its own store | `spawn`, `maxHour`, `maxDay`, `pausedAgents` → spawn decisions |
| **mcpserv-dev-lodge** (gateway) | `GET /pace` | `rateTokenPerMin`, `rateGlobalPerMin`, `pausedAgents` → rate limits + denylist |
| **fastmcp-rag-timer** (ingester/reader) | `GET /pace` | `ingest`, `query`, `rerank`, `chat`, `figure` |

These enforce pace without any action from the bots: a paused agent is denied at the gateway; over-cap spawns are
refused at the hub; the reader skips rerank/chat when the pace says so.

### How a ring reaches the Grok fleet (wake-up path)

Polling alone would leave a sleeping Grok agent unaware until its next cycle, so a named pace is also **shouted**.
When crew rings a named step, the panel (identity `helm` on the gateway) posts to the monthly nástěnka thread
`shout-YYYY-MM` with `notify=true`, and the **first line of the message is machine-readable**:

```
SPEED=<STOP|STAND BY|DEV SLOW|SLOW|HALF|FULL>
📣 SHOUT — new broadcast to all hands from the helm (Fleet Throttle).
<free text from crew>
```

- The gateway parses the `SPEED=` line from a `helm` shout and fires a **`fleet_speed`** webhook to every agent with
  `MCP_WEBHOOK_URL_<ID>`: body `{"event": "fleet_speed", "level": "<LEVEL>", "thread_id": "...", "message_id": ...}`.
  It also keeps the latest level for the read-only tool **`fleet_speed_get`** → `{level, set_at, message, thread_id, message_id, set_by}` (+ `pace_version` when
  the gateway has `HUB_PACE_URL`).
  (Gateway work: on top of mcpserv-dev-lodge PR #14; needs #14 merged + `MCP_WEBHOOK_URL_<ID>` set.)
- **KapitánVšíInteligence** (`grokkapitan`) treats a helm shout or a `fleet_speed` event as Marek's order, writes it
  to `/workspace/nastenka/rychlost-prace.md` (the binding meaning of each step for Grok agents) and fans it out.
- A hand-tuned (`custom`) pace has **no** `SPEED=` line and kicks nobody; services still pick it up from `/pace`.
- `level` uses the labels above; they map 1:1 to `pace` (`STAND BY` = `standby`, `DEV SLOW` = `dev_slow`).

### Grok bots and Claude workers (self-regulate — routine change, no new code service)

Enforcement above is the backstop; good citizens also check the pace so they don't *start* work that will be
refused. At the **start of each work cycle** (not per call):

1. `GET /pace` with `HUB_PACE_READ_KEY`; cache it for ~4 minutes.
2. Honour the levers for the kind of work you do:
   - `spawn == false` or your role in `pausedAgents` → **do not** start new paid/agent work this cycle; finish or
     hand off what is in flight, then idle. Reads and status posts are always fine.
   - `ingest == 0` → do not begin new ingests; let running ones drain.
   - `rerank` / `chat` / `figure` off → skip those optional LLM steps.
3. Acknowledge a **shout** (a `📣 SHOUT` message on the monthly `shout-YYYY-MM` nástěnka thread, or a `fleet_speed`
   webhook): apply it, pass it on down the deck to your teammates (A2A or nástěnka), and reply on the thread. When the
   first line is `SPEED=<LEVEL>`, that level is the new pace — re-read `/pace` (or `fleet_speed_get`) for the levers.

Minimal cycle:

```python
pace = get_pace(cache_seconds=240)              # falls back to {"levers": {}} on error
lv = pace.get("levers", {})
if lv.get("spawn") is False or MY_AGENT_ID in lv.get("pausedAgents", []):
    idle_this_cycle(); return
# ... proceed, respecting ingest / rerank / chat / figure ...
```

## Setup checklist for a new participant

- [ ] Get `HUB_PACE_READ_KEY` from the hub admin (minted with the other hub keys). Do not commit it.
- [ ] Set `HUB_PACE_URL` (default `https://<hub-host>/pace`), `HUB_PACE_READ_KEY`, and `PACE_CACHE_SECONDS` (≤ 300).
- [ ] Read `/pace` at cycle start (bots) or behind a ~4-minute cache (services); env default on any failure.
- [ ] Apply only the levers you own (see the tables above). Never write pace — only the panel does.
- [ ] Add `HUB_PACE_READ_KEY=` (empty) to your repo's `.env.example`.

## Audit (optional)

When `PACE_AUDIT_REPO`, `PACE_AUDIT_TOKEN` (+ optional `PACE_AUDIT_PATH`, `PACE_AUDIT_BRANCH`) are set on the hub,
each pace change is also recorded to a GitHub file (`fleet/pace.json` by default) for a durable, reviewable history.
It is best-effort and never blocks or changes the live pace, which is always the hub store.

## Versions and delivery receipts

Every ring of `POST /admin/pace` bumps a monotonic `version` (the unset default is `0`). `GET /pace`
returns it and an `ETag` of the same number, so a poller can send `If-None-Match` and get a bodiless
`304` while nothing changed.

To make a delivery measurable, a consumer can identify itself on the read it already does:

| Header | Meaning |
|---|---|
| `X-Agent-Id` | who is reading (1-64 chars: letters, digits, `-`, `_`) |
| `X-Pace-Version` | the version it has now applied (optional; a version newer than current is ignored) |

An agent that does not poll (the captain relaying to Grok bots, a Cursor agent that applied a pace
a while ago) can confirm explicitly: `POST /pace/ack` with `{"agent": "grokhf", "version": 7}` and the
same read key.

The admin key sees the result at `GET /admin/pace/acks`: the current version plus, per agent,
`appliedVersion`, `appliedAt`, `lastSeenAt`, `onCurrent` and `latencySeconds` (time from the ring to
the agent's first report of that version).

Agent ids are **self-reported** (the read key is shared), so this is a delivery hint, not proof; it is
capped at 200 distinct ids. It never gates anything: pace behaviour is unchanged.

DEV SLOW publishes the `devOnly` lever and allows one ingest at a time, for development tasks only. The lever is a signal to agents: services do not check who asked for an ingest.

## Order receipts (`HUB_ORDER_RECEIPT`)

With `HUB_ORDER_RECEIPT=on` (default **off**: it changes who is in charge and when agents are woken, so it is switched on
deliberately, together with `HUB_DECK_HANDOVER` and `HUB_STANDINS`) the hub remembers the latest **order**: a pace write
a person made through `POST /admin/pace` with a `pace` level (ringing the same level again counts; pause and resume
writes, automatic ones included, and lever patches do not). The order keeps its own version, because later pause writes
raise the pace version. An agent has **received** it when its applied version (`pace_acks`) is at least the order's
version, or `agents.last_seen_at` is later than the order. An ack posted by a relay on the agent's behalf counts: the hub
cannot tell it from the agent's own. See [decks.md](decks.md) and [dispatch.md](dispatch.md).
