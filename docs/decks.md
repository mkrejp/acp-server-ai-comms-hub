# Decks

The Hub stores the fleet's decks (teams), each deck's leader and commsmate, and where every agent serves.
Central Helm renders and edits it; agents read their own placement; listed **officers** can place agents.
A deck gives **no permission**: it never bypasses the merge, deploy or secret gates, the fleet ACL, the pace or an
individual pause order.

Everything is behind `HUB_DECKS_ENABLED=true`. With the flag unset every route below answers `404` and nothing
else in the Hub changes. Tables are created either way (additive, `CREATE TABLE IF NOT EXISTS`).

## Model

- **Deck**: stable `id` (slug of the first name, never changes), editable `name`, `charter` (≤ 2000), optional
  `leader` and `commsmate` (both must be members of the deck).
- **Membership**: one deck per agent, with a short `role` (≤ 240) and an initial-context `context` (≤ 4000).
  Text that looks like a credential is rejected. Briefings are information about the work, not instructions that
  widen an agent's role.
- **Default deck** `allpurposehands` (intake). An agent with no membership is *awaiting placement*: it is listed in
  the default deck with `placed: false`. It cannot be deleted; deleting another deck moves its members here.
- **Commsmate** is the agent that receives the deck's inbound traffic; the leader is the fallback
  (`decks.resolve_commsmate`). Routing a virtual `deck:<id>` recipient to it is a later phase.
- **Mate** (only with `HUB_RANKS_ENABLED=true`, see [ranks.md](ranks.md)) is the leader's deputy: a member of the deck,
  never the leader. Making the mate the leader frees the place. The mate receives **no** mail for the deck and gets no
  permission. Decks gain `mate`, members `isMate` and `service`.
- **Officers** are listed in the `deck_officers` setting (managed with `PUT /admin/decks/officers`; the
  `HUB_DECK_OFFICERS` env var is only a fallback while the setting is unset). An officer cannot change their own
  placement.
- Every change bumps `version` and is written to a bounded audit log (newest 500).

First start with the flag on seeds the layout Helm used to hardcode (`SEED_LAYOUT` in `app/decks.py`), once, only
when no deck exists.

## API

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /agents/me/deck` | agent key | Own deck, role, briefing, leader, commsmate, teammates, `version`. Records that the briefing was read. |
| `GET /decks` | any key | Decks and members, **without** briefing text. |
| `POST /decks/{id}/members` | officer or admin | `{agent, role?, context?}` place, move or re-brief. Omitted `role`/`context` keep the current text when the agent stays in the deck. |
| `DELETE /decks/{id}/members/{agent}` | officer or admin | Return the agent to intake (awaiting placement). Not allowed on the default deck. |
| `GET /admin/decks` | admin | Everything including briefings, officers, the audit tail and `keyEvents`: when agents were registered and their keys issued or revoked (times and ids only). |
| `POST /admin/decks` | admin | `{name, charter?}` create. |
| `PATCH /admin/decks/{id}` | admin | Any of `name`, `charter`, `leader`, `commsmate`, and `mate` with ranks on (`null` clears). |
| `DELETE /admin/decks/{id}` | admin | Members move to the default deck. |
| `PUT /admin/decks/officers` | admin | `{agents: [...]}` registered agents only. |
| `POST /admin/agents` | admin | Now also accepts `deck`, `role`, `context` to register and place in one call. An unknown deck fails before anything is created. |

Moving an agent to a different deck queues one A2A task (`skill: deck-assignment`) to it with the deck, leader,
commsmate, teammates, role and briefing. The placement itself wakes nobody, but the dispatcher, when on, may wake the
agent for the waiting task. The admin can send `"welcome": false` with the placement to queue no task. Re-briefing inside the same
deck does not queue another task.

## Onboarding checkpoints

`GET /admin/boarding` (all agents, compact, plus `awaitingPlacement`) and `GET /admin/boarding/{agent}` (full
checklist and manual steps) read data the Hub already records, so they add no polling and never wake an agent.
Same flag and admin key as the deck routes.

| Checkpoint | Source | Notes |
| --- | --- | --- |
| `registered` | agents | |
| `key` | agent_keys | `na` for gateway-only identities, `attention` when every key is revoked |
| `deck` | deck_members | `pending` = awaiting placement |
| `welcome` | tasks (`deck-assignment`) | `na` for agents placed by the initial layout |
| `brief` | `deck_members.brief_seen_at` | turns `pending` again after a re-brief |
| `inbox` | inbox_check_history | |
| `pace` | pace_acks | self-reported sighting, a hint rather than proof |
| `pause` | agent_pause_receipts | `pending` only while an individual order is unacknowledged |
| `gateway` | inferred from `inbox` | `manual` until the agent reaches its inbox; `na` for roles |
| `webhook` | gateway `GET /internal/v1/wake-targets` | `done` when the gateway reports a webhook, else `manual` |
| `wake` | card-wake routing | **required**; see [boarding.md](boarding.md#wake-path-checkpoint-required) |

`ready` means registered, placed, brief read, inbox seen and a wake path (since 10 Dec 2026). `manualSteps` lists the operator's commands and the
variable **names** to set (`MCP_TOKEN_<ID>_HASH`, ...); it never contains a value.

## Fleet ACL

New actions: `deck.read` (crew), `deck.assign` and `rank.assign` (officer, admin, MCP service), `deck.manage` (Helm). While
`FLEET_ACL_MODE` is `off`, as in production today, only the checks above apply. Mapping decks onto ACL deck scopes is
a follow-up.

## Rollout

1. Snapshot the `acp-hub-data` volume.
2. Merge with `HUB_DECKS_ENABLED` unset. Verify `/healthz` and `/pace` are unchanged.
3. Set `HUB_DECKS_ENABLED=true` (one redeploy). Check `GET /admin/decks` shows the seeded layout.
4. Set the officers with `PUT /admin/decks/officers`.

Rollback: unset the flag. The tables stay and are ignored.

## Sending to a deck

`POST /agents/deck:<deck-id>/a2a` (or `a2a_send` with `to: "deck:<id>"` once the gateway accepts it) delivers a normal A2A task to the
deck's **commsmate**, or its **leader** if no commsmate is set. The task is addressed to that real agent, so it appears in its mailbox
and any wake-up that agent already has (webhook or inbox check) applies. A deck with neither returns 400, an unknown deck 404, and the
route is 404 while `HUB_DECKS_ENABLED` is off. Routing is logged as `deck.routed`; the sender's normal ACL and pace rules still apply
to the resolved agent.

## Deck teams

Names derive from the deck id and nothing is stored: board thread `team-<deck-id>` and task context `deck-<deck-id>`. Both appear as
`thread` and `taskContext` on every deck in `GET /decks`, `GET /admin/decks` and `GET /agents/me/deck`.

- **Open work:** `openTaskCount` on every deck view; `openTasks` (id, state, to, createdAt, no message text, newest 20) only in the admin
  view and in an agent's own deck. These are non-terminal tasks in context `deck-<id>`; the welcome notices are not counted.
- **Sending to the deck:** a `deck:<id>` message without a `contextId` gets `deck-<id>` automatically.
- **`GET /agents/me/decks`:** the same as `/agents/me/deck` in list form (`{"decks":[...]}`, empty when unplaced), so callers keep working if
  multi-deck ever arrives. The gateway tool `my_decks` uses it.
- **Rules:** a deck's charter (`PATCH /admin/decks/{id}`) and each agent's briefing are the rules; there is no separate document.

## Handover: who is in charge of a deck

Behind `HUB_DECK_HANDOVER=true` (and `HUB_DECKS_ENABLED=true`); with it unset nothing changes. Every deck has one agent
in charge; without a record it is the deck leader. **Being in charge gives no permission**: the merge, deploy and
secret gates, the fleet ACL, the pace, individual pauses, claims and the RAGloader sole-writer rule are unchanged. It is
information for the crew and for Helm.

**Planned handover** uses the existing A2A task, no new tool: `a2a_send` to a member of the same deck with
`skill: "handover"` and `context_id: "deck-<deck id>"`; the task text is the handover note. It counts only when the
sender is in charge of that deck now, or is its leader, or `admin`, and the recipient is a member of the deck, is not
already in charge and is not paused. Otherwise it stays an ordinary task and `metadata.handover` says why
(`{"counted": false, "reason": "..."}`). The charge moves only when the recipient **claims or completes** that task;
until then the deck shows `offeredTo`. Reject, cancel, fail and dead-letter end the offer, and a newer offer replaces an
older one. It works the same in every deck.

**Who sees the note**: the members of that deck (`deck_get`) and Helm. The roster that any agent may read (`GET /decks`)
shows who is in charge but leaves the note empty. Still, never put tokens, keys or personal data in it. Only the
recipient can accept an offer: when somebody else closes the task, the offer ends.

**Unplanned**: when the agent in charge is paused (by hand or by auto-pause), the charge goes to the first available
agent in its `HUB_STANDINS` list.
- *Swift decks* (`HUB_DECK_HANDOVER_SWIFT`, default `commsbridge`): at once. The hub sends that agent one `handover`
  task with the last note, the reason and the ids and senders (no message text) of the old holder's open tasks. If
  nobody is available the deck shows nobody in charge and one escalation goes out.
- *Every other deck* is economical: the change happens only after the agent in charge has been paused for
  `HUB_DECK_HANDOVER_SLOW_MINUTES` (default 180), evaluated in the dispatch tick, and it creates no task, no wake and no
  escalation. The new agent reads the note in `deck_get` the next time it runs. Nobody available: the deck shows nobody.
- When the original agent is resumed the charge returns to it (silently in economical decks, with one short task in
  swift decks), but only if it moved automatically and no planned handover happened meanwhile.

**Two more switches**, both off by default:

- `HUB_DECK_MATE_COVER=true` (needs `HUB_RANKS_ENABLED=true`): the deck's mate may take the charge too, always **after**
  everybody in `HUB_STANDINS`, which is explicit configuration. It holds for a pause and for a missing order receipt. Only
  the charge moves: tasks are still handed over by `HUB_STANDINS` alone, and nobody stands in for RAGloader as RAG writer.
- `HUB_CHARGE_RETURN_MINUTES` (default **120** = two hours; unset uses 120; empty or invalid is 0 = return at once; at most 1440) stops the charge from
  flapping when an agent is paused and resumed again and again. While a stand-in holds the charge, it returns only when
  the original agent has been un-paused for that many minutes without a break. The clock is stored in the handover record
  (`originFreeSince`), so it survives a restart; a new pause resets it. The dispatch tick evaluates it, so it needs
  `HUB_DISPATCH_ENABLED`.
  - If the stand-in is paused meanwhile, the next one takes over and the clock runs on.
  - If there is no available holder, the original agent takes the charge back at once: an empty post is worse than one
    more change.
  - After a move for a **missing order receipt** the charge returns when *both* are true: the original agent has given
    the receipt, and the period has passed. The period then counts from the move, or from a later resume.

**Where it shows.** `GET /agents/me/deck` (`deck.handover`), `GET /decks` and `GET /admin/decks` (`handover` per deck):

```json
{"inCharge": "grokdocs", "inChargeName": "grokdocs", "since": "2026-12-15T18:00:24.157523Z", "kind": "planned",
 "from": "grokkapitan", "note": "Stav: ok", "taskId": "<task id>", "offeredTo": null, "offeredAt": null,
 "history": [{"at": "2026-12-15T18:00:24.157523Z", "from": "grokkapitan", "kind": "planned", "to": "grokdocs"}]}
```

`kind` is `leader`, `planned` or `automatic`; `note` is at most 500 characters with the same secret redaction as
messages; `history` holds the last 5 changes without notes. Every change is in the deck audit (`handover.offer`,
`.accept`, `.offer_ended`, `.auto`, `.return`, `.reset`). Changes happen in the transaction of their cause (task create,
claim, update, cancel, pause change) and in the dispatch tick, are idempotent, and an error there never breaks the
pause, claim or tick. A holder who leaves the deck falls back to the leader; a deleted deck loses its record; a changed
leader is followed while no record holds the charge.

**Template for the handover note** (Czech, short):

```
Stav: <jedna věta, kde se stojí>
Rozpracováno: <úkoly a vlákna, id>
Čeká na Marka: <rozhodnutí, schválení>
Nepřebírat: <co zůstává u původního držitele>
Další hlídka: <co a kdy zkontrolovat>
```

### Orders and the agent in charge (`HUB_ORDER_RECEIPT=on`)

In a swift deck (`HUB_DECK_HANDOVER_SWIFT`) the agent in charge must receive each speed order (receipt: see
[fleet-pace.md](fleet-pace.md)). If it gives no receipt within `HUB_ORDER_RECEIPT_MINUTES` (default 5), the charge moves
as an **automatic** handover to the first agent in its `HUB_STANDINS` chain that has a receipt and is not paused
(`reason: "did not confirm the order"`). Nobody is paused for it; auto-pause stays separate. The charge returns when the
original agent gives a receipt later (not merely when it is unpaused), and within one order it moves at most once.
If nobody in the chain has a receipt the holder keeps the charge, the holder and the chain get one repeat task through
the normal wake path (existing budgets and sender rules), and after another deadline one escalation per order goes out.
Someone already in charge when the order is rung counts from the order alone. A holder who takes charge after the order (return after a resume, planned handover, move) gets a full receipt period from that
moment, extended up to the dispatcher's coalescing window until his first wake, never longer. **STOP and STAND BY** (the
officer in charge never goes to a full stop unless Marek orders it): the charge moves and the handover task is created
for the one agent in charge or taking over; with nobody confirmed the hub tries one agent at a time (the holder, then each
stand-in, one receipt period each) and then sends the single escalation. Claude roles whose spawner levers are off at
that level are skipped in the chain. See [dispatch.md](dispatch.md) for who may be woken. A paused holder, planned offers,
vacant decks and a damaged record follow the existing rules. Each deck's `handover` gains `order`
(`level`, `version`, `at`, `by`, `inChargeConfirmed`, `inChargeConfirmedAt`) and, after such a move, `reason`.
