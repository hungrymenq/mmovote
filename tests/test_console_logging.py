"""Зависшее окно консоли не должно останавливать Telegram и планировщик."""
import io
import logging
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


class BlockedConsole:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.lines = []

    def write(self, text):
        self.started.set()
        self.release.wait(5)
        self.lines.append(text)

    def flush(self):
        pass


class ConsoleLoggingTests(unittest.TestCase):
    def test_worker_logging_uses_stdout_only_when_launcher_requests_it(self):
        from utils import logging_setup

        worker_root = logging.Logger('проверка')
        stdout = io.StringIO()
        with (
            patch.dict(os.environ, {'MMOVOTE_SUPERVISED': '1', 'MMOVOTE_WORKER_LOG_PIPE': '1'}),
            patch('utils.logging_setup.logging.getLogger', return_value=worker_root),
            patch('utils.logging_setup.logging.basicConfig') as configure,
            patch('utils.logging_setup.configure_windows_console'),
            patch('utils.logging_setup.sys.stdout', stdout),
        ):
            logging_setup.setup_logging()
        file_handler, console_handler = configure.call_args.kwargs['handlers']
        try:
            console_handler.handle(logging.LogRecord('бот', logging.INFO, '', 1, 'Запуск завершён', (), None))
            console_handler.queue.join()
            self.assertIn('Запуск завершён', stdout.getvalue())
        finally:
            console_handler.close()
            file_handler.close()

    def test_windows_console_disables_quick_edit_and_preserves_other_input_flags(self):
        import ctypes
        from ctypes import wintypes
        from utils.logging_setup import configure_windows_console
        api = MagicMock()
        api.GetStdHandle.return_value = 42
        def read_mode(handle, pointer):
            ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD)).contents.value = 0x1f7
            return True
        api.GetConsoleMode.side_effect = read_mode
        self.assertTrue(configure_windows_console(api))
        self.assertEqual(api.SetConsoleMode.call_args.args, (42, (0x1f7 | 0x80) & ~0x40))

    def exercise(self, handler_class):
        stream = BlockedConsole()
        logger = logging.Logger('проверка консоли', level=logging.INFO)
        finished = threading.Event()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'проверка.log'
            file_handler = logging.FileHandler(path, encoding='utf8')
            console_handler = handler_class(stream=stream)
            logger.addHandler(file_handler)
            logger.addHandler(console_handler)
            def produce():
                logger.info('Первое сообщение')
                logger.info('Второе сообщение')
                finished.set()
            worker = threading.Thread(target=produce)
            worker.start()
            try:
                self.assertTrue(stream.started.wait(1))
                completed_while_console_blocked = finished.wait(0.2)
                text = path.read_text(encoding='utf8')
            finally:
                stream.release.set()
                worker.join(2)
                console_handler.close()
                file_handler.close()
            self.assertFalse(worker.is_alive())
            return completed_while_console_blocked, text

    def test_original_stream_handler_blocks_bot_thread(self):
        completed, text = self.exercise(logging.StreamHandler)
        self.assertFalse(completed)
        self.assertNotIn('Второе сообщение', text)

    def test_console_pause_does_not_block_file_or_producer(self):
        from utils.logging_setup import NonBlockingConsoleHandler
        completed, text = self.exercise(NonBlockingConsoleHandler)
        self.assertTrue(completed)
        self.assertIn('Второе сообщение', text)

    def test_full_console_queue_stays_bounded_and_close_never_waits_for_console(self):
        from utils.logging_setup import NonBlockingConsoleHandler
        stream = BlockedConsole()
        handler = NonBlockingConsoleHandler(stream=stream, capacity=3)
        record = logging.LogRecord('проверка', logging.INFO, '', 1, 'Сообщение', (), None)
        try:
            handler.handle(record)
            self.assertTrue(stream.started.wait(1))
            for _ in range(100):
                handler.handle(record)
            self.assertLessEqual(handler.queue.qsize(), 3)
            self.assertGreater(handler.dropped, 0)
            finished = threading.Event()
            closer = threading.Thread(target=lambda: (handler.close(), finished.set()))
            closer.start()
            self.assertTrue(finished.wait(0.2))
            closer.join(1)
        finally:
            stream.release.set()
            handler.close()
