"""Отметка живости основного цикла и диагностика зависаний без личных данных."""
import asyncio
import faulthandler
import json
import os
from pathlib import Path
import sys
import time

import psutil

_writer = None


def mark_ready():
    if _writer:
        _writer.ready = True


class HeartbeatWriter:
    def __init__(self, path, token, interval, timeout, startup_timeout):
        self.path = Path(path)
        self.token = token
        self.interval = interval
        self.timeout = timeout
        self.startup_timeout = startup_timeout
        self.created_at = psutil.Process().create_time()
        self.ready = False
        self.sequence = 0
        self.started = time.monotonic()
        self.diagnostic = False
        self.dumped = False

    def operation(self):
        if not self.ready:
            return {}
        try:
            from db.models import get_db, get_now
            from datetime import datetime
            row = get_db().execute("SELECT id,started_at FROM task_queue WHERE owner_pid=? "
                                   "AND state IN ('running','sending') ORDER BY started_at LIMIT 1",
                                   (os.getpid(),)).fetchone()
            if row and row['started_at']:
                return {'task_id': row['id'], 'age': max(0, (get_now()-datetime.fromisoformat(row['started_at'])).total_seconds())}
        except Exception:
            # Ошибка чтения БД не должна мешать показать, что основной цикл жив.
            pass
        return {}

    def write(self):
        self.sequence += 1
        record = {'pid': os.getpid(), 'created_at': self.created_at, 'token': self.token,
                  'sequence': self.sequence, 'ready': self.ready, 'written_at': time.time(),
                  'operation': self.operation()}
        temporary = self.path.with_name(f'{self.path.name}.{os.getpid()}.tmp')
        temporary.write_text(json.dumps(record, ensure_ascii=False), encoding='utf8')
        temporary.replace(self.path)
        if self.diagnostic:
            import config
            operation_stuck = record['operation'].get('age', 0) > config.BOT_OPERATION_TIMEOUT - 30
            startup_stuck = not self.ready and time.monotonic()-self.started > self.startup_timeout - 30
            if (operation_stuck or startup_stuck) and not self.dumped:
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                self.dumped = True
            # Этот таймер работает и когда основной Python-поток перестал отвечать.
            faulthandler.dump_traceback_later(max(1, self.timeout-30), file=sys.stderr)

    async def run(self):
        while True:
            try:
                self.write()
            except OSError:
                pass
            await asyncio.sleep(self.interval)

    def close(self):
        if self.diagnostic:
            faulthandler.cancel_dump_traceback_later()
        try:
            record = json.loads(self.path.read_text(encoding='utf8'))
            if record.get('token') == self.token and record.get('pid') == os.getpid():
                self.path.unlink()
        except (OSError, ValueError):
            pass


async def run_with_heartbeat(operation):
    global _writer
    import config
    path = Path(__file__).resolve().parents[1]/'.mmovote.heartbeat.json'
    _writer = HeartbeatWriter(path, os.getenv('MMOVOTE_RUN_TOKEN', ''), config.BOT_HEARTBEAT_INTERVAL,
                              config.BOT_HEARTBEAT_TIMEOUT, config.BOT_STARTUP_TIMEOUT)
    if os.getenv('MMOVOTE_SUPERVISED') == '1':
        faulthandler.enable(file=sys.stderr, all_threads=True)
        _writer.diagnostic = True
    _writer.write()
    ticker = asyncio.create_task(_writer.run())
    try:
        await operation()
    finally:
        ticker.cancel()
        try:
            await ticker
        except asyncio.CancelledError:
            pass
        _writer.close()
        _writer = None
