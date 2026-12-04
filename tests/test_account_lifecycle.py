"""Проверка добавления и отключения аккаунтов без реальных входов и голосов."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from db import models
from tests.test_regressions import TempDatabaseMixin


class AccountInputTests(TempDatabaseMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        models.add_user(123, 'Тест')

    async def send(self, text, admin=False):
        from bot import handlers
        message = SimpleNamespace(text=text, from_user=SimpleNamespace(id=123, first_name='Тест'), reply=AsyncMock())
        with patch.object(handlers, 'is_admin_user', new=AsyncMock(return_value=admin)):
            await handlers.handle_text_message(None, message)
        return message

    async def test_account_with_spaces_is_not_silently_ignored(self):
        message = await self.send('test@example.com : Сложный пароль : Новый герой', admin=True)
        self.assertEqual(len(models.get_user_accounts(123)), 1)
        message.reply.assert_awaited()

    async def test_password_colon_is_preserved(self):
        await self.send('test@example.com:Сложный:пароль:Герой', admin=True)
        self.assertEqual(models.get_user_accounts(123)[0]['password'], 'Сложный:пароль')

    async def test_three_free_slots_accept_three_accounts_in_one_message(self):
        await self.send('\n'.join(f'test{i}@example.com:Пароль:Герой{i}' for i in range(3)))
        self.assertEqual(len(models.get_user_accounts(123)), 3)

    async def test_prompt_clears_old_delete_mode(self):
        from bot import handlers
        models.set_setting('delete_user_123', '1')
        callback = SimpleNamespace(from_user=SimpleNamespace(id=123), message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
        await handlers.prompt_user_add_account(None, callback)
        self.assertEqual(models.get_setting('delete_user_123'), '')
        await self.send('неправильный ввод')
        self.assertEqual(models.get_user_accounts(123), [])


class AccountLifecycleTests(TempDatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        models.add_user(123, 'Тест')
        self.account_id = models.add_account('test@example.com', 'Пароль', 'Герой', owner_tg_id=123)

    def test_site_lock_is_terminal_and_not_a_proxy_error(self):
        from engine.voter import VoteEngine
        error = 'Ошибка сайта: Ошибка!\nУчетная запись заблокирована, на ваш email отправлено письмо с инструкцией.'
        self.assertEqual(models._account_status_after_failed_vote(error), 'banned')
        engine = VoteEngine()
        engine.last_login_error = error
        with patch('config.USE_PROXY', False), patch.object(engine, '_create_driver'), \
             patch.object(engine, 'login', return_value=False) as login, patch.object(engine, 'close'), \
             patch.object(engine, '_capture_failure_screenshot', return_value=''):
            result = engine.run_account('test@example.com', 'Пароль', 'Герой')
        self.assertFalse(result['success'])
        self.assertEqual(login.call_count, 1)
        self.assertFalse(engine._should_mark_proxy_failed(error))

    def test_deleted_snapshot_cannot_launch_browser(self):
        from services.voting import run_vote
        account = models.get_account(self.account_id)
        models.delete_account(self.account_id)
        with patch('engine.voter.VoteEngine') as engine:
            result = run_vote(account)
        self.assertTrue(result['skipped'])
        engine.assert_not_called()

    def test_deletion_during_login_prevents_click(self):
        from services.voting import run_vote
        account = models.get_account(self.account_id)
        engine = MagicMock()
        def login_then_delete(**kwargs):
            models.delete_account(self.account_id)
            engine.before_submit()
            self.fail('Удалённому аккаунту разрешена отправка')
        engine.run_account.side_effect = login_then_delete
        with patch('engine.voter.VoteEngine', return_value=engine):
            result = run_vote(account)
        self.assertFalse(result['success'])
        self.assertFalse(result.get('uncertain'))
        self.assertEqual(models.get_db().execute('SELECT status FROM accounts WHERE id=?', (self.account_id,)).fetchone()[0], 'deleted')

    def test_late_result_never_reactivates_deleted_account(self):
        account = models.get_account(self.account_id)
        models.delete_account(self.account_id)
        models.save_vote_result(account, {'success': True})
        self.assertEqual(models.get_db().execute('SELECT status FROM accounts WHERE id=?', (self.account_id,)).fetchone()[0], 'deleted')

    def test_blocked_owner_cannot_launch_browser(self):
        from services.voting import run_vote
        models.ban_user(123)
        with patch('engine.voter.VoteEngine') as engine:
            self.assertTrue(run_vote(models.get_account(self.account_id))['skipped'])
        engine.assert_not_called()

    def test_blocked_account_report_does_not_promise_retry(self):
        from bot.vote_reports import report_rows, render_report
        account = models.get_account(self.account_id)
        models.save_vote_result(account, {'success': False, 'error': 'Учетная запись заблокирована'})
        day = models.get_now().date().isoformat()
        items = report_rows(123, day)
        text, _, _ = render_report(items, day)
        self.assertIn('повторы остановлены', text)
        self.assertNotIn('будет повтор', text)

    def test_deletion_cancels_task_before_send(self):
        from db.runtime import claim_task, begin_send
        task = claim_task('проверка удаления', 'vote', self.account_id)
        models.delete_account(self.account_id)
        with self.assertRaises(RuntimeError):
            begin_send(task['id'])

    def test_deleted_and_locked_accounts_do_not_enter_background_login_queue(self):
        from datetime import timedelta
        vote = models.add_vote(self.account_id, '29150', 'Герой')
        conn = models.get_db()
        conn.execute('UPDATE votes SET voted_at=? WHERE id=?', ((models.get_now()-timedelta(hours=4)).isoformat(), vote))
        conn.commit()
        self.assertEqual(len(models.get_unconfirmed_votes()), 1)
        models.update_account_status(self.account_id, 'banned')
        self.assertEqual(models.get_unconfirmed_votes(), [])
        models.delete_account(self.account_id)
        self.assertEqual(models.get_unconfirmed_votes(), [])

    def test_site_lock_during_history_check_stops_further_background_logins(self):
        import main
        from datetime import timedelta
        vote = models.add_vote(self.account_id, '29150', 'Герой')
        conn = models.get_db()
        conn.execute('UPDATE votes SET voted_at=? WHERE id=?', ((models.get_now()-timedelta(hours=4)).isoformat(), vote))
        conn.commit()
        engine = MagicMock()
        engine.login.return_value = False
        engine.last_login_error = 'Учетная запись заблокирована, на ваш email отправлено письмо с инструкцией.'
        with patch('config.USE_PROXY', False), patch('engine.voter.VoteEngine', return_value=engine):
            main.verify_votes_sync()
            main.verify_votes_sync()
        self.assertEqual(engine.login.call_count, 1)
        self.assertEqual(models.get_account(self.account_id)['status'], 'banned')
        row = conn.execute('SELECT status,check_count FROM votes WHERE id=?', (vote,)).fetchone()
        self.assertEqual((row['status'], row['check_count']), ('submitted', 0))

    def test_admin_account_list_fits_telegram_and_has_pages(self):
        from bot import handlers
        import asyncio
        for number in range(50):
            models.add_account(f'test{number}@example.com', 'Пароль', 'Персонаж' * 6, owner_tg_id=123)
        callback = SimpleNamespace(data='admin_accounts', message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
        asyncio.run(handlers.show_admin_accounts(None, callback))
        call = callback.message.edit_text.call_args
        self.assertLessEqual(len(call.args[0]), 4096)
        self.assertTrue(any(b.callback_data.startswith('admin_accounts:') for row in call.kwargs['reply_markup'].inline_keyboard for b in row))
