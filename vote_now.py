#!/usr/bin/env python3
"""Запустить daily voting прямо сейчас (вне scheduled time)."""
import sys
import os
import logging
import tempfile

current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

log_dir = os.path.join(current_dir, 'logs')
os.makedirs(log_dir, exist_ok=True)
log_file = os.path.join(log_dir, 'mmovote-vote-now.log')

from utils.logging_setup import setup_logging
setup_logging('mmovote-vote-now.log')
logger = logging.getLogger("vote_now")

from engine.voter import VoteEngine

def main():
    logger.info("=" * 60)
    logger.info('Ручной запуск голосования')
    from db.models import init_db
    from db.runtime import recover_tasks
    init_db()
    recover_tasks()
    logger.info("=" * 60)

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
                return 1
        else:
            logger.error(f'Voting lock {_VOTE_LOCK} already held by another process. Skipping manual run.')
            return 1

    try:
        v = VoteEngine()
        results = v.run_all_active(is_cancelled=None)
        ok = sum(1 for r in results if r["success"])
        fail = sum(1 for r in results if not r["success"])
        logger.info(f'Готово: ok={ok} fail={fail} total={len(results)}')
        for r in results:
            mark = "OK" if r["success"] else "FAIL"
            err = f" -- {r.get('error', '')[:80]}" if not r["success"] else ""
            logger.info(f"  [{mark}] {r['email']}{err}")
        return 0 if fail == 0 else 1
    except Exception as e:
        logger.exception(f'Voting завершилась ошибкой: {e}')
        return 2
    finally:
        if _lock_fd is not None:
            try:
                os.close(_lock_fd)
            except OSError:
                pass
            try:
                os.unlink(_VOTE_LOCK)
            except FileNotFoundError:
                pass
            except OSError:
                pass

if __name__ == "__main__":
    sys.exit(main())
