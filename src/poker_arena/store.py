"""SQLite store: users (player_id, player_type), tokens, rooms, hand event logs.

Synchronous and single-connection; used only from the server's event loop thread.
"""

import hashlib
import hmac
import json
import secrets
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    player_id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    salt BLOB NOT NULL,
    pw_hash BLOB NOT NULL,
    player_type TEXT NOT NULL CHECK (player_type IN ('bot', 'human')),
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    player_id TEXT NOT NULL REFERENCES users(player_id),
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rooms (
    code TEXT PRIMARY KEY,
    host_id TEXT NOT NULL REFERENCES users(player_id),
    salt BLOB NOT NULL,
    pw_hash BLOB NOT NULL,
    config TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS hands (
    hand_id TEXT PRIMARY KEY,
    room_code TEXT NOT NULL REFERENCES rooms(code),
    hand_no INTEGER NOT NULL,
    seed TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS hand_participants (
    hand_id TEXT NOT NULL REFERENCES hands(hand_id),
    player_id TEXT NOT NULL REFERENCES users(player_id),
    PRIMARY KEY (hand_id, player_id)
);
CREATE TABLE IF NOT EXISTS hand_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hand_id TEXT NOT NULL REFERENCES hands(hand_id),
    seq INTEGER NOT NULL,
    recipient TEXT,  -- NULL = public
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS hand_events_hand ON hand_events(hand_id);
"""


def hash_password(password: str, salt: bytes) -> bytes:
    """Deliberately slow; call it off the event loop."""
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


class Store:
    def __init__(self, path: str, secret_key: str) -> None:
        self._key = secret_key.encode()
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def _one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.db.execute(sql, args).fetchone()

    # ---- users and tokens ------------------------------------------------

    def create_user(self, username: str, salt: bytes, pw_hash: bytes, player_type: str) -> str | None:
        """Returns the new player_id, or None if the username is taken."""
        player_id = "p_" + secrets.token_hex(8)
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO users VALUES (?, ?, ?, ?, ?, ?)",
                    (player_id, username, salt, pw_hash, player_type, time.time()),
                )
        except sqlite3.IntegrityError:
            return None
        return player_id

    def user_by_name(self, username: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM users WHERE username = ?", username)

    def _token_hash(self, token: str) -> str:
        return hmac.new(self._key, token.encode(), hashlib.sha256).hexdigest()

    def create_token(self, player_id: str, ttl_s: int) -> str:
        token = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("DELETE FROM tokens WHERE expires_at < ?", (time.time(),))
            self.db.execute(
                "INSERT INTO tokens VALUES (?, ?, ?)",
                (self._token_hash(token), player_id, time.time() + ttl_s),
            )
        return token

    def user_by_token(self, token: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT users.* FROM tokens JOIN users USING (player_id)"
            " WHERE token_hash = ? AND expires_at >= ?",
            self._token_hash(token),
            time.time(),
        )

    def revoke_token(self, token: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM tokens WHERE token_hash = ?", (self._token_hash(token),))

    # ---- rooms -----------------------------------------------------------

    def create_room(self, code: str, host_id: str, salt: bytes, pw_hash: bytes, config: dict) -> bool:
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO rooms VALUES (?, ?, ?, ?, ?, ?)",
                    (code, host_id, salt, pw_hash, json.dumps(config), time.time()),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def room(self, code: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM rooms WHERE code = ?", code)

    # ---- hands -----------------------------------------------------------

    def create_hand(self, hand_id: str, code: str, hand_no: int, seed: str, player_ids: list[str]) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO hands VALUES (?, ?, ?, ?, ?, NULL)",
                (hand_id, code, hand_no, seed, time.time()),
            )
            self.db.executemany(
                "INSERT INTO hand_participants VALUES (?, ?)", [(hand_id, p) for p in player_ids]
            )

    def add_hand_event(self, hand_id: str, message: dict, recipient: str | None) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO hand_events (hand_id, seq, recipient, payload) VALUES (?, ?, ?, ?)",
                (hand_id, message["seq"], recipient, json.dumps(message)),
            )

    def finish_hand(self, hand_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE hands SET finished_at = ? WHERE hand_id = ?", (time.time(), hand_id))

    def hands_for(self, code: str, player_id: str, limit: int, offset: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT h.hand_id, h.hand_no, h.started_at, h.finished_at FROM hands h"
            " JOIN hand_participants p ON p.hand_id = h.hand_id AND p.player_id = ?"
            " WHERE h.room_code = ? ORDER BY h.started_at DESC, h.rowid DESC LIMIT ? OFFSET ?",
            (player_id, code, limit, offset),
        )
        return [dict(r) for r in rows]

    def hand_for(self, hand_id: str, player_id: str) -> dict | None:
        """A hand's log as seen by `player_id`; None unless they took part."""
        hand = self._one(
            "SELECT h.hand_id, h.room_code, h.hand_no, h.started_at, h.finished_at FROM hands h"
            " JOIN hand_participants p ON p.hand_id = h.hand_id AND p.player_id = ?"
            " WHERE h.hand_id = ?",
            player_id,
            hand_id,
        )
        if hand is None:
            return None
        rows = self.db.execute(
            "SELECT payload FROM hand_events WHERE hand_id = ?"
            " AND (recipient IS NULL OR recipient = ?) ORDER BY id",
            (hand_id, player_id),
        )
        return {**dict(hand), "events": [json.loads(r["payload"]) for r in rows]}
