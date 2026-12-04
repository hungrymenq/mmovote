"""Регрессии реальных отказов подбора прокси: браузер, старый пул, очередь."""
import unittest
import threading
from datetime import timedelta
from unittest.mock import patch
from tests.test_regressions import TempDatabaseMixin
from db import models


class ProxyTimeTests(unittest.TestCase):
    def test_browser_time_does_not_exhaust_next_proxy_lookup(self):
        from utils.proxy_budget import ProxyBudget, bounded_proxy_search, proxy_budget_scope, current_budget
        clock=[100.0]
        @bounded_proxy_search
        def lookup():
            current_budget().take()
            clock[0]+=2
            return 'Рабочий прокси'
        with patch('utils.proxy_budget.time.monotonic',side_effect=lambda:clock[0]):
            with proxy_budget_scope(ProxyBudget(checks=4,seconds=10)):
                self.assertEqual(lookup(),'Рабочий прокси')
                clock[0]+=120  # Браузер работал две минуты, поиска в это время не было.
                self.assertEqual(lookup(),'Рабочий прокси')


class FreshPoolTests(TempDatabaseMixin,unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()

    def test_stale_working_proxy_is_rechecked_before_it_counts_as_ready(self):
        from services.proxy_pool import prepare_proxy_pool, safe_group_count
        address='http://192.0.2.1:80'
        models.add_proxy(address)
        conn=models.get_db()
        conn.execute("UPDATE proxies SET status='working',exit_ip='203.0.113.1',last_checked='2000-01-01',next_check_at='2300-01-01'")
        conn.commit()
        self.assertEqual(safe_group_count(30),0)
        with patch('utils.proxy.scrape_github_lists',return_value=[]), \
             patch('utils.proxy.scrape_geonode_proxies',return_value=[]), \
             patch('utils.proxy.check_proxy',return_value=(True,30,'203.0.113.1','http')) as check:
            result=prepare_proxy_pool(1)
        self.assertEqual(result['safe'],1)
        check.assert_called_once()

    def test_candidate_limit_counts_actual_checks_and_keeps_requested_target(self):
        from services.proxy_pool import prepare_proxy_pool
        for number in range(1,35):models.add_proxy(f'http://192.0.2.{number}:80')
        def check(address,timeout=8):
            from utils.proxy import parse_proxy
            number=parse_proxy(address)['host'].rsplit('.',1)[1]
            return True,30,f'203.0.{number}.1','http'
        with patch('utils.proxy.scrape_github_lists',return_value=[]), \
             patch('utils.proxy.scrape_geonode_proxies',return_value=[]), \
             patch('utils.proxy.check_proxy',side_effect=check), \
             patch('config.PROXY_PREPARE_LIMIT',25),patch('config.PROXY_POOL_TARGET',200):
            result=prepare_proxy_pool(1)
        self.assertEqual(result,{'checked':25,'safe':25,'target':200})

    def test_many_ports_of_one_host_do_not_displace_other_hosts(self):
        from services.proxy_pool import prepare_proxy_pool
        addresses=[f'http://192.0.2.1:{port}' for port in range(8000,8025)]
        addresses+=['http://198.51.100.1:80','http://203.0.113.1:80']
        checked=[]
        def check(address,timeout=8):
            checked.append(address)
            return False,0,'',''
        with patch('utils.proxy.scrape_github_lists',return_value=addresses), \
             patch('utils.proxy.scrape_geonode_proxies',return_value=[]), \
             patch('utils.proxy.check_proxy',side_effect=check),patch('config.PROXY_PREPARE_LIMIT',20):
            prepare_proxy_pool(1)
        self.assertIn(addresses[-1],checked)
        self.assertIn(addresses[-2],checked)

    def test_fresh_sources_are_not_blocked_by_old_untested_backlog(self):
        from services.proxy_pool import prepare_proxy_pool
        from utils import proxy
        for n in range(1,50):
            models.add_proxy(f'http://192.0.2.{n}:80')
        fresh='http://198.51.100.1:80'
        def check(address,timeout=8):
            return (True,30,'203.0.113.1','http') if address==fresh else (False,0,'','')
        with patch.object(proxy,'scrape_github_lists',return_value=[fresh]) as source, \
             patch.object(proxy,'scrape_geonode_proxies',return_value=[]), \
             patch.object(proxy,'check_proxy',side_effect=check), \
             patch('config.PROXY_PREPARE_LIMIT',20):
            result=prepare_proxy_pool(1)
        source.assert_called_once()
        self.assertEqual(result['safe'],1)

    def test_temporary_ip_reservation_does_not_use_daily_ip(self):
        p='http://192.0.2.1:80'
        models.add_proxy(p)
        self.assertTrue(models.reserve_proxy_exit_ip(p,'203.0.113.1'))
        conn=models.get_db()
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM proxy_ip_usage').fetchone()[0],0)
        self.assertIsNone(conn.execute('SELECT last_used FROM proxies').fetchone()[0])
        models.release_proxy(p)
        self.assertTrue(models.reserve_proxy_exit_ip('http://192.0.2.2:80','203.0.113.1'))

    def test_due_failed_fresh_candidate_has_priority_over_old_untested(self):
        from services.proxy_pool import prepare_proxy_pool
        from utils import proxy
        for number in range(1,40):models.add_proxy(f'http://192.0.2.{number}:80')
        fresh='http://198.51.100.1:80'
        models.add_proxy(fresh)
        models.get_db().execute("UPDATE proxies SET status='failed',next_check_at='2000-01-01' WHERE proxy=?",(fresh,))
        models.get_db().commit()
        checked=[]
        def check(address,timeout=8):
            checked.append(address)
            return (True,20,'203.0.113.1','http') if address==fresh else (False,0,'','')
        with patch.object(proxy,'scrape_github_lists',return_value=[fresh]), \
             patch.object(proxy,'scrape_geonode_proxies',return_value=[]), \
             patch.object(proxy,'check_proxy',side_effect=check),patch('config.PROXY_PREPARE_LIMIT',20):
            prepare_proxy_pool(1)
        self.assertIn(fresh,checked)

    def test_actual_submission_promotes_reservation_and_keeps_daily_protection(self):
        from engine.voter import VoteEngine
        p='http://192.0.2.1:80'
        models.add_proxy(p)
        self.assertTrue(models.reserve_proxy_exit_ip(p,'203.0.113.1'))
        engine=VoteEngine()
        engine._voting_proxy=p
        engine.exit_ip='203.0.113.1'
        engine._begin_submission()
        self.assertTrue(engine._submit_started)
        self.assertEqual(models.get_db().execute('SELECT COUNT(*) FROM proxy_ip_usage').fetchone()[0],1)
        self.assertEqual(models.get_db().execute('SELECT COUNT(*) FROM proxy_ip_reservations').fetchone()[0],0)
        models.release_proxy(p)
        self.assertFalse(models.reserve_proxy_exit_ip('http://192.0.2.2:80','203.0.113.1'))

    def test_failed_persistence_never_consumes_ip_or_enables_submit(self):
        from engine.voter import VoteEngine
        from unittest.mock import Mock
        engine=VoteEngine()
        engine._voting_proxy='http://192.0.2.1:80'
        engine.exit_ip='203.0.113.1'
        models.reserve_proxy_exit_ip(engine._voting_proxy,engine.exit_ip)
        engine.before_submit=Mock(side_effect=RuntimeError('БД недоступна'))
        with self.assertRaises(RuntimeError):
            engine._begin_submission()
        self.assertFalse(engine._submit_started)
        self.assertEqual(models.get_db().execute('SELECT COUNT(*) FROM proxy_ip_usage').fetchone()[0],0)

    def test_capacity_excludes_other_endpoint_with_reserved_ip(self):
        from services.proxy_pool import safe_group_count
        for number in (1,2):
            models.add_proxy(f'http://192.0.2.{number}:80')
        models.get_db().execute("UPDATE proxies SET status='working',exit_ip='203.0.113.1',exit_subnet='203.0.113.0/24'")
        models.get_db().commit()
        self.assertEqual(safe_group_count(),1)
        models.reserve_proxy_exit_ip('http://192.0.2.1:80','203.0.113.1')
        self.assertEqual(safe_group_count(),0)
        self.assertIsNone(models.reserve_next_working_proxy())

    def test_two_threads_cannot_share_reserved_ip_even_with_same_proxy(self):
        barrier=threading.Barrier(2)
        results=[]
        def reserve():
            barrier.wait()
            results.append(models.reserve_proxy_exit_ip('http://192.0.2.1:80','203.0.113.1'))
            models.get_db().close();models._local.conn=None
        threads=[threading.Thread(target=reserve) for _ in range(2)]
        for thread in threads:thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(results),[False,True])

    def test_expired_temporary_reservation_can_be_reused(self):
        p='http://192.0.2.1:80'
        self.assertTrue(models.reserve_proxy_exit_ip(p,'203.0.113.1'))
        models.get_db().execute('UPDATE proxy_ip_reservations SET expires_at=?',((models.get_now()-timedelta(minutes=1)).isoformat(),))
        models.get_db().commit()
        self.assertTrue(models.reserve_proxy_exit_ip('http://192.0.2.2:80','203.0.113.1'))

    def test_proxy_wait_is_not_saved_as_account_error_or_sent_vote(self):
        from services.voting import run_vote
        from unittest.mock import MagicMock
        from bot.vote_reports import report_rows
        from db.runtime import claim_task
        models.add_user(123)
        account_id=models.add_account('test@example.com','Пароль','Персонаж',owner_tg_id=123)
        engine=MagicMock()
        engine.run_account.return_value={'success':False,'error':'нет доступных рабочих прокси'}
        with patch('engine.voter.VoteEngine',return_value=engine):
            run_vote(models.get_account(account_id))
        conn=models.get_db()
        self.assertEqual(conn.execute('SELECT status FROM votes').fetchone()[0],'deferred')
        task=conn.execute('SELECT * FROM task_queue').fetchone()
        self.assertEqual(task['state'],'deferred')
        self.assertIsNone(claim_task(task['task_key'],'vote',account_id))
        self.assertEqual(models.get_active_accounts(),[])
        self.assertEqual(report_rows(123,models.get_now().date().isoformat())[0]['status'],'deferred')
        self.assertEqual(models.get_today_stats()['deferred'],1)
        self.assertEqual(models.get_today_stats()['errors'],0)

    def test_final_validation_has_one_check_left_after_candidate_search(self):
        from utils.proxy_budget import ProxyBudget,proxy_budget_scope,current_budget
        from utils import proxy
        p='http://192.0.2.1:80'
        models.add_proxy(p)
        def check(address,timeout=8):
            current_budget().take()
            return True,20,'203.0.113.1','http'
        with patch.object(proxy,'check_proxy',side_effect=check),patch('config.USE_PROXY',True), \
             proxy_budget_scope(ProxyBudget(checks=2,seconds=10)):
            self.assertEqual(proxy.resolve_and_verify_proxy('',claim_for_vote=True),p)
