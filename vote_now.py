#!/usr/bin/env python3
"""Запустить daily voting прямо сейчас (вне scheduled time)."""
import sys, os, logging

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    handlers=[
        logging.FileHandler('/workspace/mmovote/mmovote/logs/mmovote-vote-now.log', encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("vote_now")

sys.path.insert(0, '/workspace/mmovote/mmovote')

from engine.voter import VoteEngine

def main():
    logger.info("=" * 60)
    logger.info("Manual voting run (vote_now.py)")
    logger.info("=" * 60)
    v = VoteEngine()
    try:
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

if __name__ == "__main__":
    sys.exit(main())
