from __future__ import annotations

import logging
import sys
from pathlib import Path

# Allow running `python run.py` directly without installing the package
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from ismb_bot.bot import ISMBStaffBot
from ismb_bot.config import BotSettings
from ismb_bot.database import Database


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    settings = BotSettings.from_env()
    if not settings.discord_token:
        raise SystemExit(
            "DISCORD_BOT_TOKEN is missing. Copy .env.example to .env and set your Discord bot token."
        )

    db = Database(settings.database_path)
    bot = ISMBStaffBot(settings=settings, db=db)
    try:
        bot.run(settings.discord_token, log_handler=None)
    finally:
        db.close()


if __name__ == "__main__":
    main()
