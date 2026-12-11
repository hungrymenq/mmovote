"""Общее выполнение массового голосования через приоритетную карусель."""
import asyncio
import logging
import config
from services.voting import VoteCarousel, run_vote
from bot.vote_reports import publish_vote_updates, refresh_report

logger = logging.getLogger('mmovote.batch')


async def run_batch(
    client,
    accounts,
    is_cancelled=None,
    initiator=None,
    on_progress=None,
    proxy_wait_timeout=None,
    max_fail_attempts=None,
    max_deferred_rounds=3,
    manual=False,
):
    if not accounts:
        return []

    effective_proxy_timeout = (
        proxy_wait_timeout
        if proxy_wait_timeout is not None
        else (0 if manual else int(getattr(config, 'PROXY_WAIT_TIMEOUT_SECONDS', 120)))
    )
    effective_deferred_rounds = None if manual and max_deferred_rounds == 3 else max_deferred_rounds
    carousel = VoteCarousel(
        accounts,
        max_fail_attempts=max_fail_attempts,
        max_deferred_rounds=effective_deferred_rounds,
        ignore_existing_quarantine=manual,
    )
    if not carousel.has_pending():
        if on_progress:
            try:
                await on_progress(carousel.completed_count)
            except Exception as error:
                logger.warning("Не удалось показать прогресс запуска (%s)", type(error).__name__)
        return carousel.ordered_results()

    worker_count = max(1, min(int(getattr(config, 'MAX_CONCURRENT_VOTES', 1)), len(carousel.accounts_order)))
    cond = asyncio.Condition()
    in_flight = set()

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

    async def worker():
        while True:
            async with cond:
                while not carousel.has_pending() and in_flight and not (is_cancelled and is_cancelled()):
                    await cond.wait()
                if (is_cancelled and is_cancelled()) or carousel.cancelled:
                    break
                account = carousel.pop_next()
                if account is None:
                    if not in_flight:
                        break
                    continue
                in_flight.add(account['id'])

            try:
                if manual:
                    result = await asyncio.to_thread(
                        run_vote, account, is_cancelled, effective_proxy_timeout, True
                    )
                else:
                    result = await asyncio.to_thread(run_vote, account, is_cancelled, effective_proxy_timeout)
            except asyncio.CancelledError:
                async with cond:
                    in_flight.discard(account['id'])
                    cond.notify_all()
                raise
            except Exception:
                logger.exception('Не удалось завершить задачу аккаунта №%s', account['id'])
                result = {'success': False, 'error': 'Техническая ошибка; результат проверяется'}

            async with cond:
                in_flight.discard(account['id'])
                carousel.record_result(account, result, is_cancelled=is_cancelled)
                cond.notify_all()

    workers = [asyncio.create_task(worker()) for _ in range(worker_count)]

    async def progress():
        last_count = -1
        while True:
            completed = carousel.completed_count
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
            await asyncio.gather(*workers)
        except asyncio.CancelledError:
            logger.info("Задача массового голосования отменена пользователем (Ctrl+C). Корректно завершаем.")
            carousel.cancelled = True
            for w in workers:
                if not w.done():
                    w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
    finally:
        ticker.cancel()
        try:
            await ticker
        except asyncio.CancelledError:
            pass

    if on_progress:
        try:
            await on_progress(carousel.completed_count)
        except Exception as error:
            logger.warning("Не удалось показать итоговый прогресс запуска (%s)", type(error).__name__)
    await notify(force=True)
    return carousel.ordered_results()
