"""Settings from the environment (see .env.example)."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8000
    db_path: str = "arena.db"
    secret_key: str = "change-me"
    resume_window_s: float = 120.0
    hand_delay_ms: int = 1500
    token_ttl_s: int = 30 * 24 * 3600

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        return cls(
            host=env.get("ARENA_HOST", cls.host),
            port=int(env.get("ARENA_PORT", cls.port)),
            db_path=env.get("ARENA_DB_PATH", cls.db_path),
            secret_key=env.get("ARENA_SECRET_KEY", cls.secret_key),
            resume_window_s=float(env.get("ARENA_RESUME_WINDOW_S", cls.resume_window_s)),
            hand_delay_ms=int(env.get("ARENA_HAND_DELAY_MS", cls.hand_delay_ms)),
        )
