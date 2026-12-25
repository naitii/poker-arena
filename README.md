# poker-arena

Authoritative poker arena server: accounts, rooms, Limit/No-Limit Texas Hold'em
engine, WebSocket game protocol, SQLite persistence, minimal browser UI.

**Read [DESIGN.md](DESIGN.md) first** — it is the source of truth for the
contract that riverbot (in `../riverbot/`) builds against. Wire schemas are in
its Appendix A. **Writing a bot?** Start with [docs/BOTS.md](docs/BOTS.md).

## Run

Needs [uv](https://docs.astral.sh/uv/).

```sh
cp .env.example .env      # then set ARENA_SECRET_KEY
uv run poker-arena        # http://127.0.0.1:8000
```

In the browser: register, create a room, join it, press Start once two or more
players are seated.

To fill seats with random-action bots:

```sh
uv run python examples/random_bot.py --username bot1 --password password123 \
    --room CODE --room-password PASSWORD
```

## Test

```sh
uv run pytest
```

## Layout

| Path | Contents |
|---|---|
| `src/poker_arena/engine/` | Cards, hand evaluation, betting rules, pots (no I/O) |
| `src/poker_arena/room.py` | Seats, hand loop, turn clock, event feed, resume |
| `src/poker_arena/app.py` | REST and WebSocket endpoints |
| `src/poker_arena/store.py` | SQLite |
| `src/poker_arena/static/` | Browser UI |

Run a single server process: live room state is in memory. There is no rate
limiting and no TLS; put a reverse proxy in front before exposing it publicly.
