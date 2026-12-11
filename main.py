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

# Monkey patch pyrogram to support 64-bit channel/supergroup IDs (starting with -1002...)
try:
    import pyrogram.utils
    def patched_get_peer_type(peer_id: int) -> str:
        peer_id_str = str(peer_id)
        if not peer_id_str.startswith("-"):
            return "user"
        elif peer_id_str.startswith("-100"):
            return "channel"
        else:
            return "chat"
    pyrogram.utils.get_peer_type = patched_get_peer_type
except ImportError:
    pass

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

from utils.logging_setup import setup_logging
setup_logging()
logger = logging.getLogger("mmovote")

# Global reference to client for scheduled notifications
bot_app = None
scheduler = None
_proxy_preparation_lock = asyncio.Lock()
_verify_lock = asyncio.Lock()


def _external_vote_lock_active() -> bool:
    import tempfile
    from utils.process_lock import vote_lock_owner_is_alive
    lock_path = os.path.join(tempfile.gettempdir(), 'mmovote_voting.lock')
    return os.path.exists(lock_path) and vote_lock_owner_is_alive(lock_path)


async def pre_vote_proxy_check():
    """Ограничить частоту плановой массовой подготовки прокси, если пул уже наполнен."""
    from bot import handlers
    from db.models import get_active_accounts, get_setting, set_setting, get_now
    from services.proxy_pool import prepare_proxy_pool, safe_group_count
    from datetime import datetime, timedelta
    if _proxy_preparation_lock.locked():
        return
    async with _proxy_preparation_lock:
        required = len(get_active_accounts(ignore_backoff=True))
        if not required:
            return
        safe_now = safe_group_count(config.PROXY_READY_MAX_AGE_MINUTES)
        previous = get_setting('last_proxy_pool_prepare')
        if previous and safe_now >= min(required, 5):
            try:
                if timedelta(0) <= get_now() - datetime.fromisoformat(previous) < timedelta(hours=1):
                    logger.info('Массовая проверка прокси уже запускалась в последний час (готово групп: %s)', safe_now)
                    return
            except ValueError:
                pass
        set_setting('last_proxy_pool_prepare', get_now().isoformat())
        result = await asyncio.to_thread(
            prepare_proxy_pool,
            required,
            cancelled=lambda: handlers.voting_cancel_requested,
        )
        logger.info('Подготовка прокси: проверено %s, безопасных групп %s', result['checked'], result['safe'])


async def scheduled_vote(is_retry=False):
    """Daily scheduled voting task"""
    logger.info("⏰ Starting scheduled daily voting..." if not is_retry else "⏰ Starting hourly retry voting...")

    # 1.3 — cross-process guard: refuse to run if a manual vote_now.py
    # invocation (or another bot process) currently holds the lock file.
    import tempfile
    from utils.process_lock import vote_lock_owner_is_alive
    _VOTE_LOCK = os.path.join(tempfile.gettempdir(), 'mmovote_voting.lock')
    _lock_fd = None
    try:
        _lock_fd = os.open(_VOTE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(_lock_fd, str(os.getpid()).encode())
    except FileExistsError:
        is_stale = not vote_lock_owner_is_alive(_VOTE_LOCK)

        if is_stale:
            try:
                os.unlink(_VOTE_LOCK)
                logger.info('Устаревшая блокировка удалена; повторяем захват…')
                _lock_fd = os.open(_VOTE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(_lock_fd, str(os.getpid()).encode())
            except Exception as recover_err:
                logger.error(f'Не удалось восстановить устаревшую блокировку: {recover_err}')
                return
        else:
            logger.warning(
                'Блокировка %s уже занята другим процессом; запуск пропущен.',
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
                        logger.warning(f'Не удалось уведомить администратора {admin_id}: {ex}')
            return  # Lock not acquired — nothing to release.

    # File lock is held from here. Guarantee it gets released on every exit path.
    try:
        from bot import handlers
        if handlers.voting_in_progress or handlers.voting_lock.locked():
            logger.warning('Голосование уже выполняется; запуск по расписанию пропущен.')
            if not is_retry and bot_app:
                for admin_id in config.ADMIN_IDS:
                    try:
                        await bot_app.send_message(
                            admin_id,
                            "⏰ **Ежедневное голосование пропущено**\n\nВ данный момент уже запущено другое голосование.",
                            parse_mode=ParseMode.MARKDOWN
                        )
                    except Exception as ex:
                        logger.warning(f'Не удалось уведомить администратора {admin_id}: {ex}')
            return

        await handlers.voting_lock.acquire()
        handlers.voting_in_progress = True
        handlers.voting_cancel_requested = False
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
                logger.warning(f'Не удалось закрыть файл блокировки: {ce}')
        try:
            os.unlink(_VOTE_LOCK)
        except FileNotFoundError:
            pass
        except OSError as oe:
            logger.warning(f'Не удалось освободить блокировку голосования {_VOTE_LOCK}: {oe}')


async def _scheduled_vote_impl(is_retry=False):
    from bot import handlers
    from db.models import get_active_accounts, set_setting, get_now
    from services.batch_voting import run_batch
    accounts = get_active_accounts()
    if not accounts:
        logger.info('Нет аккаунтов, готовых к голосованию')
        return
    handlers.voting_in_progress = True
    if config.USE_PROXY:
        await pre_vote_proxy_check()
    try:
        results = await run_batch(bot_app, accounts,
                                  is_cancelled=lambda: handlers.voting_cancel_requested)
    except asyncio.CancelledError:
        logger.info('Запланированное голосование отменено пользователем (Ctrl+C). Корректно завершаем.')
        results = []
    successful = sum(bool(r.get('success') and not r.get('skipped')) for r in results)
    deferred = sum(bool(r.get('deferred') or r.get('skipped') or r.get('cancelled')) for r in results)
    logger.info('Голосование завершено: %s успешных результатов, %s отложено, %s ошибок',
                successful, deferred, len(results)-successful-deferred)
    set_setting('last_completed_vote_job', get_now().isoformat())
    if successful:
        set_setting('last_successful_vote_job', get_now().isoformat())
    # НЕ сбрасываем voting_in_progress здесь!
    # scheduled_vote() сбрасывает его в своём finally ПОСЛЕ возврата из этой функции.
    # Ранний сброс приводил к тому, что is_cancelled()=True срабатывал для ещё
    # работающих параллельных задач → массовые "Отменено пользователем".


def verify_votes_sync(is_cancelled=None) -> list[dict]:
    """Сверить ожидающие отправки с историей ЛК MMOTOP через строгий разбор таблицы."""
    from db.models import (
        close_db, get_unconfirmed_votes, confirm_vote, mark_vote_not_found,
        defer_vote_check, release_proxy, get_db, update_proxy_status, get_account,
    )
    from engine.voter import VoteEngine
    from services.login_guard import LOGIN_SITE_ERRORS
    from utils.mmotop_history import HistoryFormatError, match_votes_to_history, parse_vote_history_rows
    from utils.proxy import check_proxy, parse_proxy, redact_proxy, resolve_and_verify_proxy
    from utils.proxy_budget import ProxyBudget, proxy_budget_scope
    import config

    try:
        votes = get_unconfirmed_votes()
        if not votes:
            return []

        logger.info(f'🔍 Проверка {len(votes)} неподтверждённых голосов в ЛК…')

        from collections import defaultdict
        account_votes = defaultdict(list)
        for v in votes:
            account_votes[(v.get("email") or "").strip().casefold()].append(v)

        updates = [{
            "owner_tg_id": vote.get("owner_tg_id"),
            "id": vote.get("account_id"),
            "email": vote.get("email"),
            "nickname": vote.get("nickname"),
            "voted_at": vote.get("voted_at"),
            "vote_id": vote['id'],
            "check_ok": False,
        } for vote in votes]
        by_vote_id = {item['vote_id']: item for item in updates}

        processed_vote_ids = set()
        for _email_key, v_list in account_votes.items():
            if is_cancelled and is_cancelled():
                logger.info('Сверка ЛК остановлена: активен процесс голосования или запрошена отмена')
                break
            processed_vote_ids.update(v['id'] for v in v_list)
            first_vote = v_list[0]
            email = first_vote["email"]
            password = first_vote["password"]
            account_id = first_vote["account_id"]
            vote_proxy = (first_vote.get("proxy") or "").strip()

            logger.info(f'Проверка голосов в ЛК для {email} (прокси: {redact_proxy(vote_proxy) or "нет"})...')
            engine = None
            temp_proxy = ""
            try:
                current_account = get_account(account_id)
                if not current_account or current_account['status'] != 'active':
                    logger.info('Проверка пропущена: аккаунт №%s отключён или удалён', account_id)
                    continue
                engine = VoteEngine(server_id=current_account.get("server_id", ""))

                proxy = ""
                proxy_ok = False
                if config.USE_PROXY:
                    if vote_proxy and parse_proxy(vote_proxy):
                        with proxy_budget_scope(ProxyBudget()):
                            proxy_ok, _, _, _ = check_proxy(vote_proxy, timeout=10, save_to_pool=False)
                        if proxy_ok:
                            proxy = vote_proxy
                        else:
                            logger.warning(f'Прокси голосования {redact_proxy(vote_proxy)} не работает для {email}')
                            try:
                                conn = get_db()
                                row = conn.execute("SELECT id FROM proxies WHERE proxy=?", (vote_proxy,)).fetchone()
                                if row:
                                    update_proxy_status(row["id"], "failed")
                            except Exception:
                                pass

                    if not proxy_ok:
                        with proxy_budget_scope(ProxyBudget()):
                            temp_proxy = resolve_and_verify_proxy("", force_check=True) or ""
                        if temp_proxy:
                            proxy = temp_proxy
                            proxy_ok = True
                            logger.info(f'Найден временный прокси для проверки {email}: {redact_proxy(proxy)}')

                    if not proxy_ok:
                        logger.error(f'Не удалось найти рабочий прокси для проверки ЛК {email}')
                        for vote in v_list:
                            defer_vote_check(vote["id"], 'Не удалось найти рабочий прокси для проверки ЛК')
                        continue

                engine._create_browser(proxy=proxy, email=email)
                logged_in = engine.login(email, password)
                if not logged_in:
                    logger.warning(f'Не удалось войти для {email}: {engine.last_login_error}')
                    from utils.account_errors import account_error_status
                    account_status = account_error_status(engine.last_login_error)
                    if account_status:
                        conn = get_db()
                        conn.execute(
                            "UPDATE accounts SET status=? WHERE id=? AND status='active' AND deleted_at IS NULL",
                            (account_status, account_id),
                        )
                        conn.commit()
                    for vote in v_list:
                        reason = engine.last_login_error
                        defer_vote_check(
                            vote["id"],
                            reason if account_status or reason in LOGIN_SITE_ERRORS
                            else 'Не удалось войти для чтения ЛК',
                        )
                    continue

                if not engine._safe_get(f"{config.MMOTOP_URL}/users/votes"):
                    for vote in v_list:
                        defer_vote_check(vote["id"], 'Не удалось загрузить страницу истории ЛК')
                    continue

                engine._random_delay(2, 3)
                history_rows = parse_vote_history_rows(engine.page.content())
                matches = match_votes_to_history(v_list, history_rows)

                for vote in v_list:
                    try:
                        if vote["id"] in matches:
                            if confirm_vote(vote["id"], matches[vote["id"]]):
                                logger.info(f"✅ Голос подтверждён в ЛК, запись {vote['id']}")
                            else:
                                logger.info(f"ℹ️ Запись {vote['id']} отмечена как дубль или уже подтверждена")
                        else:
                            rejected = mark_vote_not_found(vote["id"])
                            state = "отклонён после повторных проверок" if rejected else "пока не найден в ЛК"
                            logger.info(f"ℹ️ Vote {vote['id']} {state}")
                        by_vote_id[vote['id']]['check_ok'] = True
                    except Exception as ex:
                        logger.error(f'Ошибка обработки голоса {vote["id"]} для {email}: {ex}')
                        defer_vote_check(vote["id"], str(ex))
            except HistoryFormatError as fmt_err:
                logger.warning(f'Страница истории MMOTOP не распознана для {email}: {fmt_err}')
                for vote in v_list:
                    defer_vote_check(vote["id"], str(fmt_err))
            except Exception as ex:
                logger.error(f'Ошибка фоновой проверки для {email}: {ex}')
                for vote in v_list:
                    try:
                        defer_vote_check(vote["id"], str(ex))
                    except Exception as defer_error:
                        logger.warning(
                            f"Не удалось отложить повторную проверку голоса {vote['id']}: {defer_error}"
                        )
            finally:
                if engine:
                    engine.close()
                if temp_proxy:
                    try:
                        release_proxy(temp_proxy)
                    except Exception:
                        pass

        return [u for u in updates if u['vote_id'] in processed_vote_ids]
    finally:
        close_db()


async def verify_votes():
    """Сверить историю, никогда не блокируя и не прерывая активное голосование."""
    from bot import handlers
    from bot.vote_reports import publish_vote_updates
    from db.models import get_now, set_setting
    def _voting_or_prep_active():
        return (
            handlers.voting_in_progress
            or handlers.voting_lock.locked()
            or _proxy_preparation_lock.locked()
            or _external_vote_lock_active()
        )

    if _verify_lock.locked() or _voting_or_prep_active():
        return
    async with _verify_lock:
        if _voting_or_prep_active():
            return
        updates = await asyncio.to_thread(
            verify_votes_sync,
            lambda: _voting_or_prep_active() or handlers.voting_cancel_requested,
        )
        if updates and bot_app:
            from collections import defaultdict
            by_day = defaultdict(list)
            for vote in updates:
                by_day[vote['voted_at'][:10]].append(vote)
            for day, votes in by_day.items():
                await publish_vote_updates(bot_app, votes, force=True, day=day)
        set_setting('last_completed_verify_job', get_now().isoformat())
        # Успех чтения истории отделён от фактического подтверждения голосов.
        if updates and all(item.get('check_ok') for item in updates):
            set_setting('last_successful_verify_job', get_now().isoformat())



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
                    logger.warning(f'Не удалось удалить старый скриншот {filename}: {ex}')
                    
        if deleted_count > 0:
            logger.info(f'🧹 Удалено {deleted_count} скриншотов старше 30 дней')
    except Exception as e:
        logger.error(f'Ошибка при очистке скриншотов: {e}')


def reschedule_voting_jobs():
    """Reschedule the voting tasks based on the current daily_vote_time setting"""
    global scheduler
    if not scheduler:
        import sys
        main_mod = sys.modules.get('__main__')
        if main_mod and hasattr(main_mod, 'scheduler') and main_mod.scheduler:
            scheduler = main_mod.scheduler
            logger.info('Использован активный планировщик главного модуля')

    if not scheduler:
        logger.warning('Планировщик не готов; изменение расписания пропущено')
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
        logger.error(f"Не удалось прочитать время голосования '{time_str}': {e}")
        vote_hour, vote_minute = 1, 0

    # Calculate pre-vote proxy check time (30 min before)
    pre_hour = vote_hour
    pre_minute = vote_minute - 30
    if pre_minute < 0:
        pre_minute += 60
        pre_hour -= 1
        if pre_hour < 0:
            pre_hour += 24

    # Calculate screenshot cleanup time (1 hour after)
    cleanup_hour = (vote_hour + 1) % 24
    cleanup_minute = vote_minute

    success = True
    try:
        scheduler.reschedule_job(
            "pre_vote_proxy_check",
            trigger=CronTrigger(hour=pre_hour, minute=pre_minute, timezone=msk_tz)
        )
        logger.info(f'Изменено расписание pre_vote_proxy_check на {pre_hour:02d}:{pre_minute:02d} МСК')
    except Exception as e:
        logger.error(f'Ошибка изменения расписания pre_vote_proxy_check: {e}')
        success = False

    try:
        scheduler.reschedule_job(
            "daily_vote",
            trigger=CronTrigger(hour=vote_hour, minute=vote_minute, timezone=msk_tz)
        )
        logger.info(f'Изменено расписание daily_vote на {vote_hour:02d}:{vote_minute:02d} МСК')
    except Exception as e:
        logger.error(f'Ошибка изменения расписания daily_vote: {e}')
        success = False

    try:
        retry_start = 4 if vote_hour < 3 else vote_hour + 1
        if retry_start <= 23:
            scheduler.reschedule_job(
                "hourly_retry_vote",
                trigger=CronTrigger(hour=f"{retry_start}-23", minute="0", timezone=msk_tz),
            )
            scheduler.resume_job("hourly_retry_vote")
            logger.info(f'Изменено расписание hourly_retry_vote на {retry_start:02d}:00–23:00 МСК')
        else:
            scheduler.pause_job("hourly_retry_vote")
            logger.info('hourly_retry_vote поставлен на паузу (основное голосование в 23:xx МСК)')
    except Exception as e:
        logger.error(f'Ошибка изменения расписания hourly_retry_vote: {e}')
        success = False

    try:
        scheduler.reschedule_job(
            "screenshot_cleanup",
            trigger=CronTrigger(hour=cleanup_hour, minute=cleanup_minute, timezone=msk_tz)
        )
        logger.info(f'Изменено расписание screenshot_cleanup на {cleanup_hour:02d}:{cleanup_minute:02d} МСК')
    except Exception as e:
        logger.error(f'Ошибка изменения расписания screenshot_cleanup: {e}')
        success = False

    return success


async def run_promo_activation_scheduled(client):
    """Сначала собирает новости Discord, затем выбирает формы для автозапуска."""
    from utils.discord_parser import (
        check_discord_promos, maybe_start_promo_activation, reset_promos_on_new_saturday_if_needed,
    )
    reset_promos_on_new_saturday_if_needed()
    try:
        await check_discord_promos(client)
    except Exception as error:
        logger.warning("Не удалось обновить промокоды из Discord: %s", error)
    await maybe_start_promo_activation(client)


async def reset_daily_votes_task():
    """Reset daily votes count at midnight Moscow time"""
    logger.info('⏰ Сброс дневных счётчиков аккаунтов…')
    try:
        from db.models import reset_daily_votes
        await asyncio.to_thread(reset_daily_votes)
        logger.info('✅ Дневные счётчики сброшены')
    except Exception as e:
        logger.error(f'Ошибка сброса дневных счётчиков: {e}')


async def _stop_runtime_safely(app) -> None:
    """Остановить планировщик и Pyrogram без фатальной ошибки при повторной отмене."""
    global scheduler
    if scheduler is not None:
        try:
            if getattr(scheduler, "running", False):
                scheduler.shutdown(wait=False)
        except Exception as error:
            logger.warning(f'Не удалось штатно остановить планировщик: {error}')

    # На остановке завершаем только браузеры из собственного PID-реестра.
    # Пользовательские окна Chrome в этот реестр никогда не попадают.
    VoteEngine.cleanup_registered_orphans(include_current_owner=True)

    if app is None or not getattr(app, "is_connected", False):
        return
    try:
        await app.stop()
    except RuntimeError as error:
        # Pyrogram может получить повторную отмену во время disconnect и выдать
        # «await wasn't used with future». На остановке это не должно ронять бот.
        logger.warning(f'Pyrogram уже останавливается: {error}')
    except Exception as error:
        logger.warning(f'Не удалось штатно остановить Pyrogram: {error}')


async def start_bot_async():
    """Start the bot asynchronously and check for updates"""
    if not config.API_ID or not config.API_HASH:
        raise ValueError("❌ CRITICAL: API_ID and API_HASH must be configured in .env! Refer to README.md for instructions.")

    # Initialize database
    init_db(backup_before_migration=True)
    from db.models import validate_encryption_key
    validate_encryption_key()
    logger.info('✅ База данных готова')
    from db.runtime import recover_tasks
    recover_tasks()
    from db.runtime import recover_proxy_waits
    recovered_proxy_waits = recover_proxy_waits()
    if recovered_proxy_waits:
        logger.info('Возвращено в ожидание прокси: %s задач', recovered_proxy_waits)
    from db.runtime import repair_history_regression
    repaired = repair_history_regression()
    if repaired:
        logger.warning('Возвращено в проверку истории после исправления формата: %s отправок', repaired)

    # Удаляем только PID, которые ранее зарегистрировал MMOVote и чей процесс-
    # владелец уже умер. Обычные окна Chrome пользователя не затрагиваются.
    VoteEngine.cleanup_registered_orphans()
    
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
        name="Подготовка прокси перед голосованием",
        replace_existing=True,
        misfire_grace_time=1800,  # 30 min grace time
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

    # Schedule hourly retry voting strictly after daily_vote
    retry_start = 4 if vote_hour < 3 else vote_hour + 1
    retry_hours = f"{retry_start}-23" if retry_start <= 23 else "23"
    scheduler.add_job(
        scheduled_vote,
        CronTrigger(hour=retry_hours, minute='0', timezone=msk_tz),
        kwargs={"is_retry": True},
        id="hourly_retry_vote",
        name=f"Hourly retry vote task ({retry_hours} MSK)",
        replace_existing=True,
        misfire_grace_time=1800,
        coalesce=True,
        max_instances=1,
    )
    if retry_start > 23:
        scheduler.pause_job("hourly_retry_vote")

    # Schedule daily screenshot cleanup
    scheduler.add_job(
        cleanup_old_screenshots,
        CronTrigger(hour=cleanup_hour, minute=cleanup_minute, timezone=msk_tz),
        id="screenshot_cleanup",
        name="Очистка старых скриншотов",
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
        name="Сброс дневных счётчиков в полночь МСК",
        replace_existing=True,
        misfire_grace_time=3600,
        coalesce=True,
        max_instances=1,
    )

    from services.vote_timing import HISTORY_SCHEDULER_MINUTES
    # После полуночи планировщик продолжает сверку ожидающих записей прошлых дат.
    scheduler.add_job(
        verify_votes,
        CronTrigger(minute=f'*/{HISTORY_SCHEDULER_MINUTES}', timezone=msk_tz),
        id="verify_votes_job",
        name=f"Проверка истории каждые {HISTORY_SCHEDULER_MINUTES} минут",
        replace_existing=True,
        misfire_grace_time=1800,
        coalesce=True,
        max_instances=1,
    )

    # Один субботний опрос управляет сбором и активацией, включая отметку 15:00 МСК.
    scheduler.add_job(
        run_promo_activation_scheduled,
        CronTrigger(day_of_week="sat", minute="*/5", timezone=msk_tz),
        args=[app],
        id="scheduled_promo_activation",
        name="Сбор и активация промокодов Rebirth",
        replace_existing=True,
        misfire_grace_time=300,
        coalesce=True,
        max_instances=1,
    )
    logger.info("Субботний сбор промокодов назначен каждые 5 минут, неполный комплект — с 15:00 МСК")

    from utils.maintenance import daily_maintenance
    scheduler.add_job(daily_maintenance, CronTrigger(hour=12, minute=0, timezone=msk_tz),
                      args=[app], id="daily_maintenance", replace_existing=True,
                      max_instances=1, coalesce=True, misfire_grace_time=3600)
    scheduler.start()
    logger.info(f'✅ Планировщик запущен (подготовка прокси {pre_hour:02d}:{pre_minute:02d} МСК, голосование {vote_hour:02d}:{vote_minute:02d} МСК, очистка {cleanup_hour:02d}:{cleanup_minute:02d} МСК)')
    try:
        from utils.proxy import refresh_direct_public_ip
        await asyncio.to_thread(refresh_direct_public_ip)
    except Exception:
        pass
    
    # Start bot client
    logger.info('🤖 Запуск бота…')
    await app.start()
    from utils.runtime_health import mark_ready
    mark_ready()
    logger.info('🤖 Бот запущен и ожидает команды…')
    from bot.manual_vote_status import restore_statuses
    await restore_statuses(app)
    from bot.vote_reports import refresh_report, refresh_saved_reports
    await refresh_saved_reports(app)
    for admin_id in config.ADMIN_IDS:
        await refresh_report(app, admin_id, force=True)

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
        logger.error(f'Ошибка отправки состояния после перезапуска: {e}')

    # Keep the async app running
    try:
        while True:
            await asyncio.sleep(86400)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await _stop_runtime_safely(app)


def main():
    """Start the bot loop"""
    logger.info("=" * 50)
    logger.info('Запуск MMOVote…')
    logger.info(f'ID сервера: {config.SERVER_ID}')
    logger.info(f'База данных: {config.DATABASE}')
    logger.info("=" * 50)
    
    from utils.process_lock import BotProcessLock
    with BotProcessLock():
        from utils.runtime_health import run_with_heartbeat
        asyncio.run(run_with_heartbeat(start_bot_async))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info('Бот остановлен пользователем')
    except Exception as e:
        logger.error(f'Критическая ошибка: {e}', exc_info=True)
        sys.exit(1)
