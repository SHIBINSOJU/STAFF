from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import GuildConfig


@dataclass
class StaffRecord:
    """Tracked state for a single ISMB staff member in a guild."""

    guild_id: int
    user_id: int
    last_active_at: float
    last_message_at: float | None
    last_voice_at: float | None
    last_game_at: float | None
    last_checkin_at: float | None
    last_promoted_at: float
    warning_count: int
    last_warning_at: float | None
    active_points: int
    last_point_at: float | None
    on_leave_until: float | None
    created_at: float


_SOURCE_COLUMN_MAP = {
    "message": "last_message_at",
    "voice": "last_voice_at",
    "game": "last_game_at",
    "checkin": "last_checkin_at",
    "dm_reply": "last_checkin_at",
}


class Database:
    """Thread-safe SQLite store for guild configs, staff states, game links, and audit logs."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS guild_configs (
                    guild_id INTEGER PRIMARY KEY,
                    config_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS staff_members (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    last_active_at REAL NOT NULL,
                    last_message_at REAL,
                    last_voice_at REAL,
                    last_game_at REAL,
                    last_checkin_at REAL,
                    last_promoted_at REAL NOT NULL,
                    warning_count INTEGER NOT NULL DEFAULT 0,
                    last_warning_at REAL,
                    active_points INTEGER NOT NULL DEFAULT 0,
                    last_point_at REAL,
                    on_leave_until REAL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS game_links (
                    guild_id INTEGER NOT NULL,
                    game_username TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, game_username)
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    details TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()

    @staticmethod
    def _row_to_staff(row: sqlite3.Row) -> StaffRecord:
        return StaffRecord(
            guild_id=int(row["guild_id"]),
            user_id=int(row["user_id"]),
            last_active_at=float(row["last_active_at"]),
            last_message_at=float(row["last_message_at"]) if row["last_message_at"] is not None else None,
            last_voice_at=float(row["last_voice_at"]) if row["last_voice_at"] is not None else None,
            last_game_at=float(row["last_game_at"]) if row["last_game_at"] is not None else None,
            last_checkin_at=float(row["last_checkin_at"]) if row["last_checkin_at"] is not None else None,
            last_promoted_at=float(row["last_promoted_at"]),
            warning_count=int(row["warning_count"]),
            last_warning_at=float(row["last_warning_at"]) if row["last_warning_at"] is not None else None,
            active_points=int(row["active_points"]),
            last_point_at=float(row["last_point_at"]) if row["last_point_at"] is not None else None,
            on_leave_until=float(row["on_leave_until"]) if row["on_leave_until"] is not None else None,
            created_at=float(row["created_at"]),
        )

    def get_guild_config(self, guild_id: int) -> GuildConfig:
        with self._lock:
            row = self._conn.execute(
                "SELECT config_json FROM guild_configs WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            if row is None:
                return GuildConfig(guild_id=guild_id)
            return GuildConfig.from_json(guild_id, row["config_json"])

    def save_guild_config(self, config: GuildConfig) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO guild_configs (guild_id, config_json)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET config_json = excluded.config_json
                """,
                (config.guild_id, config.to_json()),
            )
            self._conn.commit()

    def get_all_configured_guild_ids(self) -> list[int]:
        with self._lock:
            rows = self._conn.execute("SELECT guild_id FROM guild_configs").fetchall()
            return [int(r["guild_id"]) for r in rows]

    def ensure_staff_member(self, guild_id: int, user_id: int, now: float | None = None) -> StaffRecord:
        ts = now if now is not None else time.time()
        with self._lock:
            existing = self.get_staff_member(guild_id, user_id)
            if existing is not None:
                return existing
            self._conn.execute(
                """
                INSERT INTO staff_members (
                    guild_id, user_id, last_active_at, last_promoted_at,
                    warning_count, active_points, created_at
                )
                VALUES (?, ?, ?, ?, 0, 0, ?)
                """,
                (guild_id, user_id, ts, ts, ts),
            )
            self._conn.commit()
            created = self.get_staff_member(guild_id, user_id)
            assert created is not None
            return created

    def get_staff_member(self, guild_id: int, user_id: int) -> StaffRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM staff_members WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
            return self._row_to_staff(row) if row is not None else None

    def list_staff_members(self, guild_id: int) -> list[StaffRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM staff_members WHERE guild_id = ? ORDER BY last_active_at DESC",
                (guild_id,),
            ).fetchall()
            return [self._row_to_staff(r) for r in rows]

    def record_activity(
        self,
        guild_id: int,
        user_id: int,
        source: str,
        now: float | None = None,
        cooldown_seconds: int = 300,
        clear_warnings: bool = True,
    ) -> tuple[StaffRecord, bool]:
        if source not in _SOURCE_COLUMN_MAP:
            raise ValueError(f"Unsupported activity source: {source}")
        ts = now if now is not None else time.time()
        source_col = _SOURCE_COLUMN_MAP[source]

        with self._lock:
            record = self.ensure_staff_member(guild_id, user_id, ts)
            warnings_cleared = clear_warnings and record.warning_count > 0
            award_point = record.last_point_at is None or (ts - record.last_point_at) >= cooldown_seconds
            new_points = record.active_points + (1 if award_point else 0)
            new_point_at = ts if award_point else record.last_point_at
            new_warning_count = 0 if clear_warnings else record.warning_count
            new_warning_at = None if clear_warnings else record.last_warning_at

            self._conn.execute(
                f"""
                UPDATE staff_members
                SET last_active_at = ?,
                    {source_col} = ?,
                    warning_count = ?,
                    last_warning_at = ?,
                    active_points = ?,
                    last_point_at = ?
                WHERE guild_id = ? AND user_id = ?
                """,
                (
                    ts,
                    ts,
                    new_warning_count,
                    new_warning_at,
                    new_points,
                    new_point_at,
                    guild_id,
                    user_id,
                ),
            )
            self._conn.commit()
            updated = self.get_staff_member(guild_id, user_id)
            assert updated is not None
            return updated, warnings_cleared

    def mark_warning_sent(self, guild_id: int, user_id: int, now: float | None = None) -> StaffRecord:
        ts = now if now is not None else time.time()
        with self._lock:
            self.ensure_staff_member(guild_id, user_id, ts)
            self._conn.execute(
                """
                UPDATE staff_members
                SET warning_count = warning_count + 1,
                    last_warning_at = ?
                WHERE guild_id = ? AND user_id = ?
                """,
                (ts, guild_id, user_id),
            )
            self._conn.commit()
            updated = self.get_staff_member(guild_id, user_id)
            assert updated is not None
            return updated

    def mark_promoted(self, guild_id: int, user_id: int, now: float | None = None) -> StaffRecord:
        ts = now if now is not None else time.time()
        with self._lock:
            self.ensure_staff_member(guild_id, user_id, ts)
            self._conn.execute(
                """
                UPDATE staff_members
                SET last_promoted_at = ?,
                    active_points = 0,
                    warning_count = 0,
                    last_warning_at = NULL
                WHERE guild_id = ? AND user_id = ?
                """,
                (ts, guild_id, user_id),
            )
            self._conn.commit()
            updated = self.get_staff_member(guild_id, user_id)
            assert updated is not None
            return updated

    def mark_demoted(self, guild_id: int, user_id: int, now: float | None = None) -> StaffRecord:
        ts = now if now is not None else time.time()
        with self._lock:
            self.ensure_staff_member(guild_id, user_id, ts)
            self._conn.execute(
                """
                UPDATE staff_members
                SET warning_count = 0,
                    last_warning_at = NULL,
                    active_points = 0,
                    last_promoted_at = ?,
                    last_active_at = ?
                WHERE guild_id = ? AND user_id = ?
                """,
                (ts, ts, guild_id, user_id),
            )
            self._conn.commit()
            updated = self.get_staff_member(guild_id, user_id)
            assert updated is not None
            return updated

    def set_leave(
        self,
        guild_id: int,
        user_id: int,
        until_ts: float | None,
        now: float | None = None,
    ) -> StaffRecord:
        ts = now if now is not None else time.time()
        with self._lock:
            self.ensure_staff_member(guild_id, user_id, ts)
            # Returning from or clearing leave also gives a fresh baseline
            if until_ts is None:
                self._conn.execute(
                    """
                    UPDATE staff_members
                    SET on_leave_until = NULL,
                        last_active_at = ?,
                        warning_count = 0,
                        last_warning_at = NULL
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (ts, guild_id, user_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE staff_members
                    SET on_leave_until = ?,
                        warning_count = 0,
                        last_warning_at = NULL
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (until_ts, guild_id, user_id),
                )
            self._conn.commit()
            updated = self.get_staff_member(guild_id, user_id)
            assert updated is not None
            return updated

    def link_game_username(self, guild_id: int, game_username: str, user_id: int) -> None:
        normalized = game_username.strip().lower()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO game_links (guild_id, game_username, user_id)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id, game_username) DO UPDATE SET user_id = excluded.user_id
                """,
                (guild_id, normalized, user_id),
            )
            self._conn.commit()

    def unlink_game_username(self, guild_id: int, game_username: str) -> bool:
        normalized = game_username.strip().lower()
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM game_links WHERE guild_id = ? AND game_username = ?",
                (guild_id, normalized),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def resolve_game_username(self, guild_id: int, game_username: str) -> int | None:
        normalized = game_username.strip().lower()
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM game_links WHERE guild_id = ? AND game_username = ?",
                (guild_id, normalized),
            ).fetchone()
            return int(row["user_id"]) if row is not None else None

    def list_game_links(self, guild_id: int) -> list[tuple[str, int]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT game_username, user_id FROM game_links WHERE guild_id = ? ORDER BY game_username ASC",
                (guild_id,),
            ).fetchall()
            return [(str(r["game_username"]), int(r["user_id"])) for r in rows]

    def get_guilds_for_user(self, user_id: int) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT guild_id FROM staff_members WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            return [int(r["guild_id"]) for r in rows]

    def add_audit_log(
        self,
        guild_id: int,
        user_id: int,
        action: str,
        details: str,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_logs (guild_id, user_id, action, details, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (guild_id, user_id, action, details, ts),
            )
            self._conn.commit()

    def get_audit_logs(self, guild_id: int, limit: int = 25) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT user_id, action, details, created_at
                FROM audit_logs
                WHERE guild_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (guild_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]
