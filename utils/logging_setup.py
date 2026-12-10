"""Ограниченный по размеру журнал с московским временем и русскими сообщениями."""
import logging
import os
import queue
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import datetime
import re
import pytz
import config

if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')
if sys.stderr.encoding != 'utf-8':
    sys.stderr.reconfigure(encoding='utf-8')


def configure_windows_console(kernel32=None):
    """Выделение мышью в консоли бота не должно приостанавливать его вывод."""
    if kernel32 is None and os.name != 'nt':
        return False
    try:
        import ctypes
        from ctypes import wintypes
        api = kernel32 if kernel32 is not None else ctypes.WinDLL('kernel32', use_last_error=True)
        api.GetStdHandle.argtypes = [wintypes.DWORD]
        api.GetStdHandle.restype = wintypes.HANDLE
        api.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        api.GetConsoleMode.restype = wintypes.BOOL
        api.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.SetConsoleMode.restype = wintypes.BOOL
        handle = api.GetStdHandle(wintypes.DWORD(-10))
        mode = wintypes.DWORD()
        if not api.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # EXTENDED_FLAGS позволяет менять QUICK_EDIT, сохраняя остальные флаги ввода.
        return bool(api.SetConsoleMode(handle, (mode.value | 0x80) & ~0x40))
    except (OSError, AttributeError):
        return False


class NonBlockingConsoleHandler(logging.Handler):
    """Файл остаётся полным, а задержка консоли не блокирует вызывающий поток."""
    def __init__(self, stream=None, capacity=500):
        super().__init__()
        self.stream = stream if stream is not None else sys.stderr
        self.queue = queue.Queue(maxsize=capacity)
        self.dropped = 0
        self._closing = False
        self._stream_failed = False
        self._worker = threading.Thread(target=self._consume, name='Вывод журнала MMOVote', daemon=True)
        self._worker.start()

    def _enqueue(self, text):
        try:
            self.queue.put_nowait(text)
        except queue.Full:
            try:
                self.queue.get_nowait()
                self.queue.task_done()
                self.dropped += 1
            except queue.Empty:
                pass
            try:
                self.queue.put_nowait(text)
            except queue.Full:
                self.dropped += 1

    def emit(self, record):
        self.write(self.format(record) + '\n')

    def write(self, text):
        """Передаёт уже подготовленный текст в очередь вывода."""
        if self._closing or self._stream_failed:
            return
        self._enqueue(text)

    def _consume(self):
        while True:
            text = self.queue.get()
            try:
                if text is None:
                    return
                try:
                    descriptor = self.stream.fileno()
                except (AttributeError, OSError, ValueError):
                    self.stream.write(text)
                    self.stream.flush()
                else:
                    # Прямая запись не захватывает блокировку Python stderr:
                    # остановка процесса также не должна ждать зависшую консоль.
                    data = text.encode(getattr(self.stream, 'encoding', None) or 'utf8', errors='replace')
                    while data:
                        written = os.write(descriptor, data)
                        if not written:
                            raise OSError('Консоль закрыта')
                        data = data[written:]
            except Exception:
                self._stream_failed = True
                return
            finally:
                self.queue.task_done()

    def close(self):
        if not self._closing:
            self._closing = True
            self._enqueue(None)
        # Заблокированный вывод не должен задерживать закрытие файла и перезапуск.
        super().close()


class MoscowFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, pytz.timezone('Europe/Moscow')).strftime('%Y-%m-%d %H:%M:%S МСК')


class RussianLogFilter(logging.Filter):
    """Скрывать сетевые адреса с паролями в служебных сообщениях."""
    def filter(self, record):
        message = record.getMessage()
        message = re.sub(r'(https?)://[^\s/@]+:[^\s/@]+@', r'\1://***:***@', message)
        record.msg = message
        record.args = ()
        return True


# Потокобезопасное хранение текущего email аккаунта для логов.
_thread_local = threading.local()


def set_current_email(email: str):
    """Установить текущий email аккаунта для контекста логов (вызывается из VoteEngine.run_account)."""
    _thread_local.current_email = email or ""


class EmailContextFilter(logging.Filter):
    """Добавляет email аккаунта в начало каждой строки лога: [user@mail.ru] сообщение."""
    def filter(self, record):
        email = getattr(_thread_local, 'current_email', '')
        if email and not getattr(record, '_email_added', False):
            record.msg = f"[{email}] {record.msg}"
            record._email_added = True
        return True


def setup_logging(filename='mmovote.log'):
    root = logging.getLogger()
    if root.handlers:
        return
    configure_windows_console()
    folder = Path(__file__).resolve().parents[1] / 'logs'
    folder.mkdir(exist_ok=True)
    output = RotatingFileHandler(folder/filename, maxBytes=config.LOG_MAX_MB*1024*1024,
                                 backupCount=config.LOG_BACKUP_COUNT, encoding='utf-8', delay=True)
    handlers = [output]
    # Всегда выводим логи в консоль (stdout), чтобы окно run_local.bat показывало действия бота
    console_handler = logging.StreamHandler(sys.stdout)
    handlers.append(console_handler)
    formatter = MoscowFormatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s')
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(RussianLogFilter())
        handler.addFilter(EmailContextFilter())
    logging.basicConfig(level=logging.INFO, handlers=handlers)
    # Полные сетевые исключения остаются на уровне отладки; итоги пулов — в INFO.
    for name in ('urllib3', 'apscheduler'):
        logging.getLogger(name).setLevel(logging.WARNING)
