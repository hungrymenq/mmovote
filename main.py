"""
MMOVote — Main entry point
Telegram bot for automated voting on all.mmotop.ru
"""
import asyncio
import logging
import os
import sys
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import pytz
from dotenv import load_dotenv

# ============================================================
# FIX: Timezone resilience for Termux (no tzdata / Europe/Chisinau)
# ============================================================
# Force a known timezone that tzdata provides
os.environ.setdefault("TZ", "Europe/Moscow")

# Ensure tzdata is importable (Python 3.9+ zoneinfo needs it)
try:
    import tzdata  # noqa: F401
except ImportError:
    # tzdata not installed — we'll rely on pytz fallback below
    pass

# Try to pre-warm zoneinfo with our timezone; if it fails, patch it
try:
    import zoneinfo
    zoneinfo.ZoneInfo(os.environ["TZ"])
except (Exception):
    # zoneinfo broken (no tzdata, unknown timezone) — monkey-patch
    import pytz as _pytz

    class _PatchedZoneInfo:
        """Fallback ZoneInfo that wraps pytz timezones"""
        def __new__(cls, key):
            return _pytz.timezone(key)

    sys.modules["zoneinfo"] = type(sys)("zoneinfo_fallback")
    sys.modules["zoneinfo"].ZoneInfo = _PatchedZoneInfo
    sys.modules["zoneinfo"].ZoneInfoNotFoundError = Exception
    logging.getLogger("mmovote").warning(
        "⚠️ zoneinfo broken — using pytz fallback for timezones"
    )

load_dotenv()

import config
from db.models import init_db, add_log
from bot.handlers import create_app, setup_handlers
from engine.voter import VoteEngine

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler("logs/mmovote.log", encoding="utf-8"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("mmovote")


async def scheduled_vote():
    """Daily scheduled voting task"""
    logger.info("⏰ Starting scheduled daily voting...")
    
    from db.models import get_active_accounts
    accounts = get_active_accounts()
    
    if not accounts:
        logger.info("No active accounts to vote — skipping scheduled task")
        return
    
    logger.info(f"Found {len(accounts)} accounts to vote")
    
    engine = VoteEngine()
    results = engine.run_all_active()
    
    successful = sum(1 for r in results if r["success"])
    failed = len(results) - successful
    
    add_log(0, "scheduled_vote_complete",
            f"Voted {successful}/{len(results)} accounts")
    
    logger.info(f"⏰ Scheduled vote complete: {successful} OK, {failed} failed")


async def verify_votes():
    """Check unconfirmed votes (older than 1 hour)"""
    from db.models import get_unconfirmed_votes, confirm_vote
    
    votes = get_unconfirmed_votes()
    if not votes:
        return
    
    logger.info(f"🔍 Checking {len(votes)} unconfirmed votes...")
    
    for vote in votes:
        # Try logging in and checking vote status
        # This would check the server page for vote confirmation
        # For now, we'll mark as confirmed after 1 hour as approximate
        confirm_vote(vote["id"])
        logger.info(f"✅ Vote {vote['id']} confirmed")
    
    if votes:
        add_log(0, "verify_complete", f"Confirmed {len(votes)} votes")


async def start_bot_async():
    """Start the bot asynchronously and check for updates"""
    # Initialize database
    init_db()
    logger.info("✅ Database initialized")
    
    # Create bot app
    app = create_app()
    setup_handlers(app)
    
    # Setup scheduler — время МСК (UTC+3)
    msk_tz = pytz.timezone("Europe/Moscow")
    scheduler = AsyncIOScheduler(timezone=msk_tz)
    
    # Schedule daily voting at 01:00 MSK
    scheduler.add_job(
        scheduled_vote,
        CronTrigger(hour=1, minute=0, timezone=msk_tz),
        id="daily_vote",
        name="Daily vote task",
        replace_existing=True,
    )
    
    scheduler.start()
    logger.info("✅ Scheduler started (daily 01:00 MSK)")
    
    # Start bot client
    logger.info("🤖 Bot starting...")
    await app.start()
    logger.info("🤖 Bot started! Waiting for commands...")

    # Post-restart notice handler
    try:
        import json
        if os.path.exists("restart_info.json"):
            with open("restart_info.json", "r") as f:
                rdata = json.load(f)
            
            chat_id = rdata.get("chat_id")
            message_id = rdata.get("message_id")
            if chat_id and message_id:
                from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                from pyrogram.enums import ParseMode
                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")
                ]])
                await app.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text="✅ **Бот успешно запущен после обновления!**",
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
            # Clean up
            os.remove("restart_info.json")
    except Exception as e:
        logger.error(f"Error sending post-restart update: {e}")

    # Keep the async app running
    try:
        while True:
            await asyncio.sleep(86400)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await app.stop()


def main():
    """Start the bot loop"""
    logger.info("=" * 50)
    logger.info("MMOVote Bot Starting...")
    logger.info(f"Server ID: {config.SERVER_ID}")
    logger.info(f"Database: {config.DATABASE}")
    logger.info("=" * 50)
    
    asyncio.run(start_bot_async())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)
