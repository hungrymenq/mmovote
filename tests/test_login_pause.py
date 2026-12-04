"""Проверки страницы ошибки, паузы и счётчиков без обращений к MMOTOP."""
from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from db import models
from services.login_guard import LOGIN_ACCESS_RESTRICTED, LOGIN_PAGE_MISSING, login_page_error
from tests.test_regressions import TempDatabaseMixin


class LoginPageTests(unittest.TestCase):
    def test_error_page_detected_with_or_without_semantic_heading(self):
        self.assertEqual(login_page_error('MMOTOP', ['СТРАНИЦА\nНЕ НАЙДЕНА']), LOGIN_PAGE_MISSING)
        self.assertEqual(login_page_error('MMOTOP', [], 'СТРАНИЦА\nНЕ НАЙДЕНА\nНА ГЛАВНУЮ'), LOGIN_PAGE_MISSING)
        self.assertEqual(login_page_error('Just a moment...', []), LOGIN_ACCESS_RESTRICTED)
        self.assertEqual(login_page_error('Вход в MMOTOP', ['Вход'], 'Вход в аккаунт'), '')

    def test_browser_returns_exact_error_without_waiting_for_email(self):
        from engine.voter import VoteEngine
        engine = VoteEngine()
        engine.driver = MagicMock()
        engine.driver.title = 'MMOTOP'
        engine.driver.find_elements.return_value = [SimpleNamespace(text='СТРАНИЦА\nНЕ НАЙДЕНА')]
        with patch.object(engine, '_safe_get', return_value=True) as load, patch('engine.voter.WebDriverWait') as wait:
            self.assertFalse(engine.login('test@example.com', 'пароль'))
        self.assertEqual(engine.last_login_error, LOGIN_PAGE_MISSING)
        self.assertEqual(load.call_count, 2)
        load.assert_called_with(engine.login_url, max_retries=1, delay_base=2)
        wait.assert_not_called()

    def test_reload_can_continue_normal_login_when_form_returns(self):
        from engine.voter import VoteEngine
        engine = VoteEngine()
        engine.driver = MagicMock()
        engine.driver.current_url = engine.login_url
        email = MagicMock()
        def submit(*args):
            engine.driver.current_url = engine.login_url.replace('sign_in', 'profile')
        engine.driver.find_element.return_value.click.side_effect = submit
        with patch.object(engine, '_safe_get', return_value=True), \
             patch.object(engine, '_login_page_error', side_effect=[LOGIN_PAGE_MISSING, '']), \
             patch.object(engine, '_random_delay'), \
             patch('engine.voter.WebDriverWait') as wait:
            wait.return_value.until.return_value = email
            self.assertTrue(engine.login('test@example.com', 'пароль'))
        email.send_keys.assert_called_once_with('test@example.com')

    def test_access_restriction_does_not_trigger_reload(self):
        from engine.voter import VoteEngine
        engine = VoteEngine()
        engine.driver = MagicMock()
        engine.driver.title = 'Just a moment...'
        with patch.object(engine, '_safe_get', return_value=True) as load:
            self.assertFalse(engine.login('test@example.com', 'пароль'))
        self.assertEqual(engine.last_login_error, LOGIN_ACCESS_RESTRICTED)
        load.assert_called_once()


class LoginPauseTests(TempDatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        self.now = datetime(2026, 11, 19, 11, 0)
        models.add_user(123, 'Тест')
        conn = models.get_db()
        conn.execute("UPDATE users SET subscription_until='2300-01-01' WHERE tg_id=123")
        conn.commit()
        self.first = models.add_account('first@example.com', 'пароль', 'Первый', owner_tg_id=123)
        self.second = models.add_account('second@example.com', 'пароль', 'Второй', owner_tg_id=123)

    def test_unavailable_form_on_first_account_does_not_block_second_account(self):
        from bot.vote_reports import report_rows
        from services.login_guard import VOTE_FORM_BLOCKED
        from services.voting import run_vote

        engine = MagicMock()
        engine.run_account.side_effect = [
            {'success': False, 'error': VOTE_FORM_BLOCKED},
            {'success': True},
        ]
        with patch('db.models.get_now', return_value=self.now), patch('engine.voter.VoteEngine', return_value=engine):
            first_res = run_vote(models.get_account(self.first))
            second_res = run_vote(models.get_account(self.second))
            rows = report_rows(123, self.now.date().isoformat())
            self.assertFalse(first_res['success'])
            self.assertTrue(second_res['success'])
            self.assertEqual([row['status'] for row in rows], ['attempted', 'submitted'])
            self.assertFalse(models.get_setting('mmotop_vote_pause'))
            self.assertFalse(models.get_setting('mmotop_login_pause_until'))
        self.assertEqual(engine.run_account.call_count, 2)

    def test_no_response_after_click_preserves_record_and_allows_retry(self):
        from services.login_guard import VOTE_RESPONSE_UNKNOWN
        from services.voting import run_vote

        engine = MagicMock()
        def click_and_lose_response(**_):
            engine.before_submit()
            return {'success': False, 'uncertain': True, 'error': VOTE_RESPONSE_UNKNOWN}
        engine.run_account.side_effect = [
            click_and_lose_response(),
            {'success': True},
        ]
        with patch('db.models.get_now', return_value=self.now), patch('engine.voter.VoteEngine', return_value=engine):
            first_res = run_vote(models.get_account(self.first))
            second_res = run_vote(models.get_account(self.second))
            self.assertTrue(first_res['uncertain'])
            self.assertTrue(second_res['success'])
            self.assertIsNone(models.get_account(self.first)['next_vote_allowed'])
        self.assertEqual(engine.run_account.call_count, 2)

    def test_explicit_site_error_on_first_account_does_not_pause_second(self):
        from services.voting import run_vote
        from bot.vote_reports import report_rows

        engine = MagicMock()
        engine.run_account.side_effect = [
            {'success': False, 'error': LOGIN_PAGE_MISSING},
            {'success': True},
        ]
        with patch('db.models.get_now', return_value=self.now), patch('engine.voter.VoteEngine', return_value=engine):
            first_res = run_vote(models.get_account(self.first))
            second_res = run_vote(models.get_account(self.second))
            rows = report_rows(123, self.now.date().isoformat())
            self.assertFalse(first_res['success'])
            self.assertTrue(second_res['success'])
            self.assertEqual([row['status'] for row in rows], ['attempted', 'submitted'])
        self.assertEqual(engine.run_account.call_count, 2)

    def test_run_all_active_continues_on_account_exception_or_failure(self):
        from engine.voter import VoteEngine
        first_acc = models.get_account(self.first)
        second_acc = models.get_account(self.second)
        voter = VoteEngine()
        with (
            patch('db.models.get_active_accounts', return_value=[first_acc, second_acc]),
            patch('services.voting.run_vote', side_effect=[RuntimeError('Сбой'), {'success': True}]),
            patch('time.sleep'),
        ):
            results = voter.run_all_active()
        self.assertEqual(len(results), 2)
        self.assertFalse(results[0]['success'])
        self.assertTrue(results[1]['success'])

    def test_failures_increase_wait_and_keep_existing_attempts(self):
        from db.runtime import claim_task, finish_task

        with patch('db.models.get_now', return_value=self.now) as clock:
            key = 'vote:тест'
            for minutes in (15, 30, 60, 120, 240, 240):
                task = claim_task(key, 'vote', self.first)
                finish_task(task['id'], 'deferred', 'нет доступных рабочих прокси')
                self.assertIsNone(claim_task(key, 'vote', self.first))
                deadline = clock.return_value + timedelta(minutes=minutes)
                row = models.get_db().execute('SELECT next_attempt_at FROM task_queue WHERE id=?', (task['id'],)).fetchone()
                self.assertEqual(row['next_attempt_at'], deadline.isoformat())
                clock.return_value = deadline

    def test_verify_votes_continues_after_site_login_error(self):
        from main import verify_votes_sync
        from utils.mmotop_history import parse_vote_history_rows
        first_acc = models.get_account(self.first)
        second_acc = models.get_account(self.second)
        with patch('db.models.get_now', return_value=self.now - timedelta(hours=4)):
            models.save_vote_result(first_acc, {'success': True})
            v2 = models.save_vote_result(second_acc, {'success': True})
        engine1 = MagicMock()
        engine1.login.return_value = False
        engine1.last_login_error = LOGIN_PAGE_MISSING
        engine2 = MagicMock()
        engine2.login.return_value = True
        engine2._safe_get.return_value = True
        engine2.driver.page_source = (
            '<table><thead><tr><th>Когда засчитан</th><th>Сервер</th>'
            '<th>Имя персонажа</th><th>Тип голоса</th><th>Количество</th></tr></thead>'
            f'<tbody><tr><td>{(self.now - timedelta(hours=4)).strftime("%d-%m-%Y")}, 07:00</td>'
            '<td><a href="/servers/29150">Fw-rebirth.com — Titanum</a></td><td>Второй</td><td>Обычный</td><td>1</td></tr></tbody></table>'
        )
        with patch('db.models.get_now', return_value=self.now), \
             patch('config.USE_PROXY', False), \
             patch('engine.voter.VoteEngine', side_effect=[engine1, engine2]):
            updates = verify_votes_sync()
        self.assertEqual(len(updates), 2)
        confirmed = models.get_db().execute('SELECT confirmed FROM votes WHERE id=?', (v2,)).fetchone()['confirmed']
        self.assertEqual(confirmed, 1)

    def test_panel_reports_account_state_and_attempt_counts_separately(self):
        from bot.handlers import admin_vote_summary
        with patch('db.models.get_now', return_value=self.now), \
             patch('bot.handlers.get_now', return_value=self.now):
            first = models.get_account(self.first)
            second = models.get_account(self.second)
            for _ in range(3):
                models.save_vote_result(first, {'success': False, 'error': 'Сбой загрузки'})
            models.save_vote_result(first, {'success': True})
            models.save_vote_result(second, {'success': False, 'error': 'Сбой загрузки'})
            text = admin_vote_summary(123)
        self.assertIn('На сверке: `1`', text)
        self.assertIn('С ошибкой: `1`', text)
        self.assertIn('Записей: `5` · сбоев: `4`', text)


class VotePageSafetyTests(unittest.TestCase):
    def test_visible_manual_check_prevents_opening_submission(self):
        from engine.voter import VoteEngine
        from services.login_guard import VOTE_MANUAL_CHECK_REQUIRED

        engine = VoteEngine()
        engine.driver = MagicMock(current_url=engine.server_url)
        with (
            patch.object(engine, '_safe_get', return_value=True),
            patch.object(engine, '_check_mmotop_ban', return_value=False),
            patch.object(engine, '_login_page_error', return_value=''),
            patch.object(engine, '_human_check_visible', return_value=True),
            patch.object(engine, '_solve_qaptcha'),
            patch.object(engine, '_solve_turnstile'),
            patch.object(engine, '_human_check_unresolved', return_value=True),
            patch.object(engine, '_begin_submission') as begin,
        ):
            result = engine.vote('Герой')
        self.assertEqual(result['error'], VOTE_MANUAL_CHECK_REQUIRED)
        begin.assert_not_called()
        engine.driver.execute_script.assert_not_called()

    def test_reads_current_page_after_normal_click_without_second_navigation(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        engine.driver = MagicMock(current_url=engine.server_url)
        field, button = MagicMock(), MagicMock()
        engine.driver.find_elements.side_effect = lambda _, selector: [button if "type='submit'" in selector else field]
        with (
            patch.object(engine, '_safe_get', return_value=True) as load,
            patch.object(engine, '_check_mmotop_ban', return_value=False),
            patch.object(engine, '_login_page_error', return_value=''),
            patch.object(engine, '_human_check_visible', return_value=False),
            patch.object(engine, '_human_check_unresolved', return_value=False),
            patch.object(engine, '_vote_feedback', side_effect=['', 'ваш голос принят']),
        ):
            result = engine.vote('Герой')
        self.assertTrue(result['success'])
        self.assertNotIn('next_vote_allowed', result)
        field.send_keys.assert_called_once_with('Герой')
        button.click.assert_called_once()
        load.assert_called_once_with(engine.server_url, max_retries=3, delay_base=3)
        engine.driver.execute_script.assert_not_called()

    def test_explicit_site_cooldown_sets_next_vote_allowed(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        engine.driver = MagicMock(current_url=engine.server_url)
        now = datetime(2026, 12, 4, 5, 0, 0)
        with (
            patch('engine.voter.get_now', return_value=now),
            patch.object(engine, '_safe_get', return_value=True),
            patch.object(engine, '_check_mmotop_ban', return_value=False),
            patch.object(engine, '_login_page_error', return_value=''),
            patch.object(engine, '_vote_feedback', return_value='вы сможете проголосовать через 2 ч. 30 мин.'),
        ):
            result = engine.vote('Герой')
        self.assertTrue(result['success'])
        self.assertTrue(result['already_voted'])
        self.assertEqual(result['next_vote_allowed'], (now + timedelta(hours=2, minutes=30)).isoformat())

    def test_turnstile_without_iframe_clicks_container_and_fails_proxy_after_timeout(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        engine.driver = MagicMock(current_url=engine.server_url)
        container = MagicMock()
        container.find_elements.return_value = []
        engine.driver.execute_script.return_value = ''
        engine.driver.find_elements.return_value = []
        engine.driver.find_element.return_value = container

        now_val = [0.0]
        def fake_time():
            return now_val[0]
        def fake_sleep(sec):
            now_val[0] += float(sec)
        with patch('engine.voter.time.time', side_effect=fake_time), patch('engine.voter.time.sleep', side_effect=fake_sleep):
            ok = engine._solve_turnstile()
        self.assertFalse(ok)
        self.assertGreaterEqual(now_val[0], 25.0)
        container.click.assert_called_once()
        self.assertIn('Cloudflare Turnstile завис', engine.last_turnstile_error)
        self.assertTrue(engine._should_mark_proxy_failed(engine.last_turnstile_error))

    def test_delayed_charname_field_becomes_visible_and_is_filled(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        engine.driver = MagicMock(current_url=engine.server_url)
        hidden_field = MagicMock()
        hidden_field.is_displayed.return_value = False
        hidden_field.is_enabled.return_value = False
        ready_field = MagicMock()
        ready_field.is_displayed.return_value = True
        ready_field.is_enabled.return_value = True
        button = MagicMock()
        button.is_displayed.return_value = True
        button.is_enabled.return_value = True

        field_calls = [0]
        def find_elements(_, selector):
            if "type='submit'" in selector:
                return [button]
            field_calls[0] += 1
            return [hidden_field] if field_calls[0] < 3 else [ready_field]

        engine.driver.find_elements.side_effect = find_elements
        with (
            patch.object(engine, '_safe_get', return_value=True),
            patch.object(engine, '_check_mmotop_ban', return_value=False),
            patch.object(engine, '_login_page_error', return_value=''),
            patch.object(engine, '_human_check_visible', return_value=False),
            patch.object(engine, '_human_check_unresolved', return_value=False),
            patch.object(engine, '_vote_feedback', side_effect=['', 'ваш голос принят']),
        ):
            result = engine.vote('Герой')
        self.assertTrue(result['success'])
        ready_field.clear.assert_called_once()
        ready_field.send_keys.assert_called_once_with('Герой')


class ScheduledManualCheckTests(TempDatabaseMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        self.now = datetime(2026, 12, 4, 3)

    async def test_scheduled_run_is_not_blocked_by_legacy_pause_settings(self):
        import main

        models.set_setting('mmotop_vote_pause', '2099-01-01T00:00:00|старая пауза')
        models.set_setting('mmotop_login_pause_until', '2099-01-01T00:00:00')
        client = AsyncMock()
        with (
            patch('db.models.get_now', return_value=self.now),
            patch('db.models.get_active_accounts', return_value=[{'id': 1}]),
            patch('config.ADMIN_IDS', [123]),
            patch('config.USE_PROXY', False),
            patch.object(main, 'bot_app', client),
            patch('services.batch_voting.run_batch', return_value=[{'success': True}]) as batch,
        ):
            await main._scheduled_vote_impl()
        batch.assert_awaited_once()

    async def test_preparation_is_not_repeated_at_daily_launch(self):
        import main

        initial = self.now - timedelta(minutes=30)
        with (
            patch('db.models.get_now', return_value=initial) as clock,
            patch('db.models.get_active_accounts', return_value=[{'id': 1}]),
            patch('services.proxy_pool.prepare_proxy_pool', return_value={'checked': 500, 'safe': 0}) as prepare,
        ):
            await main.pre_vote_proxy_check()
            clock.return_value = self.now
            await main.pre_vote_proxy_check()
        prepare.assert_called_once_with(1)
