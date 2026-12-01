from __future__ import annotations

import hmac
import logging
import time
from aiohttp import web

from .database import Database

logger = logging.getLogger(__name__)


def create_webhook_app(db: Database, secret: str) -> web.Application:
    """Create the aiohttp app for receiving optional in-game staff activity pings."""
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def post_activity(request: web.Request) -> web.Response:
        if secret:
            provided = request.headers.get("X-ISMB-Secret", "")
            if not hmac.compare_digest(provided, secret):
                return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)

        guild_raw = payload.get("guild_id")
        if guild_raw is None:
            return web.json_response({"ok": False, "error": "guild_id is required"}, status=400)
        try:
            guild_id = int(guild_raw)
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "invalid guild_id"}, status=400)

        user_id: int | None = None
        if payload.get("discord_id") is not None:
            try:
                user_id = int(payload["discord_id"])
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "invalid discord_id"}, status=400)
        elif payload.get("game_username"):
            user_id = db.resolve_game_username(guild_id, str(payload["game_username"]))
            if user_id is None:
                return web.json_response(
                    {"ok": False, "error": "unknown game_username"},
                    status=404,
                )
        else:
            return web.json_response(
                {"ok": False, "error": "discord_id or game_username is required"},
                status=400,
            )

        cfg = db.get_guild_config(guild_id)
        now = time.time()
        record, cleared = db.record_activity(
            guild_id=guild_id,
            user_id=user_id,
            source="game",
            now=now,
            cooldown_seconds=cfg.activity_cooldown_seconds,
            clear_warnings=True,
        )
        if cleared:
            db.add_audit_log(
                guild_id,
                user_id,
                "GAME_ACTIVITY_CLEARED_WARNINGS",
                "In-game activity recorded via webhook; warnings cleared",
                now,
            )

        return web.json_response(
            {
                "ok": True,
                "guild_id": guild_id,
                "user_id": user_id,
                "active_points": record.active_points,
                "warnings_cleared": cleared,
            }
        )

    app.router.add_get("/health", health)
    app.router.add_post("/activity", post_activity)
    return app


class GameWebhookServer:
    """Lifecycle wrapper for running the game activity webhook inside the bot loop."""

    def __init__(self, db: Database, port: int, secret: str) -> None:
        self.db = db
        self.port = port
        self.secret = secret
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        if self.port <= 0:
            return
        if not self.secret:
            logger.warning(
                "GAME_WEBHOOK_SECRET is empty; webhook endpoint /activity is unauthenticated."
            )
        app = create_webhook_app(self.db, self.secret)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host="0.0.0.0", port=self.port)
        await site.start()
        logger.info("Game activity webhook listening on http://0.0.0.0:%s/activity", self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
