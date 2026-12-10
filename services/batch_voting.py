"""Общее выполнение массового голосования без потока отдельных сообщений."""
import asyncio
import logging
import config
from services.voting import run_vote
from bot.vote_reports import publish_vote_updates, refresh_report

logger = logging.getLogger('mmovote.batch')


async def run_batch(client, accounts, is_cancelled=None, initiator=None, on_progress=None):
    sem = asyncio.Semaphore(config.MAX_CONCURRENT_VOTES)
    async def publish(force=False):
        await publish_vote_updates(client, accounts, force=force)
        if force and initiator and initiator not in config.ADMIN_IDS:
            await refresh_report(client, initiator, force=True)

    async def notify(force=False):
        if client:
            try:
                await asyncio.wait_for(publish(force), timeout=8)
            except Exception as error:
                logger.warning("Обновление отчёта не завершилось (%s)", type(error).__name__)

    async def one(account):
        async with sem:
            if is_cancelled and is_cancelled():
                return {'success': False, 'error': 'Отменено пользователем', 'cancelled': True}
            try:
                result = await asyncio.to_thread(run_vote, account, is_cancelled)
            except Exception:
                logger.exception('Не удалось завершить задачу аккаунта №%s', account['id'])
                result = {'success': False, 'error': 'Техническая ошибка; результат проверяется'}
            return result

    workers = [asyncio.create_task(one(account)) for account in accounts]

    async def progress():
        last_count = 0
        while True:
            completed = sum(worker.done() for worker in workers)
            if on_progress and completed != last_count:
                try:
                    await on_progress(completed)
                except Exception as error:
                    logger.warning("Не удалось показать прогресс запуска (%s)", type(error).__name__)
                last_count = completed
            await notify()
            await asyncio.sleep(5)

    ticker = asyncio.create_task(progress())
    try:
        try:
            results = await asyncio.gather(*workers, return_exceptions=True)
        except asyncio.CancelledError:
            logger.info("Задача массового голосования отменена пользователем (Ctrl+C). Корректно завершаем.")
            for w in workers:
                if not w.done():
                    w.cancel()
            results = []
    finally:
        ticker.cancel()
        try:
            await ticker
        except asyncio.CancelledError:
            pass
    await notify(force=True)
    return [r if isinstance(r, dict) else {'success': False, 'error': 'Техническая ошибка задачи'} for r in results]
