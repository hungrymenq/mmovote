"""
MMOVote — Main entry point
Telegram bot for automated voting on all.mmotop.ru
"""
import asyncio
import logging
import os
import sys
import time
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
from pyrogram.enums import ParseMode
from engine.voter import VoteEngine
# Create required directories before setup
os.makedirs("logs", exist_ok=True)
os.makedirs("screenshots", exist_ok=True)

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

# Global reference to client for scheduled notifications
bot_app = None
scheduler = None


async def pre_vote_proxy_check():
    """
    Mass check all proxies in database 30 minutes before voting.
    Delete non-working ones, scrape and check new ones until we have enough.
    """
    global bot_app
    logger.info("⏰ Starting scheduled pre-vote proxy check...")
    
    from db.models import get_active_accounts, get_db, add_log, get_proxies, delete_proxy, update_proxy_status
    from utils.proxy import scrape_geonode_proxies, scrape_gologin_proxies, check_proxy, parse_proxy
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from pyrogram.enums import ParseMode
    
    conn = get_db()
    
    # 1. Determine active accounts count and target working proxies count
    accounts = get_active_accounts()
    active_accounts_count = len(accounts)
    required_proxies = max(active_accounts_count, 5)
    
    logger.info(f"Active accounts: {active_accounts_count}. Required working proxies: {required_proxies}")
    
    # 2. Check existing proxies in DB in parallel
    db_proxies = get_proxies()  # returns list of dicts
    
    if db_proxies:
        logger.info(f"Checking {len(db_proxies)} existing proxies in database...")
        
        def test_one(p_item):
            is_ok, ms, ip, proto = check_proxy(p_item["proxy"], timeout=8)
            return p_item, is_ok, ms
            
        with ThreadPoolExecutor(max_workers=min(len(db_proxies), 25)) as executor:
            futures = {executor.submit(test_one, p): p for p in db_proxies}
            for future in as_completed(futures):
                p_item, is_ok, ms = future.result()
                if is_ok:
                    update_proxy_status(p_item["id"], "working", ms)
                else:
                    logger.info(f"Marking non-working proxy as failed: {p_item['proxy']}")
                    update_proxy_status(p_item["id"], "failed")
                    
    # 3. Count working proxies after initial cleanup
    working_row = conn.execute("SELECT COUNT(*) as c FROM proxies WHERE status='working'").fetchone()
    working_count = working_row["c"] if working_row else 0
    logger.info(f"Working proxies after DB check: {working_count}/{required_proxies}")
    
    # 4. If not enough working proxies, scrape and check new ones (max 3 loops)
    scrape_loop = 0
    while working_count < required_proxies and scrape_loop < 3:
        scrape_loop += 1
        logger.info(f"Not enough proxies ({working_count} < {required_proxies}). Scrape attempt {scrape_loop}/3...")
        
        scraped = scrape_geonode_proxies() + scrape_gologin_proxies()
        if not scraped:
            logger.warning("No proxies scraped, breaking scrape loop")
            break
            
        # Insert new proxies as untested
        new_untested = []
        for p_str in scraped:
            parsed = parse_proxy(p_str)
            if parsed:
                try:
                    c = conn.execute(
                        "INSERT OR IGNORE INTO proxies (proxy, type, status) VALUES (?, ?, 'untested')",
                        (parsed['str'], parsed['type'])
                    )
                    if c.rowcount > 0:
                        new_untested.append(parsed['str'])
                except Exception:
                    pass
        conn.commit()
        
        if not new_untested:
            logger.info("No unique new proxies scraped in this attempt")
            continue
            
        logger.info(f"Scraped {len(new_untested)} new unique proxies. Testing them...")
        
        untested_rows = conn.execute("SELECT id, proxy FROM proxies WHERE status='untested'").fetchall()
        untested_list = [dict(r) for r in untested_rows]
        
        if untested_list:
            def test_untested(p_item):
                is_ok, ms, ip, proto = check_proxy(p_item["proxy"], timeout=8)
                return p_item, is_ok, ms
                
            with ThreadPoolExecutor(max_workers=min(len(untested_list), 25)) as executor:
                futures = {executor.submit(test_untested, p): p for p in untested_list}
                for future in as_completed(futures):
                    p_item, is_ok, ms = future.result()
                    if is_ok:
                        update_proxy_status(p_item["id"], "working", ms)
                    else:
                        update_proxy_status(p_item["id"], "failed")
                        
        # Re-evaluate count of working proxies
        working_row = conn.execute("SELECT COUNT(*) as c FROM proxies WHERE status='working'").fetchone()
        working_count = working_row["c"] if working_row else 0
        logger.info(f"Working proxies after scrape attempt {scrape_loop}: {working_count}/{required_proxies}")
        
    add_log(0, "pre_vote_proxy_check_complete",
            f"Pre-vote proxy check finished: {working_count} working proxies (Required: {required_proxies})")
            
    # 5. Send notification to admins
    notify_text = (
        f"🔌 **Предварительная проверка прокси завершена**\n\n"
        f"📊 **Результаты:**\n"
        f"├ Аккаунтов готово к голосованию: `{active_accounts_count}`\n"
        f"├ Требуемое количество прокси: `{required_proxies}`\n"
        f"├ Найдено рабочих прокси в пуле: `{working_count}`\n\n"
        f"✅ Все нерабочие прокси удалены из базы данных."
    )
    
    if bot_app:
        from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
        ])
        for admin_id in config.ADMIN_IDS:
            try:
                await bot_app.send_message(
                    admin_id,
                    notify_text,
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
            except Exception as ex:
                logger.warning(f"Failed to notify admin {admin_id} about proxies: {ex}")


async def pre_vote_accounts_proxy_check():
    """
    Check all personal proxies assigned to accounts 15 minutes before voting.
    If a proxy is dead, delete/clear it from the account, assign a new working proxy from the DB,
    and notify the account owner.
    """
    global bot_app
    logger.info("⏰ Starting scheduled pre-vote accounts proxy check...")
    
    from db.models import get_all_accounts, get_db
    from utils.proxy import check_proxy, get_working_proxy_for_vote, assign_proxy_to_account
    from pyrogram.enums import ParseMode
    
    accounts = get_all_accounts()
    conn = get_db()
    
    replaced_count = 0
    for acc in accounts:
        # Check only active accounts that have a custom proxy assigned
        if acc.get("status") == "active" and acc.get("proxy"):
            proxy_str = acc["proxy"]
            logger.info(f"Checking personal proxy for account {acc['email']}: {proxy_str[:40]}...")
            
            is_ok, ms, ip, proto = check_proxy(proxy_str, timeout=8)
            if is_ok:
                logger.info(f"✅ Personal proxy for {acc['email']} is OK ({ms}ms)")
            else:
                logger.warning(f"❌ Personal proxy for {acc['email']} failed verification! Releasing and replacing...")
                
                # Clear the failed proxy from the database (both from proxies pool if it exists there, and from the account)
                try:
                    conn.execute("DELETE FROM proxies WHERE proxy=?", (proxy_str,))
                    conn.commit()
                except Exception as db_ex:
                    logger.debug(f"Could not delete proxy from pool: {db_ex}")
                
                # Fetch a new working proxy from the pool
                new_proxy = get_working_proxy_for_vote()
                if new_proxy:
                    assign_proxy_to_account(acc["id"], new_proxy)
                    logger.info(f"🔄 Reassigned account {acc['email']} to new working proxy: {new_proxy[:40]}")
                    replaced_count += 1
                    
                    # Notify the user
                    if bot_app and acc.get("owner_tg_id"):
                        try:
                            notify_text = (
                                f"⚠️ **Внимание!** Ваш личный прокси для аккаунта `{acc['email']}` не работает.\n"
                                f"Он был автоматически заменен на рабочий прокси из базы данных бота.\n\n"
                                f"🌐 **Новый прокси:** `{new_proxy}`"
                            )
                            await bot_app.send_message(
                                chat_id=acc["owner_tg_id"],
                                text=notify_text,
                                parse_mode=ParseMode.MARKDOWN
                            )
                        except Exception as notify_ex:
                            logger.warning(f"Failed to notify owner {acc['owner_tg_id']}: {notify_ex}")
                else:
                    # Clear/delete the proxy from account anyway so it falls back to direct or gets another one later
                    conn.execute("UPDATE accounts SET proxy='' WHERE id=?", (acc["id"],))
                    conn.commit()
                    logger.warning(f"⚠️ No working proxy available in DB to replace failed proxy for {acc['email']}. Cleared proxy setting.")
                    
                    # Notify the user that proxy failed and was cleared
                    if bot_app and acc.get("owner_tg_id"):
                        try:
                            notify_text = (
                                f"⚠️ **Внимание!** Ваш личный прокси для аккаунта `{acc['email']}` не работает.\n"
                                f"Рабочих прокси для замены в базе данных не обнаружено. Настройки прокси сброшены (будут использоваться бесплатные)."
                            )
                            await bot_app.send_message(
                                chat_id=acc["owner_tg_id"],
                                text=notify_text,
                                parse_mode=ParseMode.MARKDOWN
                            )
                        except Exception as notify_ex:
                            logger.warning(f"Failed to notify owner {acc['owner_tg_id']}: {notify_ex}")
                            
    logger.info(f"⏰ Pre-vote accounts proxy check complete. Replaced {replaced_count} failing proxies.")


async def scheduled_vote(is_retry=False):
    """Daily scheduled voting task"""
    logger.info("⏰ Starting scheduled daily voting..." if not is_retry else "⏰ Starting hourly retry voting...")

    # 1.3 — cross-process guard: refuse to run if a manual vote_now.py
    # invocation (or another bot process) currently holds the lock file.
    import tempfile
    _VOTE_LOCK = os.path.join(tempfile.gettempdir(), 'mmovote_voting.lock')
    _lock_fd = None
    try:
        _lock_fd = os.open(_VOTE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(_lock_fd, str(os.getpid()).encode())
    except FileExistsError:
        logger.warning(
            "Voting lock %s already held — another process is voting. Skipping scheduled run.",
            _VOTE_LOCK,
        )
        if not is_retry and bot_app:
            for admin_id in config.ADMIN_IDS:
                try:
                    await bot_app.send_message(
                        admin_id,
                        "⏰ **Ежедневное голосование пропущено**\n\n"
                        "Другой процесс уже выполняет голосование (файл-блокировка занят).",
                        parse_mode=ParseMode.MARKDOWN,
                    )
                except Exception as ex:
                    logger.warning(f"Failed to notify admin {admin_id}: {ex}")
        return  # Lock not acquired — nothing to release.

    # File lock is held from here. Guarantee it gets released on every exit path.
    try:
        from bot import handlers
        if handlers.voting_in_progress or handlers.voting_lock.locked():
            logger.warning("Manual or other voting is already in progress. Skipping scheduled vote to avoid conflicts.")
            if not is_retry and bot_app:
                for admin_id in config.ADMIN_IDS:
                    try:
                        await bot_app.send_message(
                            admin_id,
                            "⏰ **Ежедневное голосование пропущено**\n\nВ данный момент уже запущено другое голосование.",
                            parse_mode=ParseMode.MARKDOWN
                        )
                    except Exception as ex:
                        logger.warning(f"Failed to notify admin {admin_id}: {ex}")
            return

        await handlers.voting_lock.acquire()
        handlers.voting_in_progress = True
        try:
            await _scheduled_vote_impl(is_retry=is_retry)
        finally:
            handlers.voting_in_progress = False
            handlers.voting_lock.release()
    finally:
        # Always release the cross-process file lock
        if _lock_fd is not None:
            try:
                os.close(_lock_fd)
            except OSError as ce:
                logger.warning(f"Failed to close lock file descriptor: {ce}")
        try:
            os.unlink(_VOTE_LOCK)
        except FileNotFoundError:
            pass
        except OSError as oe:
            logger.warning(f"Failed to release vote lock {_VOTE_LOCK}: {oe}")


async def _scheduled_vote_impl(is_retry=False):
    from bot import handlers
    try:
        from db.models import get_active_accounts, add_vote, update_account_after_vote, add_log
        accounts = get_active_accounts()
        
        if not accounts:
            logger.info("No active accounts to vote — skipping scheduled task")
            if not is_retry and bot_app:
                from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                keyboard = InlineKeyboardMarkup([
                    [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")],
                    [InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
                ])
                for admin_id in config.ADMIN_IDS:
                    try:
                        await bot_app.send_message(
                            admin_id,
                            "⏰ **Ежедневное голосование пропущено**\n\nНет активных аккаунтов, готовых к голосованию на сегодня.",
                            reply_markup=keyboard,
                            parse_mode=ParseMode.MARKDOWN
                        )
                    except Exception as ex:
                        logger.warning(f"Failed to notify admin {admin_id}: {ex}")
            return
        
        logger.info(f"Found {len(accounts)} accounts to vote")
        
        # Notify admins about start
        if bot_app:
            for admin_id in config.ADMIN_IDS:
                try:
                    msg_text = (
                        f"⏰ **Запуск ежедневного голосования...**\n\nАккаунтов в очереди: `{len(accounts)}`"
                        if not is_retry else
                        f"🔄 **Повторная попытка авто-голосования...**\n\nАккаунтов в очереди: `{len(accounts)}`"
                    )
                    await bot_app.send_message(
                        admin_id,
                        msg_text,
                        parse_mode=ParseMode.MARKDOWN
                    )
                except Exception as ex:
                    logger.warning(f"Failed to notify admin {admin_id} about daily start: {ex}")
        
        from engine.voter import VoteEngine
        
        results = []
        sem = asyncio.Semaphore(config.MAX_CONCURRENT_VOTES)

        async def vote_for_account_task(i, account):
            if not handlers.voting_in_progress:
                return {"success": False, "error": "Cancelled"}

            # Send status update message to admins
            admin_messages = []
            if bot_app:
                for admin_id in config.ADMIN_IDS:
                    try:
                        m = await bot_app.send_message(
                            admin_id,
                            f"⏳ **Голосование {i+1}/{len(accounts)}:** `{account['email']}`...",
                            parse_mode=ParseMode.MARKDOWN
                        )
                        admin_messages.append((admin_id, m.id))
                    except Exception as ex:
                        logger.warning(f"Failed to notify admin {admin_id}: {ex}")

            # Run vote for single account in a separate thread, controlled by semaphore
            engine = VoteEngine()
            async with sem:
                result = await asyncio.to_thread(
                    engine.run_account,
                    email=account["email"],
                    password=account["password"],
                    nickname=account.get("nickname", ""),
                    proxy=account.get("proxy", ""),
                    take_screenshot=True,
                    is_cancelled=lambda: not handlers.voting_in_progress
                )

            # Save result to DB and update admin messages
            if bot_app:
                for admin_id, msg_id in admin_messages:
                    try:
                        await bot_app.delete_messages(chat_id=admin_id, message_ids=msg_id)
                    except:
                        pass

            if result["success"]:
                vote_id = add_vote(
                    account_id=account["id"],
                    server_id=config.SERVER_ID,
                    nickname=account.get("nickname", ""),
                    screenshot_path=result.get("screenshot", ""),
                )
                update_account_after_vote(account["id"], success=True, proxy=result.get("proxy", ""))
                result["vote_id"] = vote_id
                result["account_email"] = account["email"]
                
                # Update admin messages to Success
                if bot_app:
                    for admin_id in config.ADMIN_IDS:
                        try:
                            caption = (
                                f"✅ **Голосование {i+1}/{len(accounts)} — Успех!**\n\n"
                                f"👤 Аккаунт: `{account['email']}`\n"
                                f"🎮 Ник: `{account.get('nickname', '')}`\n"
                                f"🌐 IP: `{result.get('proxy', 'Без прокси')}`"
                            )
                            if result.get("screenshot") and os.path.exists(result["screenshot"]):
                                await bot_app.send_photo(
                                    chat_id=admin_id,
                                    photo=result["screenshot"],
                                    caption=caption,
                                    parse_mode=ParseMode.MARKDOWN
                                )
                            else:
                                await bot_app.send_message(
                                    chat_id=admin_id,
                                    text=caption,
                                    parse_mode=ParseMode.MARKDOWN
                                )
                        except Exception as ex:
                            logger.warning(f"Failed to send success to admin: {ex}")

                # Notify owner
                if account.get("owner_tg_id") and bot_app:
                    try:
                        caption = (
                            f"✅ **Голос отправлен!**\n\n"
                            f"Аккаунт: `{account['email']}`\n"
                            f"Ник: `{account.get('nickname', '')}`\n"
                            f"Подтверждение через ~1 час.\n"
                            f"Проверить: 👤 Личный кабинет → 🔄 Проверить голоса"
                        )
                        if result.get("screenshot") and os.path.exists(result["screenshot"]):
                            await bot_app.send_photo(
                                chat_id=account["owner_tg_id"],
                                photo=result["screenshot"],
                                caption=caption,
                                parse_mode=ParseMode.MARKDOWN
                            )
                        else:
                            await bot_app.send_message(
                                chat_id=account["owner_tg_id"],
                                text=caption,
                                parse_mode=ParseMode.MARKDOWN
                            )
                    except Exception as ex:
                        logger.warning(f"Failed to notify owner: {ex}")
            else:
                add_vote(
                    account_id=account["id"],
                    server_id=config.SERVER_ID,
                    nickname=account.get("nickname", ""),
                    error=result.get("error", ""),
                )
                update_account_after_vote(account["id"], success=False, error=result.get("error", ""))
                
                # Update admin messages to Failure
                if bot_app:
                    for admin_id in config.ADMIN_IDS:
                        try:
                            caption = (
                                f"❌ **Голосование {i+1}/{len(accounts)} — Ошибка!**\n\n"
                                f"👤 Аккаунт: `{account['email']}`\n"
                                f"🎮 Ник: `{account.get('nickname', '')}`\n"
                                f"⚠️ Ошибка: `{result.get('error', 'неизвестна')}`"
                            )
                            if result.get("screenshot") and os.path.exists(result["screenshot"]):
                                await bot_app.send_photo(
                                    chat_id=admin_id,
                                    photo=result["screenshot"],
                                    caption=caption,
                                    parse_mode=ParseMode.MARKDOWN
                                )
                            else:
                                await bot_app.send_message(
                                    chat_id=admin_id,
                                    text=caption,
                                    parse_mode=ParseMode.MARKDOWN
                                )
                        except Exception as ex:
                            logger.warning(f"Failed to send fail to admin: {ex}")

                # Notify owner about error
                if account.get("owner_tg_id") and bot_app:
                    try:
                        if result.get("error") == "account_not_activated":
                            from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                            keyboard = InlineKeyboardMarkup([[
                                InlineKeyboardButton("✅ Я активировал аккаунт", callback_data=f"activate_acc_{account['id']}")
                            ]])
                            text = (
                                f"⚠️ **Внимание: Аккаунт не активирован на MMOTOP!**\n\n"
                                f"Аккаунт: `{account['email']}`\n"
                                f"Бот зафиксировал перенаправление на страницу `/profile` (это означает, что аккаунт не подтвержден по email/телефону).\n\n"
                                f"**Голосование для этого аккаунта приостановлено.**\n"
                                f"Пожалуйста, зайдите на сайт MMOTOP, подтвердите ваш профиль, а затем нажмите кнопку ниже, чтобы вернуть его в автоголосование."
                            )
                            if result.get("screenshot") and os.path.exists(result["screenshot"]):
                                await bot_app.send_photo(
                                    chat_id=account["owner_tg_id"],
                                    photo=result["screenshot"],
                                    caption=text,
                                    reply_markup=keyboard,
                                    parse_mode=ParseMode.MARKDOWN
                                )
                            else:
                                await bot_app.send_message(
                                    chat_id=account["owner_tg_id"],
                                    text=text,
                                    reply_markup=keyboard,
                                    parse_mode=ParseMode.MARKDOWN
                                )
                        else:
                            text = (
                                f"❌ **Ошибка голосования**\n\n"
                                f"Аккаунт: `{account['email']}`\n"
                                f"Ник: `{account.get('nickname', '')}`\n"
                                f"Ошибка: `{result.get('error', 'неизвестна')}`\n\n"
                                f"Если ошибка повторяется — нажми «⚠️ Отправить алерт» в личном кабинете."
                            )
                            if result.get("screenshot") and os.path.exists(result["screenshot"]):
                                await bot_app.send_photo(
                                    chat_id=account["owner_tg_id"],
                                    photo=result["screenshot"],
                                    caption=text,
                                    parse_mode=ParseMode.MARKDOWN
                                )
                            else:
                                await bot_app.send_message(
                                    chat_id=account["owner_tg_id"],
                                    text=text,
                                    parse_mode=ParseMode.MARKDOWN
                                )
                    except Exception as ex:
                        logger.warning(f"Failed to notify owner of fail: {ex}")
            
            return result

        # Run all account tasks in parallel with the concurrency limit
        results = await asyncio.gather(*[vote_for_account_task(i, account) for i, account in enumerate(accounts)])

        successful = sum(1 for r in results if r and r.get("success"))
        failed = len(results) - successful
        
        add_log(0, "scheduled_vote_complete",
                f"Voted {successful}/{len(results)} accounts")
        
        logger.info(f"⏰ Scheduled daily vote complete: {successful} OK, {failed} failed")
    finally:
        handlers.voting_in_progress = False

    # Notify admins about completion
    if bot_app:
        from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 Админ-панель", callback_data="admin_panel")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="back_main")]
        ])
        notify_text = (
            f"🏁 **Ежедневное голосование завершено!**\n\n"
            f"✅ Успешно: `{successful}`\n"
            f"❌ Ошибок: `{failed}`\n"
            f"📊 Всего: `{len(results)}`"
        )
        for admin_id in config.ADMIN_IDS:
            try:
                await bot_app.send_message(
                    admin_id,
                    notify_text,
                    reply_markup=keyboard,
                    parse_mode=ParseMode.MARKDOWN
                )
            except Exception as ex:
                logger.warning(f"Failed to notify admin {admin_id} about completion: {ex}")


def verify_votes_sync():
    """Check unconfirmed votes (older than 55 min) using voter engine (synchronous)"""
    from db.models import get_unconfirmed_votes, confirm_vote, get_db, add_log, get_now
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
            if config.USE_PROXY:
                from utils.proxy import resolve_and_verify_proxy
                proxy = resolve_and_verify_proxy(proxy, force_check=True)
                if not proxy:
                    logger.warning(f"No working proxies available for verifying {email}, skipping...")
                    continue
            engine._create_driver(proxy=proxy, email=email)
            
            if engine.login(email, password):
                engine._safe_get(f"{config.MMOTOP_URL}/users/votes")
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
                                (get_now().isoformat(), vote["id"])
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
                            age = get_now() - datetime.fromisoformat(ts_str)
                            if age > timedelta(hours=3):
                                conn.execute(
                                    "UPDATE votes SET confirmed=0, error=? WHERE id=?",
                                    ("Голос не появился в истории за 3 часа", vote["id"])
                                )
                                logger.info(f"❌ Background marked vote {vote['id']} date {target_date} as failed (timeout)")
                else:
                    logger.warning(f"No history table found for {email}")
            else:
                logger.warning(f"Login failed for {email}: {engine.last_login_error}")
            engine.close()
        except Exception as ex:
            logger.error(f"Error background verifying for {email}: {ex}")
            
    conn.commit()


async def verify_votes():
    """Check unconfirmed votes (older than 55 min) using voter engine"""
    await asyncio.to_thread(verify_votes_sync)



def cleanup_old_screenshots():
    """Delete screenshots older than 30 days"""
    try:
        folder = "screenshots"
        if not os.path.exists(folder):
            return
        
        now = time.time()
        # 30 days in seconds
        cutoff = now - (30 * 86400)
        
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
            logger.info(f"🧹 Cleaned up {deleted_count} screenshots older than 30 days")
    except Exception as e:
        logger.error(f"Error during screenshots cleanup: {e}")


def reschedule_voting_jobs():
    """Reschedule the voting tasks based on the current daily_vote_time setting"""
    global scheduler
    if not scheduler:
        import sys
        main_mod = sys.modules.get('__main__')
        if main_mod and hasattr(main_mod, 'scheduler') and main_mod.scheduler:
            scheduler = main_mod.scheduler
            logger.info("Borrowed active scheduler from __main__ module")

    if not scheduler:
        logger.warning("Scheduler is not initialized, skipping rescheduling")
        return False

    from db.models import get_setting
    from apscheduler.triggers.cron import CronTrigger
    import pytz

    msk_tz = pytz.timezone("Europe/Moscow")
    time_str = get_setting("daily_vote_time", "01:00")
    try:
        parts = time_str.split(":")
        vote_hour = int(parts[0])
        vote_minute = int(parts[1])
    except Exception as e:
        logger.error(f"Failed to parse daily_vote_time setting '{time_str}': {e}")
        vote_hour, vote_minute = 1, 0

    # Calculate pre-vote proxy check time (30 min before)
    pre_hour = vote_hour
    pre_minute = vote_minute - 30
    if pre_minute < 0:
        pre_minute += 60
        pre_hour -= 1
        if pre_hour < 0:
            pre_hour += 24

    # Calculate pre-vote accounts proxy check time (15 min before)
    acc_check_hour = vote_hour
    acc_check_minute = vote_minute - 15
    if acc_check_minute < 0:
        acc_check_minute += 60
        acc_check_hour -= 1
        if acc_check_hour < 0:
            acc_check_hour += 24

    # Calculate screenshot cleanup time (1 hour after)
    cleanup_hour = (vote_hour + 1) % 24
    cleanup_minute = vote_minute

    success = True
    try:
        scheduler.reschedule_job(
            "pre_vote_proxy_check",
            trigger=CronTrigger(hour=pre_hour, minute=pre_minute, timezone=msk_tz)
        )
        logger.info(f"Rescheduled pre_vote_proxy_check to {pre_hour:02d}:{pre_minute:02d} MSK")
    except Exception as e:
        logger.error(f"Error rescheduling pre_vote_proxy_check: {e}")
        success = False

    try:
        scheduler.reschedule_job(
            "pre_vote_accounts_proxy_check",
            trigger=CronTrigger(hour=acc_check_hour, minute=acc_check_minute, timezone=msk_tz)
        )
        logger.info(f"Rescheduled pre_vote_accounts_proxy_check to {acc_check_hour:02d}:{acc_check_minute:02d} MSK")
    except Exception as e:
        logger.error(f"Error rescheduling pre_vote_accounts_proxy_check: {e}")
        success = False

    try:
        scheduler.reschedule_job(
            "daily_vote",
            trigger=CronTrigger(hour=vote_hour, minute=vote_minute, timezone=msk_tz)
        )
        logger.info(f"Rescheduled daily_vote to {vote_hour:02d}:{vote_minute:02d} MSK")
    except Exception as e:
        logger.error(f"Error rescheduling daily_vote: {e}")
        success = False

    try:
        scheduler.reschedule_job(
            "screenshot_cleanup",
            trigger=CronTrigger(hour=cleanup_hour, minute=cleanup_minute, timezone=msk_tz)
        )
        logger.info(f"Rescheduled screenshot_cleanup to {cleanup_hour:02d}:{cleanup_minute:02d} MSK")
    except Exception as e:
        logger.error(f"Error rescheduling screenshot_cleanup: {e}")
        success = False

    return success


async def reset_daily_votes_task():
    """Reset daily votes count at midnight Moscow time"""
    logger.info("⏰ Resetting daily votes count for all accounts...")
    try:
        from db.models import reset_daily_votes
        await asyncio.to_thread(reset_daily_votes)
        logger.info("✅ Daily votes count reset complete")
    except Exception as e:
        logger.error(f"Error resetting daily votes count: {e}")


async def pre_warm_sign_in_pages():
    """Daily cache pre-warming job at 01:30 MSK"""
    logger.info("⏰ Starting scheduled daily proxy and page cache pre-warming...")
    try:
        import socket
        import ssl
        import requests
        import random
        import time
        from db.models import get_db, update_proxy_status
        from utils.proxy import parse_proxy

        # 1. Pre-resolve DNS for key hosts
        hosts_to_resolve = ["all.mmotop.ru", "www.google.com", "mc.yandex.ru", "api.ipify.org", "httpbin.org"]
        logger.info("Pre-resolving DNS for key hosts...")
        for host in hosts_to_resolve:
            try:
                ip = socket.gethostbyname(host)
                logger.info(f"DNS cached: {host} -> {ip}")
            except Exception as de:
                logger.warning(f"DNS resolve failed for {host}: {de}")

        # 2. Warm up TCP and TLS connection to all.mmotop.ru
        logger.info("Performing TCP and TLS warmups to all.mmotop.ru...")
        try:
            ip = socket.gethostbyname("all.mmotop.ru")
            sock = socket.create_connection((ip, 443), timeout=5)
            sock.close()
            logger.info("TCP socket pre-warmed successfully")
        except Exception as te:
            logger.warning(f"TCP warmup failed: {te}")

        try:
            ctx = ssl.create_default_context()
            with socket.create_connection(("all.mmotop.ru", 443), timeout=5) as sock:
                with ctx.wrap_socket(sock, server_hostname="all.mmotop.ru") as ssock:
                    cert = ssock.getpeercert()
            logger.info("TLS handshake pre-warmed successfully")
        except Exception as tse:
            logger.warning(f"TLS warmup failed: {tse}")

        # 3. Fast TCP test & warm up of active proxies (working & untested)
        conn = get_db()
        active_proxies = conn.execute(
            "SELECT id, proxy FROM proxies WHERE status IN ('working', 'untested')"
        ).fetchall()

        logger.info(f"Pre-warming and checking {len(active_proxies)} active proxies...")

        def warm_and_test_proxy(p_id, p_str):
            parsed = parse_proxy(p_str)
            if not parsed:
                return p_id, p_str, False, 0
            
            host = parsed["host"]
            port = parsed["port"]
            try:
                start_time = time.time()
                # Fast TCP port connection check
                sock = socket.create_connection((host, port), timeout=4)
                sock.close()
                elapsed = int((time.time() - start_time) * 1000)
                return p_id, p_str, True, elapsed
            except Exception as e:
                logger.debug(f"TCP check failed for proxy {p_str[:30]}: {e}")
                return p_id, p_str, False, 0

        # Perform checks in parallel in a thread pool
        results = []
        if active_proxies:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=20) as executor:
                futures = [
                    executor.submit(warm_and_test_proxy, r["id"], r["proxy"])
                    for r in active_proxies
                ]
                for fut in futures:
                    results.append(fut.result())
            
            # Update DB with results
            for p_id, p_str, is_ok, ms in results:
                if is_ok:
                    update_proxy_status(p_id, "working", ms)
                else:
                    update_proxy_status(p_id, "failed")
                    logger.info(f"Proxy marked failed during pre-warm: {p_str[:40]}")

        # 4. Fetch sign_in page using top 5 working proxies to pre-warm page/Cloudflare cache
        working_db_proxies = conn.execute(
            "SELECT proxy FROM proxies WHERE status='working' ORDER BY score DESC LIMIT 5"
        ).fetchall()

        best_proxies = [r["proxy"] for r in working_db_proxies]
        url = f"{config.MMOTOP_URL}/users/sign_in"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        }

        if best_proxies:
            logger.info(f"Fetching sign_in page via top {len(best_proxies)} working proxies for page cache pre-warming...")
            
            def fetch_page(proxy_str):
                try:
                    proxies_dict = {"http": proxy_str, "https": proxy_str}
                    r = requests.get(url, headers=headers, proxies=proxies_dict, timeout=10)
                    logger.info(f"Page cache pre-warmed via {proxy_str[:30]} status: {r.status_code}")
                    return True
                except Exception as e:
                    logger.debug(f"Failed to fetch sign_in page via {proxy_str[:30]}: {e}")
                    return False
            
            await asyncio.gather(*[asyncio.to_thread(fetch_page, p) for p in best_proxies])

        logger.info("✅ Advanced pre-warming task complete")
    except Exception as e:
        logger.error(f"Error in pre_warm_sign_in_pages: {e}")


async def start_bot_async():
    """Start the bot asynchronously and check for updates"""
    if not config.API_ID or not config.API_HASH:
        raise ValueError("❌ CRITICAL: API_ID and API_HASH must be configured in .env! Refer to README.md for instructions.")

    # Initialize database
    init_db()
    logger.info("✅ Database initialized")
    
    # Run immediate screenshot cleanup on startup
    cleanup_old_screenshots()
    
    # Create bot app
    app = create_app()
    setup_handlers(app)
    
    global bot_app, scheduler
    bot_app = app
    
    # Setup scheduler — время МСК (UTC+3)
    msk_tz = pytz.timezone("Europe/Moscow")
    scheduler = AsyncIOScheduler(timezone=msk_tz)
    
    # Load initial times from setting
    from db.models import get_setting
    time_str = get_setting("daily_vote_time", "01:00")
    try:
        parts = time_str.split(":")
        vote_hour = int(parts[0])
        vote_minute = int(parts[1])
    except Exception:
        vote_hour, vote_minute = 1, 0
        
    pre_hour = vote_hour
    pre_minute = vote_minute - 30
    if pre_minute < 0:
        pre_minute += 60
        pre_hour -= 1
        if pre_hour < 0:
            pre_hour += 24
            
    cleanup_hour = (vote_hour + 1) % 24
    cleanup_minute = vote_minute
    
    # Schedule pre-vote proxy check
    scheduler.add_job(
        pre_vote_proxy_check,
        CronTrigger(hour=pre_hour, minute=pre_minute, timezone=msk_tz),
        id="pre_vote_proxy_check",
        name="Pre-vote proxy check task",
        replace_existing=True,
        misfire_grace_time=1800,  # 30 min grace time
        coalesce=True,
        max_instances=1,
    )
    
    # Calculate pre-vote accounts proxy check time (15 min before)
    acc_check_hour = vote_hour
    acc_check_minute = vote_minute - 15
    if acc_check_minute < 0:
        acc_check_minute += 60
        acc_check_hour -= 1
        if acc_check_hour < 0:
            acc_check_hour += 24
            
    # Schedule pre-vote accounts proxy check
    scheduler.add_job(
        pre_vote_accounts_proxy_check,
        CronTrigger(hour=acc_check_hour, minute=acc_check_minute, timezone=msk_tz),
        id="pre_vote_accounts_proxy_check",
        name="Pre-vote accounts proxy check task",
        replace_existing=True,
        misfire_grace_time=900,  # 15 min grace time
        coalesce=True,
        max_instances=1,
    )
    
    # Schedule daily voting
    scheduler.add_job(
        scheduled_vote,
        CronTrigger(hour=vote_hour, minute=vote_minute, timezone=msk_tz),
        id="daily_vote",
        name="Daily vote task",
        replace_existing=True,
        misfire_grace_time=7200,  # 2 hours grace time (highly resilient if bot was restarting/updating)
        coalesce=True,
        max_instances=1,
    )
    
    # Schedule hourly retry voting from 04:00 MSK to 23:00 MSK
    scheduler.add_job(
        scheduled_vote,
        CronTrigger(hour='4-23', minute='0', timezone=msk_tz),
        kwargs={"is_retry": True},
        id="hourly_retry_vote",
        name="Hourly retry vote task (04:00-23:00 MSK)",
        replace_existing=True,
        misfire_grace_time=1800,
        coalesce=True,
        max_instances=1,
    )
    
    # Schedule daily screenshot cleanup
    scheduler.add_job(
        cleanup_old_screenshots,
        CronTrigger(hour=cleanup_hour, minute=cleanup_minute, timezone=msk_tz),
        id="screenshot_cleanup",
        name="Daily screenshot cleanup task",
        replace_existing=True,
        misfire_grace_time=3600,  # 1 hour grace time
        coalesce=True,
        max_instances=1,
    )
    
    # Schedule daily votes reset at midnight MSK
    scheduler.add_job(
        reset_daily_votes_task,
        CronTrigger(hour=0, minute=0, timezone=msk_tz),
        id="daily_votes_reset",
        name="Daily votes reset task at midnight MSK",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
        max_instances=1,
    )

    # Schedule daily page pre-warming at 01:30 MSK
    scheduler.add_job(
        pre_warm_sign_in_pages,
        CronTrigger(hour=1, minute=30, timezone=msk_tz),
        id="page_pre_warming",
        name="Daily page pre-warming task at 01:30 MSK",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
        max_instances=1,
    )

    # Schedule verify-votes task every 30 minutes, 03:00..23:30 MSK
    # (intentionally excludes 00:00..02:30 to avoid clashing with daily_vote and
    # proxy-check jobs that run in that window)
    scheduler.add_job(
        verify_votes,
        CronTrigger(hour='3-23', minute='*/30', timezone=msk_tz),
        id="verify_votes_job",
        name="Verify votes task (every 30 min, 03:00-23:30 MSK)",
        replace_existing=True,
        misfire_grace_time=1800,
        coalesce=True,
        max_instances=1,
    )

    scheduler.start()
    logger.info(f"✅ Scheduler started (pre-check {pre_hour:02d}:{pre_minute:02d} MSK, acc-check {acc_check_hour:02d}:{acc_check_minute:02d} MSK, daily voting {vote_hour:02d}:{vote_minute:02d} MSK, cleanup {cleanup_hour:02d}:{cleanup_minute:02d} MSK)")
    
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
