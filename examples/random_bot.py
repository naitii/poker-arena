"""A minimal arena client that plays random legal actions. A protocol example.

    python examples/random_bot.py --username bot1 --password secret123 \
        --room ABC234 --room-password xyz
"""

import argparse
import asyncio
import json
import random
import urllib.error
import urllib.request

import websockets


def post(base: str, path: str, body: dict) -> dict:
    request = urllib.request.Request(
        base + path, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def choose(legal: list[dict]) -> dict:
    by_name = {a["action"]: a for a in legal}
    passive = "check" if "check" in by_name else "call"
    roll = random.random()
    if "raise" in by_name and roll < 0.2:
        spec = by_name["raise"]
        return {"action": "raise", "amount": random.randint(spec["min"], min(spec["max"], spec["min"] * 3))}
    if passive == "call" and roll > 0.75:
        return {"action": "fold"}
    return {"action": passive}


async def play(args: argparse.Namespace) -> None:
    credentials = {"username": args.username, "password": args.password}
    try:
        post(args.url, "/auth/register", {**credentials, "player_type": "bot"})
    except urllib.error.HTTPError as exc:
        if exc.code != 409:  # already registered
            raise
    token = post(args.url, "/auth/login", credentials)["token"]
    seat = post(args.url, f"/rooms/{args.room}/join", {"token": token, "password": args.room_password})
    async with websockets.connect(seat["ws_url"]) as ws:
        await ws.send(json.dumps({"type": "hello", "player_type": "bot", "session_id": seat["session_id"]}))
        async for raw in ws:
            message = json.loads(raw)
            if message["type"] == "your_turn":
                reply = {"type": "action", "turn_id": message["turn_id"], **choose(message["legal_actions"])}
                await ws.send(json.dumps(reply))
            elif message["type"] == "error":
                print("error:", message["code"], message["message"])
            elif message["type"] == "leaderboard":
                print(", ".join(f"{r['name']} {r['net']:+}" for r in message["standings"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--username", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--room-password", required=True)
    asyncio.run(play(parser.parse_args()))
