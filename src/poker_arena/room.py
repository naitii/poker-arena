"""Live room runtime: seats, sessions, the hand loop, turn clock and event feed.

Everything here runs on the server's event loop thread. State changes and the
enqueueing of the resulting messages happen without an intervening await, so
every client sees events in `seq` order.
"""

import asyncio
import logging
import secrets
from collections import deque
from dataclasses import dataclass

from .config import Settings
from .engine.cards import shuffled_deck
from .engine.holdem import Hand, IllegalAction, next_blinds
from .store import Store

log = logging.getLogger(__name__)

BUFFER_LIMIT = 20_000  # replayable events kept per room


class RoomError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class Outbox:
    """Per-connection send queue, so a slow client never stalls the room."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict | None] = asyncio.Queue()
        self.closed = False

    def send(self, message: dict) -> None:
        if self.closed:
            return
        if self.queue.qsize() > 2 * BUFFER_LIMIT:
            self.close()
        else:
            self.queue.put_nowait(message)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(None)


@dataclass(eq=False)
class Session:
    session_id: str
    player_id: str
    name: str
    player_type: str
    join_seq: int
    seat: int | None = None  # None = busted spectator
    outbox: Outbox | None = None
    has_connected: bool = False
    sitting_out: bool = False
    leaving: bool = False  # remove once the current hand is over
    expired: bool = False
    expiry: asyncio.TimerHandle | None = None


@dataclass
class Standing:
    name: str
    buy_in: int
    stack: int
    busted: bool = False


@dataclass
class Turn:
    session_player_id: str
    turn_id: str
    message: dict
    expires_at: float
    reply: asyncio.Future


class Room:
    def __init__(self, code: str, host_id: str, config: dict, store: Store, settings: Settings) -> None:
        self.code = code
        self.host_id = host_id
        self.config = config
        self.store = store
        self.settings = settings
        self.seats: dict[int, Session] = {}
        self.sessions: dict[str, Session] = {}  # by player_id
        self.standings: dict[str, Standing] = {}  # this room session, incl. departed players
        self.seq = 0
        self.buffer: deque[tuple[int, str | None, dict]] = deque(maxlen=BUFFER_LIMIT)
        self.dropped_through = 0  # highest seq no longer replayable
        self.running = False
        self.started_before = False
        self.task: asyncio.Task | None = None
        self.changed = asyncio.Event()
        self.hand: Hand | None = None
        self.hand_id: str | None = None
        self.hand_no = 0
        self.turn: Turn | None = None
        self.prev_bb: int | None = None

    # ---- feed ------------------------------------------------------------

    def emit(self, message: dict) -> dict:
        """Publish a public room event: assigns the next seq."""
        self.seq += 1
        message = {**message, "seq": self.seq}
        self._remember(None, message)
        for session in self.sessions.values():
            if session.outbox:
                session.outbox.send(message)
        if self.hand_id:
            self.store.add_hand_event(self.hand_id, message, None)
        return message

    def emit_private(self, session: Session, message: dict, *, replayable: bool = True) -> dict:
        """Send to one player. Carries the seq of the last public event; consumes none."""
        message = {**message, "seq": self.seq}
        if replayable:
            self._remember(session.player_id, message)
        if session.outbox:
            session.outbox.send(message)
        if self.hand_id:
            self.store.add_hand_event(self.hand_id, message, session.player_id)
        return message

    def _remember(self, recipient: str | None, message: dict) -> None:
        if len(self.buffer) == self.buffer.maxlen:
            self.dropped_through = self.buffer[0][0]
        self.buffer.append((message["seq"], recipient, message))

    def replay(self, session: Session, since: int) -> None:
        floor = max(since, session.join_seq)  # never leak events from before they joined
        for seq, recipient, message in self.buffer:
            public = recipient is None and seq > floor
            private = recipient == session.player_id and seq >= floor
            if public or private:
                session.outbox.send(message)
        session.outbox.send(
            {
                "type": "replay_complete",
                "since": since,
                "latest_seq": self.seq,
                "truncated": floor < self.dropped_through,
            }
        )
        self._resend_turn(session)

    def _resend_turn(self, session: Session) -> None:
        turn = self.turn
        if turn and turn.session_player_id == session.player_id and session.outbox:
            left = max(int((turn.expires_at - asyncio.get_running_loop().time()) * 1000), 0)
            session.outbox.send({**turn.message, "deadline_ms": left})

    # ---- views -----------------------------------------------------------

    def _player_view(self, s: Session) -> dict:
        standing = self.standings.get(s.player_id)
        return {
            "player_id": s.player_id,
            "name": s.name,
            "player_type": s.player_type,
            "seat": s.seat,
            "stack": standing.stack if standing else 0,
            "sitting_out": s.sitting_out,
            "connected": s.outbox is not None,
        }

    def leaderboard(self) -> list[dict]:
        rows = [
            {
                "player_id": pid,
                "name": st.name,
                "net": st.stack - st.buy_in,
                "stack": st.stack,
                "buy_in": st.buy_in,
                "busted": st.busted,
                "seated": pid in self.sessions and self.sessions[pid].seat is not None,
            }
            for pid, st in self.standings.items()
        ]
        return sorted(rows, key=lambda r: (-r["net"], r["name"]))

    def _welcome(self, session: Session) -> dict:
        hand = None
        if self.hand and not self.hand.complete:
            me = self.hand.by_seat.get(session.seat) if session.seat is not None else None
            hand = {
                "hand_id": self.hand_id,
                "dealer_seat": self.hand.button,
                "sb_seat": self.hand.sb_seat,
                "bb_seat": self.hand.bb_seat,
                "street": self.hand.street_name,
                "board": list(self.hand.board),
                "pot": self.hand.pot,
                "stacks": self.hand.snapshot(),
                "to_act": self.hand.to_act,
                "hole_cards": list(me.hole) if me and me.player_id == session.player_id else None,
            }
        return {
            "type": "welcome",
            "room": self.code,
            "config": self.config,
            "player_id": session.player_id,
            "seat": session.seat,
            "is_host": session.player_id == self.host_id,
            "seq": self.seq,
            "running": self.running,
            "players": [self._player_view(s) for s in self.sessions.values()],
            "hand": hand,
            "leaderboard": self.leaderboard(),
        }

    # ---- membership ------------------------------------------------------

    def join(self, player_id: str, name: str, player_type: str, buy_in: int | None) -> Session:
        session = self.sessions.get(player_id)
        standing = self.standings.get(player_id)
        if standing and standing.busted:
            if session:
                return session  # still here as a spectator
            raise RoomError(403, "busted", "you busted out of this session")
        if session and session.seat is not None:
            session.leaving = session.expired = False
            if session.outbox is None:
                self._start_expiry(session)
            return session

        free = [n for n in range(self.config["seats"]) if n not in self.seats]
        if not free:
            raise RoomError(409, "room_full", "no free seat")
        if standing is None:
            low, high = self.config["buy_in_min"], self.config["buy_in_max"]
            amount = high if buy_in is None else buy_in
            if not low <= amount <= high:
                raise RoomError(422, "bad_buy_in", f"buy_in must be in [{low}, {high}]")
            self.standings[player_id] = Standing(name, amount, amount)
        # else: returning player gets their old stack back (no rebuy)

        if session is None:
            session = Session(secrets.token_urlsafe(32), player_id, name, player_type, self.seq)
            self.sessions[player_id] = session
        session.seat = free[0]
        session.sitting_out = session.leaving = session.expired = False
        self.seats[session.seat] = session
        self._emit_seat("joined", session)
        if session.outbox is None:
            self._start_expiry(session)
        self.changed.set()
        return session

    def _emit_seat(self, change: str, session: Session) -> None:
        self.emit({"type": "seat_update", "change": change, **self._player_view(session)})

    def _in_hand(self, session: Session) -> bool:
        return bool(self.hand and any(p.player_id == session.player_id for p in self.hand.players))

    def leave(self, session: Session) -> None:
        if self.sessions.get(session.player_id) is not session:
            return
        if self._in_hand(session):
            session.leaving = True
        else:
            self._remove(session)

    def _remove(self, session: Session) -> None:
        if session.expiry:
            session.expiry.cancel()
        self._emit_seat("left", session)
        if session.seat is not None:
            self.seats.pop(session.seat, None)
        self.sessions.pop(session.player_id, None)
        if session.outbox:
            session.outbox.close()
        self.changed.set()

    def set_sitting_out(self, session: Session, sitting_out: bool) -> None:
        if session.seat is None or session.sitting_out == sitting_out:
            return
        session.sitting_out = sitting_out
        self._emit_seat("sit_out" if sitting_out else "sit_in", session)
        self.changed.set()

    # ---- connections -----------------------------------------------------

    def _start_expiry(self, session: Session) -> None:
        if session.expiry:
            session.expiry.cancel()
        session.expiry = asyncio.get_running_loop().call_later(
            self.settings.resume_window_s, self._expire, session
        )

    def _expire(self, session: Session) -> None:
        if session.outbox is None and self.sessions.get(session.player_id) is session:
            session.expired = True
            self.leave(session)

    def connect(self, session: Session, outbox: Outbox, since: int | None) -> None:
        if session.expiry:
            session.expiry.cancel()
            session.expiry = None
        if session.outbox:
            session.outbox.close()  # newest connection wins
        session.outbox = outbox
        session.has_connected = True
        outbox.send(self._welcome(session))
        if since is None:
            self._resend_turn(session)
        else:
            self.replay(session, since)
        self.changed.set()

    def disconnect(self, session: Session, outbox: Outbox) -> None:
        if session.outbox is not outbox:
            return
        session.outbox = None
        if self.sessions.get(session.player_id) is session:
            self._start_expiry(session)

    # ---- actions ---------------------------------------------------------

    def submit(self, session: Session, turn_id: object, action: object, amount: object) -> None:
        turn = self.turn
        if not turn or turn.session_player_id != session.player_id:
            raise IllegalAction("not_your_turn", "you have no pending turn")
        if turn_id != turn.turn_id or turn.reply.done():
            raise IllegalAction("stale_turn", "that turn_id is not the pending one")
        if not isinstance(action, str):
            raise IllegalAction("bad_request", "action must be a string")
        self.hand.validate(action, amount)
        turn.reply.set_result((action, amount if action == "raise" else None))

    # ---- host controls ---------------------------------------------------

    def start(self) -> None:
        if self.running or (self.task and not self.task.done()):
            raise RoomError(409, "already_running", "the room is running or still finishing a hand")
        if self.started_before:
            self._new_session()
        self.running = self.started_before = True
        self.emit({"type": "room_status", "running": True})
        self.task = asyncio.create_task(self._run())

    def stop(self) -> None:
        if not self.running:
            raise RoomError(409, "not_running", "the room is not running")
        self.running = False
        self.changed.set()

    def _new_session(self) -> None:
        """Stacks back to buy-in, busts and departed players forgotten."""
        self.standings = {
            s.player_id: Standing(s.name, self.standings[s.player_id].buy_in, self.standings[s.player_id].buy_in)
            for s in self.seats.values()
        }
        self.buffer.clear()
        self.dropped_through = self.seq
        self.prev_bb = None

    def shutdown(self) -> None:
        if self.task:
            self.task.cancel()
        for session in self.sessions.values():
            if session.expiry:
                session.expiry.cancel()
            if session.outbox:
                session.outbox.close()

    # ---- hand loop -------------------------------------------------------

    def _ready(self) -> list[Session]:
        return [
            s
            for _, s in sorted(self.seats.items())
            if s.has_connected and not s.sitting_out and not s.leaving and self.standings[s.player_id].stack > 0
        ]

    async def _run(self) -> None:
        try:
            while self.running:
                self.changed.clear()
                ready = self._ready()
                if len(ready) < 2:
                    await self.changed.wait()
                    continue
                await self._play_hand(ready)
                await self._pause()
        except Exception:
            log.exception("room %s: hand loop failed", self.code)
            self.hand = self.hand_id = self.turn = None
        finally:
            self.running = False
        self.emit({"type": "room_status", "running": False})

    async def _pause(self) -> None:
        loop = asyncio.get_running_loop()
        until = loop.time() + self.settings.hand_delay_ms / 1000
        while self.running and (left := until - loop.time()) > 0:
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), left)
            except TimeoutError:
                return

    async def _play_hand(self, ready: list[Session]) -> None:
        by_seat = {s.seat: s for s in ready}
        button, sb_seat, bb_seat = next_blinds(list(by_seat), self.prev_bb)
        self.prev_bb = bb_seat
        seed = secrets.token_bytes(32)  # logged server-side only
        self.hand_no += 1
        hand = Hand(
            variant=self.config["variant"],
            sb=self.config["sb"],
            bb=self.config["bb"],
            players=[(s.seat, s.player_id, self.standings[s.player_id].stack) for s in ready],
            button=button,
            sb_seat=sb_seat,
            bb_seat=bb_seat,
            deck=shuffled_deck(seed),
        )
        hand_id = "h_" + secrets.token_hex(12)
        self.store.create_hand(hand_id, self.code, self.hand_no, seed.hex(), [s.player_id for s in ready])
        self.hand, self.hand_id = hand, hand_id

        started, *events = hand.start()
        started["hand_no"] = self.hand_no
        started["players"] = [{"player_id": s.player_id, "seat": s.seat, "name": s.name} for s in ready]
        self._publish([started])
        for s in ready:
            self.emit_private(s, {"type": "cards_dealt", "hand_id": hand_id, "cards": hand.by_seat[s.seat].hole})
        self._publish(events)

        turn_no = 0
        while not hand.complete:
            turn_no += 1
            await self._take_turn(by_seat[hand.to_act], f"{hand_id}:{turn_no}")

        self._settle_room(hand, ready)

    def _publish(self, events: list[dict]) -> None:
        for event in events:
            self.emit({**event, "hand_id": self.hand_id})

    async def _take_turn(self, session: Session, turn_id: str) -> None:
        hand = self.hand
        player = hand.by_seat[hand.to_act]
        loop = asyncio.get_running_loop()
        deadline_ms = self.config["deadline_ms"]
        reply = loop.create_future()
        message = self.emit_private(
            session,
            {
                "type": "your_turn",
                "hand_id": self.hand_id,
                "turn_id": turn_id,
                "player_id": session.player_id,
                "seat": player.seat,
                "street": hand.street_name,
                "hole_cards": list(player.hole),
                "board": list(hand.board),
                "pot": hand.pot,
                "to_call": hand.to_call(player),
                "legal_actions": hand.legal_actions(),
                "deadline_ms": deadline_ms,
                "stacks": hand.snapshot(),
            },
            replayable=False,  # only the pending turn is ever re-sent
        )
        self.turn = Turn(session.player_id, turn_id, message, loop.time() + deadline_ms / 1000, reply)
        try:
            await asyncio.wait({reply}, timeout=deadline_ms / 1000)
        finally:
            self.turn = None
        if reply.done():
            events = hand.act(*reply.result())
        else:
            free = any(a["action"] == "check" for a in hand.legal_actions())
            events = hand.act("check" if free else "fold", auto=True)
        self._publish(events)

    def _settle_room(self, hand: Hand, ready: list[Session]) -> None:
        busted = []
        for s in ready:
            standing = self.standings[s.player_id]
            standing.stack = hand.by_seat[s.seat].stack
            if standing.stack == 0:
                standing.busted = True
                busted.append(s)
        self.store.finish_hand(self.hand_id)
        self.hand = None
        for s in busted:
            seat = s.seat
            self.seats.pop(seat)
            s.seat = None
            s.sitting_out = False
            self.emit({"type": "player_busted", "player_id": s.player_id, "seat": seat, "hand_id": self.hand_id})
        self.hand_id = None
        for s in list(self.sessions.values()):
            if s.leaving:
                self._remove(s)
        self.emit({"type": "leaderboard", "standings": self.leaderboard()})
