"""Отдельный контроль бота: завершение, зависание, диагностика и перезапуск."""
import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime

import psutil

logger = logging.getLogger('mmovote.watchdog')


class SupervisorAlreadyRunning(RuntimeError):
    """Повторное открытие запускателя не должно создавать цикл ошибок."""


class SupervisorLock:
    def __init__(self, path):
        self.path = Path(path)
        self.identity = {'pid': os.getpid(), 'created_at': psutil.Process().create_time()}

    def __enter__(self):
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                record = json.loads(self.path.read_text(encoding='utf8'))
                live = abs(psutil.Process(record['pid']).create_time()-record['created_at']) < 0.1
            except psutil.AccessDenied:
                live = True
            except (OSError, ValueError, KeyError, psutil.Error):
                live = time.time()-self.path.stat().st_mtime < 5
            if live:
                raise SupervisorAlreadyRunning('Контроль бота уже запущен')
            self.path.unlink()
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w', encoding='utf8') as stream:
            json.dump(self.identity, stream)
        return self

    def __exit__(self, *_args):
        try:
            if json.loads(self.path.read_text(encoding='utf8')) == self.identity:
                self.path.unlink()
        except (OSError, ValueError):
            pass


class HeartbeatMonitor:
    def __init__(self, token, timeout, startup_timeout, operation_timeout, now):
        self.token = token
        self.timeout = timeout
        self.startup_timeout = startup_timeout
        self.operation_timeout = operation_timeout
        self.started = now
        self.last_progress = now
        self.sequence = -1
        self.ready = False

    def inspect(self, record, now):
        if record and record.get('token') == self.token:
            sequence = record.get('sequence', -1)
            if isinstance(sequence, int) and sequence > self.sequence:
                self.sequence = sequence
                self.last_progress = now
                self.ready = self.ready or record.get('ready', False)
            operation = record.get('operation') or {}
            if operation.get('age', 0) > self.operation_timeout:
                return f"Задача №{operation.get('task_id', '?')} выполняется дольше {self.operation_timeout:g} секунд"
        if not self.ready and now-self.started > self.startup_timeout:
            return 'Бот не завершил подключение за отведённое время'
        if self.sequence >= 0 and now-self.last_progress > self.timeout:
            return f'Основной цикл бота не отвечает более {self.timeout:g} секунд'
        return ''


class Supervisor:
    def __init__(self, command, root, timeout=180, startup_timeout=300, operation_timeout=1800,
                 poll_interval=5, restart_delay=None, max_restarts=None, stop_event=None,
                 console_write=None):
        self.command = command
        self.root = Path(root).resolve()
        self.heartbeat = self.root/'.mmovote.heartbeat.json'
        self.timeout = timeout
        self.startup_timeout = startup_timeout
        self.operation_timeout = operation_timeout
        self.poll_interval = poll_interval
        self.restart_delay = restart_delay
        self.max_restarts = max_restarts
        self.stop = stop_event if stop_event is not None else threading.Event()
        self.console_write = console_write
        self._console_reader = None
        self.restarts = 0
        self.child = None
        self.worker_pid = None
        self.monitor = None
        self.child_created = None
        self.owned = {}

    def _read_console(self, output):
        """Переносит строки бота в очередь консоли вне потока контроля."""
        try:
            with io.TextIOWrapper(output, encoding='utf-8', errors='replace') as stream:
                for text in iter(lambda: stream.readline(16384), ''):
                    self.console_write(text)
        except (OSError, ValueError):
            pass

    def start(self):
        token = uuid.uuid4().hex
        folder = self.root/'logs'
        folder.mkdir(exist_ok=True)
        self.diagnostic = folder/f'worker_{datetime.now():%Y%m%d_%H%M%S}_{token[:8]}.log'
        environment = os.environ.copy()
        environment.update(MMOVOTE_RUN_TOKEN=token, MMOVOTE_SUPERVISED='1', PYTHONUTF8='1')
        environment['MMOVOTE_WORKER_LOG_PIPE'] = '1' if self.console_write else '0'
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        with self.diagnostic.open('ab', buffering=0) as output:
            worker_stdout = subprocess.PIPE if self.console_write else output
            worker_stderr = output if self.console_write else subprocess.STDOUT
            self.child = subprocess.Popen(self.command, cwd=self.root, env=environment,
                                          stdout=worker_stdout, stderr=worker_stderr, creationflags=flags)
        try:
            self.child_created = psutil.Process(self.child.pid).create_time()
        except psutil.NoSuchProcess:
            self.child_created = None
        self.worker_pid = None
        self.owned = {}
        if self.child.stdout is not None:
            self._console_reader = threading.Thread(target=self._read_console, args=(self.child.stdout,),
                                                   name='Журнал процесса бота', daemon=True)
            self._console_reader.start()
        self.monitor = HeartbeatMonitor(token, self.timeout, self.startup_timeout, self.operation_timeout, time.monotonic())
        # Последний аварийный отчёт сохраняется, старые не накапливаются бесконечно.
        for old in sorted(folder.glob('worker_*.log'), key=lambda p: p.stat().st_mtime)[:-10]:
            try:
                old.unlink()
            except OSError:
                pass
        logger.info('Запущен бот, процесс №%s. Диагностика: %s', self.child.pid, self.diagnostic.name)

    def read_heartbeat(self):
        self.remember_tree()
        try:
            record = json.loads(self.heartbeat.read_text(encoding='utf8'))
            if record.get('token') != self.monitor.token:
                return None
            process = psutil.Process(record['pid'])
            if abs(process.create_time()-record['created_at']) >= 0.1:
                return None
            # Windows venv запускает промежуточный python.exe; живость присылает его потомок.
            # Случайно завершившаяся оболочка venv не делает её бот чужим процессом.
            if process.pid not in self.owned and not (
                    self.child.poll() is not None and self.child_created is not None and
                    process.create_time() >= self.child_created-1 and Path(process.cwd()).resolve() == self.root):
                return None
            self.worker_pid = process.pid
            self.owned[process.pid] = process.create_time()
            for descendant in process.children(recursive=True):
                self.owned[descendant.pid] = descendant.create_time()
            return record
        except (OSError, ValueError, KeyError, TypeError, psutil.Error):
            return None

    def remember_tree(self):
        if self.child is None:
            return
        try:
            root = psutil.Process(self.child.pid)
            if self.child_created is not None and abs(root.create_time()-self.child_created) < 0.1:
                for process in [root]+root.children(recursive=True):
                    self.owned[process.pid] = process.create_time()
        except psutil.Error:
            pass

    def stop_child(self):
        if self.child is None:
            return
        self.remember_tree()
        try:
            tree = {}
            for pid, created in self.owned.items():
                try:
                    process = psutil.Process(pid)
                    if abs(process.create_time()-created) < 0.1:
                        tree[pid] = (process, created)
                except psutil.Error:
                    pass
            # Сначала прекращается код бота, затем его собственные браузеры и оболочка venv.
            order = ([self.worker_pid] if self.worker_pid in tree else []) + [self.child.pid]
            order += list(reversed(tree))
            for pid in dict.fromkeys(order):
                if pid not in tree:
                    continue
                process, created = tree[pid]
                try:
                    current = psutil.Process(pid)
                    if abs(current.create_time()-created) < 0.1:
                        current.kill()
                except psutil.Error:
                    pass
            _, alive = psutil.wait_procs([pair[0] for pair in tree.values()], timeout=5)
            if alive:
                logger.error('Не все собственные процессы завершены; новый бот не запускается')
                self.stop.set()
        except psutil.NoSuchProcess:
            pass
        finally:
            try:
                self.child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.error('Процесс не завершился; повторный экземпляр запускаться не будет')
                self.stop.set()
            if self._console_reader:
                self._console_reader.join(timeout=0.2)
                self._console_reader = None

    def run(self):
        try:
            while not self.stop.is_set():
                self.start()
                reason = ''
                while self.child.poll() is None and not self.stop.is_set():
                    was_ready = self.monitor.ready
                    reason = self.monitor.inspect(self.read_heartbeat(), time.monotonic())
                    if self.monitor.ready and not was_ready:
                        logger.info('Telegram подключён. Контроль живости бота включён')
                    if reason:
                        logger.error('%s. Перезапускаю процесс; очередь восстановится при запуске', reason)
                        break
                    self.stop.wait(self.poll_interval)
                code = self.child.poll()
                self.read_heartbeat()
                self.stop_child()
                if self.stop.is_set():
                    break
                logger.warning('Бот остановился: %s. Диагностика сохранена в %s', reason or f'код {code}', self.diagnostic.name)
                if self.max_restarts is not None and self.restarts >= self.max_restarts:
                    break
                self.restarts += 1
                delay = self.restart_delay if self.restart_delay is not None else (1 if code == 5 else min(60, 2**min(self.restarts, 6)))
                logger.info('Повторный запуск через %s секунд. Для остановки нажмите Ctrl+C', delay)
                self.stop.wait(delay)
        except KeyboardInterrupt:
            logger.info('Остановка запрошена пользователем')
            self.stop.set()
        finally:
            self.stop_child()
        return 0


def main():
    import config
    from utils.logging_setup import NonBlockingConsoleHandler, setup_logging
    from utils.process_lock import bot_is_running
    setup_logging('watchdog.log')
    console_write = None
    if os.getenv('MMOVOTE_SHOW_WORKER_LOGS') == '1':
        console = next((handler for handler in logging.getLogger().handlers
                        if isinstance(handler, NonBlockingConsoleHandler)), None)
        if console:
            console_write = console.write
    root = Path(__file__).resolve().parent
    with SupervisorLock(root/'.mmovote.watchdog.pid'):
        if bot_is_running():
            logger.error('Бот уже запущен; второй экземпляр не создаётся')
            return 0
        return Supervisor([sys.executable, '-B', str(root/'main.py')], root,
                          timeout=config.BOT_HEARTBEAT_TIMEOUT, startup_timeout=config.BOT_STARTUP_TIMEOUT,
                          operation_timeout=config.BOT_OPERATION_TIMEOUT, console_write=console_write).run()


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except SupervisorAlreadyRunning as error:
        logger.warning('%s', error)
        raise SystemExit(0)
    except Exception:
        logger.exception('Ошибка контролирующего процесса')
        raise SystemExit(1)
