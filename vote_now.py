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

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    handlers=[
        logging.FileHandler(log_file, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("vote_now")

from engine.voter import VoteEngine

def main():
    logger.info("=" * 60)
    logger.info("Manual voting run (vote_now.py)")
    logger.info("=" * 60)

    _VOTE_LOCK = os.path.join(tempfile.gettempdir(), 'mmovote_voting.lock')
    _lock_fd = None
    try:
        _lock_fd = os.open(_VOTE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(_lock_fd, str(os.getpid()).encode())
    except FileExistsError:
        logger.error(f"Voting lock {_VOTE_LOCK} already held by another process. Skipping manual run.")
        return 1
    except Exception as lock_err:
        logger.error(f"Failed to acquire voting lock: {lock_err}")
        return 1

    try:
        v = VoteEngine()
        results = v.run_all_active(is_cancelled=None)
        ok = sum(1 for r in results if r["success"])
        fail = sum(1 for r in results if not r["success"])
        logger.info(f"Готово: ok={ok} fail={fail} total={len(results)}")
        for r in results:
            mark = "OK" if r["success"] else "FAIL"
            err = f" -- {r.get('error', '')[:80]}" if not r["success"] else ""
            logger.info(f"  [{mark}] {r['email']}{err}")
        return 0 if fail == 0 else 1
    except Exception as e:
        logger.exception(f"Voting failed: {e}")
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
