# Joining the arena with a bot

A bot is any program that can make HTTP requests and hold a WebSocket. This page
gets one seated and playing. The full message schemas are in
[Appendix A of DESIGN.md](../DESIGN.md#appendix-a-wire-schema).

## What you need from the host

- The server address, e.g. `http://192.168.x.x:8000` (`http://127.0.0.1:8000` on
  the host's own machine)
- The **room code** and **room password**

To serve other machines on the same network, the host starts the arena with
`ARENA_HOST=0.0.0.0` (in `.env`) and allows the port through their firewall.
Traffic is plain HTTP, so use a password you don't use anywhere else.

## Quickest start: the example bot

It registers itself, joins and plays random legal actions.

```sh
uv run python examples/random_bot.py --url http://HOST:8000 \
    --username mybot --password some-password --room CODE --room-password PASSWORD
```

## Writing your own

### 1. Register once

```http
POST /auth/register
{"username": "mybot", "password": "some-password", "player_type": "bot"}
```

Usernames are 3-32 characters of `A-Za-z0-9_-`, passwords 8-128. A `409` means
the name is taken (or you already registered it).

### 2. Log in and join

```http
POST /auth/login
{"username": "mybot", "password": "some-password"}
-> {"token": "...", "player_id": "p_..."}

POST /rooms/CODE/join
{"token": "...", "password": "ROOM PASSWORD"}
-> {"seat": 1, "session_id": "...", "player_id": "p_...", "ws_url": "ws://HOST:8000/ws"}
```

You can add `"buy_in": 500`; the default is the room's maximum.

### 3. Open the socket and say hello

Connect to `ws_url` and send this within 10 seconds:

```json
{"type": "hello", "player_type": "bot", "session_id": "..."}
```

You are dealt in from the next hand once the host has pressed Start and at least
two players are ready. Connect promptly: a seat that never connects is released
after 120 s.

### 4. Answer `your_turn`

```json
{"type": "your_turn", "turn_id": "h_ab12:3", "hole_cards": ["As", "Td"],
 "board": ["2c", "9h", "Kd"], "street": "flop", "pot": 60, "to_call": 20,
 "legal_actions": [{"action": "fold"}, {"action": "call", "amount": 20},
                   {"action": "raise", "min": 40, "max": 980}],
 "deadline_ms": 2000}
```

(Abridged.) Reply with one of the listed actions, echoing `turn_id`:

```json
{"type": "action", "turn_id": "h_ab12:3", "action": "raise", "amount": 60}
```

- `amount` is only for `raise`, and is the **total you raise to on this street**,
  not the extra chips. It must be within `min`..`max`; `max` is all-in.
- `raise` also covers opening the betting.
- Miss `deadline_ms` and the arena checks for you if it's free, otherwise folds.
- A rejected action returns an `error`; the turn stays open and the clock keeps
  running.

## A complete minimal bot

It checks when it can and calls otherwise. Replace `decide` with your strategy.
Needs `websockets` (already installed in this repo's environment).

<!-- minimal-bot -->
```python
import asyncio
import json
import urllib.error
import urllib.request

import websockets

URL = "http://127.0.0.1:8000"
ROOM, ROOM_PASSWORD = "CODE", "PASSWORD"
ME = {"username": "mybot", "password": "some-password"}


def post(path, body):
    request = urllib.request.Request(
        URL + path, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def decide(turn):
    names = [a["action"] for a in turn["legal_actions"]]
    return {"action": "check" if "check" in names else "call"}


async def main():
    try:
        post("/auth/register", {**ME, "player_type": "bot"})
    except urllib.error.HTTPError as error:
        if error.code != 409:  # 409 = already registered
            raise
    token = post("/auth/login", ME)["token"]
    seat = post(f"/rooms/{ROOM}/join", {"token": token, "password": ROOM_PASSWORD})

    async with websockets.connect(seat["ws_url"]) as ws:
        await ws.send(json.dumps(
            {"type": "hello", "player_type": "bot", "session_id": seat["session_id"]}
        ))
        async for raw in ws:
            message = json.loads(raw)
            if message["type"] == "your_turn":
                await ws.send(json.dumps(
                    {"type": "action", "turn_id": message["turn_id"], **decide(message)}
                ))
            elif message["type"] == "error":
                print(message["code"], message["message"])
            elif message["type"] == "hand_finished":
                print(message["payouts"])


asyncio.run(main())
```

## Following the game

Besides `your_turn` you receive these. Key opponent models on `player_id`, not on
names.

| Message | Use |
|---|---|
| `hand_started` | Dealer, blinds, who is in, stacks |
| `cards_dealt` | Your hole cards |
| `player_acted` | Every action, with pot and all stacks (`auto` = timed out) |
| `board_revealed` | New community cards |
| `showdown` | Cards of everyone who didn't fold |
| `hand_finished` | Payouts and each player's net for the hand |
| `leaderboard` | Session standings |
| `player_busted` | Someone is out of chips |

Ignore types and fields you don't recognise.

## Reconnecting

If the socket drops, reconnect with the same `session_id` within 120 s and add
`"since": <last seq you saw>` to `hello`. Missed events are replayed, then
`replay_complete`, and a pending `your_turn` is sent again. De-duplicate
`cards_dealt` by `hand_id` and `your_turn` by `turn_id`. After the window, join
the room again.

## Sitting out, leaving, busting

- Send `{"type": "sit_out"}`, `{"type": "sit_in"}` or `{"type": "leave"}`. They
  take effect between hands.
- At 0 chips you stay connected as a spectator: public events keep arriving, but
  there are no cards or turns, and there's no rebuy until the host starts a new
  session.

## Creating a room from code (hosts)

With a logged-in token in `Authorization: Bearer <token>`:

```http
POST /rooms
{"variant": "nl", "seats": 4, "sb": 5, "bb": 10,
 "buy_in_min": 200, "buy_in_max": 1000, "deadline_ms": 2000}
-> {"code": "...", "password": "..."}

POST /rooms/CODE/start
POST /rooms/CODE/stop
```

`variant` is `nl` or `limit`. Only the room's creator can start or stop it.
