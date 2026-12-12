import logging
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

logging.basicConfig(level=logging.INFO, handlers=[logging.StreamHandler(sys.stdout)])

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import config


class IsolatedDBTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_db = config.DATABASE
        self.orig_key = config.DB_ENCRYPTION_KEY
        self.orig_use_proxy = config.USE_PROXY
        self.orig_ignore_ip = config.IGNORE_IP_LIMIT
        config.DATABASE = str(Path(self.tmpdir.name) / "test.db")
        from cryptography.fernet import Fernet
        config.DB_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
        config.USE_PROXY = True
        config.IGNORE_IP_LIMIT = False
        from db.models import close_db, init_db
        close_db()
        init_db()

    def tearDown(self):
        from db.models import close_db
        close_db()
        config.DATABASE = self.orig_db
        config.DB_ENCRYPTION_KEY = self.orig_key
        config.USE_PROXY = self.orig_use_proxy
        config.IGNORE_IP_LIMIT = self.orig_ignore_ip
        self.tmpdir.cleanup()


class AuditFixesTest(IsolatedDBTestCase):
    def test_imports_clean(self):
        import main  # noqa: F401
        import watchdog  # noqa: F401
        import vote_now  # noqa: F401
        import bot.handlers  # noqa: F401
        import bot.operations  # noqa: F401
        import bot.vote_reports  # noqa: F401
        import engine.promo_voter  # noqa: F401
        import engine.voter  # noqa: F401
        import engine.vote_process  # noqa: F401
        import services.voting  # noqa: F401
        import services.batch_voting  # noqa: F401
        import services.proxy_pool  # noqa: F401
        import utils.discord_parser  # noqa: F401
        import utils.proxy  # noqa: F401

    def test_socks5_supported_socks4_blocked_and_parse_proxy(self):
        from db.models import add_account, add_user
        from utils.proxy import parse_proxy, assign_proxy_to_account
        from engine.browser_factory import _resolve_proxy

        p_s5 = parse_proxy("socks5://user:pass@1.2.3.4:1080")
        self.assertIsNotNone(p_s5)
        self.assertEqual(p_s5["str"], "socks5://user:pass@1.2.3.4:1080")
        p_s5h = parse_proxy("socks5h://user:pass@1.2.3.4:1080")
        self.assertEqual(p_s5h["str"], "socks5://user:pass@1.2.3.4:1080")
        p_gl = parse_proxy("USA 25ms socks5 elite 1.2.3.4:1080")
        self.assertEqual(p_gl["str"], "socks5://1.2.3.4:1080")

        self.assertIsNone(parse_proxy("socks4://1.2.3.4:1080"))
        self.assertIsNone(parse_proxy("1.2.3.4:99999"))
        self.assertIsNone(parse_proxy("1.2.3.4:0"))

        p1 = parse_proxy("1.2.3.4:1080")
        self.assertEqual(p1["str"], "socks5://1.2.3.4:1080")
        p2 = parse_proxy("socks5:secret@1.2.3.4:8080")
        self.assertEqual(p2["str"], "http://socks5:secret@1.2.3.4:8080")
        p3 = parse_proxy("https://u:p@5.6.7.8:8443")
        self.assertEqual(p3["str"], "https://u:p@5.6.7.8:8443")
        p4 = parse_proxy("5.6.7.8:3128:u:p")
        self.assertEqual(p4["str"], "http://u:p@5.6.7.8:3128")

        with self.assertRaises(ValueError):
            _resolve_proxy({"scheme": "socks4", "host": "1.2.3.4", "port": "1080"})

        add_user(101, "u0")
        aid = add_account("bind@example.com", "secret", "BindNick", owner_tg_id=101)
        self.assertTrue(assign_proxy_to_account(aid, "socks5://1.2.3.4:1080"))
        self.assertFalse(assign_proxy_to_account(aid, "socks4://1.2.3.4:1080"))

    def test_socks_db_migration_and_private_proxy_isolation(self):
        from db.models import (
            add_account, add_user, get_db, reserve_next_working_proxy,
            reserve_working_proxy_for_check, get_now,
        )
        from db.runtime import migrate_runtime
        from utils.proxy import check_proxy
        from utils.proxy_budget import ProxyBudget, ProxyBudgetExceeded, proxy_budget_scope

        conn = get_db()
        conn.execute("INSERT INTO proxies(proxy, type, status) VALUES ('socks4://9.9.9.9:1080', 'socks4', 'working')")
        conn.execute("INSERT INTO proxies(proxy, type, status) VALUES ('socks5://9.9.9.8:1080', 'socks5', 'working')")
        add_user(111, "u1")
        acc4 = add_account("a4@example.com", "secret123", "NickA4", owner_tg_id=111, proxy="socks4://8.8.8.8:1080")
        acc5 = add_account("a5@example.com", "secret123", "NickA5", owner_tg_id=111, proxy="socks5://7.7.7.7:1080")
        conn.commit()

        migrate_runtime(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM proxies").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT proxy FROM proxies").fetchone()[0], "socks5://9.9.9.8:1080")
        self.assertEqual(conn.execute("SELECT proxy FROM accounts WHERE id=?", (acc4,)).fetchone()[0], "")
        self.assertEqual(conn.execute("SELECT proxy FROM accounts WHERE id=?", (acc5,)).fetchone()[0], "socks5://7.7.7.7:1080")
        conn.execute("DELETE FROM proxies")
        conn.commit()

        # Personal proxy check with save_to_pool=False must not leak into proxies table
        fake_resp = MagicMock(status_code=200, text="93.184.217.10")
        fake_resp.json.side_effect = ValueError()
        with patch("utils.proxy.requests.get", return_value=fake_resp):
            ok, _ms, ip, proto = check_proxy("http://priv:pass@93.184.217.10:8080", save_to_pool=False)
        self.assertTrue(ok)
        self.assertEqual(ip, "93.184.217.10")
        self.assertEqual(proto, "http")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM proxies").fetchone()[0], 0)

        # Even if a personal proxy is in proxies table, reserve_* must skip it
        conn.execute(
            "INSERT INTO proxies(proxy, type, status, exit_ip, exit_subnet, last_checked) VALUES (?,?,?,?,?,?)",
            ("http://priv:pass@93.184.217.10:8080", "http", "working", "93.184.217.10", "93.184.217.0/24", get_now().isoformat()),
        )
        conn.execute("UPDATE accounts SET proxy=? WHERE id=?", ("http://priv:pass@93.184.217.10:8080", acc5))
        conn.commit()
        self.assertIsNone(reserve_next_working_proxy())
        self.assertIsNone(reserve_working_proxy_for_check())

        # ProxyBudgetExceeded inside check_proxy must propagate
        budget = ProxyBudget(checks=1, seconds=0.05)
        with proxy_budget_scope(budget):
            with self.assertRaises(ProxyBudgetExceeded):
                check_proxy("http://1.2.3.4:8080")

    def test_vote_idempotency_and_ip_usage(self):
        from db.models import add_account, add_user, get_active_accounts, get_db, vote_block_reason
        from services.voting import run_vote

        add_user(222, "u2")
        acc_id = add_account("v@example.com", "secret123", "Voter1", owner_tg_id=222)
        acc = {"id": acc_id, "email": "v@example.com", "password": "secret123", "nickname": "Voter1", "server_id": config.SERVER_ID, "proxy": ""}

        def fake_run_account(self_engine, **kwargs):
            if self_engine.before_submit:
                self_engine.before_submit()
            return {"success": True, "already_voted": False, "proxy": "http://198.51.100.5:8080", "exit_ip": "198.51.100.5"}

        with patch("engine.voter.VoteEngine.run_account", new=fake_run_account):
            res1 = run_vote(acc)
        self.assertTrue(res1["success"])
        self.assertEqual(res1["task_state"], "awaiting_confirm")

        conn = get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM proxy_ip_usage WHERE exit_ip='198.51.100.5'").fetchone()[0], 1)
        self.assertEqual(vote_block_reason(acc_id, config.SERVER_ID), "awaiting_confirm")
        self.assertEqual(get_active_accounts(ignore_backoff=True), [])

        with patch("engine.voter.VoteEngine.run_account", side_effect=AssertionError("Must not run twice!")):
            res2 = run_vote(acc)
        self.assertTrue(res2["skipped"])
        self.assertTrue(res2.get("awaiting_confirm"))

    def test_vote_engine_checks_and_before_submit_guard(self):
        from engine.voter import VoteEngine
        from engine import vote_process
        from services.login_guard import LOGIN_ACCESS_RESTRICTED

        # 1. solve_turnstile accepts max_wait_sec
        page = MagicMock()
        page.evaluate.return_value = "tok123"
        self.assertEqual(vote_process.solve_turnstile(page, max_wait_sec=5), "already_solved")

        # 2. login detects already-authenticated redirect even without #user_email
        eng = VoteEngine()
        eng.page = MagicMock()
        eng.page.url = "https://all.mmotop.ru/"
        eng.page.title.return_value = "MMOTOP"
        eng.page.content.return_value = "<html><body>Profile</body></html>"
        eng.page.locator.return_value.count.return_value = 0
        eng.page.locator.return_value.all.return_value = []
        with patch.object(eng, "_safe_get", return_value=True):
            self.assertTrue(eng.login("a@b.ru", "pass123"))

        # 3. login detects Cloudflare even without #user_email
        eng2 = VoteEngine()
        eng2.page = MagicMock()
        eng2.page.url = "https://all.mmotop.ru/users/sign_in"
        eng2.page.title.return_value = "Just a moment..."
        eng2.page.locator.return_value.count.return_value = 0
        eng2.page.locator.return_value.all.return_value = []
        with patch.object(eng2, "_safe_get", return_value=True):
            self.assertFalse(eng2.login("a@b.ru", "pass123"))
            self.assertEqual(eng2.last_login_error, LOGIN_ACCESS_RESTRICTED)

        # 4. vote detects already_voted even without .Slider, and aborts on before_submit error
        eng3 = VoteEngine()
        eng3.page = MagicMock()
        eng3.page.url = "https://all.mmotop.ru/servers/29150/votes/new"
        eng3.page.content.return_value = "Вы уже голосовали сегодня"
        eng3.page.locator.return_value.count.return_value = 0
        with patch.object(eng3, "_safe_get", return_value=True):
            res = eng3.vote("Nick")
        self.assertTrue(res["success"])
        self.assertTrue(res["already_voted"])

        eng4 = VoteEngine()
        eng4.page = MagicMock()
        eng4.page.url = "https://all.mmotop.ru/servers/29150/votes/new"
        eng4.page.content.return_value = "<html></html>"
        eng4.page.locator.return_value.count.return_value = 1
        eng4.page.locator.return_value.all.return_value = []
        eng4.before_submit = MagicMock(side_effect=RuntimeError("Нет активной подписки"))
        with patch.object(eng4, "_safe_get", return_value=True), \
             patch.object(eng4, "_check_mmotop_ban", return_value=False), \
             patch.object(eng4, "_vote_feedback", return_value=""), \
             patch.object(eng4, "_wait_for_vote_form_ready", return_value="ready"), \
             patch("engine.vote_process.check_already_voted", return_value=False), \
             patch("engine.vote_process.solve_qaptcha", return_value=True), \
             patch("engine.vote_process.fill_nickname", return_value=True), \
             patch("engine.vote_process.solve_turnstile", return_value="not_required"), \
             patch("engine.vote_process.submit_vote") as mock_submit:
            res4 = eng4.vote("Nick")
        self.assertFalse(res4["success"])
        self.assertTrue(res4["before_submit_aborted"])
        mock_submit.assert_not_called()

    def test_verify_votes_sync_yesterday_and_format_error(self):
        import main
        from db.models import add_account, add_user, get_db, get_now

        config.USE_PROXY = False
        add_user(333, "u3")
        acc_id = add_account("hist@example.com", "secret123", "HeroNick", owner_tg_id=333)
        yesterday = get_now() - timedelta(days=1)
        yesterday_iso = yesterday.replace(hour=18, minute=30, second=0, microsecond=0).isoformat()
        yesterday_site = yesterday.strftime("%d-%m-%Y")
        conn = get_db()
        conn.execute(
            "INSERT INTO votes(account_id, server_id, nickname, voted_at, status, exit_ip) VALUES (?,?,?,?,?,?)",
            (acc_id, config.SERVER_ID, "HeroNick", yesterday_iso, "submitted", "198.51.100.99"),
        )
        conn.commit()

        history_html = f"""
        <table>
          <tr><th>Дата</th><th>IP</th><th>Ник</th><th>Сервер</th><th>Количество</th><th>Статус</th></tr>
          <tr>
            <td>{yesterday_site} 18:31</td>
            <td>198.51.100.99</td>
            <td>HeroNick</td>
            <td><a href="/servers/{config.SERVER_ID}">Server</a></td>
            <td>1</td>
            <td>Засчитан</td>
          </tr>
        </table>
        """

        class FakeEngine:
            def __init__(self, server_id=""):
                self.page = MagicMock()
                self.page.content.return_value = history_html
                self.last_login_error = ""
            def _create_browser(self, **kwargs): pass
            def login(self, email, pwd): return True
            def _safe_get(self, url): return True
            def _random_delay(self, a, b): pass
            def close(self): pass

        with patch("engine.voter.VoteEngine", FakeEngine):
            updates = main.verify_votes_sync()
        self.assertEqual(len(updates), 1)
        self.assertTrue(updates[0]["check_ok"])
        conn = get_db()
        row = conn.execute("SELECT confirmed, status, history_key FROM votes WHERE account_id=?", (acc_id,)).fetchone()
        self.assertEqual(row["confirmed"], 1)
        self.assertEqual(row["status"], "confirmed")
        self.assertTrue(bool(row["history_key"]))

        # Format error must defer, not mark_vote_not_found
        four_hours_ago = (get_now() - timedelta(hours=4)).isoformat()
        conn.execute(
            "INSERT INTO votes(account_id, server_id, nickname, voted_at, status) VALUES (?,?,?,?,?)",
            (acc_id, config.SERVER_ID, "HeroNick", four_hours_ago, "submitted"),
        )
        conn.commit()

        class BadHtmlEngine(FakeEngine):
            def __init__(self, server_id=""):
                super().__init__(server_id)
                self.page.content.return_value = "<html><body>Cloudflare challenge</body></html>"

        with patch("engine.voter.VoteEngine", BadHtmlEngine):
            updates2 = main.verify_votes_sync()
        self.assertEqual(len(updates2), 1)
        self.assertFalse(updates2[0]["check_ok"])
        conn = get_db()
        row2 = conn.execute("SELECT check_count, check_error, status FROM votes WHERE account_id=? ORDER BY id DESC LIMIT 1", (acc_id,)).fetchone()
        self.assertEqual(row2["check_count"], 0)
        self.assertEqual(row2["status"], "submitted")
        self.assertIn("не распознана", row2["check_error"])

    def test_promo_engine_no_selenium_and_scheduler(self):
        from engine.promo_voter import PromoVoterEngine, MultiPromoVoterEngine
        e = PromoVoterEngine()
        self.assertIsNone(e.page)
        e.close_driver()

        multi = MultiPromoVoterEngine(2)
        multi.close_all()

        # Verify report_rows bulk query & cancelled precedence
        from bot.vote_reports import report_rows
        from db.models import add_account, add_user, get_db, get_now
        add_user(444, "u4")
        acc_id = add_account("rep@example.com", "secret123", "RepNick", owner_tg_id=444)
        day = get_now().date().isoformat()
        conn = get_db()
        conn.execute(
            "INSERT INTO votes(account_id, server_id, nickname, voted_at, status) VALUES (?,?,?,?,?)",
            (acc_id, config.SERVER_ID, "RepNick", get_now().isoformat(), "deferred"),
        )
        conn.execute(
            "INSERT INTO task_queue(task_key, kind, target_id, state, updated_at) VALUES (?,?,?,?,?)",
            (f"vote:{acc_id}:{config.SERVER_ID}:{day}", "vote", acc_id, "cancelled", get_now().isoformat()),
        )
        conn.commit()
        rows = report_rows(444, day)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "cancelled")

    def test_run_account_does_not_repeat_failed_personal_proxy_and_reschedule(self):
        from engine.voter import VoteEngine
        from db.models import add_account, add_user, set_setting
        import main

        add_user(555, "u5")
        add_account("p@example.com", "secret123", "ProxyNick", owner_tg_id=555, proxy="http://93.184.216.77:8080")

        seen_proxies = []

        def fake_check(proxy_str, timeout=10, save_to_pool=True, update_db=True, **kwargs):
            return True, 50, "93.184.216.77", "http"

        def fake_create_browser(self_eng, proxy="", email="", use_persistent_profile=None):
            seen_proxies.append(proxy)
            self_eng.page = MagicMock()
            self_eng.context = MagicMock()
            self_eng.playwright = MagicMock()

        eng = VoteEngine()
        orig_wait_flag = config.WAIT_FOR_PROXY_UNTIL_FOUND
        config.WAIT_FOR_PROXY_UNTIL_FOUND = False
        try:
            with patch("engine.voter.check_proxy", side_effect=fake_check), \
                 patch("engine.voter.resolve_and_verify_proxy", return_value=None), \
                 patch.object(VoteEngine, "_create_browser", new=fake_create_browser), \
                 patch.object(VoteEngine, "login", return_value=False):
                eng.last_login_error = "Не удалось загрузить страницу входа"
                res = eng.run_account("p@example.com", "secret123", "ProxyNick")
        finally:
            config.WAIT_FOR_PROXY_UNTIL_FOUND = orig_wait_flag
        self.assertEqual(seen_proxies, ["http://93.184.216.77:8080"])
        self.assertTrue(res.get("deferred"))

        # Test reschedule_voting_jobs updates hourly_retry_vote after daily_vote
        set_setting("daily_vote_time", "06:30")
        fake_sched = MagicMock()
        main.scheduler = fake_sched
        try:
            self.assertTrue(main.reschedule_voting_jobs())
            rescheduled_ids = [call.args[0] for call in fake_sched.reschedule_job.call_args_list]
            self.assertIn("hourly_retry_vote", rescheduled_ids)
            self.assertNotIn("pre_vote_accounts_proxy_check", rescheduled_ids)
        finally:
            main.scheduler = None

    def test_proxy_budget_pause_fast_fail_and_pool_replenishment(self):
        import requests
        from db.models import get_db, get_now
        from services.proxy_pool import prepare_proxy_pool
        from utils.proxy import check_proxy, resolve_and_verify_proxy
        from utils.proxy_budget import ProxyBudget, proxy_budget_scope

        # 1. ProxyBudget.search() pauses timer between search calls
        budget = ProxyBudget(checks=10, seconds=60)
        with proxy_budget_scope(budget):
            with budget.search():
                budget.take()
            # Simulate 90s spent inside Chromium outside search()
            budget.deadline -= 90
            with budget.search():
                budget.take()  # Must NOT raise ProxyBudgetExceeded!

        # 2. check_proxy fast-fails on ProxyError (calls requests.get once, not twice)
        with patch("utils.proxy.requests.get", side_effect=requests.exceptions.ProxyError("dead")) as mock_get:
            ok, _ms, _ip, _proto = check_proxy("http://1.2.3.4:8080")
            self.assertFalse(ok)
            self.assertEqual(mock_get.call_count, 1)

        # 3. prepare_proxy_pool increments success_count once (not twice) and refreshes when pool is dead
        conn = get_db()
        for idx in range(5):
            conn.execute(
                "INSERT INTO proxies(proxy, type, status, exit_ip, exit_subnet, last_checked) VALUES (?,?,?,?,?,?)",
                (f"http://94.184.216.{idx+1}:8080", "http", "working", f"94.184.216.{idx+1}", "94.184.216.0/24", get_now().isoformat()),
            )
        conn.commit()

        def fake_get(url, proxies=None, timeout=None):
            p = (proxies or {}).get("http", "")
            if "93.184.216.55" in p:
                r = MagicMock(status_code=200, text="93.184.216.55")
                r.json.side_effect = ValueError()
                return r
            raise requests.exceptions.ProxyError("dead stale proxy")

        with patch("utils.proxy.requests.get", side_effect=fake_get), \
             patch("utils.proxy.scrape_github_lists", return_value=["http://93.184.216.55:8080"]), \
             patch("utils.proxy.scrape_geonode_proxies", return_value=[]):
            with proxy_budget_scope(ProxyBudget(checks=40, seconds=60)):
                chosen = resolve_and_verify_proxy("", force_check=True, claim_for_vote=True)

        self.assertEqual(chosen, "http://93.184.216.55:8080")
        row = conn.execute("SELECT success_count, status FROM proxies WHERE proxy=?", (chosen,)).fetchone()
        self.assertEqual(row["status"], "working")
        # 1 проверка в prepare_proxy_pool + 1 контрольная проверка в resolve_and_verify_proxy = 2
        self.assertEqual(row["success_count"], 2)

        # 4. Turnstile proxy error in VoteEngine.run_account retries with another proxy
        from engine.voter import VoteEngine
        from db.models import add_account, add_user
        add_user(666, "u6")
        add_account("turn@example.com", "secret123", "TurnNick", owner_tg_id=666, proxy="http://93.184.216.1:8080")

        used_proxies = []

        def fake_check_2(proxy_str, timeout=10, save_to_pool=True, update_db=True, **kwargs):
            return True, 20, proxy_str.split("://")[1].split(":")[0], "http"

        def fake_create_2(self_eng, proxy="", email="", use_persistent_profile=None):
            used_proxies.append(proxy)
            self_eng.page = MagicMock()
            self_eng.context = MagicMock()
            self_eng.playwright = MagicMock()

        def fake_vote_2(self_eng, nickname, take_screenshot=False, is_final_attempt=False):
            if len(used_proxies) == 1:
                self_eng.last_turnstile_error = "turnstile_failed_not_rendered"
                return {"success": False, "error": "turnstile_failed_not_rendered"}
            return {"success": True, "already_voted": False}

        eng = VoteEngine()
        with patch("engine.voter.check_proxy", side_effect=fake_check_2), \
             patch("engine.voter.resolve_and_verify_proxy", return_value="http://93.184.216.2:8080"), \
             patch.object(VoteEngine, "_create_browser", new=fake_create_2), \
             patch.object(VoteEngine, "login", return_value=True), \
             patch.object(VoteEngine, "vote", new=fake_vote_2):
            res = eng.run_account("turn@example.com", "secret123", "TurnNick")

        self.assertTrue(res["success"])
        self.assertEqual(used_proxies, ["http://93.184.216.1:8080", "http://93.184.216.2:8080"])

    def test_empty_pool_lk_verify_budget_pause_and_qaptcha_wait(self):
        import main
        import requests
        from db.models import add_account, add_user, get_db, get_now
        from engine import vote_process
        from engine.voter import VoteEngine
        from utils.proxy import resolve_and_verify_proxy
        from utils.proxy_budget import ProxyBudget, proxy_budget_scope

        # 1. verify_votes_sync with config.USE_PROXY=True and EMPTY pool triggers replenish & no NameError
        add_user(777, "u7")
        acc_id = add_account("lk@example.com", "secret123", "LkNick", owner_tg_id=777, proxy="http://192.0.2.1:8080")
        four_hours_ago = get_now() - timedelta(hours=4)
        conn = get_db()
        conn.execute(
            "INSERT INTO votes(account_id, server_id, nickname, voted_at, status, exit_ip) VALUES (?,?,?,?,?,?)",
            (acc_id, config.SERVER_ID, "LkNick", four_hours_ago.isoformat(), "submitted", "198.51.100.88"),
        )
        conn.commit()

        history_html = f"""
        <table>
          <tr><th>Дата</th><th>IP</th><th>Ник</th><th>Сервер</th><th>Количество</th><th>Статус</th></tr>
          <tr>
            <td>{four_hours_ago.strftime('%d-%m-%Y %H:%M')}</td>
            <td>198.51.100.88</td>
            <td>LkNick</td>
            <td><a href="/servers/{config.SERVER_ID}">Server</a></td>
            <td>1</td>
            <td>Засчитан</td>
          </tr>
        </table>
        """

        seen_verify_proxies = []

        class FakeVerifyEngine:
            def __init__(self, server_id=""):
                self.page = MagicMock()
                self.page.content.return_value = history_html
                self.last_login_error = ""
            def _create_browser(self, proxy="", **kwargs):
                seen_verify_proxies.append(proxy)
            def login(self, email, pwd): return True
            def _safe_get(self, url): return True
            def _random_delay(self, a, b): pass
            def close(self): pass

        def fake_requests_get(url, proxies=None, timeout=None):
            p = (proxies or {}).get("http", "")
            if "93.184.216.88" in p:
                r = MagicMock(status_code=200, text="93.184.216.88")
                r.json.side_effect = ValueError()
                return r
            raise requests.exceptions.ProxyError("personal proxy dead")

        with patch("utils.proxy.requests.get", side_effect=fake_requests_get), \
             patch("utils.proxy.scrape_github_lists", return_value=["http://93.184.216.88:8080"]), \
             patch("utils.proxy.scrape_geonode_proxies", return_value=[]), \
             patch("engine.voter.VoteEngine", FakeVerifyEngine):
            updates = main.verify_votes_sync()

        self.assertEqual(seen_verify_proxies, ["http://93.184.216.88:8080"])
        self.assertTrue(updates and updates[0]["check_ok"])
        conn = get_db()
        self.assertEqual(conn.execute("SELECT status FROM votes WHERE account_id=?", (acc_id,)).fetchone()[0], "confirmed")

        # 2. Outer ProxyBudget doesn't expire across slow prepare_proxy_pool
        conn.execute("DELETE FROM proxies")
        conn.commit()
        outer_budget = ProxyBudget(checks=1, seconds=0.4)

        def slow_prepare(*args, **kwargs):
            import time as _t
            _t.sleep(0.6)
            c = get_db()
            c.execute(
                "INSERT INTO proxies(proxy, type, status, exit_ip, exit_subnet, last_checked) VALUES (?,?,?,?,?,?)",
                ("http://93.184.217.44:3128", "http", "working", "93.184.217.44", "93.184.217.0/24", get_now().isoformat()),
            )
            c.commit()
            return {"checked": 1, "safe": 1, "target": 15}

        def fake_get_slow(url, proxies=None, timeout=None):
            r = MagicMock(status_code=200, text="93.184.217.44")
            r.json.side_effect = ValueError()
            return r

        with patch("services.proxy_pool.prepare_proxy_pool", side_effect=slow_prepare), \
             patch("utils.proxy.requests.get", side_effect=fake_get_slow), \
             proxy_budget_scope(outer_budget):
            chosen = resolve_and_verify_proxy("", force_check=True, claim_for_vote=True)
        self.assertEqual(chosen, "http://93.184.217.44:3128")

        # 3. solve_qaptcha refuses to falsely succeed when .QapTcha has no .Slider
        page_missing_slider = MagicMock()
        def loc_missing(sel):
            m = MagicMock()
            if ".can-vote" in sel:
                m.count.return_value = 0
                m.first.is_visible.return_value = False
            elif ".Slider" in sel:
                m.count.return_value = 0
                m.first.wait_for.side_effect = TimeoutError("no slider")
            elif ".QapTcha" in sel:
                m.count.return_value = 1
            else:
                m.count.return_value = 0
            return m
        page_missing_slider.locator.side_effect = loc_missing
        self.assertFalse(vote_process.solve_qaptcha(page_missing_slider))

        # 4. After reload Timeout on attempt 2, VoteEngine.vote still waits before Step 3 & runs solve_qaptcha
        eng = VoteEngine()
        eng.page = MagicMock()
        eng.page.url = "https://all.mmotop.ru/servers/29150/votes/new"
        eng.page.reload.side_effect = TimeoutError("Page.reload timeout")
        slider_visible = {"ready": False}

        def loc_vote(sel):
            m = MagicMock()
            m.all.return_value = []
            if ".new_vote" in sel or "ПРОГОЛОСОВАТЬ" in sel:
                m.count.return_value = 1
            elif ".QapTcha" in sel:
                m.count.return_value = 1
                m.first.is_visible.return_value = slider_visible["ready"]
                m.first.bounding_box.return_value = {"width": 40, "height": 40} if slider_visible["ready"] else None
                m.all.return_value = [m.first] if slider_visible["ready"] else []
            elif ".Slider" in sel:
                m.count.return_value = 1 if slider_visible["ready"] else 0
                m.first.is_visible.return_value = slider_visible["ready"]
                m.first.bounding_box.return_value = {"width": 40, "height": 40} if slider_visible["ready"] else None
                m.all.return_value = [m.first] if slider_visible["ready"] else []
            else:
                m.count.return_value = 0
            return m

        eng.page.locator.side_effect = loc_vote
        solve_calls = []

        def fake_wait_ready(timeout_ms=15000):
            slider_visible["ready"] = True
            return "qaptcha"

        def fake_solve(p):
            solve_calls.append(len(solve_calls) + 1)
            return len(solve_calls) >= 2  # fails attempt 1, succeeds attempt 2 after reload timeout

        with patch.object(eng, "_safe_get", return_value=True), \
             patch.object(eng, "_check_mmotop_ban", return_value=False), \
             patch.object(eng, "_vote_feedback", return_value=""), \
             patch.object(eng, "_wait_for_vote_form_ready", side_effect=fake_wait_ready) as mock_wait, \
             patch("engine.vote_process.check_already_voted", return_value=False), \
             patch("engine.vote_process.solve_qaptcha", side_effect=fake_solve), \
             patch("engine.vote_process.fill_nickname", return_value=True), \
             patch("engine.vote_process.solve_turnstile", return_value="solved"), \
             patch("engine.vote_process.submit_vote", return_value=(True, "")), \
             patch("engine.voter.time.sleep"):
            res_vote = eng.vote("HeroNick")

        self.assertTrue(res_vote["success"])
        self.assertEqual(mock_wait.call_count, 2)
        self.assertEqual(solve_calls, [1, 2])

    def test_image_blocking_and_persistent_proxy_wait(self):
        from db.models import add_account, add_user, get_db
        from engine.browser_factory import _should_abort_image_request, create_browser
        from engine.voter import VoteEngine

        # 1. Image blocking filter keeps Cloudflare Turnstile & non-images, aborts site images
        self.assertTrue(_should_abort_image_request("image", "https://all.mmotop.ru/banner.png"))
        self.assertFalse(_should_abort_image_request("image", "data:image/png;base64,AAA"))
        self.assertFalse(_should_abort_image_request("image", "https://challenges.cloudflare.com/cdn-cgi/foo.png"))
        self.assertFalse(_should_abort_image_request("script", "https://all.mmotop.ru/app.js"))

        fake_ctx = MagicMock()
        fake_browser = MagicMock()
        fake_browser.new_context.return_value = fake_ctx
        fake_pw = MagicMock()
        fake_pw.chromium.launch.return_value = fake_browser
        with patch("engine.browser_factory.sync_playwright") as mock_sp:
            mock_sp.return_value.start.return_value = fake_pw
            create_browser(block_images=True)

        launch_args = fake_pw.chromium.launch.call_args.kwargs["args"]
        self.assertIn("--blink-settings=imagesEnabled=false", launch_args)
        fake_ctx.route.assert_called_once()
        route_cb = fake_ctx.route.call_args.args[1]
        img_route = MagicMock()
        img_route.request.resource_type = "image"
        img_route.request.url = "https://all.mmotop.ru/logo.jpg"
        route_cb(img_route)
        img_route.abort.assert_called_once()

        # 2. Persistent proxy wait searches across rounds until found and finishes account
        add_user(888, "u8")
        acc_id = add_account("wait@example.com", "secret123", "WaitNick", owner_tg_id=888)
        calls = {"n": 0}

        def resolve_round3(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                return None
            return "http://198.51.100.99:8080"

        orig_pause = config.PROXY_RETRY_PAUSE_SECONDS
        orig_wait = config.WAIT_FOR_PROXY_UNTIL_FOUND
        config.PROXY_RETRY_PAUSE_SECONDS = 1
        config.WAIT_FOR_PROXY_UNTIL_FOUND = True
        try:
            eng = VoteEngine()
            with patch("engine.voter.resolve_and_verify_proxy", side_effect=resolve_round3), \
                 patch("engine.voter.time.sleep"), \
                 patch("engine.voter.get_proxy_exit_ip", return_value="198.51.100.99"), \
                 patch.object(VoteEngine, "_create_browser", new=lambda s, **kw: setattr(s, "page", MagicMock())), \
                 patch.object(VoteEngine, "login", return_value=True), \
                 patch.object(VoteEngine, "vote", return_value={"success": True, "already_voted": False}):
                res = eng.run_account("wait@example.com", "secret123", "WaitNick")

            self.assertTrue(res["success"])
            self.assertEqual(calls["n"], 3)
            self.assertEqual(get_db().execute("SELECT proxy FROM accounts WHERE id=?", (acc_id,)).fetchone()[0], "http://198.51.100.99:8080")

            # 3. User cancellation stops persistent wait cleanly without deferred=True
            get_db().execute("UPDATE accounts SET proxy='' WHERE id=?", (acc_id,))
            get_db().commit()
            cancelled_flag = {"stop": False}
            def resolve_cancel(*args, **kwargs):
                cancelled_flag["stop"] = True
                return None

            eng2 = VoteEngine()
            with patch("engine.voter.resolve_and_verify_proxy", side_effect=resolve_cancel):
                res2 = eng2.run_account("wait@example.com", "secret123", "WaitNick", is_cancelled=lambda: cancelled_flag["stop"])
            self.assertFalse(res2["success"])
            self.assertFalse(res2.get("deferred", False))
            self.assertEqual(res2["error"], "Отменено пользователем")
        finally:
            config.PROXY_RETRY_PAUSE_SECONDS = orig_pause
            config.WAIT_FOR_PROXY_UNTIL_FOUND = orig_wait

    def test_get_working_proxy_for_vote_untested_manual_prep_and_full_reset(self):
        import asyncio
        from bot import handlers
        from db.models import (
            add_account, add_user, force_reset_all_accounts,
            get_active_accounts, get_db, get_now, reserve_proxy_exit_ip, set_setting,
        )
        from utils.proxy import get_working_proxy_for_vote
        from utils.proxy_budget import ProxyBudget, proxy_budget_scope

        # 1. get_working_proxy_for_vote with untested rows executes proxy_budget_scope cleanly (no NameError)
        conn = get_db()
        conn.execute("INSERT INTO proxies(proxy, type, status) VALUES ('http://93.184.216.66:8080', 'http', 'untested')")
        conn.commit()
        fake_resp = MagicMock(status_code=200, text="93.184.216.66")
        fake_resp.json.side_effect = ValueError()
        with patch("utils.proxy.requests.get", return_value=fake_resp), \
             proxy_budget_scope(ProxyBudget(checks=10, seconds=30)):
            chosen = get_working_proxy_for_vote()
        self.assertEqual(chosen, "http://93.184.216.66:8080")

        # 2. force_reset_all_accounts clears errors, today's votes, proxy/LK waits, keeps yesterday history
        add_user(999, "u9")
        a_err = add_account("err@example.com", "p", "ErrNick", owner_tg_id=999)
        a_conf = add_account("conf@example.com", "p", "ConfNick", owner_tg_id=999)
        a_wait = add_account("waitlk@example.com", "p", "WaitLkNick", owner_tg_id=999)
        a_def = add_account("def@example.com", "p", "DefNick", owner_tg_id=999)

        now = get_now()
        today = now.date().isoformat()
        yesterday_iso = (now - timedelta(days=1)).isoformat()
        conn.execute("UPDATE accounts SET status='error', votes_today=1 WHERE id=?", (a_err,))
        conn.execute(
            "INSERT INTO votes(account_id, server_id, nickname, voted_at, status, confirmed) VALUES (?,?,?,?,?,?)",
            (a_conf, config.SERVER_ID, "ConfNick", yesterday_iso, "confirmed", 1),
        )
        cur_conf = conn.execute(
            "INSERT INTO votes(account_id, server_id, nickname, voted_at, status, confirmed) VALUES (?,?,?,?,?,?)",
            (a_conf, config.SERVER_ID, "ConfNick", now.isoformat(), "confirmed", 1),
        )
        conn.execute(
            "INSERT INTO vote_confirmations(account_id, server_id, vote_day, vote_id, history_key, confirmed_at) VALUES (?,?,?,?,?,?)",
            (a_conf, config.SERVER_ID, today, cur_conf.lastrowid, f"hk:{today}", now.isoformat()),
        )
        conn.execute(
            "INSERT INTO votes(account_id, server_id, nickname, voted_at, status) VALUES (?,?,?,?,?)",
            (a_wait, config.SERVER_ID, "WaitLkNick", now.isoformat(), "uncertain"),
        )
        conn.execute(
            "INSERT INTO task_queue(task_key, kind, target_id, state, fail_attempts, updated_at) VALUES (?,?,?,?,?,?)",
            (f"vote:{a_def}:{config.SERVER_ID}:{today}", "vote", a_def, "failed", config.MAX_DAILY_FAIL_ATTEMPTS, now.isoformat()),
        )
        conn.commit()
        reserve_proxy_exit_ip("http://198.51.100.66:8080", "198.51.100.66")
        set_setting("last_proxy_pool_prepare", now.isoformat())

        self.assertEqual(get_active_accounts(), [])  # all 4 blocked before reset!
        force_reset_all_accounts()
        ready_emails = sorted(a["email"] for a in get_active_accounts())
        self.assertEqual(ready_emails, ["conf@example.com", "def@example.com", "err@example.com", "waitlk@example.com"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM vote_confirmations WHERE vote_day=?", (today,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM proxy_ip_reservations").fetchone()[0], 0)
        # Yesterday's confirmed vote stays intact
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM votes WHERE account_id=? AND substr(voted_at,1,10)=?", (a_conf, yesterday_iso[:10])).fetchone()[0], 1)

        # 3. Manual launch prepares proxy pool before running batch when safe count is low
        prep_calls = []

        async def fake_update_status(*args, **kwargs):
            return True

        async def fake_finish_status(*args, **kwargs):
            return True

        async def fake_run_impl(client, chat_id, accs, on_progress=None):
            return [{"success": True, "already_voted": False} for _ in accs]

        def fake_prepare_pool(required, **kwargs):
            prep_calls.append((required, kwargs.get("target_override"), kwargs.get("timeout_override")))
            return {"checked": 5, "safe": 5, "target": kwargs.get("target_override", 15)}

        conn.execute("DELETE FROM proxies")
        conn.commit()
        with patch("bot.manual_vote_status.update_status", side_effect=fake_update_status), \
             patch("bot.manual_vote_status.finish_status", side_effect=fake_finish_status), \
             patch("services.proxy_pool.prepare_proxy_pool", side_effect=fake_prepare_pool), \
             patch.object(handlers, "_run_voting_impl", side_effect=fake_run_impl):
            asyncio.run(handlers.run_voting_async(MagicMock(), 999, get_active_accounts(), 123, now.date()))

        self.assertEqual(len(prep_calls), 1)
        self.assertEqual(prep_calls[0][0], 4)

    def test_mmotop_reachability_login_proxy_ban_and_turnstile_click(self):
        import requests
        from db.models import add_account, add_user, get_db
        from engine import vote_process
        from engine.voter import VoteEngine
        from utils.proxy import check_proxy

        # 1. check_proxy(verify_mmotop=True) rejects ISP captive portal / dead MMOTOP even if ipify succeeds
        def fake_req_captive(url, proxies=None, timeout=None, allow_redirects=True):
            if "api.ipify.org" in url:
                r = MagicMock(status_code=200, text="93.184.216.77")
                r.json.side_effect = ValueError()
                return r
            r = MagicMock(status_code=200, text="<html>Blocked by ISP</html>", url="http://blocked.isp.local/", headers={"Server": "nginx"})
            return r

        with patch("utils.proxy.requests.get", side_effect=fake_req_captive):
            ok, _ms, _ip, _proto = check_proxy("http://93.184.216.77:8080", verify_mmotop=True, save_to_pool=False, update_db=False)
        self.assertFalse(ok)

        def fake_req_mmotop_cf(url, proxies=None, timeout=None, allow_redirects=True):
            if "api.ipify.org" in url:
                r = MagicMock(status_code=200, text="93.184.216.78")
                r.json.side_effect = ValueError()
                return r
            return MagicMock(status_code=403, text="<html>Cloudflare</html>", url="https://all.mmotop.ru/users/sign_in", headers={"Server": "cloudflare"})

        with patch("utils.proxy.requests.get", side_effect=fake_req_mmotop_cf):
            ok2, _ms2, ip2, _proto2 = check_proxy("http://93.184.216.78:8080", verify_mmotop=True, save_to_pool=False, update_db=False)
        self.assertTrue(ok2)
        self.assertEqual(ip2, "93.184.216.78")

        # Latency cap rejects slow proxy
        with patch("utils.proxy.requests.get", side_effect=fake_req_mmotop_cf), \
             patch("utils.proxy.time.time", side_effect=[100.0, 108.0]):
            ok_slow, ms_slow, _ip3, _p3 = check_proxy("http://93.184.216.78:8080", max_latency_ms=5500, save_to_pool=False, update_db=False)
        self.assertFalse(ok_slow)
        self.assertEqual(ms_slow, 8000)

        # 2. Failed login on proxy marks proxy failed in DB and clears account binding
        add_user(1010, "u10")
        acc_id = add_account("banproxy@example.com", "secret", "BanNick", owner_tg_id=1010)
        conn = get_db()
        conn.execute("INSERT INTO proxies(proxy, type, status) VALUES ('http://93.184.216.210:8080', 'http', 'working')")
        conn.execute("INSERT INTO proxies(proxy, type, status) VALUES ('http://93.184.216.211:8080', 'http', 'working')")
        conn.commit()

        chosen_seq = iter(["http://93.184.216.210:8080", "http://93.184.216.211:8080"])
        eng = VoteEngine()
        orig_wait = config.WAIT_FOR_PROXY_UNTIL_FOUND
        config.WAIT_FOR_PROXY_UNTIL_FOUND = False
        try:
            def fake_login(self_eng, email, pwd, clear_cookies=False):
                if getattr(self_eng, "_voting_proxy", "") == "http://93.184.216.210:8080":
                    self_eng.last_login_error = "Не удалось загрузить страницу входа"
                    return False
                return True

            with patch.object(eng, "_acquire_vote_proxy", side_effect=lambda is_cancelled=None: next(chosen_seq)), \
                 patch("engine.voter.get_proxy_exit_ip", return_value="93.184.216.210"), \
                 patch.object(VoteEngine, "_create_browser", new=lambda s, **kw: setattr(s, "page", MagicMock())), \
                 patch.object(VoteEngine, "login", new=fake_login), \
                 patch.object(VoteEngine, "vote", return_value={"success": True, "already_voted": False}):
                res = eng.run_account("banproxy@example.com", "secret", "BanNick")
        finally:
            config.WAIT_FOR_PROXY_UNTIL_FOUND = orig_wait

        self.assertTrue(res["success"])
        row_bad = get_db().execute("SELECT status, fail_count FROM proxies WHERE proxy='http://93.184.216.210:8080'").fetchone()
        self.assertEqual(row_bad["status"], "failed")
        self.assertGreaterEqual(row_bad["fail_count"], 1)

        # 3. Turnstile click targets checkbox box center via real mouse.move + mouse.click
        page = MagicMock()
        tokens = iter(["", "tok_ok"])
        page.evaluate.side_effect = lambda script: next(tokens)
        page.content.return_value = "<html></html>"

        iframe_loc = MagicMock()
        iframe_loc.count.return_value = 1
        frame_mock = MagicMock()
        cb_mock = MagicMock()
        cb_mock.count.return_value = 1
        cb_mock.is_visible.return_value = True
        cb_mock.bounding_box.return_value = {"x": 100.0, "y": 200.0, "width": 24.0, "height": 24.0}
        fail_mock = MagicMock()
        fail_mock.count.return_value = 0

        def frame_loc_fn(sel):
            m = MagicMock()
            if sel == "input[type='checkbox']":
                m.first = cb_mock
            elif sel == "#fail-icon, .fail":
                m.first = fail_mock
            else:
                m.first = MagicMock(count=MagicMock(return_value=0))
            return m

        frame_mock.locator.side_effect = frame_loc_fn
        page.locator.return_value.first = iframe_loc
        page.frame_locator.return_value.first = frame_mock

        self.assertEqual(vote_process.solve_turnstile(page, max_wait_sec=5), "solved")
        page.mouse.move.assert_called()
        page.mouse.click.assert_called()
        cx, cy = page.mouse.click.call_args.args
        self.assertAlmostEqual(cx, 112.0)
        self.assertAlmostEqual(cy, 212.0)

    def test_socks5_bridge_pool_priority_and_delayed_binding(self):
        import socket
        import struct
        import threading
        from db.models import add_account, add_user, get_db, get_now
        from engine.browser_factory import _CONTEXT_BRIDGES, _prepare_browser_proxy, close_browser, create_browser
        from engine.voter import VoteEngine
        from services.proxy_pool import prepare_proxy_pool
        from utils.proxy import check_proxy
        from utils.socks_bridge import Socks5HttpBridge

        # 1. End-to-end TCP test for Socks5HttpBridge (auth + socks5h ATYP=0x03 CONNECT & HTTP)
        captured = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv_port = srv.getsockname()[1]
        stop_srv = threading.Event()

        def mock_socks5_server():
            srv.settimeout(0.2)
            while not stop_srv.is_set():
                try:
                    c, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    c.settimeout(2.0)
                    greet = c.recv(16)
                    self.assertEqual(greet[:2], b"\x05\x02")
                    c.sendall(b"\x05\x02")  # require user/pass auth
                    auth = c.recv(256)
                    ulen = auth[1]
                    uname = auth[2:2 + ulen].decode("utf-8")
                    plen = auth[2 + ulen]
                    upass = auth[3 + ulen:3 + ulen + plen].decode("utf-8")
                    self.assertEqual((uname, upass), ("u1", "p1"))
                    c.sendall(b"\x01\x00")

                    req = c.recv(512)
                    self.assertEqual(req[:4], b"\x05\x01\x00\x03")  # socks5h remote domain ATYP=0x03
                    dlen = req[4]
                    dest_host = req[5:5 + dlen].decode("idna")
                    dest_port = struct.unpack("!H", req[5 + dlen:7 + dlen])[0]
                    captured.append((dest_host, dest_port))
                    c.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50")

                    payload = c.recv(1024)
                    c.sendall(b"ECHO:" + payload)
                finally:
                    c.close()

        t = threading.Thread(target=mock_socks5_server, daemon=True)
        t.start()
        bridge = Socks5HttpBridge("127.0.0.1", srv_port, username="u1", password="p1").start()
        try:
            with socket.create_connection(("127.0.0.1", bridge.local_port), timeout=3) as cli:
                cli.sendall(b"CONNECT all.mmotop.ru:443 HTTP/1.1\r\nHost: all.mmotop.ru:443\r\n\r\n")
                head = cli.recv(256)
                self.assertIn(b"200 Connection Established", head)
                cli.sendall(b"PING_TLS")
                echo = cli.recv(256)
                self.assertEqual(echo, b"ECHO:PING_TLS")

            with socket.create_connection(("127.0.0.1", bridge.local_port), timeout=3) as cli2:
                cli2.sendall(b"GET http://example.org:8080/ping?x=1 HTTP/1.1\r\nHost: example.org:8080\r\nProxy-Connection: keep-alive\r\n\r\n")
                echo2 = cli2.recv(512)
                self.assertTrue(echo2.startswith(b"ECHO:GET /ping?x=1 HTTP/1.1\r\n"))
                self.assertNotIn(b"Proxy-Connection", echo2)
        finally:
            bridge.stop()
            stop_srv.set()
            srv.close()
            t.join(timeout=2)

        self.assertEqual(captured, [("all.mmotop.ru", 443), ("example.org", 8080)])

        # 2. create_browser registers Socks5HttpBridge for socks5 and close_browser stops it
        fake_ctx = MagicMock()
        fake_browser = MagicMock()
        fake_browser.new_context.return_value = fake_ctx
        fake_pw = MagicMock()
        fake_pw.chromium.launch.return_value = fake_browser
        with patch("engine.browser_factory.sync_playwright") as mock_sp:
            mock_sp.return_value.start.return_value = fake_pw
            pw, ctx, _pg = create_browser(proxy={"scheme": "socks5", "host": "127.0.0.1", "port": 1080, "username": "u", "password": "p"})
        self.assertIn(id(ctx), _CONTEXT_BRIDGES)
        launch_proxy = fake_pw.chromium.launch.call_args.kwargs["proxy"]
        self.assertTrue(launch_proxy["server"].startswith("http://127.0.0.1:"))
        close_browser(pw, ctx)
        self.assertNotIn(id(ctx), _CONTEXT_BRIDGES)

        # 3. check_proxy uses socks5h:// for socks5
        seen_proxies_arg = []
        def fake_s5_get(url, proxies=None, timeout=None):
            seen_proxies_arg.append((url, dict(proxies or {})))
            r = MagicMock(status_code=200, text="93.184.216.123", url="https://all.mmotop.ru/users/sign_in", headers={"Server": "cloudflare"})
            r.json.side_effect = ValueError()
            return r

        with patch("utils.proxy.requests.get", side_effect=fake_s5_get):
            ok_s5, _ms_s5, ip_s5, proto_s5 = check_proxy("socks5://u:p@93.184.216.123:1080", verify_mmotop=True, save_to_pool=False, update_db=False)
        self.assertTrue(ok_s5)
        self.assertEqual(proto_s5, "socks5")
        self.assertEqual(seen_proxies_arg[0][1]["http"], "socks5h://u:p@93.184.216.123:1080")

        # 4. prepare_proxy_pool checks stale 'working' BEFORE 'untested' and calls verify_mmotop=True
        conn = get_db()
        old_ts = (get_now() - timedelta(minutes=60)).isoformat()
        conn.execute("INSERT INTO proxies(proxy, type, status, last_checked, exit_ip, exit_subnet, score) VALUES (?,?,?,?,?,?,?)",
                     ("socks5://93.184.216.10:1080", "socks5", "working", old_ts, "93.184.216.10", "93.184.216.0/24", 50.0))
        conn.execute("INSERT INTO proxies(proxy, type, status) VALUES (?,?,?)",
                     ("http://93.184.216.11:8080", "http", "untested"))
        conn.commit()
        check_order = []

        def fake_pool_check(p, timeout=5, update_db=False, verify_mmotop=False, max_latency_ms=None):
            check_order.append((p, verify_mmotop))
            ip = p.split("://")[1].split(":")[0]
            return True, 120, ip, p.split("://")[0]

        with patch("utils.proxy.check_proxy", side_effect=fake_pool_check), \
             patch("utils.proxy.scrape_github_lists", return_value=[]), \
             patch("utils.proxy.scrape_geonode_proxies", return_value=[]):
            prepare_proxy_pool(1, target_override=2, timeout_override=15)

        self.assertEqual(check_order[0], ("socks5://93.184.216.10:1080", True))
        self.assertEqual(check_order[1], ("http://93.184.216.11:8080", True))

        # 5. Delayed binding: pool proxy is NOT written to accounts.proxy if login/vote fails
        add_user(1212, "u12")
        del_id = add_account("delayed@example.com", "secret", "DelayNick", owner_tg_id=1212)
        eng = VoteEngine()
        orig_wait = config.WAIT_FOR_PROXY_UNTIL_FOUND
        config.WAIT_FOR_PROXY_UNTIL_FOUND = False
        try:
            with patch.object(eng, "_acquire_vote_proxy", return_value="socks5://198.51.100.10:1080"), \
                 patch("engine.voter.get_proxy_exit_ip", return_value="198.51.100.10"), \
                 patch.object(VoteEngine, "_create_browser", new=lambda s, **kw: setattr(s, "page", MagicMock())), \
                 patch.object(VoteEngine, "login", return_value=False):
                eng.last_login_error = "Не удалось загрузить страницу входа"
                res_fail = eng.run_account("delayed@example.com", "secret", "DelayNick")
        finally:
            config.WAIT_FOR_PROXY_UNTIL_FOUND = orig_wait

        self.assertFalse(res_fail["success"])
        self.assertFalse(bool(get_db().execute("SELECT proxy FROM accounts WHERE id=?", (del_id,)).fetchone()[0]))

    def _build_turnstile_page(
        self,
        tokens=None,
        iframe_count: int = 0,
        iframe_visible: bool = True,
        iframe_box=None,
        cb_visible: bool = False,
        cb_box=None,
        resp_count: int = 0,
    ):
        page = MagicMock()
        page.content.return_value = "<html></html>"
        if tokens is None:
            page.evaluate.return_value = ""
        elif isinstance(tokens, list):
            seq = iter(tokens)
            page.evaluate.side_effect = lambda script: next(seq, tokens[-1] if tokens else "")
        else:
            page.evaluate.return_value = tokens

        iframe_first = MagicMock()
        iframe_first.count.return_value = iframe_count
        iframe_first.is_visible.return_value = iframe_visible
        iframe_first.bounding_box.return_value = (
            iframe_box if iframe_box is not None else {"x": 10.0, "y": 20.0, "width": 300.0, "height": 65.0}
        )

        iframe_all = MagicMock()
        iframe_all.count.return_value = iframe_count
        iframe_all.first = iframe_first

        empty_loc = MagicMock()
        empty_loc.count.return_value = 0
        empty_loc.first = MagicMock()
        empty_loc.first.count.return_value = 0
        empty_loc.first.is_visible.return_value = False

        resp_loc = MagicMock()
        resp_loc.count.return_value = resp_count

        submit_btn = MagicMock()
        submit_btn.count.return_value = 1

        def page_loc_fn(sel):
            if "challenges.cloudflare.com" in sel or ("turnstile" in sel and "iframe" in sel):
                return iframe_all
            if "cf-turnstile-response" in sel:
                return resp_loc
            if ".new_vote" in sel or "ПРОГОЛОСОВАТЬ" in sel:
                m = MagicMock()
                m.first = submit_btn
                return m
            return empty_loc

        page.locator.side_effect = page_loc_fn

        frame_mock = MagicMock()
        cb_mock = MagicMock()
        cb_mock.count.return_value = 1 if cb_visible else 0
        cb_mock.is_visible.return_value = cb_visible
        cb_mock.bounding_box.return_value = (
            cb_box if cb_box is not None else ({"x": 100.0, "y": 200.0, "width": 24.0, "height": 24.0} if cb_visible else None)
        )
        if not cb_visible:
            cb_mock.wait_for.side_effect = TimeoutError("Timeout 8000ms exceeded")

        fail_mock = MagicMock()
        fail_mock.count.return_value = 0

        def frame_loc_fn(sel):
            m = MagicMock()
            if sel == "input[type='checkbox']" or "input[type='checkbox']" in sel:
                m.first = cb_mock
            elif sel == "#fail-icon, .fail":
                m.first = fail_mock
            else:
                m.first = MagicMock(
                    count=MagicMock(return_value=0),
                    is_visible=MagicMock(return_value=False),
                    wait_for=MagicMock(side_effect=TimeoutError("not visible")),
                )
            return m

        frame_mock.locator.side_effect = frame_loc_fn
        page.frame_locator.return_value.first = frame_mock
        page._submit_btn = submit_btn
        return page

    def test_turnstile_not_required(self):
        from engine import vote_process

        page = self._build_turnstile_page(tokens="", iframe_count=0, resp_count=0)
        self.assertEqual(vote_process.solve_turnstile(page), "not_required")
        page.wait_for_timeout.assert_any_call(3000)

    def test_turnstile_already_solved(self):
        from engine import vote_process

        page = self._build_turnstile_page(tokens="tok_preexisting", iframe_count=1)
        self.assertEqual(vote_process.solve_turnstile(page), "already_solved")
        page.mouse.click.assert_not_called()

    def test_turnstile_click_success(self):
        from engine import vote_process

        page = self._build_turnstile_page(
            tokens=["", "tok_clicked"],
            iframe_count=1,
            iframe_visible=True,
            cb_visible=True,
        )
        self.assertEqual(vote_process.solve_turnstile(page), "solved")
        page.mouse.click.assert_called_once()

    def test_turnstile_managed_challenge(self):
        from engine import vote_process

        page = self._build_turnstile_page(
            tokens=["", "", "tok_passive"],
            iframe_count=1,
            iframe_visible=True,
            cb_visible=False,
        )
        self.assertEqual(vote_process.solve_turnstile(page), "solved_passive")
        page.mouse.click.assert_not_called()

    def test_turnstile_managed_challenge_timeout(self):
        from engine import vote_process

        page = self._build_turnstile_page(
            tokens="",
            iframe_count=1,
            iframe_visible=True,
            cb_visible=False,
        )
        self.assertEqual(vote_process.solve_turnstile(page), "failed_passive")
        # При checkbox_visible=False после 5с ожидания должен быть human-like клик по iframe
        page.mouse.click.assert_called_once()

    def test_turnstile_iframe_not_rendered(self):
        from engine import vote_process

        page = self._build_turnstile_page(
            tokens="",
            iframe_count=1,
            iframe_visible=True,
            iframe_box={"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0},
        )
        self.assertEqual(vote_process.solve_turnstile(page), "failed_not_rendered")
        page.mouse.click.assert_not_called()

    def test_submit_vote_no_widget_no_token(self):
        from engine import vote_process

        page = self._build_turnstile_page(tokens="", iframe_count=0)
        page.url = "https://all.mmotop.ru/servers/29150/votes/new"
        with patch("engine.vote_process.check_already_voted", return_value=True):
            ok, err = vote_process.submit_vote(page, turnstile_status="not_required")
        self.assertTrue(ok)
        self.assertEqual(err, "")
        page._submit_btn.click.assert_called_once()

    def test_submit_vote_widget_appeared_late(self):
        from engine import vote_process

        page = self._build_turnstile_page(tokens="", iframe_count=1)
        ok, err = vote_process.submit_vote(page, turnstile_status="not_required")
        self.assertFalse(ok)
        self.assertEqual(err, "turnstile_appeared_late")
        page._submit_btn.click.assert_not_called()

    def test_mark_proxy_failed_clears_account(self):
        from db.models import add_account, add_user, get_db
        from engine.voter import VoteEngine

        add_user(4141, "u41")
        acc_id = add_account("markfail@example.com", "secret", "MarkNick", owner_tg_id=4141)
        conn = get_db()
        proxy_url = "http://198.51.100.77:8080"
        conn.execute("INSERT INTO proxies(proxy, type, status) VALUES (?, 'http', 'working')", (proxy_url,))
        conn.execute("UPDATE accounts SET proxy=? WHERE id=?", (proxy_url, acc_id))
        conn.commit()

        eng = VoteEngine()
        eng._voting_proxy = proxy_url
        eng.current_email = "markfail@example.com"
        self.assertTrue(eng._mark_current_proxy_failed())

        p_row = conn.execute("SELECT status FROM proxies WHERE proxy=?", (proxy_url,)).fetchone()
        a_row = conn.execute("SELECT proxy FROM accounts WHERE id=?", (acc_id,)).fetchone()
        self.assertEqual(p_row["status"], "failed")
        self.assertIsNone(a_row["proxy"])

    def test_mark_proxy_failed_noop_on_empty(self):
        from engine.voter import VoteEngine

        eng = VoteEngine()
        eng._voting_proxy = ""
        eng.current_email = "a@b.ru"
        self.assertFalse(eng._mark_current_proxy_failed())

        eng._voting_proxy = "http://198.51.100.77:8080"
        eng.current_email = ""
        self.assertFalse(eng._mark_current_proxy_failed())

    def test_mark_proxy_failed_db_error(self):
        from engine.voter import VoteEngine

        eng = VoteEngine()
        eng._voting_proxy = "http://93.184.216.77:8080"
        eng.current_email = "dberr@example.com"
        with patch("engine.voter.get_db", side_effect=RuntimeError("db locked")):
            self.assertFalse(eng._mark_current_proxy_failed())

    def test_private_and_reserved_ips_rejected(self):
        from utils.proxy import check_proxy, parse_proxy, _extract_public_ip

        for bad in (
            "http://198.51.100.88:8080",
            "http://203.0.113.10:8080",
            "http://10.0.0.1:8080",
            "http://192.168.1.5:8080",
            "socks5://127.0.0.1:1080",
        ):
            self.assertIsNone(parse_proxy(bad))
            with patch("utils.proxy.requests.get") as mock_get:
                res = check_proxy(bad, save_to_pool=False, update_db=False)
                self.assertEqual(res, (False, 0, "", ""))
                mock_get.assert_not_called()

        bad_resp = MagicMock(text="198.51.100.1")
        bad_resp.json.side_effect = ValueError()
        self.assertEqual(_extract_public_ip(bad_resp), "")

    def test_reload_failed_marks_proxy_and_returns(self):
        from engine.voter import VoteEngine

        eng = VoteEngine()
        eng.page = MagicMock()
        eng.page.url = "https://all.mmotop.ru/servers/29150/votes/new"
        eng.page.reload.side_effect = TimeoutError("reload timeout")
        eng._voting_proxy = "http://93.184.216.77:8080"
        eng.current_email = "reload@example.com"

        def loc_fn(sel):
            m = MagicMock()
            m.all.return_value = []
            m.count.return_value = 1 if ".new_vote" in sel else 0
            return m

        eng.page.locator.side_effect = loc_fn

        safe_get_calls = {"n": 0}
        def fake_safe_get(*args, **kwargs):
            safe_get_calls["n"] += 1
            return safe_get_calls["n"] == 1  # step 1 succeeds, retry 0 fallback fails

        with patch.object(eng, "_safe_get", side_effect=fake_safe_get), \
             patch.object(eng, "_check_mmotop_ban", return_value=False), \
             patch.object(eng, "_vote_feedback", return_value=""), \
             patch.object(eng, "_wait_for_vote_form_ready", return_value="ready"), \
             patch.object(eng, "_mark_current_proxy_failed", return_value=True) as mock_mark, \
             patch("engine.vote_process.check_already_voted", return_value=False), \
             patch("engine.vote_process.solve_qaptcha", return_value=True), \
             patch("engine.vote_process.fill_nickname", return_value=True), \
             patch("engine.vote_process.solve_turnstile", return_value="solved"), \
             patch("engine.vote_process.submit_vote", return_value=(False, "vote_not_confirmed")), \
             patch("engine.voter.time.sleep"):
            res = eng.vote("Hero")

        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "reload_failed")
        mock_mark.assert_called_once()

    def test_qaptcha_not_rendered_marks_proxy_and_returns(self):
        from engine.voter import VoteEngine

        eng = VoteEngine()
        eng.page = MagicMock()
        eng.page.url = "https://all.mmotop.ru/servers/29150/votes/new"
        eng._voting_proxy = "http://93.184.216.77:8080"
        eng.current_email = "qaptcha@example.com"

        def loc_fn(sel):
            m = MagicMock()
            m.all.return_value = []
            m.count.return_value = 1 if (".QapTcha" in sel or ".new_vote" in sel) else 0
            return m

        eng.page.locator.side_effect = loc_fn

        with patch.object(eng, "_safe_get", return_value=True), \
             patch.object(eng, "_check_mmotop_ban", return_value=False), \
             patch.object(eng, "_vote_feedback", return_value=""), \
             patch.object(eng, "_wait_for_vote_form_ready", return_value="timeout"), \
             patch.object(eng, "_human_check_visible", return_value=False), \
             patch.object(eng, "_mark_current_proxy_failed", return_value=True) as mock_mark, \
             patch("engine.vote_process.check_already_voted", return_value=False), \
             patch("engine.vote_process.solve_qaptcha", return_value=False), \
             patch("engine.voter.time.sleep"):
            res = eng.vote("Hero")

        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "qaptcha_not_rendered")
        mock_mark.assert_called_once_with("qaptcha_not_rendered")

    def test_turnstile_non_str_return_handled(self):
        from engine.voter import VoteEngine

        eng = VoteEngine()
        eng.page = MagicMock()
        eng.page.url = "https://all.mmotop.ru/servers/29150/votes/new"
        eng._voting_proxy = "http://93.184.216.77:8080"
        eng.current_email = "badret@example.com"

        def loc_fn(sel):
            m = MagicMock()
            m.all.return_value = []
            m.count.return_value = 1 if ".new_vote" in sel else 0
            return m

        eng.page.locator.side_effect = loc_fn

        with patch.object(eng, "_safe_get", return_value=True), \
             patch.object(eng, "_check_mmotop_ban", return_value=False), \
             patch.object(eng, "_vote_feedback", return_value=""), \
             patch.object(eng, "_wait_for_vote_form_ready", return_value="ready"), \
             patch.object(eng, "_human_check_visible", return_value=False), \
             patch.object(eng, "_mark_current_proxy_failed", return_value=True) as mock_mark, \
             patch("engine.vote_process.check_already_voted", return_value=False), \
             patch("engine.vote_process.fill_nickname", return_value=True), \
             patch("engine.vote_process.solve_turnstile", return_value=None):
            res = eng.vote("Hero")

        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "turnstile_bad_return")
        mock_mark.assert_not_called()

    def test_socks5_bridge_rejects_oversized_auth(self):
        import asyncio
        from utils.socks_bridge import Socks5HttpBridge

        bridge = Socks5HttpBridge("93.184.216.1", 1080, username="a" * 256, password="p")

        async def _fake_readexactly(n):
            return b"\x05\x02"

        async def _noop_coro():
            return None

        async def _fake_open(*args, **kwargs):
            mr = MagicMock()
            mr.readexactly = _fake_readexactly
            mw = MagicMock()
            mw.drain = _noop_coro
            return mr, mw

        async def run_check():
            with patch("utils.socks_bridge.asyncio.open_connection", side_effect=_fake_open):
                with self.assertRaises(ValueError):
                    await bridge._open_socks5_tunnel("all.mmotop.ru", 443)

        asyncio.run(run_check())

    def test_compat_recaptcha_token_and_banner(self):
        from engine import vote_process

        # 1. compat=recaptcha puts token in g-recaptcha-response without cf-turnstile-response
        page = self._build_turnstile_page(tokens="g_recap_tok", iframe_count=1)
        self.assertEqual(vote_process.solve_turnstile(page), "already_solved")
        js_eval = page.evaluate.call_args.args[0]
        self.assertIn("g-recaptcha-response", js_eval)
        self.assertIn("cf-turnstile-response", js_eval)

        # 2. .g-recaptcha container checkbox detected when no iframe yet
        page2 = MagicMock()
        tokens = iter(["", "g_tok2"])
        page2.evaluate.side_effect = lambda script: next(tokens, "g_tok2")
        page2.locator.side_effect = lambda sel: (
            MagicMock(count=MagicMock(return_value=1), first=MagicMock(is_visible=MagicMock(return_value=True), bounding_box=MagicMock(return_value={"x": 10, "y": 10, "width": 20, "height": 20})))
            if ".g-recaptcha" in sel
            else MagicMock(count=MagicMock(return_value=0), all=MagicMock(return_value=[]))
        )
        self.assertEqual(vote_process.solve_turnstile(page2), "solved")

        # 3. _has_turnstile_failure_banner checks element visibility, not raw HTML 'display: none'
        hidden_el = MagicMock()
        hidden_el.is_visible.return_value = False
        page_hidden = MagicMock()
        page_hidden.locator.return_value.all.return_value = [hidden_el]
        self.assertFalse(vote_process._has_turnstile_failure_banner(page_hidden))

        vis_el = MagicMock()
        vis_el.is_visible.return_value = True
        page_vis = MagicMock()
        page_vis.locator.return_value.all.return_value = [vis_el]
        self.assertTrue(vote_process._has_turnstile_failure_banner(page_vis))

    def test_browser_factory_no_fake_stealth_and_defaults(self):
        from engine.browser_factory import create_browser

        self.assertFalse(config.BLOCK_IMAGES)
        self.assertEqual(config.PROXY_IP_COOLDOWN_HOURS, 24)

        fake_ctx = MagicMock()
        fake_browser = MagicMock()
        fake_browser.new_context.return_value = fake_ctx
        fake_pw = MagicMock()
        fake_pw.chromium.launch.side_effect = [RuntimeError("chrome not installed"), fake_browser]

        with patch("engine.browser_factory.sync_playwright") as mock_sp:
            mock_sp.return_value.start.return_value = fake_pw
            pw, ctx, pg = create_browser()

        self.assertEqual(fake_pw.chromium.launch.call_count, 2)
        first_kwargs = fake_pw.chromium.launch.call_args_list[0].kwargs
        second_kwargs = fake_pw.chromium.launch.call_args_list[1].kwargs
        self.assertEqual(first_kwargs.get("channel"), config.BROWSER_CHANNEL)
        self.assertNotIn("channel", second_kwargs)
        self.assertNotIn("--disable-gpu", second_kwargs["args"])
        self.assertNotIn("--disable-blink-features=AutomationControlled", second_kwargs["args"])
        self.assertTrue(fake_browser.new_context.call_args.kwargs.get("no_viewport"))
        fake_ctx.add_init_script.assert_not_called()
        fake_ctx.route.assert_not_called()

    def test_proxy_anonymity_rejects_multi_ip_and_direct_ip(self):
        import utils.proxy as proxy_mod

        xff_resp = MagicMock(text='{"origin": "89.149.70.206, 93.184.216.10"}')
        xff_resp.json.return_value = {"origin": "89.149.70.206, 93.184.216.10"}
        self.assertEqual(proxy_mod._extract_public_ip(xff_resp), "")

        orig_direct = proxy_mod._DIRECT_PUBLIC_IP
        proxy_mod._DIRECT_PUBLIC_IP = "93.184.216.99"
        try:
            leak_resp = MagicMock(status_code=200, text="93.184.216.99")
            leak_resp.json.side_effect = ValueError()
            with patch("utils.proxy.requests.get", return_value=leak_resp):
                ok, _ms, ip, _proto = proxy_mod.check_proxy("http://93.184.216.99:8080", save_to_pool=False, update_db=False)
            self.assertFalse(ok)
            self.assertEqual(ip, "")
        finally:
            proxy_mod._DIRECT_PUBLIC_IP = orig_direct

    def test_captcha_error_does_not_burn_proxy(self):
        from db.models import add_account, add_user, get_db
        from engine.voter import VoteEngine

        add_user(5252, "u52")
        add_account("noburn@example.com", "secret", "NoBurnNick", owner_tg_id=5252)
        conn = get_db()
        p1, p2 = "http://93.184.216.31:8080", "http://93.184.216.32:8080"
        conn.execute("INSERT INTO proxies(proxy, type, status, fail_count) VALUES (?, 'http', 'working', 0)", (p1,))
        conn.execute("INSERT INTO proxies(proxy, type, status, fail_count) VALUES (?, 'http', 'working', 0)", (p2,))
        conn.commit()

        seq = iter([p1, p2])
        eng = VoteEngine()
        orig_wait = config.WAIT_FOR_PROXY_UNTIL_FOUND
        config.WAIT_FOR_PROXY_UNTIL_FOUND = False
        try:
            def fake_vote_cap(self_eng, nickname, take_screenshot=False, is_final_attempt=False):
                if self_eng._voting_proxy == p1:
                    self_eng.last_turnstile_error = "turnstile_failed_passive"
                    return {"success": False, "error": "turnstile_failed_passive"}
                return {"success": True, "already_voted": False}

            with patch.object(eng, "_acquire_vote_proxy", side_effect=lambda is_cancelled=None: next(seq)), \
                 patch("engine.voter.get_proxy_exit_ip", return_value="93.184.216.32"), \
                 patch.object(VoteEngine, "_create_browser", new=lambda s, **kw: setattr(s, "page", MagicMock())), \
                 patch.object(VoteEngine, "login", return_value=True), \
                 patch.object(VoteEngine, "vote", new=fake_vote_cap):
                res = eng.run_account("noburn@example.com", "secret", "NoBurnNick")
        finally:
            config.WAIT_FOR_PROXY_UNTIL_FOUND = orig_wait

        self.assertTrue(res["success"])
        row1 = get_db().execute("SELECT status, fail_count FROM proxies WHERE proxy=?", (p1,)).fetchone()
        self.assertEqual(row1["status"], "working")
        self.assertEqual(row1["fail_count"], 0)

    def test_before_submit_allows_proxy_retry_after_captcha_fail(self):
        from db.models import add_account, add_user, get_db
        from engine.voter import VoteEngine
        from services.voting import run_vote

        add_user(5353, "u53")
        acc_id = add_account("retryok@example.com", "secret", "RetryNick", owner_tg_id=5353)
        acc = {"id": acc_id, "email": "retryok@example.com", "password": "secret", "nickname": "RetryNick", "server_id": config.SERVER_ID, "proxy": ""}
        p1, p2 = "http://93.184.216.41:8080", "http://93.184.216.42:8080"
        seq = iter([p1, p2])

        def fake_vote_seq(self_eng, nickname, take_screenshot=False, is_final_attempt=False):
            # Имитируем реальный порядок: до отправки before_submit НЕ дёргается на failed_passive,
            # а на втором прокси (успешном) before_submit вызывается непосредственно перед отправкой
            if self_eng._voting_proxy == p1:
                self_eng.last_turnstile_error = "turnstile_failed_passive"
                return {"success": False, "error": "turnstile_failed_passive"}
            if self_eng.before_submit:
                self_eng.before_submit()
            return {"success": True, "already_voted": False}

        orig_wait = config.WAIT_FOR_PROXY_UNTIL_FOUND
        config.WAIT_FOR_PROXY_UNTIL_FOUND = False
        try:
            with patch("engine.voter.VoteEngine._acquire_vote_proxy", side_effect=lambda is_cancelled=None: next(seq)), \
                 patch("engine.voter.get_proxy_exit_ip", side_effect=lambda p: p.split("://")[1].split(":")[0]), \
                 patch.object(VoteEngine, "_create_browser", new=lambda s, **kw: setattr(s, "page", MagicMock())), \
                 patch.object(VoteEngine, "login", return_value=True), \
                 patch.object(VoteEngine, "vote", new=fake_vote_seq):
                res = run_vote(acc)
        finally:
            config.WAIT_FOR_PROXY_UNTIL_FOUND = orig_wait

        self.assertTrue(res["success"])
        self.assertEqual(res["task_state"], "awaiting_confirm")

    def test_turnstile_cross_origin_iframe_click_success(self):
        from engine import vote_process

        # Первые 12 чтений (initial check + 10 шагов + финальное чтение 5с цикла) пусто,
        # затем после _click_iframe_box приходит токен
        tokens = [""] * 12 + ["tok_iframe_box"]
        page = self._build_turnstile_page(
            tokens=tokens,
            iframe_count=1,
            iframe_visible=True,
            iframe_box={"x": 100.0, "y": 200.0, "width": 300.0, "height": 65.0},
            cb_visible=False,
        )
        self.assertEqual(vote_process.solve_turnstile(page), "solved_passive")
        page.mouse.click.assert_called_once()
        cx, cy = page.mouse.click.call_args.args
        self.assertGreaterEqual(cx, 127.0)
        self.assertLessEqual(cx, 133.0)
        self.assertGreaterEqual(cy, 229.5)
        self.assertLessEqual(cy, 235.5)

    def test_turnstile_scroll_center_recomputes_box_and_dismisses_overlays(self):
        from engine import vote_process
        from engine.browser_factory import create_browser

        # 1. Chrome args include Translate suppression flag
        fake_ctx = MagicMock()
        fake_browser = MagicMock()
        fake_browser.new_context.return_value = fake_ctx
        fake_pw = MagicMock()
        fake_pw.chromium.launch.return_value = fake_browser
        with patch("engine.browser_factory.sync_playwright") as mock_sp:
            mock_sp.return_value.start.return_value = fake_pw
            create_browser()
        self.assertIn("--disable-features=Translate", fake_pw.chromium.launch.call_args.kwargs["args"])

        # 2. _click_iframe_box dismisses visible overlay, scrolls iframe to center, waits 550-950ms,
        #    and reads bounding_box AFTER scroll (clicking updated y=400 rather than pre-scroll y=1500)
        events = []
        overlay_btn = MagicMock()
        overlay_btn.is_visible.return_value = True
        overlay_btn.click.side_effect = lambda **kw: events.append("overlay_click")

        overlay_loc = MagicMock()
        overlay_loc.count.return_value = 1
        overlay_loc.first = overlay_btn

        iframe_loc = MagicMock()
        iframe_loc.evaluate.side_effect = lambda script: events.append(("scroll_eval", script))

        def post_scroll_box():
            events.append("bounding_box")
            return {"x": 20.0, "y": 400.0, "width": 300.0, "height": 65.0}

        iframe_loc.bounding_box.side_effect = post_scroll_box

        page = MagicMock()
        page.wait_for_timeout.side_effect = lambda ms: events.append(("wait", ms))
        page.locator.side_effect = lambda sel: (
            overlay_loc if ".cookie-banner" in sel
            else MagicMock(count=MagicMock(return_value=0))
        )

        self.assertTrue(vote_process._click_iframe_box(page, iframe_loc))
        self.assertEqual(events[0], "overlay_click")
        scroll_idx = next(i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "scroll_eval")
        self.assertIn("block: 'center'", events[scroll_idx][1])
        self.assertEqual(events[scroll_idx + 1][0], "wait")
        self.assertTrue(550 <= events[scroll_idx + 1][1] <= 950)
        box_idx = events.index("bounding_box")
        self.assertGreater(box_idx, scroll_idx + 1)
        cx, cy = page.mouse.click.call_args.args
        self.assertAlmostEqual(cy, 432.5, delta=3.5)

    def test_vote_report_75_historical_30_deleted_continuous_numbering_across_pages(self):
        from bot import vote_reports
        from db.models import add_account, add_user, delete_account, get_db, get_now

        admin_id = 900101
        add_user(admin_id, "admin1")
        orig_admins = list(config.ADMIN_IDS)
        config.ADMIN_IDS = [admin_id]
        vote_reports._locks.clear()
        vote_reports._updated.clear()
        try:
            created_ids = []
            for i in range(1, 76):
                acc_id = add_account(f"u{i}@example.com", "secret123", f"Char{i:02d}", owner_tg_id=admin_id)
                created_ids.append(acc_id)
            self.assertEqual(created_ids[-1], 75)

            # Soft-delete 30 accounts (scattered IDs so remaining 45 have sparse SQLite IDs up to 75)
            deleted_ids = created_ids[:15] + created_ids[20:30] + created_ids[69:74]
            self.assertEqual(len(deleted_ids), 30)
            for acc_id in deleted_ids:
                delete_account(acc_id)

            day = get_now().date().isoformat()
            items = vote_reports.report_rows(admin_id, day)
            self.assertEqual(len(items), 45)
            self.assertEqual(items[-1]["id"], 75)
            self.assertEqual(len({item["id"] for item in items}), 45)

            # Verify continuous 1..45 numbering across all pages and matching header/footer totals
            all_lines = []
            expected_ranges = [(0, 1, 18), (1, 19, 36), (2, 37, 45)]
            for page_idx, start_num, end_num in expected_ranges:
                text, _kb, actual_page = vote_reports.render_report(items, day, page=page_idx, admin=True)
                self.assertEqual(actual_page, page_idx)
                self.assertIn("аккаунтов: 45", text)
                self.assertIn(f"Аккаунтов: 45 · страница {page_idx + 1}/3", text)
                numbered_lines = [ln for ln in text.splitlines() if ln and ln[0].isdigit() and ". " in ln]
                all_lines.extend(numbered_lines)
                self.assertEqual(len(numbered_lines), end_num - start_num + 1)
                self.assertTrue(numbered_lines[0].startswith(f"{start_num}. "))
                self.assertTrue(numbered_lines[-1].startswith(f"{end_num}. "))

            self.assertEqual([int(ln.split(".", 1)[0]) for ln in all_lines], list(range(1, 46)))
            self.assertNotIn("75. ", "\n".join(all_lines))

            # Archived accounts are also excluded cleanly
            get_db().execute("UPDATE accounts SET status='archived' WHERE id=?", (items[0]["id"],))
            get_db().commit()
            items_after_archive = vote_reports.report_rows(admin_id, day)
            self.assertEqual(len(items_after_archive), 44)
        finally:
            config.ADMIN_IDS = orig_admins
            vote_reports._locks.clear()
            vote_reports._updated.clear()

    def test_vote_report_edit_account_does_not_duplicate(self):
        import asyncio
        from unittest.mock import AsyncMock
        from bot import handlers, vote_reports
        from db.models import add_account, add_user, get_now

        admin_id = 900102
        add_user(admin_id, "admin2")
        orig_admins = list(config.ADMIN_IDS)
        config.ADMIN_IDS = [admin_id]
        try:
            add_account("edit@example.com", "secret123", "OldNick", owner_tg_id=admin_id)
            msg = MagicMock()
            msg.reply = AsyncMock()
            asyncio.run(handlers.handle_edit_account_by_number(MagicMock(), msg, ["1", "2", "NewNick"]))

            day = get_now().date().isoformat()
            items = vote_reports.report_rows(admin_id, day)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["nickname"], "NewNick")
            text, _kb, _page = vote_reports.render_report(items, day, page=0, admin=True)
            self.assertIn("1. NewNick", text)
            self.assertNotIn("OldNick", text)
            self.assertIn("Аккаунтов: 1 · страница 1/1", text)
        finally:
            config.ADMIN_IDS = orig_admins

    def test_vote_report_delete_updates_report_and_adjusts_page(self):
        import asyncio
        from unittest.mock import AsyncMock
        from bot import vote_reports
        from db.models import add_account, add_user, delete_account, get_db, get_now

        admin_id = 900103
        add_user(admin_id, "admin3")
        orig_admins = list(config.ADMIN_IDS)
        config.ADMIN_IDS = [admin_id]
        vote_reports._locks.clear()
        vote_reports._updated.clear()
        try:
            acc_ids = [
                add_account(f"d{i}@example.com", "secret123", f"DelChar{i:02d}", owner_tg_id=admin_id)
                for i in range(1, 21)
            ]
            day = get_now().date().isoformat()

            fake_client = MagicMock()
            fake_client.send_message = AsyncMock(return_value=MagicMock(id=501))
            fake_client.edit_message_text = AsyncMock()

            # Admin opens page 2 (index 1: items 19..20 of 20)
            ok = asyncio.run(vote_reports.refresh_report(fake_client, admin_id, day, force=True, page=1))
            self.assertTrue(ok)
            sent_text = fake_client.send_message.call_args.args[1]
            self.assertIn("Аккаунтов: 20 · страница 2/2", sent_text)
            self.assertIn("19. DelChar19", sent_text)

            # Delete 3 accounts -> 17 remain -> total pages drops from 2 to 1; refresh auto-clamps to page 0 (1/1)
            for aid in acc_ids[:3]:
                delete_account(aid)

            ok = asyncio.run(vote_reports.refresh_report(fake_client, admin_id, day, force=True))
            self.assertTrue(ok)
            fake_client.edit_message_text.assert_awaited_once()
            edited_text = fake_client.edit_message_text.call_args.args[2]
            self.assertIn("аккаунтов: 17", edited_text)
            self.assertIn("Аккаунтов: 17 · страница 1/1", edited_text)
            self.assertIn("1. DelChar04", edited_text)
            self.assertIn("17. DelChar20", edited_text)
            self.assertNotIn("DelChar01", edited_text)
            saved = get_db().execute(
                "SELECT page FROM report_messages WHERE chat_id=? AND report_day=?",
                (admin_id, day),
            ).fetchone()
            self.assertEqual(saved["page"], 0)
        finally:
            config.ADMIN_IDS = orig_admins
            vote_reports._locks.clear()
            vote_reports._updated.clear()

    def test_vote_report_non_admin_blocked_and_personal_notices_preserved(self):
        import asyncio
        from unittest.mock import AsyncMock
        from bot import operations, vote_reports
        from db.models import add_account, add_user, get_db, get_now

        admin_id = 900104
        user_id = 777001
        other_id = 777002
        add_user(admin_id, "admin4")
        add_user(user_id, "user1")
        add_user(other_id, "user2")
        orig_admins = list(config.ADMIN_IDS)
        config.ADMIN_IDS = [admin_id]
        vote_reports._locks.clear()
        vote_reports._updated.clear()
        try:
            a1 = add_account("u1_a@example.com", "secret123", "User1A", owner_tg_id=user_id)
            a2 = add_account("u1_b@example.com", "secret123", "User1B", owner_tg_id=user_id)
            _other = add_account("u2_a@example.com", "secret123", "SecretOtherChar", owner_tg_id=other_id)
            day = get_now().date().isoformat()
            conn = get_db()
            now_iso = get_now().isoformat()
            conn.execute(
                "INSERT INTO votes(account_id, server_id, nickname, voted_at, status) VALUES (?,?,?,?,?)",
                (a1, config.SERVER_ID, "User1A", now_iso, "confirmed"),
            )
            conn.execute(
                "INSERT INTO votes(account_id, server_id, nickname, voted_at, status) VALUES (?,?,?,?,?)",
                (a2, config.SERVER_ID, "User1B", now_iso, "attempted"),
            )
            conn.commit()

            fake_client = MagicMock()
            fake_client.send_message = AsyncMock(return_value=MagicMock(id=701))
            fake_client.edit_message_text = AsyncMock()

            # 1. Forged pagination callback by regular user is denied server-side
            cb_report = MagicMock()
            cb_report.data = f"vote_report:{day}:0"
            cb_report.from_user = MagicMock(id=user_id)
            cb_report.message = MagicMock(chat=MagicMock(id=user_id))
            cb_report.answer = AsyncMock()
            asyncio.run(vote_reports.handle_report_callback(fake_client, cb_report))
            cb_report.answer.assert_awaited_once()
            self.assertTrue(cb_report.answer.call_args.kwargs.get("show_alert"))
            fake_client.send_message.assert_not_called()

            # 2. Forged operations_report callback by regular user is denied
            cb_ops = MagicMock()
            cb_ops.data = "operations_report"
            cb_ops.from_user = MagicMock(id=user_id)
            cb_ops.answer = AsyncMock()
            asyncio.run(operations.operations_callback(fake_client, cb_ops))
            self.assertTrue(cb_ops.answer.call_args.kwargs.get("show_alert"))
            fake_client.send_message.assert_not_called()

            # 3. Direct refresh_report for non-admin refuses cleanly
            self.assertFalse(asyncio.run(vote_reports.refresh_report(fake_client, user_id, day, force=True)))
            fake_client.send_message.assert_not_called()

            # 4. publish_vote_updates sends general report ONLY to admin, and personal own-account notices ONLY to user
            user_rows = vote_reports.report_rows(user_id, day)
            self.assertEqual([r["email"] for r in user_rows], ["u1_a@example.com", "u1_b@example.com"])

            asyncio.run(vote_reports.publish_vote_updates(fake_client, [{"owner_tg_id": user_id}, {"owner_tg_id": other_id}], force=True, day=day))
            admin_msgs = [c.args[1] for c in fake_client.send_message.call_args_list if c.args[0] == admin_id]
            user_msgs = [c.args[1] for c in fake_client.send_message.call_args_list if c.args[0] == user_id]
            self.assertEqual(len(admin_msgs), 1)
            self.assertIn("Голосование — общий список", admin_msgs[0])
            self.assertEqual(len(user_msgs), 2)
            self.assertTrue(all("Голосование — общий список" not in m for m in user_msgs))
            self.assertTrue(any("User1A" in m for m in user_msgs))
            self.assertTrue(any("User1B" in m for m in user_msgs))
            self.assertTrue(all("SecretOtherChar" not in m for m in user_msgs))
        finally:
            config.ADMIN_IDS = orig_admins
            vote_reports._locks.clear()
            vote_reports._updated.clear()

    def test_vote_report_admin_open_refresh_and_paginate(self):
        import asyncio
        from unittest.mock import AsyncMock
        from bot import operations, vote_reports
        from db.models import add_account, add_user, get_now

        admin_id = 900105
        add_user(admin_id, "admin5", is_admin=True)
        orig_admins = list(config.ADMIN_IDS)
        config.ADMIN_IDS = []  # Admin granted strictly via DB users.is_admin=1
        vote_reports._locks.clear()
        vote_reports._updated.clear()
        try:
            for i in range(1, 46):
                add_account(f"adm{i}@example.com", "secret123", f"AdmChar{i:02d}", owner_tg_id=admin_id)
            day = get_now().date().isoformat()

            fake_client = MagicMock()
            fake_client.send_message = AsyncMock(return_value=MagicMock(id=801))
            fake_client.edit_message_text = AsyncMock()

            cb_open = MagicMock()
            cb_open.data = "operations_report"
            cb_open.from_user = MagicMock(id=admin_id)
            cb_open.answer = AsyncMock()
            asyncio.run(operations.operations_callback(fake_client, cb_open))
            fake_client.send_message.assert_awaited_once()
            self.assertIn("страница 1/3", fake_client.send_message.call_args.args[1])

            cb_page2 = MagicMock()
            cb_page2.data = f"vote_report:{day}:2"
            cb_page2.from_user = MagicMock(id=admin_id)
            cb_page2.message = MagicMock(chat=MagicMock(id=admin_id))
            cb_page2.answer = AsyncMock()
            asyncio.run(vote_reports.handle_report_callback(fake_client, cb_page2))
            page2_text = fake_client.edit_message_text.call_args.args[2]
            self.assertIn("страница 3/3", page2_text)
            self.assertIn("37. AdmChar37", page2_text)
            self.assertIn("45. AdmChar45", page2_text)

            # Refresh on page 2 works smoothly
            cb_refresh = MagicMock()
            cb_refresh.data = f"vote_report:{day}:2"
            cb_refresh.from_user = MagicMock(id=admin_id)
            cb_refresh.message = MagicMock(chat=MagicMock(id=admin_id))
            cb_refresh.answer = AsyncMock()
            asyncio.run(vote_reports.handle_report_callback(fake_client, cb_refresh))
            self.assertEqual(fake_client.edit_message_text.await_count, 2)
        finally:
            config.ADMIN_IDS = orig_admins
            vote_reports._locks.clear()
            vote_reports._updated.clear()

    def test_vote_report_preserves_historical_data_and_sqlite_sequence(self):
        from bot import vote_reports
        from db.models import add_account, add_user, delete_account, get_db, get_now

        admin_id = 900106
        add_user(admin_id, "admin6")
        orig_admins = list(config.ADMIN_IDS)
        config.ADMIN_IDS = [admin_id]
        try:
            ids = [
                add_account(f"hist{i}@example.com", "secret123", f"Hist{i:02d}", owner_tg_id=admin_id)
                for i in range(1, 76)
            ]
            conn = get_db()
            day = get_now().date().isoformat()
            now_iso = get_now().isoformat()
            for aid in ids:
                conn.execute(
                    "INSERT INTO votes(account_id, server_id, nickname, voted_at, status) VALUES (?,?,?,?,?)",
                    (aid, config.SERVER_ID, f"Hist{aid:02d}", now_iso, "confirmed"),
                )
                conn.execute(
                    "INSERT INTO vote_confirmations(account_id, server_id, vote_day, vote_id, confirmed_at) VALUES (?,?,?,?,?)",
                    (aid, config.SERVER_ID, day, aid, now_iso),
                )
            conn.commit()

            for aid in ids[:30]:
                delete_account(aid)

            items = vote_reports.report_rows(admin_id, day)
            text, _kb, _page = vote_reports.render_report(items, day, page=0, admin=True)
            self.assertEqual(len(items), 45)
            self.assertIn("1. Hist31", text)

            # Historical records, remaining DB IDs (31..75), and AUTOINCREMENT sequence must remain untouched
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM votes").fetchone()[0], 75)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM vote_confirmations").fetchone()[0], 75)
            self.assertEqual([item["id"] for item in items], list(range(31, 76)))
            seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='accounts'").fetchone()["seq"]
            self.assertGreaterEqual(seq, 75)
        finally:
            config.ADMIN_IDS = orig_admins

    def test_show_admin_accounts_sequential_and_banned_admin_blocked(self):
        import asyncio
        from unittest.mock import AsyncMock
        from bot import handlers, vote_reports
        from db.models import add_account, add_user, delete_account, get_db, get_now, is_admin

        banned_admin = 900107
        add_user(banned_admin, "banned_adm", is_admin=True)
        get_db().execute("UPDATE users SET status='banned' WHERE tg_id=?", (banned_admin,))
        get_db().commit()

        orig_admins = list(config.ADMIN_IDS)
        config.ADMIN_IDS = []
        try:
            self.assertFalse(is_admin(banned_admin))
            self.assertFalse(asyncio.run(handlers.is_admin_user(banned_admin)))

            a1 = add_account("sa1@example.com", "secret123", "FirstDel", owner_tg_id=banned_admin)
            add_account("sa2@example.com", "secret123", "SecondAct", owner_tg_id=banned_admin)
            delete_account(a1)

            cb = MagicMock()
            cb.data = "admin_accounts"
            cb.message = MagicMock()
            cb.message.edit_text = AsyncMock()
            cb.answer = AsyncMock()
            asyncio.run(handlers.show_admin_accounts(MagicMock(), cb))
            shown_text = cb.message.edit_text.call_args.args[0]
            self.assertIn("**№1**", shown_text)
            self.assertNotIn("**№2**", shown_text)
            self.assertFalse(vote_reports._is_report_admin(banned_admin))
        finally:
            config.ADMIN_IDS = orig_admins

    def test_carousel_success_excluded(self):
        import asyncio
        from db.models import add_account, add_user
        from services.batch_voting import run_batch

        add_user(9101, "cu1", is_admin=True)
        a1 = add_account("ok1@example.com", "secret123", "Ok1", owner_tg_id=9101)
        a2 = add_account("ok2@example.com", "secret123", "Ok2", owner_tg_id=9101)
        calls = []

        def fake_run_vote(account, is_cancelled=None, proxy_wait_timeout=None):
            calls.append(account["id"])
            return {"success": True, "already_voted": False, "task_state": "awaiting_confirm"}

        with patch("services.batch_voting.run_vote", side_effect=fake_run_vote):
            res = asyncio.run(run_batch(None, [{"id": a1, "email": "ok1@example.com"}, {"id": a2, "email": "ok2@example.com"}]))

        self.assertEqual(sorted(calls), [a1, a2])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(r["success"] for r in res))

    def test_carousel_failed_requeued_with_priority(self):
        import asyncio
        from db.models import add_account, add_user, get_active_accounts
        from db.runtime import claim_task, finish_task
        from services.batch_voting import run_batch

        add_user(9102, "cu2", is_admin=True)
        a1 = add_account("flaky@example.com", "secret123", "Flaky", owner_tg_id=9102)
        a2 = add_account("fresh@example.com", "secret123", "Fresh", owner_tg_id=9102)

        # No exponential backoff blackout in finish_task / get_active_accounts
        today = __import__("db.models", fromlist=["get_now"]).get_now().date().isoformat()
        t = claim_task(f"vote:{a1}:{config.SERVER_ID}:{today}", "vote", a1, {})
        finish_task(t["id"], "failed", "temporary turnstile fail")
        from db.models import get_db
        row = get_db().execute("SELECT next_attempt_at, fail_attempts FROM task_queue WHERE id=?", (t["id"],)).fetchone()
        self.assertIsNone(row["next_attempt_at"])
        self.assertEqual(row["fail_attempts"], 1)
        # Fresh account a2 has 0 attempts vs a1 (1 attempt), and BOTH remain active
        active_ids = {a["id"] for a in get_active_accounts()}
        self.assertEqual(active_ids, {a1, a2})

        # Carousel priority runs attempts=0 (a2) before attempts=1 (a1), and retries failures in the same cycle
        order = []
        state = {"a1_calls": 0}
        orig_conc = config.MAX_CONCURRENT_VOTES
        config.MAX_CONCURRENT_VOTES = 1
        try:
            def fake_run_vote(account, is_cancelled=None, proxy_wait_timeout=None):
                order.append(account["id"])
                if account["id"] == a1:
                    state["a1_calls"] += 1
                    if state["a1_calls"] == 1:
                        return {"success": False, "error": "temp"}
                    return {"success": True}
                return {"success": True}

            # Clear initial task row so both start attempts=0; a1 fails on 1st try, then runs AFTER fresh a2!
            get_db().execute("DELETE FROM task_queue")
            get_db().commit()
            accounts = [{"id": a1, "email": "flaky@example.com"}, {"id": a2, "email": "fresh@example.com"}]
            with patch("services.batch_voting.run_vote", side_effect=fake_run_vote):
                res = asyncio.run(run_batch(None, accounts))
        finally:
            config.MAX_CONCURRENT_VOTES = orig_conc

        self.assertEqual(order, [a1, a2, a1])
        self.assertTrue(all(r["success"] for r in res))

    def test_carousel_quarantine_after_20_separate_from_deferred(self):
        import asyncio
        from bot import vote_reports
        from db.models import add_account, add_user, get_active_accounts, get_db, get_now, save_vote_result
        from db.runtime import claim_task, finish_task
        from services.batch_voting import run_batch

        add_user(9103, "cu3", is_admin=True)
        a_bad = add_account("bad20@example.com", "secret123", "Bad20", owner_tg_id=9103)
        a_def = add_account("defonly@example.com", "secret123", "DefOnly", owner_tg_id=9103)
        now = get_now()
        today = now.date().isoformat()
        yesterday = (now - timedelta(days=1)).date().isoformat()

        # Yesterday's 20 failures must NOT block today's get_active_accounts
        t_old = claim_task(f"vote:{a_bad}:{config.SERVER_ID}:{yesterday}", "vote", a_bad, {})
        for _ in range(20):
            finish_task(t_old["id"], "failed", "old error")
        self.assertEqual({a["id"] for a in get_active_accounts()}, {a_bad, a_def})

        # 25 deferred attempts never increment fail_attempts and never quarantine a_def
        t_def = claim_task(f"vote:{a_def}:{config.SERVER_ID}:{today}", "vote", a_def, {})
        for _ in range(25):
            finish_task(t_def["id"], "deferred", "нет доступных рабочих прокси")
        row_def = get_db().execute("SELECT fail_attempts, next_attempt_at FROM task_queue WHERE id=?", (t_def["id"],)).fetchone()
        self.assertEqual(row_def["fail_attempts"], 0)
        self.assertIsNone(row_def["next_attempt_at"])
        self.assertIn(a_def, {a["id"] for a in get_active_accounts()})

        # Carousel quarantines a_bad strictly at MAX_DAILY_FAIL_ATTEMPTS (20) real errors
        bad_calls = {"n": 0}
        def_calls = {"n": 0}

        def fake_run_vote(account, is_cancelled=None, proxy_wait_timeout=None):
            from db.models import close_db
            try:
                if account["id"] == a_bad:
                    bad_calls["n"] += 1
                    t = claim_task(f"vote:{a_bad}:{config.SERVER_ID}:{today}", "vote", a_bad, {}, ignore_backoff=True)
                    res = {"success": False, "error": "site glitch", "task_id": t["id"], "task_state": "failed",
                           "attempt_key": f"task:{t['id']}:{t['attempts']}"}
                    save_vote_result(account, res, server_id=str(config.SERVER_ID))
                    return res
                def_calls["n"] += 1
                return {"success": False, "deferred": True, "error": "нет доступных рабочих прокси", "task_state": "deferred"}
            finally:
                close_db()

        with patch("services.batch_voting.run_vote", side_effect=fake_run_vote), \
             self.assertLogs("mmovote.voting", level="WARNING") as cm:
            res = asyncio.run(run_batch(None, [
                {"id": a_bad, "email": "bad20@example.com", "server_id": config.SERVER_ID},
                {"id": a_def, "email": "defonly@example.com", "server_id": config.SERVER_ID},
            ], max_deferred_rounds=3))

        self.assertEqual(bad_calls["n"], 20)
        self.assertEqual(def_calls["n"], 3)
        self.assertTrue(res[0].get("quarantined"))
        self.assertFalse(res[1].get("quarantined"))
        self.assertTrue(any("требует ручного разбора" in line for line in cm.output))

        # After 20 real fails: a_bad is excluded from get_active_accounts (until tomorrow/reset), a_def remains eligible
        self.assertEqual([a["id"] for a in get_active_accounts()], [a_def])
        self.assertIsNone(claim_task(f"vote:{a_bad}:{config.SERVER_ID}:{today}", "vote", a_bad, {}))

        # Report marks a_bad as quarantined without scheduling retry
        report = vote_reports.report_rows(9103, today)
        bad_row = next(r for r in report if r["id"] == a_bad)
        self.assertIn("требует ручного разбора", bad_row["reason"])
        self.assertEqual(bad_row["action"], "")

    def test_carousel_proxy_timeout_returns_deferred_and_advances_queue(self):
        from db.models import add_account, add_user
        from engine.voter import VoteEngine

        add_user(9104, "cu4", is_admin=True)
        a1 = add_account("tout1@example.com", "secret123", "Tout1", owner_tg_id=9104)
        a2 = add_account("tout2@example.com", "secret123", "Tout2", owner_tg_id=9104)

        orig_wait = config.WAIT_FOR_PROXY_UNTIL_FOUND
        orig_pause = config.PROXY_RETRY_PAUSE_SECONDS
        config.WAIT_FOR_PROXY_UNTIL_FOUND = True
        config.PROXY_RETRY_PAUSE_SECONDS = 1
        try:
            # 1. _acquire_vote_proxy stops when deadline expires even with WAIT_FOR_PROXY_UNTIL_FOUND=True
            eng = VoteEngine()
            eng.current_email = "tout1@example.com"
            fake_clock = {"t": 100.0}

            def fake_monotonic():
                return fake_clock["t"]

            def fake_resolve(*args, **kwargs):
                fake_clock["t"] += 15.0
                return None

            with patch("engine.voter.time.monotonic", side_effect=fake_monotonic), \
                 patch("engine.voter.resolve_and_verify_proxy", side_effect=fake_resolve), \
                 patch("engine.voter.time.sleep"):
                res = eng.run_account("tout1@example.com", "secret123", "Tout1", proxy_wait_timeout=20)
            self.assertFalse(res["success"])
            self.assertTrue(res.get("deferred"))
            self.assertEqual(res["error"], "нет доступных рабочих прокси")

            # 2. run_all_active uses VoteCarousel + proxy_wait_timeout and moves to second account
            seen = []
            def fake_run_vote(account, is_cancelled=None, proxy_wait_timeout=None):
                seen.append((account["id"], proxy_wait_timeout))
                if account["id"] == a1:
                    return {"success": False, "deferred": True, "error": "нет доступных рабочих прокси", "task_state": "deferred"}
                return {"success": True}

            with patch("services.voting.run_vote", side_effect=fake_run_vote):
                res_all = eng.run_all_active(proxy_wait_timeout=45, max_deferred_rounds=2)
            self.assertEqual(seen, [(a1, 45), (a2, 45), (a1, 45)])
            self.assertEqual(len(res_all), 2)
            self.assertTrue(res_all[1]["success"])
        finally:
            config.WAIT_FOR_PROXY_UNTIL_FOUND = orig_wait
            config.PROXY_RETRY_PAUSE_SECONDS = orig_pause

    def test_verify_votes_does_not_block_or_interrupt_active_voting(self):
        import asyncio
        from bot import handlers
        from db.models import add_account, add_user, get_db, get_now
        import main

        add_user(9105, "cu5", is_admin=True)
        acc_id = add_account("ver1@example.com", "secret123", "Ver1", owner_tg_id=9105)
        add_account("ver2@example.com", "secret123", "Ver2", owner_tg_id=9105)
        old_time = (get_now() - timedelta(hours=4)).isoformat()
        conn = get_db()
        conn.execute(
            "INSERT INTO votes(account_id, server_id, nickname, voted_at, status) VALUES (?,?,?,?,?)",
            (acc_id, config.SERVER_ID, "Ver1", old_time, "submitted"),
        )
        conn.commit()

        orig_in_progress = handlers.voting_in_progress
        try:
            # 1. If voting_in_progress=True, verify_votes returns immediately without calling verify_votes_sync
            handlers.voting_in_progress = True
            with patch.object(main, "verify_votes_sync") as mock_sync:
                asyncio.run(main.verify_votes())
            mock_sync.assert_not_called()

            # 2. verify_votes_sync stops cleanly before checking if is_cancelled() signals active voting
            handlers.voting_in_progress = False
            with patch("engine.voter.VoteEngine") as mock_eng:
                updates = main.verify_votes_sync(is_cancelled=lambda: True)
            self.assertEqual(updates, [])
            mock_eng.assert_not_called()

            # 3. verify_votes keeps mmovote_voting.lock free (never blocks scheduled_vote/start_voting)
            called = {"count": 0}
            def fake_sync(is_cancelled=None):
                called["count"] += 1
                self.assertFalse(main._external_vote_lock_active())
                return []

            with patch.object(main, "verify_votes_sync", side_effect=fake_sync):
                asyncio.run(main.verify_votes())
            self.assertEqual(called["count"], 1)
        finally:
            handlers.voting_in_progress = orig_in_progress

    def test_manual_voting_prepares_pool_ignores_prior_quarantine_and_keeps_searching(self):
        import asyncio
        from bot import handlers
        from db.models import add_account, add_user, get_now
        from db.runtime import claim_task, finish_task
        from engine.voter import VoteEngine
        from services.batch_voting import run_batch

        add_user(9106, "cu6", is_admin=True)
        a1 = add_account("man1@example.com", "secret123", "Man1", owner_tg_id=9106)
        today = get_now().date().isoformat()
        t = claim_task(f"vote:{a1}:{config.SERVER_ID}:{today}", "vote", a1, {})
        for _ in range(config.MAX_DAILY_FAIL_ATTEMPTS):
            finish_task(t["id"], "failed", "earlier error")

        # 1. run_voting_async triggers prepare_proxy_pool even if safe_group_count == 20 (when needed_groups == 60)
        prep_calls = []
        run_impl_kwargs = []

        async def fake_ok(*args, **kwargs):
            return True

        def fake_prep(required, **kwargs):
            prep_calls.append((required, kwargs))
            return {"checked": 10, "safe": 60, "target": kwargs.get("target_override")}

        async def fake_run_batch(client, accs, **kwargs):
            run_impl_kwargs.append(kwargs)
            return [{"success": True, "already_voted": False} for _ in accs]

        fake_accs = [{"id": i, "email": f"m{i}@example.com", "server_id": config.SERVER_ID} for i in range(1, 46)]
        with patch("bot.manual_vote_status.update_status", side_effect=fake_ok), \
             patch("bot.manual_vote_status.finish_status", side_effect=fake_ok), \
             patch("services.proxy_pool.safe_group_count", return_value=20), \
             patch("services.proxy_pool.prepare_proxy_pool", side_effect=fake_prep), \
             patch("services.batch_voting.run_batch", side_effect=fake_run_batch):
            asyncio.run(handlers.run_voting_async(MagicMock(), 999, fake_accs, 555, get_now().date()))

        self.assertEqual(len(prep_calls), 1)
        self.assertEqual(prep_calls[0][1]["timeout_override"], config.PROXY_PREPARE_TIMEOUT)
        self.assertTrue(prep_calls[0][1]["force_refresh"])
        self.assertTrue(run_impl_kwargs[0].get("manual"))

        # 2. run_batch(manual=True) ignores prior daily quarantine, passes proxy_wait_timeout=0 & force_proxy_wait=True,
        #    and retries past 3 deferred rounds until success
        calls = []
        def fake_run_vote(account, is_cancelled=None, proxy_wait_timeout=None, force_proxy_wait=False):
            calls.append((proxy_wait_timeout, force_proxy_wait))
            if len(calls) <= 4:
                return {"success": False, "deferred": True, "error": "нет доступных рабочих прокси", "task_state": "deferred"}
            return {"success": True, "already_voted": False}

        with patch("services.batch_voting.run_vote", side_effect=fake_run_vote):
            res = asyncio.run(run_batch(None, [{"id": a1, "email": "man1@example.com", "server_id": config.SERVER_ID}], manual=True))

        self.assertEqual(len(calls), 5)
        self.assertTrue(all(pt == 0 and fw is True for pt, fw in calls))
        self.assertTrue(res[0]["success"])

        # 3. _acquire_vote_proxy(wait_timeout=0, force_wait=True) searches & force-refreshes even if WAIT_FOR_PROXY_UNTIL_FOUND=False
        orig_wait = config.WAIT_FOR_PROXY_UNTIL_FOUND
        orig_pause = config.PROXY_RETRY_PAUSE_SECONDS
        config.WAIT_FOR_PROXY_UNTIL_FOUND = False
        config.PROXY_RETRY_PAUSE_SECONDS = 1
        try:
            eng = VoteEngine()
            eng.current_email = "man1@example.com"
            seen_refresh = []
            def fake_resolve(*args, **kwargs):
                seen_refresh.append(kwargs.get("force_refresh", False))
                return "http://93.184.216.99:8080" if len(seen_refresh) >= 2 else None
            with patch("engine.voter.resolve_and_verify_proxy", side_effect=fake_resolve), \
                 patch("engine.voter.time.sleep"):
                chosen = eng._acquire_vote_proxy(wait_timeout=0, force_wait=True)
            self.assertEqual(chosen, "http://93.184.216.99:8080")
            self.assertEqual(seen_refresh, [False, True])
        finally:
            config.WAIT_FOR_PROXY_UNTIL_FOUND = orig_wait
            config.PROXY_RETRY_PAUSE_SECONDS = orig_pause

    def test_promo_engine_single_driver_pins_thread_and_clicks_refill(self):
        import asyncio
        import threading
        from engine.promo_voter import MultiPromoVoterEngine, PromoVoterEngine, create_engine

        # 1. create_engine(1) uses MultiPromoVoterEngine(1) so prewarm, every submit_promo,
        #    and close_driver execute on ONE dedicated thread, never on asyncio or random pool threads.
        seen_threads = []
        loop_thread = threading.get_ident()
        eng = create_engine(1)
        self.assertIsInstance(eng, MultiPromoVoterEngine)
        try:
            def rec_prewarm(forms):
                seen_threads.append(("prewarm", threading.get_ident()))

            def rec_submit(nick, promo, link, tab_index, check_cache=None):
                seen_threads.append((f"submit:{nick}", threading.get_ident()))
                return {"success": True, "detected_index": tab_index, "error": ""}

            def rec_close():
                seen_threads.append(("close", threading.get_ident()))

            eng.engines[0].prewarm_forms = rec_prewarm
            eng.engines[0].submit_promo = rec_submit
            eng.engines[0].close_driver = rec_close

            async def run_async_sequence():
                await asyncio.to_thread(eng.prewarm_forms, [(0, "CODE1", "https://forms.yandex.ru/cloud/abc/?page=1")])
                await asyncio.to_thread(eng.submit_promo, "Nick1", "CODE1", "https://forms.yandex.ru/cloud/abc/?page=1", 0)
                await asyncio.to_thread(eng.submit_promo, "Nick2", "CODE1", "https://forms.yandex.ru/cloud/abc/?page=1", 0)
                await asyncio.to_thread(eng.close_driver)

            asyncio.run(run_async_sequence())
        finally:
            eng.close_all()

        tids = [tid for _tag, tid in seen_threads]
        self.assertEqual(len(set(tids)), 1)
        self.assertNotEqual(tids[0], loop_thread)

        # 2. _try_click_refill_button finds and clicks "Заполнить ещё" when confirmation screen stays open
        promo_eng = PromoVoterEngine()
        refill_btn = MagicMock()
        refill_btn.is_visible.return_value = True
        refill_btn.is_enabled.return_value = True
        refill_loc = MagicMock()
        refill_loc.count.return_value = 1
        refill_loc.nth.return_value = refill_btn
        promo_eng.page = MagicMock()
        promo_eng.page.locator.return_value = refill_loc
        self.assertTrue(promo_eng._try_click_refill_button())
        refill_btn.click.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
