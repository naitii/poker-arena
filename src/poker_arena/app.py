"""FastAPI app: auth + room REST endpoints and the game WebSocket.

Implements ../DESIGN.md. All endpoints are `async def` on purpose: room state is
only ever touched from the event loop thread.
"""

import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import Settings
from .engine.holdem import IllegalAction
from .room import Outbox, Room, RoomError, Session
from .store import Store, hash_password

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
HELLO_TIMEOUT_S = 10
PlayerType = Literal["bot", "human"]


class Register(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_-]{3,32}$")
    password: str = Field(min_length=8, max_length=128)
    player_type: PlayerType


class Login(BaseModel):
    username: str = Field(max_length=32)
    password: str = Field(max_length=128)


class RoomConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    variant: Literal["limit", "nl"]
    seats: int = Field(4, ge=2, le=9)
    sb: int = Field(ge=1, le=1_000_000)
    bb: int = Field(ge=2, le=2_000_000)
    buy_in_min: int = Field(ge=1, le=1_000_000_000)
    buy_in_max: int = Field(ge=1, le=1_000_000_000)
    deadline_ms: int = Field(2000, ge=100, le=120_000)

    @model_validator(mode="after")
    def check_stakes(self):
        if self.sb > self.bb:
            raise ValueError("sb must not exceed bb")
        if self.buy_in_min < 2 * self.bb:
            raise ValueError("buy_in_min must be at least 2 * bb")
        if self.buy_in_max < self.buy_in_min:
            raise ValueError("buy_in_max must be at least buy_in_min")
        return self


class Join(BaseModel):
    token: str | None = None
    password: str = Field(max_length=128)
    buy_in: int | None = None


def fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


class Arena:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = Store(settings.db_path, settings.secret_key)
        self.rooms: dict[str, Room] = {}
        self.sessions: dict[str, tuple[Room, Session]] = {}  # by session_id

    def room(self, code: str) -> Room:
        code = code.upper()
        if code not in self.rooms:
            row = self.store.room(code)
            if row is None:
                raise fail(404, "no_such_room", "room not found")
            self.rooms[code] = Room(code, row["host_id"], json.loads(row["config"]), self.store, self.settings)
        return self.rooms[code]

    def lookup(self, session_id: str) -> tuple[Room, Session] | None:
        found = self.sessions.get(session_id)
        if found:
            room, session = found
            if room.sessions.get(session.player_id) is session and not session.expired:
                return found
        return None

    def close(self) -> None:
        for room in self.rooms.values():
            room.shutdown()
        self.store.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.secret_key == "change-me":
            log.warning("ARENA_SECRET_KEY is the default; set a real one before exposing this server")
        app.state.arena = Arena(settings)
        try:
            yield
        finally:
            app.state.arena.close()

    app = FastAPI(title="poker-arena", lifespan=lifespan)

    @app.exception_handler(RoomError)
    async def room_error(request: Request, exc: RoomError) -> JSONResponse:
        return JSONResponse({"detail": {"code": exc.code, "message": exc.message}}, exc.status)

    def arena_of(request: Request) -> Arena:
        return request.app.state.arena

    def bearer(authorization: str | None) -> str | None:
        scheme, _, token = (authorization or "").partition(" ")
        return token if scheme.lower() == "bearer" and token else None

    def authenticate(arena: Arena, token: str | None):
        user = arena.store.user_by_token(token) if token else None
        if user is None:
            raise fail(401, "unauthorized", "missing, invalid or expired token")
        return user

    async def current_user(request: Request, authorization: str | None = Header(None)):
        return authenticate(arena_of(request), bearer(authorization))

    # ---- auth ------------------------------------------------------------

    @app.post("/auth/register", status_code=201)
    async def register(body: Register, request: Request):
        salt = secrets.token_bytes(16)
        pw_hash = await asyncio.to_thread(hash_password, body.password, salt)
        player_id = arena_of(request).store.create_user(body.username, salt, pw_hash, body.player_type)
        if player_id is None:
            raise fail(409, "username_taken", "that username is taken")
        return {"player_id": player_id, "username": body.username, "player_type": body.player_type}

    @app.post("/auth/login")
    async def login(body: Login, request: Request):
        arena = arena_of(request)
        user = arena.store.user_by_name(body.username)
        # Hash even for unknown names so timing does not reveal which exist.
        pw_hash = await asyncio.to_thread(hash_password, body.password, user["salt"] if user else bytes(16))
        if user is None or not secrets.compare_digest(pw_hash, user["pw_hash"]):
            raise fail(401, "bad_credentials", "wrong username or password")
        token = arena.store.create_token(user["player_id"], settings.token_ttl_s)
        return {"token": token, "player_id": user["player_id"], "player_type": user["player_type"]}

    @app.post("/auth/logout", status_code=204)
    async def logout(request: Request, authorization: str | None = Header(None)):
        if token := bearer(authorization):
            arena_of(request).store.revoke_token(token)

    # ---- rooms -----------------------------------------------------------

    @app.post("/rooms", status_code=201)
    async def create_room(config: RoomConfig, request: Request, user=Depends(current_user)):
        arena = arena_of(request)
        # Letters and digits only: easy to read out, never mistaken for a command-line flag.
        password = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
        salt = secrets.token_bytes(16)
        pw_hash = await asyncio.to_thread(hash_password, password, salt)
        while True:
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
            if arena.store.create_room(code, user["player_id"], salt, pw_hash, config.model_dump()):
                break
        return {"code": code, "password": password, "config": config.model_dump()}

    @app.get("/rooms/{code}")
    async def get_room(code: str, request: Request, user=Depends(current_user)):
        room = arena_of(request).room(code)
        return {
            "code": room.code,
            "config": room.config,
            "running": room.running,
            "seats_taken": sorted(room.seats),
            "is_host": user["player_id"] == room.host_id,
        }

    @app.post("/rooms/{code}/join")
    async def join(code: str, body: Join, request: Request, authorization: str | None = Header(None)):
        arena = arena_of(request)
        user = authenticate(arena, body.token or bearer(authorization))
        room = arena.room(code)
        row = arena.store.room(room.code)
        pw_hash = await asyncio.to_thread(hash_password, body.password, row["salt"])
        if not secrets.compare_digest(pw_hash, row["pw_hash"]):
            raise fail(403, "bad_room_password", "wrong room password")
        session = room.join(user["player_id"], user["username"], user["player_type"], body.buy_in)
        arena.sessions[session.session_id] = (room, session)
        scheme = "wss" if request.url.scheme == "https" else "ws"
        return {
            "seat": session.seat,
            "session_id": session.session_id,
            "player_id": session.player_id,
            "ws_url": f"{scheme}://{request.url.netloc}/ws",
        }

    @app.post("/rooms/{code}/leave", status_code=204)
    async def leave(code: str, request: Request, user=Depends(current_user)):
        room = arena_of(request).room(code)
        if session := room.sessions.get(user["player_id"]):
            room.leave(session)

    def host_room(request: Request, code: str, user) -> Room:
        room = arena_of(request).room(code)
        if user["player_id"] != room.host_id:
            raise fail(403, "not_host", "only the host can do that")
        return room

    @app.post("/rooms/{code}/start")
    async def start(code: str, request: Request, user=Depends(current_user)):
        host_room(request, code, user).start()
        return {"running": True}

    @app.post("/rooms/{code}/stop")
    async def stop(code: str, request: Request, user=Depends(current_user)):
        host_room(request, code, user).stop()
        return {"running": False}

    # ---- hand histories --------------------------------------------------

    @app.get("/rooms/{code}/hands")
    async def room_hands(
        code: str,
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        user=Depends(current_user),
    ):
        arena = arena_of(request)
        room = arena.room(code)
        return {"hands": arena.store.hands_for(room.code, user["player_id"], limit, offset)}

    @app.get("/hands/{hand_id}")
    async def hand_history(hand_id: str, request: Request, user=Depends(current_user)):
        hand = arena_of(request).store.hand_for(hand_id, user["player_id"])
        if hand is None:
            raise fail(404, "no_such_hand", "hand not found")
        return hand

    # ---- websocket -------------------------------------------------------

    @app.websocket("/ws")
    async def game_socket(ws: WebSocket):
        await ws.accept()
        outbox = Outbox()

        async def writer():
            try:
                while (message := await outbox.queue.get()) is not None:
                    await ws.send_json(message)
                await ws.close()
            except (WebSocketDisconnect, RuntimeError, OSError):
                pass  # the peer went away; the reader notices and cleans up

        writing = asyncio.create_task(writer())
        room = session = None
        try:
            hello = await asyncio.wait_for(receive_object(ws, outbox), HELLO_TIMEOUT_S)
            found = None
            if hello is not None:
                found, problem = check_hello(ws.app.state.arena, hello)
                if problem:
                    outbox.send(error(*problem))
            if found:
                room, session = found
                room.connect(session, outbox, hello.get("since"))
                while True:
                    message = await receive_object(ws, outbox)
                    if message is not None and not outbox.closed:
                        handle(room, session, outbox, message)
        except (WebSocketDisconnect, TimeoutError):
            pass
        finally:
            if room:
                room.disconnect(session, outbox)
            outbox.close()
            await writing

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def error(code: str, message: str, turn_id: object = None) -> dict:
    reply = {"type": "error", "code": code, "message": message}
    if isinstance(turn_id, str):
        reply["turn_id"] = turn_id
    return reply


async def receive_object(ws: WebSocket, outbox: Outbox) -> dict | None:
    """Next JSON object from the client; None (after replying) if it was junk."""
    frame = await ws.receive()
    if frame["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(frame.get("code", 1000))
    try:
        message = json.loads(frame.get("text") or "")
    except (ValueError, RecursionError):
        message = None
    if not isinstance(message, dict):
        outbox.send(error("bad_json", "expected a JSON object"))
        return None
    return message


def is_seq(value: object) -> bool:
    return type(value) is int and value >= 0


def check_hello(arena: Arena, hello: dict):
    """Returns ((room, session), None) or (None, (code, message))."""
    session_id = hello.get("session_id")
    if hello.get("type") != "hello" or not isinstance(session_id, str):
        return None, ("bad_request", "first message must be hello with a session_id")
    found = arena.lookup(session_id)
    if found is None:
        return None, ("invalid_session", "unknown or expired session; join the room again")
    if hello.get("player_type") != found[1].player_type:
        return None, ("player_type_mismatch", "player_type differs from the account")
    if hello.get("since") is not None and not is_seq(hello["since"]):
        return None, ("bad_request", "since must be a non-negative integer")
    return found, None


def handle(room: Room, session: Session, outbox: Outbox, message: dict) -> None:
    kind = message.get("type")
    if kind == "action":
        try:
            room.submit(session, message.get("turn_id"), message.get("action"), message.get("amount"))
        except IllegalAction as exc:
            outbox.send(error(exc.code, exc.message, message.get("turn_id")))
    elif kind == "events_since":
        if is_seq(message.get("since")):
            room.replay(session, message["since"])
        else:
            outbox.send(error("bad_request", "since must be a non-negative integer"))
    elif kind in ("sit_out", "sit_in"):
        room.set_sitting_out(session, kind == "sit_out")
    elif kind == "leave":
        room.leave(session)
    else:
        outbox.send(error("unknown_type", "unknown message type"))


app = create_app()
