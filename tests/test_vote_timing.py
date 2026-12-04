"""Граница дня, сроки сверки и время в Telegram на выдуманных данных."""
from datetime import datetime, timedelta
import unittest
from unittest.mock import MagicMock, patch

from db import models
from tests.test_history_safety import site_page
from tests.test_regressions import TempDatabaseMixin


class MidnightTests(TempDatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        models.add_user(123, 'Тест')
        conn = models.get_db()
        conn.execute("UPDATE users SET subscription_until='2300-01-01' WHERE tg_id=123")
        conn.commit()
        self.account_id = models.add_account('test@example.com', 'Пароль', 'Персонаж', owner_tg_id=123)
        self.account = models.get_account(self.account_id)
        self.cutoff = datetime(2026, 11, 19, 23, 55)

    def record_submission(self, voted_at):
        with patch('db.models.get_now', return_value=voted_at):
            return models.save_vote_result(self.account, {'success': True})

    def test_soft_window_allows_manual_and_background_near_midnight(self):
        from bot.handlers import _sync_check_vote_history, sync_run_screenshot_for_account
        from main import verify_votes_sync
        from services.vote_timing import window_closed
        from services.voting import run_vote

        engine = MagicMock()
        engine.run_account.return_value = {'success': True}
        with patch('db.models.get_now', return_value=self.cutoff), \
             patch('bot.handlers.get_now', return_value=self.cutoff), \
             patch('config.USE_PROXY', False), \
             patch('engine.voter.VoteEngine', return_value=engine):
            self.assertFalse(window_closed(self.cutoff.date()))
            result = run_vote(self.account)
            self.assertTrue(result['success'])
            self.assertEqual(verify_votes_sync(), [])
            engine.login.return_value = True
            engine._safe_get.return_value = True
            engine.driver.page_source = site_page(day='19-11-2026', server=self.account['server_id'])
            self.assertEqual(_sync_check_vote_history(self.account)['status'], 'confirmed')
            self.assertTrue(sync_run_screenshot_for_account(self.account, self.account_id)['success'])

    def test_vote_crossing_midnight_completes_normally(self):
        from services.voting import run_vote

        engine = MagicMock()
        before = self.cutoff - timedelta(seconds=1)
        with patch('db.models.get_now', return_value=before) as clock, \
             patch('engine.voter.VoteEngine', return_value=engine):
            def during_vote(**kwargs):
                engine.before_submit()
                clock.return_value = self.cutoff + timedelta(minutes=6)
                self.assertFalse(kwargs['is_cancelled']())
                return {'success': True}
            engine.run_account.side_effect = during_vote
            self.assertTrue(run_vote(self.account)['success'])
        conn = models.get_db()
        self.assertEqual(tuple(conn.execute('SELECT voted_at,status FROM votes').fetchone()), (before.isoformat(), 'submitted'))

    def test_history_crossing_cutoff_confirms_without_aborting(self):
        from main import verify_votes_sync
        vote = self.record_submission(datetime(2026, 11, 19, 20, 50))
        engine = MagicMock()
        engine.driver.page_source = site_page(day='19-11-2026', server=self.account['server_id'])
        with patch('db.models.get_now', return_value=self.cutoff-timedelta(seconds=1)) as clock, \
             patch('config.USE_PROXY', False), patch('engine.voter.VoteEngine', return_value=engine):
            def finish_after_cutoff(*args):
                clock.return_value = self.cutoff
                return True
            engine._safe_get.side_effect = finish_after_cutoff
            verify_votes_sync()
            conn = models.get_db()
            self.assertEqual(tuple(conn.execute('SELECT vote_day,vote_id FROM vote_confirmations').fetchone()), ('2026-11-19', vote))

    def test_manual_history_after_midnight_updates_yesterday_without_confirming_today(self):
        from bot.handlers import _sync_check_vote_history
        vote = self.record_submission(datetime(2026, 11, 19, 21, 0))
        engine = MagicMock()
        engine.driver.page_source = site_page(day='19-11-2026', server=self.account['server_id'])
        now = datetime(2026, 11, 20, 0, 5)
        with patch('db.models.get_now', return_value=now), patch('bot.handlers.get_now', return_value=now), \
             patch('config.USE_PROXY', False), patch('engine.voter.VoteEngine', return_value=engine):
            result = _sync_check_vote_history(self.account)
        self.assertEqual(result['status'], 'not_found')
        self.assertIn('Отправка за 19.11 найдена', result['error'])
        self.assertEqual(result['updated_days'], {'2026-11-19'})
        conn = models.get_db()
        self.assertEqual(tuple(conn.execute('SELECT vote_day,vote_id FROM vote_confirmations').fetchone()), ('2026-11-19', vote))

    def test_technical_history_waits_twenty_minutes_while_empty_history_waits_three_hours(self):
        now = datetime(2026, 11, 19, 20, 0)
        vote = self.record_submission(now-timedelta(hours=5))
        with patch('db.models.get_now', return_value=now) as clock:
            models.defer_vote_check(vote, 'Не удалось открыть историю голосов')
            clock.return_value = now + timedelta(minutes=19, seconds=59)
            self.assertEqual(models.get_unconfirmed_votes(), [])
            clock.return_value = now + timedelta(minutes=20)
            self.assertEqual([row['id'] for row in models.get_unconfirmed_votes()], [vote])
            models.mark_vote_not_found(vote)
            clock.return_value = now + timedelta(minutes=50)
            self.assertEqual(models.get_unconfirmed_votes(), [])

    def test_report_shows_public_reason_and_both_retry_types_with_dates(self):
        from bot.vote_reports import render_report, report_rows
        from db.runtime import claim_task
        from services.login_guard import LOGIN_FORM_TIMEOUT
        now = datetime(2026, 11, 19, 20, 30)
        second = models.add_account('second@example.com', 'Пароль', 'Второй', owner_tg_id=123)
        vote = self.record_submission(datetime(2026, 11, 19, 20, 56))
        with patch('db.models.get_now', return_value=now) as clock:
            task = claim_task(f"vote:{second}:{self.account['server_id']}:2026-11-19", 'vote', second)
            models.save_vote_result(models.get_account(second), {'success': False, 'error': LOGIN_FORM_TIMEOUT,
                                                                  'task_id': task['id'], 'task_state': 'failed'})
            clock.return_value = datetime(2026, 11, 19, 21, 0)
            text, _, _ = render_report(report_rows(123, '2026-11-19'), '2026-11-19', admin=False)
            self.assertIn('Вход: форма отсутствует', text)
            self.assertIn('повтор не раньше 22:00 МСК', text)
            self.assertIn('сверка не раньше 20.11 00:00 МСК', text)
