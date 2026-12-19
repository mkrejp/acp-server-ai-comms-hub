# Deck queues

Asked for by Marek on 19 Dec 2026. Send work to a **deck**, not to a person: the order waits in the deck's queue and the
deck's own rules decide who gets it, when, and whether he is woken. Off unless `HUB_DECK_QUEUES=true` (needs
`HUB_DECKS_ENABLED=true`). With it off, `deck:<id>` still goes straight to the commsmate or leader.

## How an order travels

1. Anyone sends to `deck:<id>` (`a2a_send`), or an officer or the deck's lead sends a batch of up to 200.
2. The order is an ordinary A2A task addressed to the deck. Merge, deploy and secret gates apply as always.
3. The feeder runs right after a new order and on every dispatcher tick. It readdresses waiting orders by the deck's rules.
4. From there nothing is new: wake routes, run caps, pauses, stand-ins, claims, the board mirror. One wake covers all orders an
   agent got, so 40 orders are not 40 wakes.
5. An order nobody took within `returnMinutes` goes to somebody else. After 3 tries it is **stuck** and waits for a person.

Every deck has its queue from the moment it is created. Deleting a deck moves its orders to the default deck.

## Rules of a deck (`PATCH /decks/{id}/queue`)

| Field | Default | Meaning |
| --- | --- | --- |
| `mode` | `duty` | `duty`: the agent in charge, else commsmate, leader, mate, then `workers`. `spread`: dealt out to `workers` (or all members), least busy first. `lead`: one notice to the agent on duty, who deals orders out or lets members take them. `hold`: nothing leaves |
| `workers` | `[]` | Members who may get orders |
| `routes` | `{}` | `{"review": "claude-dev"}`: orders of one kind always go to one member |
| `wake` | `auto` | `inbox`: never wake; the agent finds the order at his next check |
| `maxPerAgent`, `maxInProgress` | 3, 6 | Orders in hand at one time |
| `minPace` | `dev_slow` | Lowest fleet speed at which the queue runs. `slow` for RAGContentIngest and LibraryCrewDeck |
| `startAt`, `startAfterMinutes` | 1, 0 | Start when this many wait, or the oldest waited this long; then run until the queue is empty |
| `hours` | any | `"22:00-06:00"`, Prague time |
| `returnMinutes`, `stallMinutes` | 60, 120 | See above and below |

Agents whose last wakes failed are used only when nobody else is left. Paused agents and services get nothing.
Only `grokragloader` ever gets a `rag-write` order.

## Who may do what

| | See | Take own share | Deal out, change rules, send batches | Other decks |
| --- | --- | --- | --- | --- |
| Member | yes | yes | | |
| Leader, mate, commsmate, in charge | yes | yes | own deck | |
| Officer in charge of CommsBridge, deck officers, Marek | yes | | yes | yes, also move orders between decks |

An order from Marek may start a Claude or Cursor run whoever the deck picks. Orders from agents keep the sender lists of each role.

Dealing out respects the rests: a lead only while his queue is open, an officer also on hold or outside the hours, but below the deck's
lowest speed only Marek can start work. Moving orders to another deck's queue is always possible and wakes nobody by itself.

## Deck watch

The hub checks for stalls itself, with no model call: orders waiting longer than `stallMinutes` while nothing moves, stuck
orders, and claimed work without any update. The officer in charge of `HUB_DECK_WATCH` (default `commsbridge`) gets **one** task
`deck-stalled` for all decks together, again only when something changes or after 6 hours. He can deal the orders out
differently, move them to another deck, or change that deck's rules. A queue that rests by its own rules is not a stall.

## What an order can bring

- `files`: up to 20 links, `hold:<sha256>` or `https://` / `sftp://`. The queue carries orders and links, never data. Links with a
  password, signature or webhook address, and addresses inside one machine or network, are refused.
- `toolkit`: optional, usually absent. `tools`, `plugins` and `connect` (`mcp`, `acp`, `a2a`, `api`). A connection is cleared only when
  its host is in `HUB_CONNECT_ALLOWED_HOSTS`; any other is marked "ask Marek first".

## What it cost

`GetTask` adds `metadata.hub.work`: working time, tokens, models, who worked on it and the history. Time comes from the hub's event log
and counts from claim to finish or question; a silence counts for at most `HUB_LEASE_STALE_SECONDS` (15 min). Tokens are what agents
report with `usage: {inputTokens, outputTokens, model}` on an update, since their last report. The hub cannot check them.
Batches and the last 24 hours of a deck have totals.

## JSON formats, export and import

`GET /schemas/{order|batch|queue|config}` returns the JSON Schemas. `GET /admin/fleet/export` gives decks, queue rules, placement and
officers as one `fleet.config/1` document, without keys or tasks. `POST /admin/fleet/import` with `{"config": ...}` returns the list of
changes and a `plan` hash and writes nothing; sending the same body with `"plan"` applies it. Import never registers agents, makes keys,
deletes decks or wakes anyone, and applies everything or nothing. From the next tick on each queue goes on by its new rules.

## Routes

| Route | Purpose |
| --- | --- |
| `GET`, `PATCH /decks/{id}/queue` | Queue, orders, batches; change rules |
| `POST /decks/{id}/queue/bulk` | `{title, items, intro?, skill?, files?, toolkit?, urgent?, key?}` |
| `POST /decks/{id}/queue/take` | `{count}`: the next orders, already claimed |
| `POST /decks/{id}/queue/dispatch` | `{tasks, agent}` or `{tasks, deck}` |
| `GET`, `DELETE /decks/batches/{batch}` | Progress; cancel what still waits |

## Rollout

Merge with the flag unset: nothing changes. Set the rules of each deck (they can be prepared by import once the flag is on and a deck is on
`hold`), then set `HUB_DECK_QUEUES=true`. To go back, unset it: orders still addressed to a deck stay in the database and wait.

**Before rolling back the code itself** to a version without deck queues, deal out or cancel every waiting order: the old version takes
`deck:<id>` for an agent, tries to wake it and gives the order up.
