"""Регрессии на выдуманных данных: повторный запуск, очередь и общий Telegram-список."""
import asyncio
import json
import logging
import sqlite3
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import config
from db import models
from db.runtime import claim_task, begin_send, finish_task, recover_tasks
from tests.test_regressions import TempDatabaseMixin


class RuntimeDatabaseTests(TempDatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        models.add_user(123, 'Тест')
        self.account_id = models.add_account('test@example.com', 'ТестовыйПароль', 'Персонаж', owner_tg_id=123)

    def row(self, **values):
        return {'date': models.get_now().strftime('%d-%m-%Y'), 'nickname': 'Персонаж',
                'ip': '203.0.113.10', 'votes': '1', 'status': 'активен', **values}

    def test_history_is_not_reused_between_separate_checks(self):
        first = models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж')
        second = models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж')
        self.assertTrue(models.confirm_vote(first, self.row()))
        self.assertFalse(models.confirm_vote(second, self.row()))
        conn = models.get_db()
        self.assertEqual(conn.execute('SELECT SUM(confirmed) FROM votes').fetchone()[0], 1)
        self.assertEqual(conn.execute('SELECT duplicate_of FROM votes WHERE id=?', (second,)).fetchone()[0], first)
        self.assertEqual(models.get_account(self.account_id)['votes_total'], 1)

    def test_rejected_unknown_pending_and_zero_rows_do_not_confirm(self):
        for status, count in [('Отклонён', '1'), ('Ожидает проверки', '1'), ('Неизвестно', '1'), ('неактивен', '1'), ('Будет засчитан', '1'), ('активен', '0'), ('активен','-1')]:
            with self.subTest(status=status):
                vote = models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж')
                self.assertFalse(models.confirm_vote(vote, self.row(status=status, votes=count)))

    def test_wrong_date_or_nickname_cannot_bypass_confirmation_helper(self):
        vote = models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж')
        self.assertFalse(models.confirm_vote(vote, self.row(date='01-01-2020')))
        self.assertFalse(models.confirm_vote(vote, self.row(nickname='Другой персонаж')))

    def test_two_threads_confirm_only_one_daily_result(self):
        votes = [models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж') for _ in range(2)]
        results = []
        barrier = threading.Barrier(2)
        def check(vote):
            barrier.wait()
            results.append(models.confirm_vote(vote, self.row()))
            models.get_db().close()
            models._local.conn = None
        threads = [threading.Thread(target=check, args=(vote,)) for vote in votes]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(results), [False, True])

    def test_migration_preserves_old_duplicate_facts_and_marks_review(self):
        conn = models.get_db()
        votes = [models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж') for _ in range(2)]
        conn.execute("UPDATE votes SET confirmed=1,status='confirmed'")
        conn.commit()
        models.init_db()
        models.init_db()
        self.assertEqual(conn.execute('SELECT SUM(confirmed) FROM votes').fetchone()[0], 2)
        self.assertEqual(conn.execute('SELECT SUM(review_needed) FROM votes').fetchone()[0], 1)
        self.assertEqual(models.get_today_stats()['confirmed'], 1)

    def test_task_is_claimed_once_and_blocks_repeat_after_send(self):
        task = claim_task('тест', 'vote', self.account_id, {'server_id': config.SERVER_ID})
        self.assertIsNone(claim_task('тест', 'vote', self.account_id))
        begin_send(task['id'])
        finish_task(task['id'], 'uncertain')
        self.assertIsNone(claim_task('тест', 'vote', self.account_id))

    def test_failed_task_has_backoff_then_can_be_reclaimed(self):
        task = claim_task('повтор', 'vote', self.account_id)
        finish_task(task['id'], 'failed')
        self.assertIsNone(claim_task('повтор', 'vote', self.account_id))
        conn = models.get_db()
        conn.execute("UPDATE task_queue SET next_attempt_at='2000-01-01' WHERE id=?", (task['id'],))
        conn.commit()
        again = claim_task('повтор', 'vote', self.account_id)
        self.assertEqual(again['attempts'], 2)

    def test_recovery_keeps_send_uncertain_and_restores_history_queue_once(self):
        task = claim_task('перезапуск', 'vote', self.account_id,
                          {'server_id': config.SERVER_ID, 'nickname': 'Персонаж'})
        begin_send(task['id'])
        conn = models.get_db()
        conn.execute('UPDATE task_queue SET owner_pid=-1 WHERE id=?', (task['id'],))
        conn.commit()
        recover_tasks()
        recover_tasks()
        self.assertEqual(conn.execute('SELECT state FROM task_queue').fetchone()[0], 'uncertain')
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM votes').fetchone()[0], 1)
        self.assertEqual(len(models.get_active_accounts()), 1)

    def test_recovery_does_not_interrupt_live_owner(self):
        task = claim_task('живой', 'vote', self.account_id)
        recover_tasks()
        self.assertEqual(models.get_db().execute('SELECT state FROM task_queue WHERE id=?', (task['id'],)).fetchone()[0], 'running')

    def test_save_result_and_task_completion_are_idempotent(self):
        task = claim_task('сохранение', 'vote', self.account_id)
        result = {'success': True, 'task_id': task['id'], 'task_state': 'awaiting_confirm', 'attempt_key': 'уникальная попытка'}
        account = models.get_account(self.account_id)
        first = models.save_vote_result(account, result)
        second = models.save_vote_result(account, result)
        self.assertEqual(first, second)
        self.assertEqual(models.get_db().execute('SELECT COUNT(*) FROM votes').fetchone()[0], 1)
        self.assertEqual(models.get_account(self.account_id)['votes_total'], 0)

    def test_bad_encryption_key_is_not_treated_as_password(self):
        account = models.get_db().execute('SELECT password FROM accounts WHERE id=?', (self.account_id,)).fetchone()
        with patch.object(config, 'DB_ENCRYPTION_KEY', 'неверный ключ'):
            with self.assertRaisesRegex(RuntimeError, 'расшифровать'):
                models.decrypt_password(account['password'])

    def test_crash_after_send_saves_uncertain_but_allows_subsequent_retry(self):
        from services.voting import run_vote
        account = models.get_account(self.account_id)
        engine = MagicMock()
        calls = [0]
        def fail_then_succeed(**kwargs):
            calls[0] += 1
            if calls[0] == 1:
                engine.before_submit()
                raise RuntimeError('Ответ драйвера потерян после клика')
            return {'success': True}
        engine.run_account.side_effect = fail_then_succeed
        with patch('engine.voter.VoteEngine', return_value=engine):
            result = run_vote(account)
            repeat = run_vote(account)
        self.assertTrue(result['uncertain'])
        self.assertTrue(repeat['success'])
        self.assertEqual(engine.run_account.call_count, 2)
        statuses = [r['status'] for r in models.get_db().execute('SELECT status FROM votes ORDER BY id').fetchall()]
        self.assertEqual(statuses, ['uncertain', 'submitted'])

    def test_old_pending_vote_does_not_block_new_attempt_without_confirmation(self):
        from services.voting import run_vote
        models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж')
        engine = MagicMock()
        engine.run_account.return_value = {'success': True}
        with patch('engine.voter.VoteEngine', return_value=engine):
            result = run_vote(models.get_account(self.account_id))
        self.assertTrue(result['success'])
        engine.run_account.assert_called_once()

    def test_promo_timeout_after_click_is_uncertain_and_not_sent_again(self):
        from engine.promo_voter import PromoVoterEngine
        nick = 'Персонаж'
        models.add_promo_nick(nick, 123)
        engine = PromoVoterEngine()
        driver = MagicMock()
        driver.title = 'Форма №1'
        driver.current_url = 'https://forms.yandex.ru/test'
        driver.page_source = 'Форма'
        driver.find_elements.return_value = [MagicMock(), MagicMock()]
        def execute(script, *args):
            if 'arguments[0].click' in script:
                raise RuntimeError('Ответ потерян после отправки')
        driver.execute_script.side_effect = execute
        engine.driver = driver
        with patch('engine.promo_voter.WebDriverWait'), patch('time.sleep'), patch.object(engine, 'close_driver'):
            first = engine.submit_promo(nick, 'ТЕСТОВЫЙКОД', 'https://example.invalid', 0)
            second = engine.submit_promo(nick, 'ТЕСТОВЫЙКОД', 'https://example.invalid', 0)
        self.assertTrue(first['uncertain'])
        self.assertTrue(second['uncertain'])
        clicks = [call for call in driver.execute_script.call_args_list if 'arguments[0].click' in call.args[0]]
        self.assertEqual(len(clicks), 1)
        self.assertEqual(models.get_db().execute('SELECT state FROM task_queue').fetchone()[0], 'uncertain')

    def test_local_driver_failure_never_penalizes_external_proxy(self):
        from engine.voter import VoteEngine
        engine = VoteEngine()
        self.assertFalse(engine._should_mark_proxy_failed("HTTPConnectionPool(host='localhost', port=3333): connection refused"))
        self.assertTrue(engine._should_mark_proxy_failed('Прокси: connection refused'))

    def test_rejecting_old_send_releases_task_without_changing_confirmed_history(self):
        day = (models.get_now()-timedelta(hours=40)).date().isoformat()
        task = claim_task(f'vote:{self.account_id}:{config.SERVER_ID}:{day}', 'vote', self.account_id)
        finish_task(task['id'], 'awaiting_confirm')
        vote = models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж')
        conn = models.get_db()
        conn.execute('UPDATE votes SET voted_at=? WHERE id=?', ((models.get_now()-timedelta(hours=40)).isoformat(), vote))
        conn.commit()
        for _ in range(3):
            models.mark_vote_not_found(vote)
        self.assertEqual(conn.execute('SELECT state FROM task_queue').fetchone()[0], 'failed')

    def test_proxy_checks_do_not_grow_admin_audit(self):
        models.add_proxy('http://203.0.113.1:8000')
        conn = models.get_db()
        proxy_id = conn.execute('SELECT id FROM proxies').fetchone()[0]
        for _ in range(20):
            models.update_proxy_status(proxy_id, 'failed')
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action='proxy_status_updated'").fetchone()[0], 0)
        row = conn.execute('SELECT fail_count,next_check_at FROM proxies').fetchone()
        self.assertEqual(row['fail_count'], 20)
        self.assertGreater(row['next_check_at'], models.get_now().isoformat())

    def test_promo_refresh_cannot_remove_success_or_uncertain(self):
        models.add_promo_nick('Персонаж', 123)
        for status in ['success', 'uncertain', 'failed']:
            models.save_promo_history('Персонаж', 0, 'ТЕСТ', 'https://example.invalid', status)
        models.clear_promo_history_today()
        states = {r[0] for r in models.get_db().execute('SELECT status FROM promo_history')}
        self.assertEqual(states, {'success', 'uncertain'})

    def test_backup_restores_committed_wal_and_does_not_mutate_source(self):
        from utils.maintenance import backup_database
        conn = models.get_db()
        before = conn.execute('SELECT COUNT(*) FROM accounts').fetchone()[0]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'копия.db'
            backup_database(path)
            with closing(sqlite3.connect(path)) as copy:
                self.assertEqual(copy.execute('SELECT COUNT(*) FROM accounts').fetchone()[0], before)
                self.assertEqual(copy.execute('PRAGMA quick_check').fetchone()[0], 'ok')
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM accounts').fetchone()[0], before)

    def test_technical_archive_keeps_admin_actions_and_recent_events(self):
        from utils.maintenance import archive_technical_audit
        conn = models.get_db()
        conn.execute("INSERT INTO audit_logs(action,created_at) VALUES ('proxy_status_updated','2000-01-01')")
        conn.execute("INSERT INTO audit_logs(action,created_at) VALUES ('subscription_updated','2000-01-01')")
        conn.commit()
        with tempfile.TemporaryDirectory() as folder, patch.object(config, 'BACKUP_DIR', folder):
            self.assertEqual(archive_technical_audit(), 1)
            self.assertEqual(len(list(Path(folder).rglob('*.gz'))), 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action='subscription_updated'").fetchone()[0], 1)

    def test_key_copy_is_separate_and_can_be_recovered_without_plaintext_on_windows(self):
        from utils.key_backup import backup_key, _windows_protect
        import os
        with tempfile.TemporaryDirectory() as folder, patch.object(config, 'KEY_BACKUP_DIR', folder):
            path = Path(backup_key())
            protected = path.read_bytes()
            if os.name == 'nt':
                self.assertNotIn(config.DB_ENCRYPTION_KEY.encode(), protected)
                self.assertEqual(_windows_protect(protected, decrypt=True).decode(), config.DB_ENCRYPTION_KEY)
            self.assertEqual(backup_key(), str(path))

    def test_restore_creates_new_file_and_refuses_overwrite(self):
        from utils.maintenance import backup_database, restore_backup
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder)/'копия.db'
            restored = Path(folder)/'восстановленная.db'
            backup_database(copy)
            restore_backup(copy, restored)
            with self.assertRaises(ValueError):
                restore_backup(copy, restored)
            with closing(sqlite3.connect(restored)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM accounts').fetchone()[0], 1)


class ReportTests(TempDatabaseMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        from bot import vote_reports
        vote_reports._locks.clear()
        vote_reports._updated.clear()
        self.client = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=17)), edit_message_text=AsyncMock())
        self.admin = 987
        self.owner = 123
        self._admins = patch.object(config, 'ADMIN_IDS', [self.admin])
        self._admins.start()
        self.addCleanup(self._admins.stop)
        self.account_id = models.add_account('one@example.com', 'Тест', 'Первый', owner_tg_id=self.owner)

    async def test_many_updates_send_one_admin_message_and_edit_it(self):
        from bot.vote_reports import publish_vote_updates
        account = models.get_account(self.account_id)
        models.save_vote_result(account, {'success': True})
        await publish_vote_updates(self.client, [account], force=True)
        models.confirm_vote(models.get_db().execute('SELECT id FROM votes').fetchone()[0])
        await publish_vote_updates(self.client, [account], force=True)
        admin_calls = [c for c in self.client.send_message.call_args_list if c.args[0] == self.admin]
        self.assertEqual(len(admin_calls), 1)
        self.assertTrue(self.client.edit_message_text.called)
        self.assertIn('Подтверждено: 1', self.client.edit_message_text.call_args.args[2])

    async def test_report_survives_memory_reset_without_new_message(self):
        from bot.vote_reports import refresh_report, _locks, _updated
        await refresh_report(self.client, self.admin, force=True)
        _locks.clear(); _updated.clear()
        models.save_vote_result(models.get_account(self.account_id), {'success': True})
        await refresh_report(self.client, self.admin, force=True)
        self.assertEqual(self.client.send_message.call_count, 1)
        self.assertEqual(self.client.edit_message_text.call_args.args[1], 17)

    async def test_admin_owner_does_not_receive_extra_single_account_notice(self):
        from bot.vote_reports import publish_vote_updates
        conn = models.get_db()
        conn.execute('UPDATE accounts SET owner_tg_id=?', (self.admin,))
        conn.commit()
        account = models.get_account(self.account_id)
        models.save_vote_result(account, {'success': True})
        await publish_vote_updates(self.client, [account], force=True)
        self.assertEqual(self.client.send_message.call_count, 1)

    async def test_single_owner_gets_one_notice_per_state(self):
        from bot.vote_reports import publish_vote_updates
        account = models.get_account(self.account_id)
        vote = models.save_vote_result(account, {'success': True})
        await publish_vote_updates(self.client, [account], force=True)
        await publish_vote_updates(self.client, [account], force=True)
        owner_calls = [c for c in self.client.send_message.call_args_list if c.args[0] == self.owner]
        self.assertEqual(len(owner_calls), 1)
        models.confirm_vote(vote)
        await publish_vote_updates(self.client, [account], force=True)
        owner_calls = [c for c in self.client.send_message.call_args_list if c.args[0] == self.owner]
        self.assertEqual(len(owner_calls), 2)

    async def test_user_with_two_accounts_gets_one_list(self):
        from bot.vote_reports import publish_vote_updates
        models.add_account('two@example.com', 'Тест', 'Второй', owner_tg_id=self.owner)
        account = models.get_account(self.account_id)
        models.save_vote_result(account, {'success': True})
        await publish_vote_updates(self.client, [account], force=True)
        owner_calls = [c for c in self.client.send_message.call_args_list if c.args[0] == self.owner]
        self.assertEqual(len(owner_calls), 1)
        self.assertIn('Первый', owner_calls[0].args[1])
        self.assertIn('Второй', owner_calls[0].args[1])

    async def test_other_users_accounts_are_hidden(self):
        from bot.vote_reports import report_rows
        models.add_account('secret@example.com', 'Тест', 'Чужой', owner_tg_id=456)
        self.assertEqual([x['nickname'] for x in report_rows(self.owner, models.get_now().date().isoformat())], ['Первый'])

    async def test_large_report_uses_pages_and_escapes_markup(self):
        from bot.vote_reports import render_report
        rows = [{'id': n, 'email': 'test@example.com', 'nickname': '<b>Имя</b>'*8, 'status': 'confirmed'} for n in range(1, 501)]
        text, keyboard, page = render_report(rows, '2026-10-13', page=1)
        self.assertLess(len(text.encode('utf-16-le'))//2, 4096)
        self.assertIn('страница 2/28', text)
        self.assertIn('&lt;b&gt;', text)
        self.assertNotIn('<b>Имя</b>', text)


class BatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_limit_and_failure_do_not_lose_other_accounts(self):
        from services.batch_voting import run_batch
        active = maximum = 0
        lock = threading.Lock()
        def worker(account, cancelled):
            import time
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            try:
                time.sleep(0.02)
                if account['id'] == 2:
                    raise RuntimeError('Тестовый сбой')
                return {'success': True}
            finally:
                with lock:
                    active -= 1
        with patch('services.batch_voting.run_vote', side_effect=worker), patch.object(config, 'MAX_CONCURRENT_VOTES', 2):
            results = await run_batch(None, [{'id': n} for n in range(6)])
        self.assertEqual(len(results), 6)
        self.assertEqual(sum(r['success'] for r in results), 5)
        self.assertEqual(maximum, 2)

    async def test_cancelled_batch_never_calls_worker(self):
        from services.batch_voting import run_batch
        with patch('services.batch_voting.run_vote') as worker:
            results = await run_batch(None, [{'id': 1}], is_cancelled=lambda: True)
        worker.assert_not_called()
        self.assertTrue(results[0]['cancelled'])


class ProcessLockTests(unittest.TestCase):
    def test_venv_parent_is_not_a_second_bot_but_foreign_process_is(self):
        from utils import process_lock
        with tempfile.TemporaryDirectory() as folder:
            parent = SimpleNamespace(pid=777001, info={'name':'python.exe'},
                                     cmdline=lambda:['python.exe','main.py'], cwd=lambda:folder)
            other = SimpleNamespace(pid=777002, info={'name':'python.exe'},
                                    cmdline=lambda:['python.exe','main.py'], cwd=lambda:folder)
            current = SimpleNamespace(parents=lambda:[parent])
            with patch.object(process_lock,'LOCK_PATH',Path(folder)/'.pid'), \
                 patch('utils.process_lock.psutil.Process',return_value=current), \
                 patch('utils.process_lock.psutil.process_iter',return_value=[parent]):
                self.assertFalse(process_lock.bot_is_running())
            with patch.object(process_lock,'LOCK_PATH',Path(folder)/'.pid'), \
                 patch('utils.process_lock.psutil.Process',return_value=current), \
                 patch('utils.process_lock.psutil.process_iter',return_value=[parent,other]):
                self.assertTrue(process_lock.bot_is_running())
