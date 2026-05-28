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
    """Check unconfirmed votes (older than 55 min) using voter engine"""
    from db.models import get_unconfirmed_votes, confirm_vote, get_db, add_log
    import re
    import os
    from datetime import datetime, timedelta
    from engine.voter import VoteEngine
    import config
    
    votes = get_unconfirmed_votes()
    if not votes:
        return
    
    logger.info(f"🔍 Checking {len(votes)} unconfirmed votes in background...")
    
    # Group by account to avoid logging in multiple times
    from collections import defaultdict
    account_votes = defaultdict(list)
    for v in votes:
        account_votes[v["account_id"]].append(v)
        
    conn = get_db()
    
    for account_id, v_list in account_votes.items():
        first_vote = v_list[0]
        email = first_vote["email"]
        password = first_vote["password"]
        proxy = first_vote["proxy"]
        
        logger.info(f"Background checking votes for {email}...")
        
        try:
            engine = VoteEngine()
            if not proxy and config.USE_PROXY:
                try:
                    from utils.proxy import get_working_proxy_for_vote
                    proxy = get_working_proxy_for_vote() or ""
                except:
                    pass
            if proxy:
                try:
                    from db.models import update_proxy_last_used
                    update_proxy_last_used(proxy)
                except Exception as pex:
                    logger.warning(f"Failed to update proxy last_used for verify: {pex}")
            engine._create_driver(proxy=proxy)
            
            if engine.login(email, password):
                engine.driver.get("https://mmotop.ru/users/votes")
                engine._random_delay(4, 6)
                
                html = engine.driver.page_source
                tbody_match = re.search(r'<tbody>(.*?)</tbody>', html, re.DOTALL | re.IGNORECASE)
                
                if tbody_match:
                    tbody_html = tbody_match.group(1)
                    rows = re.findall(r'<tr[^>]*>(.*?)</tr>', tbody_html, re.DOTALL | re.IGNORECASE)
                    
                    # Parse all date rows
                    parsed_dates = []
                    for row in rows:
                        cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL | re.IGNORECASE)
                        if len(cells) >= 1:
                            d_str = re.sub(r'<[^>]+>', '', cells[0]).strip()
                            parsed_dates.append(d_str)
                            
                    for vote in v_list:
                        # Convert YYYY-MM-DD from voted_at to DD-MM-YYYY
                        parts = vote["voted_at"].replace("T", " ").split(" ")[0].split("-")
                        if len(parts) == 3:
                            target_date = f"{parts[2]}-{parts[1]}-{parts[0]}"
                        else:
                            target_date = ""
                            
                        found = False
                        for pd in parsed_dates:
                            if target_date and target_date in pd:
                                found = True
                                break
                                
                        if found:
                            conn.execute(
                                "UPDATE votes SET confirmed=1, confirmed_at=? WHERE id=?",
                                (datetime.now().isoformat(), vote["id"])
                            )
                            logger.info(f"✅ Background verified vote {vote['id']} date {target_date}")
                        else:
                            # Not found yet, we do NOT confirm it
                            # If it is older than 3 hours, we mark it as failed. Otherwise leave it to check again
                            # Normalize ISO timestamp for fromisoformat
                            ts_str = vote["voted_at"]
                            if " " in ts_str:
                                ts_str = ts_str.replace(" ", "T")
                            # Strip milliseconds if present and too long
                            if "." in ts_str:
                                ts_str = ts_str.split(".")[0]
                            age = datetime.now() - datetime.fromisoformat(ts_str)
                            if age > timedelta(hours=3):
                                conn.execute(
                                    "UPDATE votes SET confirmed=0, error=? WHERE id=?",
                                    ("Голос не появился в истории за 3 часа", vote["id"])
                                )
                                logger.info(f"❌ Background marked vote {vote['id']} date {target_date} as failed (timeout)")
                else:
                    logger.warning(f"No history table found for {email}")
            else:
                logger.warning(f"Login failed for {email}")
            engine.close()
        except Exception as ex:
            logger.error(f"Error background verifying for {email}: {ex}")
            
    conn.commit()


def cleanup_old_screenshots():
    """Delete screenshots older than 7 days"""
    try:
        folder = "screenshots"
        if not os.path.exists(folder):
            return
        
        now = time.time()
        # 7 days in seconds
        cutoff = now - (7 * 86400)
        
        deleted_count = 0
        for filename in os.listdir(folder):
            filepath = os.path.join(folder, filename)
            if not os.path.isfile(filepath):
                continue
            
            # Check modification time
            mtime = os.path.getmtime(filepath)
            if mtime < cutoff:
                try:
                    os.remove(filepath)
                    deleted_count += 1
                except Exception as ex:
                    logger.warning(f"Failed to delete old screenshot {filename}: {ex}")
                    
        if deleted_count > 0:
            logger.info(f"🧹 Cleaned up {deleted_count} screenshots older than 7 days")
    except Exception as e:
        logger.error(f"Error during screenshots cleanup: {e}")


async def start_bot_async():
    """Start the bot asynchronously and check for updates"""
    # Initialize database
    init_db()
    logger.info("✅ Database initialized")
    
    # Run immediate screenshot cleanup on startup
    cleanup_old_screenshots()
    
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
    
    # Schedule daily screenshot cleanup at 02:00 MSK
    scheduler.add_job(
        cleanup_old_screenshots,
        CronTrigger(hour=2, minute=0, timezone=msk_tz),
        id="screenshot_cleanup",
        name="Daily screenshot cleanup task",
        replace_existing=True,
    )
    
    scheduler.start()
    logger.info("✅ Scheduler started (daily voting 01:00 MSK, cleanup 02:00 MSK)")
    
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
