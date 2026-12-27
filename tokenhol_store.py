"""Persistent user and device ownership for the optional shared notifier."""

import hashlib
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

PAIRING_TTL = 600
REPLAY_TTL = 900
RATE_LIMIT = 10
SCHEMA_VERSION = 2


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class Store:
    """Use short SQLite transactions; never persist raw pairing or device secrets."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise sqlite3.DatabaseError("Unsupported notification schema version")
            if version == 0:
                self._migrate_v1(db)
            if version < 2:
                db.execute(
                    "ALTER TABLE devices ADD COLUMN limits_enabled INTEGER NOT NULL DEFAULT 0 "
                    "CHECK(limits_enabled IN (0, 1))"
                )
                db.execute(
                    "CREATE UNIQUE INDEX one_limit_source ON devices(user_id) "
                    "WHERE limits_enabled = 1"
                )
                db.execute("PRAGMA user_version = 2")

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA busy_timeout = 3000")
            with db:
                yield db

    @staticmethod
    def _migrate_v1(db: sqlite3.Connection) -> None:
        statements = (
            """CREATE TABLE users (
                id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL UNIQUE,
                enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)))""",
            """CREATE TABLE devices (
                id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                label TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
                revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0, 1)))""",
            """CREATE TABLE pairing_codes (
                code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
                expires INTEGER NOT NULL)""",
            """CREATE TABLE multi_events (
                device_id TEXT NOT NULL REFERENCES devices(id), id TEXT NOT NULL,
                received INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'reserved'
                CHECK(status IN ('reserved', 'sent', 'failed')),
                PRIMARY KEY(device_id, id))""",
            "CREATE INDEX devices_user ON devices(user_id)",
            "CREATE INDEX multi_events_received ON multi_events(received)",
            """CREATE TABLE telegram_polling (
                id INTEGER PRIMARY KEY CHECK(id = 1), offset INTEGER NOT NULL DEFAULT 0)""",
            "INSERT INTO telegram_polling(id, offset) VALUES (1, 0)",
        )
        for statement in statements:
            db.execute(statement)

    def ensure_user(self, user_id: int, chat_id: int) -> None:
        """Bind only a private Telegram chat to its own Telegram user."""
        if user_id <= 0 or chat_id != user_id:
            raise ValueError("A private Telegram chat is required")
        with self._connect() as db:
            db.execute(
                "INSERT INTO users(id, chat_id) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET chat_id = excluded.chat_id",
                (user_id, chat_id),
            )

    def create_pairing(self, user_id: int, now: int) -> str:
        code = secrets.token_urlsafe(24)
        with self._connect() as db:
            db.execute("DELETE FROM pairing_codes WHERE expires <= ?", (now,))
            db.execute(
                "INSERT INTO pairing_codes VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET code_hash = excluded.code_hash, "
                "expires = excluded.expires",
                (_digest(code), user_id, now + PAIRING_TTL),
            )
        return code

    def pair(self, code: str, label: str, now: int) -> dict | None:
        if not isinstance(code, str) or not code or len(code) > 128:
            return None
        if not isinstance(label, str) or not label.strip() or len(label) > 80:
            raise ValueError("Device label must contain 1 to 80 characters")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM pairing_codes WHERE expires <= ?", (now,))
            row = db.execute(
                "SELECT p.user_id FROM pairing_codes p JOIN users u ON u.id = p.user_id "
                "WHERE p.code_hash = ? AND u.enabled = 1", (_digest(code),),
            ).fetchone()
            if row is None:
                return None
            device_id, token = str(uuid4()), secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO devices(id, user_id, label, token_hash) VALUES (?, ?, ?, ?)",
                (device_id, row["user_id"], label.strip(), _digest(token)),
            )
            db.execute("DELETE FROM pairing_codes WHERE code_hash = ?", (_digest(code),))
            return {"device_id": device_id, "token": token}

    def authenticate(self, token: str) -> dict | None:
        if not isinstance(token, str) or not token or len(token) > 128:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT d.id AS device_id, d.user_id, u.chat_id "
                "FROM devices d JOIN users u ON u.id = d.user_id "
                "WHERE d.token_hash = ? AND d.revoked = 0 AND u.enabled = 1",
                (_digest(token),),
            ).fetchone()
            return dict(row) if row else None

    def list_devices(self, user_id: int) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id, label FROM devices WHERE user_id = ? AND revoked = 0 ORDER BY rowid",
                (user_id,),
            )]

    def revoke_device(self, user_id: int, device_id: str) -> bool:
        with self._connect() as db:
            return bool(db.execute(
                "UPDATE devices SET revoked = 1, limits_enabled = 0 "
                "WHERE id = ? AND user_id = ? AND revoked = 0",
                (device_id, user_id),
            ).rowcount)

    def set_enabled(self, user_id: int, enabled: bool) -> None:
        with self._connect() as db:
            db.execute("UPDATE users SET enabled = ? WHERE id = ?", (int(enabled), user_id))
            if not enabled:
                db.execute("DELETE FROM pairing_codes WHERE user_id = ?", (user_id,))

    def limit_source(self, user_id: int) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT id, label FROM devices "
                "WHERE user_id = ? AND limits_enabled AND NOT revoked",
                (user_id,),
            ).fetchone()
            return dict(row) if row else None

    def select_limit_source(self, user_id: int, device_id: str | None) -> bool:
        """Only the owner can select a paired device. None disables just reset notices."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if device_id is not None and not db.execute(
                "SELECT 1 FROM devices WHERE user_id = ? AND id = ? AND NOT revoked",
                (user_id, device_id),
            ).fetchone():
                return False
            db.execute("UPDATE devices SET limits_enabled = 0 WHERE user_id = ?", (user_id,))
            if device_id is not None:
                db.execute(
                    "UPDATE devices SET limits_enabled = 1 WHERE user_id = ? AND id = ?",
                    (user_id, device_id),
                )
            return True

    def claim_event(
        self, device_id: str, event_id: str, now: int, *, require_limits: bool = False,
    ) -> str:
        """Reserve one attempt, with a shared per-user rate limit across devices."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = db.execute(
                "SELECT d.user_id, d.limits_enabled FROM devices d "
                "JOIN users u ON u.id = d.user_id "
                "WHERE d.id = ? AND d.revoked = 0 AND u.enabled = 1", (device_id,),
            ).fetchone()
            if owner is None or (require_limits and not owner["limits_enabled"]):
                return "unauthorized"
            db.execute("DELETE FROM multi_events WHERE received < ?", (now - REPLAY_TTL,))
            if db.execute(
                "SELECT 1 FROM multi_events WHERE device_id = ? AND id = ?",
                (device_id, event_id),
            ).fetchone():
                return "duplicate"
            count = db.execute(
                "SELECT COUNT(*) FROM multi_events e JOIN devices d ON d.id = e.device_id "
                "WHERE d.user_id = ? AND e.received > ?", (owner["user_id"], now - 60),
            ).fetchone()[0]
            if count >= RATE_LIMIT:
                return "rate_limited"
            db.execute(
                "INSERT INTO multi_events(device_id, id, received) VALUES (?, ?, ?)",
                (device_id, event_id, now),
            )
            return "accepted"

    def record_delivery(self, device_id: str, event_id: str, status: str) -> None:
        if status not in {"sent", "failed"}:
            raise ValueError("Invalid delivery status")
        with self._connect() as db:
            db.execute(
                "UPDATE multi_events SET status = ? WHERE device_id = ? AND id = ?",
                (status, device_id, event_id),
            )

    def get_poll_offset(self) -> int:
        with self._connect() as db:
            return db.execute("SELECT offset FROM telegram_polling WHERE id = 1").fetchone()[0]

    def set_poll_offset(self, offset: int) -> None:
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("Invalid Telegram update offset")
        with self._connect() as db:
            db.execute(
                "UPDATE telegram_polling SET offset = MAX(offset, ?) WHERE id = 1", (offset,),
            )
