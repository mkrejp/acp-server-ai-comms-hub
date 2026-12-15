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
| `GET /admin/decks` | admin | Everything including briefings, officers and the audit tail. |
| `POST /admin/decks` | admin | `{name, charter?}` create. |
| `PATCH /admin/decks/{id}` | admin | Any of `name`, `charter`, `leader`, `commsmate` (`null` clears). |
| `DELETE /admin/decks/{id}` | admin | Members move to the default deck. |
| `PUT /admin/decks/officers` | admin | `{agents: [...]}` registered agents only. |
| `POST /admin/agents` | admin | Now also accepts `deck`, `role`, `context` to register and place in one call. An unknown deck fails before anything is created. |

Moving an agent to a different deck queues one A2A task (`skill: deck-assignment`) to it with the deck, leader,
commsmate, teammates, role and briefing. It is queue-only: no wake-up and no model call. Re-briefing inside the same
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
| `contact` | agent_profile | **required**; summary + chatUrl + contact ids/skills/howto — see [card-wake.md](card-wake.md#waker-relay-and-mate-contact-card-boarding-fields) |

`ready` means registered, placed, brief read, inbox seen, a wake path (since 10 Dec 2026), and a mate contact card
(since 15 Dec 2026). `manualSteps` lists the operator's commands and the
variable **names** to set (`MCP_TOKEN_<ID>_HASH`, ...); it never contains a value.

## Fleet ACL

New actions: `deck.read` (crew), `deck.assign` (officer, admin, MCP service), `deck.manage` (Helm). While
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
