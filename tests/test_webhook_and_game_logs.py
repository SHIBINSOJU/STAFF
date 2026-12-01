from __future__ import annotations

from aiohttp.test_utils import TestClient, TestServer
import pytest

from ismb_bot.bot import ISMBStaffBot, extract_game_activity_user_ids
from ismb_bot.config import BotSettings
from ismb_bot.database import Database
from ismb_bot.game_webhook import create_webhook_app


def test_extract_game_activity_user_ids_word_boundaries() -> None:
    links = [("ali", 111), ("faha_pro", 222)]
    # Should NOT match "alice" for "ali", SHOULD match "faha_pro" and mention 333
    matched = extract_game_activity_user_ids(
        "Player alice joined. Staff faha_pro completed patrol.",
        mentioned_user_ids=[333],
        game_links=links,
    )
    assert matched == {222, 333}


@pytest.mark.asyncio
async def test_game_webhook_endpoints() -> None:
    db = Database(":memory:")
    db.link_game_username(guild_id=10, game_username="FahaGame", user_id=501)
    db.ensure_staff_member(guild_id=10, user_id=501, now=1000.0)
    db.mark_warning_sent(guild_id=10, user_id=501, now=2000.0)

    app = create_webhook_app(db=db, secret="topsecret")
    async with TestClient(TestServer(app)) as client:
        resp_health = await client.get("/health")
        assert resp_health.status == 200

        # Unauthorized without header
        resp_unauth = await client.post("/activity", json={"guild_id": 10, "game_username": "FahaGame"})
        assert resp_unauth.status == 401

        # Authorized game username ping clears warnings
        resp_ok = await client.post(
            "/activity",
            headers={"X-ISMB-Secret": "topsecret"},
            json={"guild_id": 10, "game_username": "fahagame"},
        )
        assert resp_ok.status == 200
        body = await resp_ok.json()
        assert body["ok"] is True
        assert body["user_id"] == 501
        assert body["warnings_cleared"] is True

        # Unknown username returns 404
        resp_missing = await client.post(
            "/activity",
            headers={"X-ISMB-Secret": "topsecret"},
            json={"guild_id": 10, "game_username": "nobody"},
        )
        assert resp_missing.status == 404


def test_bot_slash_commands_registered() -> None:
    db = Database(":memory:")
    settings = BotSettings(
        discord_token="dummy",
        database_path=db.db_path,
        game_webhook_port=0,
    )
    bot = ISMBStaffBot(settings=settings, db=db)
    cmd_names = {cmd.name for cmd in bot.tree.get_commands()}
    expected = {
        "setup_ladder",
        "ladder_view",
        "config",
        "checkin",
        "link_game",
        "leave",
        "staff_status",
        "run_check",
        "promote",
        "demote",
        "audit_log",
    }
    assert expected.issubset(cmd_names)
    db.close()
