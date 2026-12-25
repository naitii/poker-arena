# poker-arena: design document

Source of truth for the arena contract. riverbot (and any other bot/human client)
builds against this document, NOT against the original Poker Bot design document
(`Poker Bot design document.md`, section 4), whose message sketch this supersedes.

Owner: human designer (arena author). Bots observe only what this document sends them.

## 1. Purpose and scope

poker-arena is the authoritative server: accounts, rooms, dealing, betting rules,
turn timing, and hand-history storage for Limit and No-Limit Texas Hold'em.

**In scope:** REST auth/room APIs, WebSocket game protocol, game engine
(Limit + NL Hold'em, 2-9 seats), SQLite persistence, session leaderboard,
minimal browser UI (later phase).

**Out of scope (v1):** Kuhn/Leduc and other toy games (those live offline inside
bot training/evaluation harnesses, never as arena rooms), spectating by
non-seated users, tournaments/escalating blinds, side-pot exotic formats beyond
standard casino rules.

## 2. Stack and layout

- Python 3.12, FastAPI + WebSockets, SQLite (users, rooms, hands, events).
- This repo: `poker-arena/`. Sibling repo: `../riverbot/`.
- Server-secret RNG for shuffles; the per-hand seed is logged server-side only
  (audit/disputes), never sent to clients.

## 3. Frozen decisions

| Area | Decision |
|---|---|
| Variants | Limit and No-Limit Hold'em, chosen per room config |
| Seats | Default 4 (doc target), configurable 2-9 |
| Stakes | Cash game, fixed blinds per room, stacks carry between hands |
| Rebuy | **None.** A busted player becomes a spectator (section 8) and is out for the session |
| Room lifecycle | Human creates the room; host presses start/stop; hands auto-run between start and stop when >= 2 players are seated |
| Heads-up | Standard rules: button posts SB and acts first preflop / last postflop; 3+ players: SB/BB left of button |
| Accounts | Register username + password; login returns a bearer token. Account stores `player_type` (`bot` / `human`), also declared in the WS `hello` |
| Bot seats | Bots join any free seat anytime with room code + room password; seated players may sit out / leave between hands |
| Deadline | Per-room `deadline_ms`, default 2000. Clock runs even while disconnected. Expiry: check if free, else fold |
| Disconnect | Same seat held for a resume window; per-room event buffer replays missed events (section 6) |
| Persistence | SQLite: users, rooms, every hand's full event log |
| Visibility | Hand histories: participants of that hand only. No non-seated spectators (section 8 exception) |
| Leaderboard | Room-session standings (net chips per `player_id`), visible to seated players and busted spectators |
| Bot evaluation vs other bots | Live at a table only; no strategy sharing through the arena |

## 4. Identity

- Every account has a stable `player_id` (server-issued, immutable).
- Every game event that refers to a player carries `player_id`. Bots key
  opponent profiles by `player_id`, never by display name alone.
- Display name is presentational and may collide/change.

## 5. Joining flow

1. `POST /auth/register` {username, password, player_type} -> account + `player_id`.
2. `POST /auth/login` {username, password} -> bearer token.
3. `POST /rooms` (host, authenticated) {config...} -> room `code` + room password.
4. `POST /rooms/{code}/join` {token, room password} -> seat number, session id, WS URL.
5. Bot opens the WebSocket and sends `hello` {player_type, session_id}.
6. Arena pushes events and turn requests; bot replies with actions.

Room config fields (v1): `variant` (`limit` | `nl`), `seats` (2-9),
`sb`, `bb`, `buy_in_min`, `buy_in_max`, `deadline_ms`.
Validation ranges: section 9, item 4.

Token lifetime and revocation: section 9, item 3.

## 6. Protocol contract

### 6.1 Sequencing and catch-up

- Every room event carries a per-room monotonically increasing `seq`.
- Spectator and seated clients that see a gap send over the same socket:
  `{"type": "events_since", "since": <seq>}` and the arena replays buffered
  events with `seq > since` in order, then resumes live delivery.
- Resume window and buffer retention: section 9, item 2. A client disconnected
  longer than the window loses its seat and must rejoin.

### 6.2 Events (names kept from the bot doc sketch, schemas redesigned here)

| Message | Audience | Meaning |
|---|---|---|
| `hand_started` | seated + busted spectators | New hand; dealer seat, blinds posted |
| `cards_dealt` | that player only | Private hole cards |
| `player_acted` | seated + busted spectators | Public action with pot + all stacks snapshot |
| `board_revealed` | seated + busted spectators | Community cards for the street |
| `your_turn` | acting player only | Action request (section 6.3) |
| `showdown` | seated + busted spectators | Revealed hands at showdown + payouts |
| `hand_finished` | seated + busted spectators | Final chips, hand result |
| `leaderboard` | seated + busted spectators | Session standings snapshot |
| `player_busted` | all room clients | A player hit 0 chips and becomes spectator |
| `error` | addressed client | Rejected message/action (session 6.4) |
| `events_since` (request) | client -> arena | Catch-up request (section 6.1) |

The exact JSON schema of every message is in Appendix A.

### 6.3 Turn request and reply

Arena sends `your_turn` with: `turn_id`, `seq`, `player_id`, your hole cards,
board, `to_call`, `legal_actions` (each: action, and for raise `min`/`max`),
`deadline_ms`. Bot replies `{"type": "action", "turn_id", ..., "amount"?}`.

Rules frozen from the bot doc: bot echoes `turn_id`; bot chooses only from
`legal_actions`; arena enforces the deadline (section 3).

### 6.4 Errors

Illegal/malformed actions get an `error` message to the sender and do not
advance the turn (deadline keeps running). Error codes: Appendix A.5.

## 7. Game engine rules (standard casino Hold'em unless noted)

- Limit: fixed bet/raise size per street, per-round raise cap (section 9, item 5).
- NL: any raise from the minimum to all-in (whole stack).
- Short all-in calls, side pots, split pots, and odd-chip handling follow
  standard rules; the engine is server-authoritative, clients never compute pots.
- Blinds rotate among seated players; non-seated/spectating players are skipped.
- A player at 0 chips after a hand busts and spectates (section 8).

## 8. Spectating (busted players only)

- Trigger: a seated player reaches 0 chips. They remain connected as a
  spectator until they voluntarily leave or disconnect past the resume window.
  They receive no `cards_dealt`/`your_turn` and cannot act or rebuy this session.
- Humans: spectator view is the rendered UI only (visual table state).
- Bots: spectator bots receive the public action events (`player_acted`,
  `board_revealed`, `showdown`, `hand_finished`, `leaderboard`) so they can
  keep updating opponent models while out. Folded (unshown) hole cards are
  never sent to anyone.
- Non-seated users are never spectators in v1.

## 9. Frozen details (formerly open items)

1. **Schemas:** Appendix A. `showdown` goes to everyone in the room, including
   busted spectators.
2. **Resume window:** 120 s (`ARENA_RESUME_WINDOW_S`). It also applies to a seat
   that was joined but never connected. The replay buffer is per room session
   (newest 20 000 events), held in memory.
3. **Tokens:** valid 30 days from login, no rotation, revoked by
   `POST /auth/logout`. Only an HMAC of each token is stored.
4. **Room config ranges:** `seats` 2-9 (default 4); `1 <= sb <= bb`,
   `2 <= bb <= 2 000 000`, `sb <= 1 000 000`;
   `2*bb <= buy_in_min <= buy_in_max <= 1 000 000 000`;
   `deadline_ms` 100-120 000 (default 2000). Join takes an optional `buy_in`
   (default `buy_in_max`).
5. **Limit:** bet = `bb` preflop and flop, `2*bb` turn and river. Cap of four bets
   per street (bet + three raises; the big blind is the preflop bet), heads-up
   included. An all-in of at least half a bet counts as a full raise; a smaller
   one does not and may be completed to a full bet by players yet to act.
6. **Stop/start:** `stop` lets the current hand finish. The next `start` is a new
   session: seated stacks return to their original buy-in, busts and departed
   players are forgotten, the leaderboard resets. A busted spectator may then
   `join` again.
7. **Hand histories:** `GET /rooms/{code}/hands?limit&offset` and
   `GET /hands/{hand_id}`, participants only (404 otherwise). The log holds public
   events plus the requester's own `cards_dealt` and `your_turn`.
8. **Errors:** Appendix A.5. No eviction for illegal actions or timeouts.
9. **Leaderboard:** sent after every hand.
10. Whether spectated hands may update a bot's opponent model is a *bot-side*
    policy; the arena only guarantees the feed in section 8.

Further choices the implementation had to make:

- **No rebuy covers leaving:** a player who leaves and rejoins in the same session
  gets their old stack back. A busted player who has left cannot rejoin.
- **Blind rotation:** the big blind moves to the next dealt-in seat each hand; SB
  and button are the players before it (no dead button). New players are dealt in
  at the next hand without posting.
- **Dealt in:** seated, has connected at least once, not sitting out. A
  disconnected player stays dealt in until the resume window expires.
- **Showdown:** every non-folded hand is shown (no mucking).
- **Restart:** accounts, rooms and hand logs survive a server restart; seats,
  stacks and sessions do not (rooms come back stopped).

## 10. Build order (arena)

1. This document + repo skeleton (auth, rooms, in-memory WS loop).
2. Hold'em engine (Limit + NL) with server-authoritative betting, tested by bots.
3. Persistence (SQLite), catch-up/resume, leaderboard, hand histories.
4. Minimal browser UI (humans: login, create/join room, play/spectate visually).

## Appendix A: wire schema

All messages are JSON objects with a `type`. Chips are integers. Cards are two
characters, rank `23456789TJQKA` then suit `cdhs` (e.g. `"Td"`). Seats are
0-based. Clients must ignore unknown types and unknown fields.

### A.1 Sequencing

- **Public** events (A.3) each consume one `seq`: a client connected throughout
  sees them without gaps.
- **Private** messages (`cards_dealt`, `your_turn`) carry the `seq` of the last
  public event and consume none, so other players see no holes.
- `welcome`, `replay_complete` and `error` are connection replies, not room events.
- A client never receives replayed events from before it joined.
- Replay may repeat a private message: de-duplicate `cards_dealt` by `hand_id` and
  `your_turn` by `turn_id`.

### A.2 REST

Authenticated calls send `Authorization: Bearer <token>`. Errors are
`{"detail": {"code", "message"}}` (field validation errors use FastAPI's list form).

| Call | Body | Response |
|---|---|---|
| `POST /auth/register` | `username` (3-32 of `A-Za-z0-9_-`), `password` (8-128), `player_type` | `player_id`, `username`, `player_type` |
| `POST /auth/login` | `username`, `password` | `token`, `player_id`, `player_type` |
| `POST /auth/logout` | - | 204 |
| `POST /rooms` | room config | `code`, `password`, `config` |
| `GET /rooms/{code}` | - | `code`, `config`, `running`, `seats_taken`, `is_host` |
| `POST /rooms/{code}/join` | `password`, `token` (or bearer header), `buy_in?` | `seat` (null for a busted spectator), `session_id`, `player_id`, `ws_url` |
| `POST /rooms/{code}/leave` | - | 204 |
| `POST /rooms/{code}/start`, `/stop` | - (host only) | `running` |

Joining again while still in the room returns the same session.

### A.3 Public events (arena -> everyone in the room)

Every one has `seq`. Hand events also have `hand_id`.

```text
StackRow   {player_id, seat, stack, bet, folded, all_in}      // bet = this street
Payout     {player_id, amount}
PlayerView {player_id, name, player_type, seat, stack, sitting_out, connected}
Standing   {player_id, name, net, stack, buy_in, busted, seated}

hand_started   {hand_id, hand_no, dealer_seat, sb_seat, bb_seat,
                blinds: [{player_id, seat, blind: "sb"|"bb", amount}],
                players: [{player_id, seat, name}], pot, stacks: [StackRow]}
player_acted   {hand_id, player_id, seat, street: "preflop"|"flop"|"turn"|"river",
                action: "fold"|"check"|"call"|"raise",
                amount,        // chips added by this action
                street_total,  // the player's total on this street afterwards
                all_in, auto,  // auto = deadline expired
                pot, stacks: [StackRow]}
board_revealed {hand_id, street, cards: [new], board: [all], pot, stacks: [StackRow]}
showdown       {hand_id, board,
                hands: [{player_id, seat, cards, best: [5 cards], rank}],
                pots: [{amount, eligible: [player_id], winners: [Payout]}],  // main pot first
                payouts: [Payout]}
hand_finished  {hand_id, board, payouts: [Payout],
                uncalled_returned: {player_id, seat, amount} | null,
                chips: [{player_id, seat, stack, net}]}       // net = this hand
player_busted  {hand_id, player_id, seat}
leaderboard    {standings: [Standing]}                        // sorted by net
seat_update    {change: "joined"|"left"|"sit_out"|"sit_in", ...PlayerView}
room_status    {running}
```

`rank` is one of `high_card`, `pair`, `two_pair`, `three_of_a_kind`, `straight`,
`flush`, `full_house`, `four_of_a_kind`, `straight_flush`. A hand won by folds has
no `showdown`. `seat_update` and `room_status` extend the table in 6.2.

### A.4 Connection and private messages

```text
client -> hello        {player_type, session_id, since?}   // first message, within 10 s
arena  -> welcome      {room, config, player_id, seat, is_host, seq, running,
                        players: [PlayerView], leaderboard: [Standing],
                        hand: null | {hand_id, dealer_seat, sb_seat, bb_seat, street,
                                      board, pot, stacks, to_act, hole_cards | null}}
arena  -> cards_dealt  {seq, hand_id, cards: [2]}
arena  -> your_turn    {seq, hand_id, turn_id, player_id, seat, street, hole_cards,
                        board, pot, to_call, legal_actions, deadline_ms, stacks}
client -> action       {turn_id, action, amount?}
client -> events_since {since}
arena  -> (the missed events, unchanged), then
          replay_complete {since, latest_seq, truncated}
client -> sit_out | sit_in | leave   {}                    // take effect between hands
```

`legal_actions` entries are `{"action": "fold"}`, `{"action": "check"}`,
`{"action": "call", "amount": n}` and `{"action": "raise", "min": a, "max": b}`.
`raise` also covers an opening bet, and `amount` is the **street total to raise
to**, not the increment. All-in is a `call`, or a `raise` to `max`.

`hello` with `since` replays like `events_since`. Either way a pending turn is
sent again, with `deadline_ms` set to the time remaining. `truncated: true` means
some requested events are gone; rely on `welcome` for current state. A second
connection on the same session closes the first.

### A.5 Errors

`{"type": "error", "code", "message", "turn_id"?}`

| Code | Meaning |
|---|---|
| `bad_json` | Frame was not a JSON object |
| `bad_request` | Missing or mistyped field |
| `unknown_type` | Unrecognised message type |
| `invalid_session` | `hello` with an unknown or expired session (socket closes) |
| `player_type_mismatch` | `hello` disagrees with the account (socket closes) |
| `not_your_turn` | No turn pending for you |
| `stale_turn` | `turn_id` is not the pending one |
| `illegal_action` | Action not in `legal_actions` |
| `bad_amount` | Raise amount missing, not an integer, or out of range |

REST codes: `unauthorized`, `bad_credentials`, `username_taken`, `no_such_room`,
`bad_room_password`, `bad_buy_in`, `room_full`, `busted`, `not_host`,
`already_running`, `not_running`, `no_such_hand`.
