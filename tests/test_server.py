"""End to end: a real server, real HTTP and real WebSockets."""

import json
import socket
import threading
import time
from itertools import count

import httpx
import pytest
import uvicorn
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from poker_arena.app import create_app
from poker_arena.config import Settings

names = count()


class Server:
    def __init__(self, tmp_path, **overrides):
        settings = Settings(db_path=str(tmp_path / "arena.db"), secret_key="test", hand_delay_ms=20, **overrides)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(create_app(settings), log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, args=([sock],), daemon=True)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.01)
        self.http = httpx.Client(base_url=self.url)

    def stop(self):
        self.http.close()
        self.server.should_exit = True
        self.thread.join(5)

    def user(self, player_type="bot"):
        body = {"username": f"user{next(names)}", "password": "password123"}
        assert self.http.post("/auth/register", json={**body, "player_type": player_type}).status_code == 201
        login = self.http.post("/auth/login", json=body).json()
        return {"Authorization": f"Bearer {login['token']}"}

    def room(self, host, **config):
        body = {"variant": "nl", "sb": 5, "bb": 10, "buy_in_min": 20, "buy_in_max": 1000, **config}
        response = self.http.post("/rooms", json=body, headers=host)
        assert response.status_code == 201, response.text
        return response.json()

    def join(self, user, room, **extra):
        return self.http.post(
            f"/rooms/{room['code']}/join", json={"password": room["password"], **extra}, headers=user
        )


class Client:
    def __init__(self, server, user, room, **join):
        self.user = user
        self.seat = server.join(user, room, **join).json()
        self.log = []
        self.open()

    def open(self, **extra):
        self.ws = connect(self.seat["ws_url"], legacy=True)
        self.send(type="hello", player_type="bot", session_id=self.seat["session_id"], **extra)
        self.welcome = self.recv("welcome")

    def send(self, **message):
        self.ws.send(json.dumps(message))

    def recv(self, kind, **match):
        while True:
            message = json.loads(self.ws.recv(timeout=5))
            self.log.append(message)
            if message["type"] == kind and all(message.get(k) == v for k, v in match.items()):
                return message

    def act(self, turn, action, **extra):
        self.send(type="action", turn_id=turn["turn_id"], action=action, **extra)


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path)
    yield s
    s.stop()


def table(server, n=2, **config):
    host = server.user()
    config.setdefault("deadline_ms", 5000)
    room = server.room(host, **config)
    clients = [Client(server, server.user(), room) for _ in range(n)]
    return host, room, clients


def start(server, host, room):
    assert server.http.post(f"/rooms/{room['code']}/start", headers=host).status_code == 200


def actor(clients):
    """The client that holds the turn, and its your_turn message (heads-up, seat 0 first)."""
    return clients[0], clients[0].recv("your_turn")


def test_rest_validation_and_auth(server):
    user = server.user()
    assert server.http.post("/rooms", json={}).status_code == 401
    bad = {"variant": "nl", "sb": 20, "bb": 10, "buy_in_min": 100, "buy_in_max": 200}
    assert server.http.post("/rooms", json=bad, headers=user).status_code == 422
    room = server.room(user)
    wrong = server.join(user, {**room, "password": "nope"})
    assert wrong.status_code == 403 and wrong.json()["detail"]["code"] == "bad_room_password"
    assert server.join(user, room, buy_in=5).json()["detail"]["code"] == "bad_buy_in"
    assert server.join(user, room).json()["seat"] == 0
    assert server.join(user, room).json()["seat"] == 0  # idempotent
    other = server.user()
    assert server.http.post(f"/rooms/{room['code']}/start", headers=other).status_code == 403
    assert server.http.post("/auth/logout", headers=other).status_code == 204
    assert server.http.get(f"/rooms/{room['code']}", headers=other).status_code == 401
    assert server.http.get("/").status_code == 200
    assert server.http.get("/static/app.js").status_code == 200


def test_hand_flow_privacy_errors_and_history(server):
    host, room, (a, b) = table(server)
    start(server, host, room)
    turn = a.recv("your_turn")
    dealt_b = b.recv("cards_dealt")
    assert len(turn["hole_cards"]) == 2 and turn["to_call"] == 5

    b.act(turn, "call")
    assert b.recv("error")["code"] == "not_your_turn"
    a.act(turn, "check")
    assert a.recv("error")["code"] == "illegal_action"
    a.act(turn, "raise", amount=1)
    assert a.recv("error")["code"] == "bad_amount"
    a.send(type="action", turn_id="nope", action="call")
    assert a.recv("error")["code"] == "stale_turn"
    a.ws.send("[1]")
    assert a.recv("error")["code"] == "bad_json"

    a.act(turn, "fold")
    finished = b.recv("hand_finished")
    assert [p["amount"] for p in finished["payouts"]] == [10]
    standings = b.recv("leaderboard")["standings"]
    assert [row["net"] for row in standings] == [5, -5]

    assert all(m["cards"] == dealt_b["cards"] for m in b.log[:-1] if m["type"] == "cards_dealt"
               and m["hand_id"] == finished["hand_id"])
    public = [m["seq"] for m in b.log if m["type"] not in ("welcome", "cards_dealt", "your_turn", "error")]
    assert public == list(range(public[0], public[0] + len(public)))

    mine = server.http.get(f"/hands/{finished['hand_id']}", headers=b.user).json()
    dealt = [m for m in mine["events"] if m["type"] == "cards_dealt"]
    assert [m["cards"] for m in dealt] == [dealt_b["cards"]]
    assert "seed" not in json.dumps(mine)
    assert server.http.get(f"/hands/{finished['hand_id']}", headers=server.user()).status_code == 404
    listed = server.http.get(f"/rooms/{room['code']}/hands", headers=b.user).json()["hands"]
    assert finished["hand_id"] in [h["hand_id"] for h in listed]


def test_timeout_folds_or_checks(server):
    host, room, (a, b) = table(server, deadline_ms=150)
    start(server, host, room)
    acted = a.recv("player_acted")
    assert acted["action"] == "fold" and acted["auto"]


def test_reconnect_replays_missed_events_and_resends_turn(server):
    host, room, (a, b) = table(server)
    start(server, host, room)
    turn = a.recv("your_turn")
    seen = b.recv("hand_started")["seq"]
    b.ws.close()
    a.act(turn, "call")
    a.recv("player_acted")
    b.open(since=seen)
    done = b.recv("replay_complete")
    assert not done["truncated"]
    replayed = [m for m in b.log if m["type"] == "player_acted"]
    assert replayed and replayed[-1]["seq"] > seen
    assert b.recv("your_turn")["player_id"] == b.seat["player_id"]


def test_new_joiner_cannot_replay_earlier_events(server):
    host, room, (a, b) = table(server, n=2, seats=3)
    start(server, host, room)
    a.act(a.recv("your_turn"), "fold")
    a.recv("leaderboard")
    c = Client(server, server.user(), room)
    joined_at = c.welcome["seq"]
    c.send(type="events_since", since=0)
    c.recv("replay_complete")
    assert all(m["seq"] >= joined_at for m in c.log if m["type"] != "replay_complete")


def test_bust_spectate_and_new_session(server):
    host, room, (a, b) = table(server, buy_in_min=20, buy_in_max=20)
    start(server, host, room)
    for _ in range(60):  # shove every hand until someone busts
        turn = a_turn = None
        clients = {a.seat["player_id"]: a, b.seat["player_id"]: b}
        started = a.recv("hand_started")
        first = next(c for c in clients.values() if c.welcome["seat"] == started["dealer_seat"])
        second = next(c for c in clients.values() if c is not first)
        turn = first.recv("your_turn", hand_id=started["hand_id"])
        raise_spec = next((x for x in turn["legal_actions"] if x["action"] == "raise"), None)
        first.act(turn, "raise", amount=raise_spec["max"]) if raise_spec else first.act(turn, "call")
        a_turn = second.recv("your_turn", hand_id=started["hand_id"])
        second.act(a_turn, "call")
        board = a.recv("leaderboard")["standings"]
        if any(row["busted"] for row in board):
            break
    else:
        pytest.fail("nobody busted")
    busted_id = next(row["player_id"] for row in board if row["busted"])
    loser = clients[busted_id]
    # `a` already read past it while waiting for the leaderboard; `b` may not have.
    notice = next((m for m in loser.log if m["type"] == "player_busted"), None) or loser.recv("player_busted")
    assert notice["player_id"] == busted_id
    again = server.join(loser.user, room).json()
    assert again["seat"] is None  # still only a spectator

    path = f"/rooms/{room['code']}"
    assert server.http.post(f"{path}/stop", headers=host).status_code == 200
    loser.recv("room_status", running=False)
    start(server, host, room)
    loser.recv("room_status", running=True)
    assert server.join(loser.user, room).json()["seat"] is not None


def test_leave_between_hands_keeps_stack_on_return(server):
    host, room, (a, b) = table(server)
    start(server, host, room)
    turn = a.recv("your_turn")
    assert server.http.post(f"/rooms/{room['code']}/leave", headers=a.user).status_code == 204
    a.act(turn, "fold")  # leaving takes effect after the hand
    b.recv("seat_update", change="left")
    back = Client(server, a.user, room)
    mine = next(p for p in back.welcome["players"] if p["player_id"] == back.seat["player_id"])
    assert mine["stack"] == 995  # no rebuy


def test_resume_window_expiry_frees_the_seat(tmp_path):
    server = Server(tmp_path, resume_window_s=0.3)
    try:
        host, room, (a, b) = table(server)
        a.ws.close()
        assert b.recv("seat_update", change="left")["player_id"] == a.seat["player_id"]
        with pytest.raises(ConnectionClosed):
            a.open()  # old session id is dead
    finally:
        server.stop()
