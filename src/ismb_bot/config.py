from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from dotenv import load_dotenv


@dataclass
class BotSettings:
    """Process-level settings loaded from environment variables."""

    discord_token: str
    database_path: Path
    game_webhook_port: int = 8765
    game_webhook_secret: str = ""
    test_guild_id: int | None = None

    @classmethod
    def from_env(cls) -> BotSettings:
        load_dotenv()
        token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
        db_path = Path(os.getenv("DATABASE_PATH", "data/ismb_staff.db"))
        port_raw = os.getenv("GAME_WEBHOOK_PORT", "8765").strip()
        port = int(port_raw) if port_raw else 0
        secret = os.getenv("GAME_WEBHOOK_SECRET", "").strip()
        guild_raw = os.getenv("TEST_GUILD_ID", "").strip()
        test_guild_id = int(guild_raw) if guild_raw else None
        return cls(
            discord_token=token,
            database_path=db_path,
            game_webhook_port=port,
            game_webhook_secret=secret,
            test_guild_id=test_guild_id,
        )


@dataclass
class GuildConfig:
    """Per-server configuration for ISMB staff lifecycle management."""

    guild_id: int
    # Ordered lowest staff rank -> highest staff rank (e.g. 6-7 ISMB roles)
    staff_ladder_role_ids: list[int] = field(default_factory=list)
    demoted_role_id: int | None = None
    warning_channel_id: int | None = None
    log_channel_id: int | None = None
    game_log_channel_id: int | None = None
    # Warn at 7 and 14 days of inactivity; demote after the 7-day grace period.
    inactivity_days: float = 7.0
    warning_interval_hours: float = 168.0
    max_warnings: int = 2
    promotion_interval_days: float = 14.0
    min_active_events_for_promo: int = 15
    auto_promote: bool = True
    auto_demote: bool = True
    activity_cooldown_seconds: int = 300

    def to_json(self) -> str:
        payload = asdict(self)
        payload.pop("guild_id", None)
        return json.dumps(payload)

    @classmethod
    def from_json(cls, guild_id: int, raw: str) -> GuildConfig:
        data = json.loads(raw) if raw else {}
        return cls(
            guild_id=guild_id,
            staff_ladder_role_ids=[int(r) for r in data.get("staff_ladder_role_ids", [])],
            demoted_role_id=int(data["demoted_role_id"]) if data.get("demoted_role_id") else None,
            warning_channel_id=int(data["warning_channel_id"]) if data.get("warning_channel_id") else None,
            log_channel_id=int(data["log_channel_id"]) if data.get("log_channel_id") else None,
            game_log_channel_id=int(data["game_log_channel_id"]) if data.get("game_log_channel_id") else None,
            inactivity_days=float(data.get("inactivity_days", 7.0)),
            warning_interval_hours=float(data.get("warning_interval_hours", 168.0)),
            max_warnings=int(data.get("max_warnings", 2)),
            promotion_interval_days=float(data.get("promotion_interval_days", 14.0)),
            min_active_events_for_promo=int(data.get("min_active_events_for_promo", 15)),
            auto_promote=bool(data.get("auto_promote", True)),
            auto_demote=bool(data.get("auto_demote", True)),
            activity_cooldown_seconds=int(data.get("activity_cooldown_seconds", 300)),
        )
