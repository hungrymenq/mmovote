"""Контроль живости проверяется на выдуманных процессах без Telegram и голосов."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock

from watchdog import HeartbeatMonitor, Supervisor, SupervisorLock
from tests.test_regressions import TempDatabaseMixin
from db import models


class MonitorTests(unittest.TestCase):
    def monitor(self):
        return HeartbeatMonitor('новый запуск', 180, 300, 1800, 0)

    def beat(self, **values):
        return {'token': 'новый запуск', 'sequence': 1, 'ready': True, **values}

    def test_old_heartbeat_does_not_prove_new_process_is_alive(self):
        monitor = self.monitor()
        self.assertTrue(monitor.inspect(self.beat(token='старый запуск'), 301))

    def test_unchanged_sequence_detects_frozen_event_loop(self):
        monitor = self.monitor()
        self.assertFalse(monitor.inspect(self.beat(), 1))
        self.assertIn('не отвечает', monitor.inspect(self.beat(written_at=time.time()), 182))

    def test_slow_browser_is_allowed_when_loop_is_alive(self):
        monitor = self.monitor()
        for number in range(1, 20):
            self.assertFalse(monitor.inspect(self.beat(sequence=number, operation={'age': number*60}), number*60))

    def test_hung_operation_is_detected_despite_live_event_loop(self):
        self.assertIn('Задача №12', self.monitor().inspect(self.beat(operation={'age': 1801, 'task_id': 12}), 10))

    def test_reconnected_loop_does_not_bypass_startup_timeout(self):
        monitor = self.monitor()
        self.assertFalse(monitor.inspect(self.beat(ready=False), 299))
        self.assertTrue(monitor.inspect(self.beat(ready=False, sequence=2), 301))

    def test_writer_keeps_health_file_small_and_removes_only_own_run(self):
        from utils.runtime_health import HeartbeatWriter
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'живость.json'
            writer = HeartbeatWriter(path, 'первый', 10, 180, 300)
            writer.write()
            self.assertEqual(json.loads(path.read_text(encoding='utf8'))['sequence'], 1)
            path.write_text(json.dumps({'token': 'другой', 'pid': os.getpid()}), encoding='utf8')
            writer.close()
            self.assertTrue(path.exists())

    def test_second_supervisor_cannot_take_live_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'контроль.pid'
            with SupervisorLock(path):
                with self.assertRaisesRegex(RuntimeError, 'уже запущен'):
                    with SupervisorLock(path):
                        self.fail('Создан второй контролирующий процесс')

    def test_reused_pid_is_not_a_live_vote_lock_owner(self):
        from utils.process_lock import vote_lock_owner_is_alive
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'голосование.lock'
            path.write_text(str(os.getpid()), encoding='utf8')
            self.assertTrue(vote_lock_owner_is_alive(path))
            process = MagicMock()
            process.create_time.return_value = time.time()+100
            with patch('utils.process_lock.psutil.Process', return_value=process):
                self.assertFalse(vote_lock_owner_is_alive(path))

    def test_new_empty_lock_is_not_deleted_while_owner_writes_pid(self):
        from utils.process_lock import vote_lock_owner_is_alive
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'голосование.lock'
            path.write_text('', encoding='utf8')
            self.assertTrue(vote_lock_owner_is_alive(path))


FAKE_WORKER = '''
import os,json,sys,time
from pathlib import Path
import psutil
root=Path.cwd()
with (root/'запуски.txt').open('a',encoding='utf8') as stream:
 stream.write(str(os.getpid())+'\\n')
if sys.argv[1]=='консоль':
 if os.environ.get('MMOVOTE_WORKER_LOG_PIPE') == '1':
  print('Строка журнала из бота',flush=True)
 print('Отдельная диагностика',file=sys.stderr,flush=True)
 os._exit(0)
if sys.argv[1]=='ошибка':
 print('Тестовая авария',file=sys.stderr,flush=True)
 os._exit(17)
if sys.argv[1]=='выход':os._exit(0)
if sys.argv[1]=='зависание':
 import faulthandler
 faulthandler.dump_traceback_later(0.15,file=sys.stderr)
sequence=0
while True:
 sequence+=1
 record={'pid':os.getpid(),'created_at':psutil.Process().create_time(),
         'token':os.environ['MMOVOTE_RUN_TOKEN'],'sequence':sequence,'ready':True}
 path=root/'.mmovote.heartbeat.json'
 temporary=root/'beat.tmp'
 temporary.write_text(json.dumps(record),encoding='utf8')
 try:
  temporary.replace(path)
 except PermissionError:
  time.sleep(0.03)
  continue
 if sys.argv[1]=='зависание':time.sleep(60)
 time.sleep(0.03)
'''


class SupervisorProcessTests(unittest.TestCase):
    def exercise(self, mode, stop_event=None, timeout=0.4, console_write=None):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            worker = root/'поддельный_бот.py'
            worker.write_text(FAKE_WORKER, encoding='utf8')
            supervisor = Supervisor([sys.executable, '-B', str(worker), mode], root, timeout=timeout,
                                    startup_timeout=5, poll_interval=0.02, restart_delay=0.01,
                                    max_restarts=1, stop_event=stop_event, console_write=console_write)
            supervisor.run()
            launches = (root/'запуски.txt').read_text(encoding='utf8').splitlines()
            diagnostics = [path.read_text(encoding='utf8') for path in (root/'logs').glob('worker_*.log')]
            self.assertIsNotNone(supervisor.child.poll())
            return launches, diagnostics, supervisor.restarts

    def test_real_exit_restarts_only_test_worker_and_preserves_stderr(self):
        launches, diagnostics, restarts = self.exercise('ошибка')
        self.assertEqual(len(launches), 2)
        self.assertEqual(restarts, 1)
        self.assertTrue(all('Тестовая авария' in text for text in diagnostics))

    def test_worker_logs_reach_console_and_diagnostics_remain_separate(self):
        lines = []
        launches, diagnostics, _ = self.exercise('консоль', console_write=lines.append)
        self.assertEqual(len(launches), 2)
        self.assertEqual(lines, ['Строка журнала из бота\n'] * 2)
        self.assertEqual(len(diagnostics), 2)
        self.assertTrue(all(text.strip() == 'Отдельная диагностика' for text in diagnostics))

    def test_real_frozen_worker_is_terminated_and_restarted(self):
        launches, diagnostics, restarts = self.exercise('зависание')
        self.assertEqual(len(launches), 2)
        self.assertEqual(restarts, 1)
        self.assertTrue(all('Timeout' in text for text in diagnostics))

    def test_unexpected_zero_exit_is_also_restarted(self):
        launches, _, restarts = self.exercise('выход')
        self.assertEqual(len(launches), 2)
        self.assertEqual(restarts, 1)

    def test_explicit_stop_does_not_restart_worker(self):
        stop = threading.Event()
        timer = threading.Timer(1, stop.set)
        timer.start()
        try:
            launches, _, restarts = self.exercise('работа', stop_event=stop)
        finally:
            timer.cancel()
        self.assertEqual(len(launches), 1)
        self.assertEqual(restarts, 0)


class RecoveryIdentityTests(TempDatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()

    def test_reused_pid_does_not_keep_interrupted_task_running_forever(self):
        from db.runtime import claim_task, recover_tasks
        task = claim_task('прерванная задача', 'vote', 1)
        process = MagicMock()
        process.create_time.return_value = time.time()+100
        with patch('utils.process_lock.psutil.Process', return_value=process):
            recover_tasks()
        self.assertEqual(models.get_db().execute('SELECT state FROM task_queue WHERE id=?', (task['id'],)).fetchone()[0], 'pending')

    def test_recovery_after_click_creates_history_check_not_second_send(self):
        from db.runtime import claim_task, begin_send, recover_tasks
        account = models.add_account('test@example.com', 'Пароль', 'Герой')
        task = claim_task('прерванная отправка', 'vote', account, {'server_id': '29150', 'nickname': 'Герой'})
        begin_send(task['id'])
        models.get_db().execute('UPDATE task_queue SET owner_pid=-1 WHERE id=?', (task['id'],))
        models.get_db().commit()
        recover_tasks()
        recover_tasks()
        self.assertIsNone(claim_task('прерванная отправка', 'vote', account))
        rows = models.get_db().execute('SELECT status,confirmed FROM votes').fetchall()
        self.assertEqual([(r['status'], r['confirmed']) for r in rows], [('uncertain', 0)])
