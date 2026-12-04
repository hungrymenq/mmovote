"""Защита настоящего формата истории, переходов дня и диагностики."""
import asyncio
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime

import config
from db import models
from tests.test_regressions import TempDatabaseMixin
from utils.mmotop_history import parse_vote_history_rows, match_votes_to_history


def site_page(day='14-10-2026', server='29150', nick='Персонаж', count='1*'):
    """Структура сохранённого снимка MMOTOP, личные данные заменены."""
    return f'''<table><thead><tr><th>Когда засчитан</th><th>Сервер</th>
    <th>Имя персонажа</th><th>Тип голоса</th><th>Количество</th></tr></thead>
    <tbody><tr><td>{day}, 04:25</td><td><a href="/servers/{server}">
    Fw-rebirth.com — Titanum</a></td><td>{nick}</td><td>Обычный</td>
    <td>{count}</td></tr></tbody></table>'''


class RealHistoryTests(unittest.TestCase):
    def test_real_columns_and_footnote_confirm_the_correct_server(self):
        rows = parse_vote_history_rows(site_page())
        vote = dict(id=1, voted_at='2026-10-14T04:00:00', nickname='Персонаж', server_id='29150')
        self.assertEqual(rows[0]['votes'], '1*')
        self.assertEqual(rows[0]['ip'], '')
        self.assertEqual(rows[0]['server_id'], '29150')
        self.assertEqual(list(match_votes_to_history([vote], rows)), [1])

    def test_other_server_cannot_confirm_the_same_nickname(self):
        vote = dict(id=1, voted_at='2026-10-14T04:00:00', nickname='Персонаж', server_id='999')
        self.assertEqual(match_votes_to_history([vote], parse_vote_history_rows(site_page())), {})

    def test_login_or_unknown_table_is_a_technical_error(self):
        for page in ['<html>Вход</html>', '<table><tbody></tbody></table>',
                     '<table><tbody><tr><td>14-10-2026</td><td>Сервер</td><td>Персонаж</td></tr></tbody></table>']:
            with self.subTest(page=page), self.assertRaises(ValueError):
                parse_vote_history_rows(page)

    def test_recognized_empty_history_is_valid(self):
        page = site_page()
        page = page[:page.index('<tbody>')] + '<tbody></tbody></table>'
        self.assertEqual(parse_vote_history_rows(page), [])

    def test_zero_with_footnote_does_not_confirm(self):
        vote = dict(id=1, voted_at='2026-10-14', nickname='Персонаж', server_id='29150')
        self.assertEqual(match_votes_to_history([vote], parse_vote_history_rows(site_page(count='0*'))), {})

    def test_reordered_columns_are_read_by_header(self):
        page = '''<table><tr><th>Количество</th><th>Имя персонажа</th><th>Сервер</th>
        <th>Когда засчитан</th><th>Тип голоса</th></tr><tr><td>1*</td><td>Персонаж</td>
        <td><a href="/servers/29150">Сервер</a></td><td>14-10-2026, 04:25</td><td>Обычный</td></tr></table>'''
        self.assertEqual(parse_vote_history_rows(page)[0]['nickname'], 'Персонаж')

    def test_known_server_without_link_is_supported_but_unknown_is_not(self):
        vote=dict(id=1,voted_at='2026-10-14',nickname='Персонаж',server_id=config.SERVER_ID)
        page=site_page(server=config.SERVER_ID)
        page=page.replace(f'<a href="/servers/{config.SERVER_ID}">','').replace('</a>','')
        self.assertEqual(list(match_votes_to_history([vote],parse_vote_history_rows(page))),[1])
        with self.assertRaises(ValueError):
            match_votes_to_history([vote],parse_vote_history_rows(page.replace('Fw-rebirth.com — Titanum','Неизвестный сервер')))


class DayBoundaryTests(TempDatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        models.add_user(123)
        models.get_db().execute("UPDATE users SET status='active',subscription_until='2099-01-01' WHERE tg_id=123")
        models.get_db().commit()
        self.account_id = models.add_account('test@example.com', 'Пароль', 'Персонаж', owner_tg_id=123)

    def add_pending(self, age):
        vote = models.add_vote(self.account_id, config.SERVER_ID, 'Персонаж')
        models.get_db().execute('UPDATE votes SET voted_at=? WHERE id=?',
                                ((models.get_now()-timedelta(hours=age)).isoformat(), vote))
        models.get_db().commit()
        return vote

    def test_old_unconfirmed_day_does_not_block_new_day_forever(self):
        self.add_pending(27)
        self.assertEqual([a['id'] for a in models.get_active_accounts()], [self.account_id])

    def test_recent_unconfirmed_send_does_not_block_next_day(self):
        with patch('db.models.get_now', return_value=models.get_now().replace(hour=2)):
            self.add_pending(4)
            self.assertEqual([a['id'] for a in models.get_active_accounts()], [self.account_id])

    def test_same_day_unconfirmed_vote_still_allows_attempt(self):
        self.add_pending(0)
        self.assertEqual([a['id'] for a in models.get_active_accounts()], [self.account_id])

    def test_explicit_cooldown_blocks_account_until_expiry(self):
        from services.voting import run_vote
        now = models.get_now()
        engine = MagicMock()
        engine.run_account.return_value = {
            'success': True,
            'already_voted': True,
            'next_vote_allowed': (now + timedelta(hours=3)).isoformat(),
        }
        with patch('db.models.get_now', return_value=now), patch('engine.voter.VoteEngine', return_value=engine):
            first = run_vote(models.get_account(self.account_id))
            self.assertTrue(first['success'])
            self.assertEqual(models.get_active_accounts(), [])
            second = run_vote(models.get_account(self.account_id))
        self.assertTrue(second['skipped'])
        engine.run_account.assert_called_once()

    def test_old_task_does_not_block_new_day_but_live_send_does(self):
        from db.runtime import claim_task, finish_task
        old_day = (models.get_now()-timedelta(days=2)).date().isoformat()
        task = claim_task(f'vote:{self.account_id}:{config.SERVER_ID}:{old_day}', 'vote', self.account_id)
        finish_task(task['id'], 'awaiting_confirm')
        self.assertEqual(len(models.get_active_accounts()), 1)
        models.get_db().execute("UPDATE task_queue SET state='sending'")
        models.get_db().commit()
        self.assertEqual(models.get_active_accounts(), [])

    def test_confirmed_yesterday_does_not_shift_new_daily_schedule(self):
        from utils.mmotop_history import match_votes_to_history
        from db.models import vote_block_reason
        with patch('db.models.get_now',return_value=datetime(2026,10,16,3)):
            vote=self.add_pending(8)
            row={'date':'15-10-2026','nickname':'Персонаж','votes':'1','status':'активен'}
            self.assertTrue(match_votes_to_history([dict(models.get_db().execute('SELECT * FROM votes WHERE id=?',(vote,)).fetchone())],[row]))
            self.assertTrue(models.confirm_vote(vote,row))
            self.assertEqual(len(models.get_active_accounts()),1)
            self.assertEqual(vote_block_reason(self.account_id,config.SERVER_ID),'')

    def test_confirmed_today_blocks_second_vote_while_unconfirmed_allows_retry(self):
        from services.voting import run_vote
        self.add_pending(27)
        engine = MagicMock()
        engine.run_account.return_value = {'success': True}
        with patch('engine.voter.VoteEngine', return_value=engine):
            self.assertTrue(run_vote(models.get_account(self.account_id))['success'])
            # Пока голос не подтверждён и сайт не дал кулдаун, повторная попытка разрешена
            second = run_vote(models.get_account(self.account_id))
            self.assertTrue(second['success'])
            vote_id = models.get_db().execute('SELECT MAX(id) FROM votes').fetchone()[0]
            models.confirm_vote(vote_id)
            third = run_vote(models.get_account(self.account_id))
        self.assertTrue(third['skipped'])
        self.assertEqual(engine.run_account.call_count, 2)


class VerificationSafetyTests(DayBoundaryTests):
    def test_real_page_confirms_and_returns_report_change(self):
        import main
        vote = self.add_pending(4)
        day = (models.get_now()-timedelta(hours=4)).strftime('%d-%m-%Y')
        engine = MagicMock()
        engine.driver.page_source = site_page(day=day, server=config.SERVER_ID)
        with patch.object(config,'USE_PROXY',False), patch('engine.voter.VoteEngine',return_value=engine):
            changes = main.verify_votes_sync()
        row = models.get_db().execute('SELECT confirmed,check_error FROM votes WHERE id=?',(vote,)).fetchone()
        self.assertEqual(row['confirmed'],1)
        self.assertEqual(row['check_error'],'')
        self.assertTrue(changes[0]['check_ok'])

    def test_unrecognized_page_does_not_increment_missing_vote_count(self):
        import main
        vote = self.add_pending(40)
        engine = MagicMock()
        engine.driver.page_source = '<html><h1>Вход</h1></html>'
        with patch.object(config,'USE_PROXY',False), patch('engine.voter.VoteEngine',return_value=engine):
            changes = main.verify_votes_sync()
        row = models.get_db().execute('SELECT status,check_count,check_error FROM votes WHERE id=?',(vote,)).fetchone()
        self.assertEqual(row['status'],'submitted')
        self.assertEqual(row['check_count'],0)
        self.assertIn('не распознана',row['check_error'])
        self.assertFalse(changes[0]['check_ok'])

    def test_valid_absence_rejects_and_returns_report_change(self):
        import main
        vote = self.add_pending(40)
        models.get_db().execute('UPDATE votes SET check_count=2 WHERE id=?',(vote,))
        models.get_db().commit()
        engine = MagicMock()
        engine.driver.page_source = site_page(day='01-01-2020', server=config.SERVER_ID)
        with patch.object(config,'USE_PROXY',False), patch('engine.voter.VoteEngine',return_value=engine):
            changes = main.verify_votes_sync()
        self.assertEqual(models.get_db().execute('SELECT status FROM votes WHERE id=?',(vote,)).fetchone()[0],'rejected')
        self.assertEqual([item['id'] for item in changes],[self.account_id])

    def test_recovery_is_precise_and_idempotent(self):
        from db.runtime import repair_history_regression
        vote = self.add_pending(40)
        conn = models.get_db()
        conn.execute("UPDATE votes SET voted_at='2026-10-14T04:00:00',status='rejected',attempt_key='task:99:1',"
                     "error='Голос не найден в истории MMOTOP после нескольких проверок' WHERE id=?",(vote,))
        conn.commit()
        self.assertEqual(repair_history_regression(),1)
        self.assertEqual(repair_history_regression(),0)
        row = conn.execute('SELECT status,confirmed FROM votes WHERE id=?',(vote,)).fetchone()
        self.assertEqual((row['status'],row['confirmed']),('uncertain',0))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action='history_layout_recovery'").fetchone()[0],1)

    def test_health_warns_about_massive_unconfirmed_results(self):
        from services.health import verification_health
        fixed = datetime(2026,10,16,20)
        with patch('db.models.get_now',return_value=fixed):
            self.add_pending(8)
            for number in range(2):
                account=models.add_account(f'test{number}@example.com','Пароль','Персонаж',owner_tg_id=123)
                vote=models.add_vote(account,config.SERVER_ID,'Персонаж')
                models.get_db().execute('UPDATE votes SET voted_at=? WHERE id=?',((fixed-timedelta(hours=8)).isoformat(),vote))
            models.get_db().commit()
            health=verification_health()
        self.assertEqual(health['overdue'],3)
        self.assertIn('Нет подтверждений',health['warning'])

    def test_failed_job_is_completed_but_not_successful(self):
        import main
        from bot import handlers
        with patch.object(config,'USE_PROXY',False), \
             patch('services.batch_voting.run_batch',new_callable=AsyncMock,return_value=[{'success':False}]), \
             patch.object(handlers,'voting_in_progress',False):
            asyncio.run(main._scheduled_vote_impl())
        self.assertTrue(models.get_setting('last_completed_vote_job'))
        self.assertFalse(models.get_setting('last_successful_vote_job'))

    def test_exhausted_hot_pool_does_not_scrape_sources(self):
        from utils import proxy
        with patch.object(proxy,'scrape_github_lists') as github, \
             patch.object(proxy,'scrape_geonode_proxies') as geonode:
            self.assertIsNone(proxy.get_working_proxy_for_vote())
        github.assert_not_called()
        geonode.assert_not_called()


class ReportChangesTests(TempDatabaseMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        self.account_id=models.add_account('test@example.com','Пароль','Персонаж',owner_tg_id=123)

    async def test_rejection_updates_same_message_without_confirmation(self):
        import main
        from bot import handlers,vote_reports
        admin=999
        client=MagicMock()
        client.send_message=AsyncMock(return_value=MagicMock(id=77))
        client.edit_message_text=AsyncMock()
        vote=models.add_vote(self.account_id,config.SERVER_ID,'Персонаж')
        day=models.get_now().date().isoformat()
        with patch.object(config,'ADMIN_IDS',[admin]):
            await vote_reports.refresh_report(client,admin,force=True)
            models.get_db().execute("UPDATE votes SET status='rejected' WHERE id=?",(vote,))
            models.get_db().commit()
            change={'id':self.account_id,'owner_tg_id':123,'voted_at':day+'T01:00:00','check_ok':True}
            with patch.object(main,'bot_app',client), patch.object(main,'verify_votes_sync',return_value=[change]), \
                 patch.object(handlers,'voting_in_progress',False), \
                 patch.object(handlers,'_try_acquire_file_vote_lock',return_value=123), \
                 patch.object(handlers,'_release_file_vote_lock'):
                await main.verify_votes()
        admin_sends=[call for call in client.send_message.call_args_list if call.args[0]==admin]
        self.assertEqual(len(admin_sends),1)
        self.assertIn('Ошибок: 1',client.edit_message_text.call_args.args[2])
        self.assertEqual(client.edit_message_text.call_args.args[1],77)

    async def test_diagnostic_is_visible_without_claiming_vote_was_lost(self):
        from bot.vote_reports import report_rows,render_report
        vote=models.add_vote(self.account_id,config.SERVER_ID,'Персонаж')
        models.defer_vote_check(vote,'Изменился формат истории')
        day=models.get_now().date().isoformat()
        rows=report_rows(123,day)
        self.assertEqual(rows[0]['status'],'check_failed')
        text,_,_=render_report(rows,day,admin=False)
        self.assertIn('отправка сохранена',text)
        self.assertIn('Ожидают: 1',text)

    async def test_manual_mass_check_does_not_send_individual_admin_notice(self):
        from bot import handlers
        models.add_vote(self.account_id,config.SERVER_ID,'Персонаж')
        client=MagicMock()
        client.send_message=AsyncMock(return_value=MagicMock(id=88))
        client.edit_message_text=AsyncMock()
        callback=MagicMock()
        callback.answer=AsyncMock()
        progress=MagicMock()
        progress.edit_text=AsyncMock()
        callback.message.edit_text=AsyncMock(return_value=progress)
        with patch.object(config,'ADMIN_IDS',[123]), \
             patch.object(handlers,'sync_check_admin_vote',return_value={'success':True,'newly_confirmed':True}):
            await handlers.handle_admin_check_vote_all(client,callback)
        self.assertEqual(client.send_message.await_count,1)
        self.assertIn('общий список',client.send_message.call_args.args[1])


class ProxyBudgetTests(unittest.TestCase):
    def test_shared_budget_counts_nested_checks(self):
        from utils.proxy_budget import ProxyBudget,ProxyBudgetExceeded,proxy_budget_scope
        from utils.proxy import check_proxy
        with proxy_budget_scope(ProxyBudget(checks=2,seconds=10)), patch('utils.proxy.requests.get',side_effect=OSError('Нет сети')) as request:
            check_proxy('http://192.0.2.1:80')
            check_proxy('http://192.0.2.2:80')
            calls=request.call_count
            with self.assertRaises(ProxyBudgetExceeded):
                check_proxy('http://192.0.2.3:80')
            self.assertEqual(request.call_count,calls)

    def test_expired_budget_does_not_start_network_request(self):
        from utils.proxy_budget import ProxyBudget,ProxyBudgetExceeded,proxy_budget_scope
        from utils.proxy import check_proxy
        with proxy_budget_scope(ProxyBudget(checks=2,seconds=0)), patch('utils.proxy.requests.get') as request:
            with self.assertRaises(ProxyBudgetExceeded):
                check_proxy('http://192.0.2.1:80')
            request.assert_not_called()

    def test_exhausted_budget_releases_reserved_proxy_without_penalty(self):
        from utils.proxy_budget import ProxyBudgetExceeded
        from utils import proxy
        with patch.object(config,'USE_PROXY',True), \
             patch.object(proxy,'check_proxy',side_effect=ProxyBudgetExceeded('Предел')), \
             patch.object(proxy,'release_proxy') as release, \
             patch.object(proxy,'update_proxy_status') as update:
            self.assertIsNone(proxy.resolve_and_verify_proxy('http://192.0.2.1:80'))
        release.assert_called_once_with('http://192.0.2.1:80')
        update.assert_not_called()


if __name__ == '__main__':
    unittest.main()
