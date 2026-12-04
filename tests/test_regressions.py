import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet

import config
from db import models


class TempDatabaseMixin:
    def setUp(self):
        self._old_database = config.DATABASE
        self._old_key = config.DB_ENCRYPTION_KEY
        fd, self._db_path = tempfile.mkstemp(prefix="mmovote_test_", suffix=".db")
        os.close(fd)
        os.unlink(self._db_path)
        config.DATABASE = self._db_path
        config.DB_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
        self._close_db()

    def tearDown(self):
        self._close_db()
        for suffix in ("", "-wal", "-shm"):
            path = self._db_path + suffix
            if os.path.exists(path):
                os.unlink(path)
        config.DATABASE = self._old_database
        config.DB_ENCRYPTION_KEY = self._old_key

    def _close_db(self):
        conn = getattr(models._local, "conn", None)
        if conn is not None:
            conn.close()
            models._local.conn = None


class DatabaseRegressionTests(TempDatabaseMixin, unittest.TestCase):
    def test_init_db_migrates_legacy_proxy_table_without_score(self):
        conn = sqlite3.connect(self._db_path)
        conn.execute("""
            CREATE TABLE proxies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                proxy TEXT NOT NULL UNIQUE,
                type TEXT DEFAULT 'http',
                status TEXT DEFAULT 'untested'
            )
        """)
        conn.commit()
        conn.close()

        models.init_db()

        columns = {
            row["name"] for row in models.get_db().execute("PRAGMA table_info(proxies)").fetchall()
        }
        index = models.get_db().execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_proxies_status_score'"
        ).fetchone()
        self.assertIn("score", columns)
        self.assertIn("exit_ip", columns)
        self.assertIsNotNone(index)

    def test_init_db_creates_clean_database_with_audit_index(self):
        models.init_db()
        conn = models.get_db()

        audit_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='audit_logs'"
        ).fetchone()
        audit_index = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_audit_logs_user_created'"
        ).fetchone()

        self.assertIsNotNone(audit_table)
        self.assertIsNotNone(audit_index)

    def test_repeated_init_preserves_rejected_vote_status(self):
        models.init_db()
        account_id = models.add_account("rejected@example.com", "secret-password", "Hero")
        vote_id = models.add_vote(account_id, config.SERVER_ID, "Hero")
        conn = models.get_db()
        conn.execute(
            "UPDATE votes SET status='rejected', error='Не найден после проверок' WHERE id=?",
            (vote_id,),
        )
        conn.commit()

        models.init_db()

        vote = conn.execute("SELECT status, error FROM votes WHERE id=?", (vote_id,)).fetchone()
        self.assertEqual(vote["status"], "rejected")
        self.assertEqual(vote["error"], "Не найден после проверок")

    def test_encryption_failure_never_saves_plaintext(self):
        with patch("db.models._get_or_create_encryption_key", side_effect=ValueError("bad key")):
            with self.assertRaises(RuntimeError):
                models.encrypt_password("open-password")

    def test_get_unconfirmed_votes_decrypts_password_and_skips_errors(self):
        models.init_db()
        account_id = models.add_account(
            "player@example.com",
            "secret-password",
            "Hero",
            owner_tg_id=123,
        )
        old_time = (models.get_now() - timedelta(hours=7)).isoformat()
        good_vote_id = models.add_vote(account_id, config.SERVER_ID, "Hero")
        error_vote_id = models.add_vote(account_id, config.SERVER_ID, "Hero", error="network failed")
        already_vote_id = models.add_vote(account_id, config.SERVER_ID, "Hero", already_voted=True)

        conn = models.get_db()
        conn.execute("UPDATE votes SET voted_at=? WHERE id IN (?, ?, ?)", (old_time, good_vote_id, error_vote_id, already_vote_id))
        conn.commit()

        votes = models.get_unconfirmed_votes()

        self.assertEqual([v["id"] for v in votes], [good_vote_id])
        self.assertEqual(votes[0]["password"], "secret-password")

    def test_get_unconfirmed_votes_respects_last_checked_interval(self):
        models.init_db()
        account_id = models.add_account(
            "player2@example.com",
            "secret-password",
            "Hero2",
            owner_tg_id=123,
        )
        old_time = (models.get_now() - timedelta(hours=7)).isoformat()
        recent_time = (models.get_now() - timedelta(minutes=30)).isoformat()
        
        # Vote 1: older than 6h, never checked -> should be returned
        vote1_id = models.add_vote(account_id, config.SERVER_ID, "Hero2")
        # Vote 2: older than 6h, checked 30 min ago -> should NOT be returned by default
        vote2_id = models.add_vote(account_id, config.SERVER_ID, "Hero2")
        
        conn = models.get_db()
        conn.execute("UPDATE votes SET voted_at=? WHERE id IN (?, ?)", (old_time, vote1_id, vote2_id))
        conn.execute("UPDATE votes SET last_checked=? WHERE id=?", (recent_time, vote2_id))
        conn.commit()
        
        # Test normal retrieval (respects last_checked with default 3-hour interval)
        votes = models.get_unconfirmed_votes(interval_hours=3)
        self.assertEqual([v["id"] for v in votes], [vote1_id])
        
        # Нулевой интервал разрешает повторную проверку без отдельного режима 23:59.
        votes_without_wait = models.get_unconfirmed_votes(interval_hours=0)
        self.assertEqual(sorted([v["id"] for v in votes_without_wait]), sorted([vote1_id, vote2_id]))

    def test_get_unconfirmed_votes_waits_three_hours_before_first_check(self):
        models.init_db()
        account_id = models.add_account(
            "three-hours@example.com",
            "secret-password",
            "Hero3",
            owner_tg_id=123,
        )
        too_early_id = models.add_vote(account_id, config.SERVER_ID, "Hero3")
        ready_id = models.add_vote(account_id, config.SERVER_ID, "Hero3")
        conn = models.get_db()
        conn.execute(
            "UPDATE votes SET voted_at=? WHERE id=?",
            ((models.get_now() - timedelta(hours=2, minutes=59)).isoformat(), too_early_id),
        )
        conn.execute(
            "UPDATE votes SET voted_at=? WHERE id=?",
            ((models.get_now() - timedelta(hours=3, minutes=1)).isoformat(), ready_id),
        )
        conn.commit()

        votes = models.get_unconfirmed_votes()

        self.assertEqual([vote["id"] for vote in votes], [ready_id])


    def test_save_vote_result_records_success_with_account_server_id(self):
        models.init_db()
        account_id = models.add_account(
            "player@example.com",
            "secret-password",
            "Hero",
            server_id="99999",
            owner_tg_id=123,
        )
        account = models.get_account(account_id)

        vote_id = models.save_vote_result(account, {"success": True, "screenshot": "ok.png", "proxy": "http://1.2.3.4:8080"})

        conn = models.get_db()
        vote = conn.execute("SELECT * FROM votes WHERE id=?", (vote_id,)).fetchone()
        updated = models.get_account(account_id)

        self.assertEqual(vote["server_id"], "99999")
        self.assertEqual(vote["already_voted"], 0)
        self.assertEqual(updated["votes_total"], 0)
        self.assertTrue(models.confirm_vote(vote_id))
        self.assertEqual(models.get_account(account_id)['votes_total'], 1)
        self.assertEqual(updated["proxy"], "http://1.2.3.4:8080")

    def test_save_vote_result_already_voted_does_not_increment_total(self):
        models.init_db()
        account_id = models.add_account(
            "player@example.com",
            "secret-password",
            "Hero",
            owner_tg_id=123,
        )
        conn = models.get_db()
        conn.execute("UPDATE accounts SET votes_total=5, votes_today=2 WHERE id=?", (account_id,))
        conn.commit()
        account = models.get_account(account_id)

        vote_id = models.save_vote_result(account, {"success": True, "already_voted": True, "proxy": "http://1.2.3.4:8080"})

        vote = conn.execute("SELECT * FROM votes WHERE id=?", (vote_id,)).fetchone()
        updated = models.get_account(account_id)

        self.assertEqual(vote["already_voted"], 1)
        self.assertEqual(updated["votes_total"], 5)
        self.assertEqual(updated["votes_today"], 2)
        self.assertIsNotNone(updated["last_vote"])

    def test_confirm_vote_preserves_already_voted_status(self):
        models.init_db()
        account_id = models.add_account(
            "already@example.com",
            "secret-password",
            "Hero",
            owner_tg_id=123,
        )
        vote_id = models.add_vote(
            account_id,
            config.SERVER_ID,
            "Hero",
            already_voted=True,
        )

        models.confirm_vote(vote_id)

        vote = models.get_db().execute(
            "SELECT confirmed, status FROM votes WHERE id=?",
            (vote_id,),
        ).fetchone()
        self.assertEqual(vote["confirmed"], 1)
        self.assertEqual(vote["status"], "already_voted")

    def test_weekly_report_separates_attempts_from_successful_votes(self):
        models.init_db()
        account_id = models.add_account("player@example.com", "secret-password", "Hero")

        models.add_vote(account_id, config.SERVER_ID, "Hero")
        models.add_vote(account_id, config.SERVER_ID, "Hero", error="network failed")
        models.add_vote(account_id, config.SERVER_ID, "Hero", already_voted=True)

        report = models.get_weekly_report()

        self.assertEqual(len(report), 1)
        self.assertEqual(report[0]["attempts"], 3)
        self.assertEqual(report[0]["votes"], 1)
        self.assertEqual(report[0]["errors"], 1)
        self.assertEqual(report[0]["already_voted"], 1)

    def test_transient_vote_error_keeps_account_active_for_retry(self):
        models.init_db()
        account_id = models.add_account(
            "player@example.com",
            "secret-password",
            "Hero",
            owner_tg_id=123,
        )
        account = models.get_account(account_id)

        models.save_vote_result(account, {"success": False, "error": "proxy timeout while loading MMOTOP"})

        updated = models.get_account(account_id)
        self.assertEqual(updated["status"], "active")

    def test_reserve_next_working_proxy_is_atomic_and_skips_reserved(self):
        models.init_db()
        models.add_proxy("http://1.1.1.1:8080")
        models.add_proxy("http://2.2.2.2:8080")
        conn = models.get_db()
        conn.execute("UPDATE proxies SET status='working', score=100, reserved_until=NULL")
        conn.commit()

        first = models.reserve_next_working_proxy(strict_24h=False, minutes=15)
        second = models.reserve_next_working_proxy(strict_24h=False, minutes=15)
        third = models.reserve_next_working_proxy(strict_24h=False, minutes=15)

        self.assertIn(first, {"http://1.1.1.1:8080", "http://2.2.2.2:8080"})
        self.assertIn(second, {"http://1.1.1.1:8080", "http://2.2.2.2:8080"})
        self.assertNotEqual(first, second)
        self.assertIsNone(third)

    def test_history_check_can_reuse_ip_but_vote_selector_cannot(self):
        models.init_db()
        proxy = "http://1.1.1.1:8080"
        models.add_proxy(proxy)
        conn = models.get_db()
        old_time = (models.get_now() - timedelta(hours=2)).isoformat()
        conn.execute(
            "UPDATE proxies SET status='working', exit_ip='203.0.113.10', "
            "exit_subnet='203.0.113.0/24', last_used=? WHERE proxy=?",
            (old_time, proxy),
        )
        conn.execute(
            "INSERT INTO proxy_ip_usage(exit_ip, exit_subnet, proxy, used_at) VALUES (?, ?, ?, ?)",
            ("203.0.113.10", "203.0.113.0/24", proxy, old_time),
        )
        conn.commit()

        self.assertIsNone(models.reserve_next_working_proxy(strict_24h=True))
        self.assertEqual(models.reserve_working_proxy_for_check(), proxy)

    def test_same_external_ip_cannot_be_claimed_twice_in_24_hours(self):
        models.init_db()

        first = models.claim_proxy_exit_ip(
            "http://1.1.1.1:8080", "203.0.113.10", strict_subnet=False
        )
        second = models.claim_proxy_exit_ip(
            "http://2.2.2.2:8080", "203.0.113.10", strict_subnet=False
        )

        self.assertTrue(first)
        self.assertFalse(second)

    def test_strict_subnet_policy_blocks_another_ipv4_in_same_subnet(self):
        models.init_db()

        first = models.claim_proxy_exit_ip(
            "http://1.1.1.1:8080", "203.0.113.10", strict_subnet=True
        )
        second = models.claim_proxy_exit_ip(
            "http://2.2.2.2:8080", "203.0.113.99", strict_subnet=True
        )

        self.assertTrue(first)
        self.assertFalse(second)

    def test_proxy_selector_skips_another_endpoint_with_used_external_ip(self):
        models.init_db()
        models.add_proxy("http://1.1.1.1:8080")
        models.add_proxy("http://2.2.2.2:8080")
        conn = models.get_db()
        conn.execute(
            "UPDATE proxies SET status='working', exit_ip='203.0.113.10', exit_subnet='203.0.113.0/24'"
        )
        conn.commit()
        self.assertTrue(models.claim_proxy_exit_ip(
            "http://1.1.1.1:8080", "203.0.113.10", strict_subnet=False
        ))

        selected = models.reserve_next_working_proxy(strict_24h=False)

        self.assertIsNone(selected)

    def test_add_account_rejects_duplicate_email_case_insensitively(self):
        models.init_db()
        models.add_account("Player@Example.com", "secret-password")

        with self.assertRaisesRegex(ValueError, "уже добавлен"):
            models.add_account("player@example.com", "another-password")

    def test_init_db_does_not_restore_manually_cleared_trial(self):
        models.init_db()
        models.add_user(777, "Пользователь")
        conn = models.get_db()
        conn.execute(
            "UPDATE users SET plan='trial', trial_until=NULL, subscription_until=NULL WHERE tg_id=777"
        )
        conn.commit()

        models.init_db()

        user = models.get_user(777)
        self.assertIsNone(user["trial_until"])

    def test_vote_result_tracks_submission_status_and_external_ip(self):
        models.init_db()
        account_id = models.add_account("status@example.com", "secret-password", "Hero")
        account = models.get_account(account_id)

        vote_id = models.save_vote_result(
            account,
            {
                "success": True,
                "proxy": "http://1.1.1.1:8080",
                "exit_ip": "203.0.113.10",
            },
        )

        row = models.get_db().execute("SELECT * FROM votes WHERE id=?", (vote_id,)).fetchone()
        self.assertEqual(row["status"], "submitted")
        self.assertEqual(row["exit_ip"], "203.0.113.10")

        models.confirm_vote(vote_id)
        row = models.get_db().execute("SELECT * FROM votes WHERE id=?", (vote_id,)).fetchone()
        self.assertEqual(row["status"], "confirmed")

    def test_vote_is_rejected_only_after_multiple_delayed_checks(self):
        models.init_db()
        account_id = models.add_account("reject@example.com", "secret-password", "Hero")
        vote_id = models.add_vote(account_id, config.SERVER_ID, "Hero")
        conn = models.get_db()
        old_time = (models.get_now() - timedelta(hours=40)).isoformat()
        conn.execute("UPDATE votes SET voted_at=? WHERE id=?", (old_time, vote_id))
        conn.commit()

        self.assertFalse(models.mark_vote_not_found(vote_id))
        self.assertFalse(models.mark_vote_not_found(vote_id))
        self.assertTrue(models.mark_vote_not_found(vote_id))

        row = conn.execute("SELECT status, check_count FROM votes WHERE id=?", (vote_id,)).fetchone()
        self.assertEqual(row["status"], "rejected")
        self.assertEqual(row["check_count"], 3)


class ProxyRegressionTests(TempDatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()

    def test_normalize_proxy_keeps_protocol_and_auth(self):
        self.assertEqual(
            models._normalize_proxy("http://user:pass@1.2.3.4:8080"),
            "http://user:pass@1.2.3.4:8080",
        )
        self.assertEqual(
            models._normalize_proxy("socks5://user:pass@1.2.3.4:1080"),
            "socks5://user:pass@1.2.3.4:1080",
        )
        self.assertEqual(
            models._normalize_proxy("1.2.3.4:8080:user:pass"),
            "http://user:pass@1.2.3.4:8080",
        )
        self.assertEqual(
            models._normalize_proxy("1.2.3.4:8080"),
            "http://1.2.3.4:8080",
        )
        self.assertEqual(
            models._normalize_proxy("1.2.3.4:1080"),
            "socks5://1.2.3.4:1080",
        )
        self.assertEqual(
            models._normalize_proxy("1.2.3.4:1080:user:pass"),
            "socks5://user:pass@1.2.3.4:1080",
        )

    def test_runtime_proxy_parser_guesses_socks_for_auth_formats(self):
        from utils.proxy import parse_proxy

        parsed = parse_proxy("1.2.3.4:1080:user:pass")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["type"], "socks5")
        self.assertEqual(parsed["str"], "socks5://user:pass@1.2.3.4:1080")

        parsed = parse_proxy("user:pass@1.2.3.4:1080")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["type"], "socks5")
        self.assertEqual(parsed["str"], "socks5://user:pass@1.2.3.4:1080")

    def test_resolve_proxy_checks_requested_proxy_first(self):
        from utils import proxy as proxy_utils

        old_use_proxy = config.USE_PROXY
        config.USE_PROXY = True
        try:
            with patch.object(proxy_utils, "check_proxy", return_value=(True, 123, "1.2.3.4", "http")) as check_mock, \
                 patch.object(proxy_utils, "get_working_proxy_for_vote", return_value="http://fallback:8080") as fallback_mock:
                result = proxy_utils.resolve_and_verify_proxy("http://personal:8080", force_check=True)
        finally:
            config.USE_PROXY = old_use_proxy

        self.assertEqual(result, "http://personal:8080")
        check_mock.assert_called_once_with("http://personal:8080", timeout=8)
        fallback_mock.assert_not_called()

    def test_resolve_proxy_returns_none_when_pool_exhausted(self):
        from utils import proxy as proxy_utils

        old_use_proxy = config.USE_PROXY
        config.USE_PROXY = True
        try:
            with patch.object(proxy_utils, "check_proxy", return_value=(False, 0, "", "")), \
                 patch.object(proxy_utils, "get_working_proxy_for_vote", return_value="http://fallback:8080"):
                result = proxy_utils.resolve_and_verify_proxy("", force_check=True)
        finally:
            config.USE_PROXY = old_use_proxy

        self.assertIsNone(result)

    def test_parallel_proxy_check_keeps_every_success_working(self):
        from utils import proxy as proxy_utils

        models.init_db()
        for address in ("http://1.1.1.1:8080", "http://2.2.2.2:8080", "http://3.3.3.3:8080"):
            models.add_proxy(address)

        ips = iter(("203.0.113.1", "203.0.113.2", "203.0.113.3"))

        def successful_check(_proxy, timeout=8):
            return True, 100, next(ips), "http"

        with patch.object(proxy_utils, "check_proxy", side_effect=successful_check), \
             patch.object(proxy_utils, "scrape_geonode_proxies", return_value=[]), \
             patch.object(proxy_utils, "scrape_gologin_proxies", return_value=[]), \
             patch.object(proxy_utils, "scrape_github_lists", return_value=[]):
            selected = proxy_utils.get_working_proxy_for_vote()

        self.assertIsNotNone(selected)
        statuses = [row["status"] for row in models.get_proxies()]
        self.assertEqual(statuses.count("working"), 3)
        self.assertEqual(statuses.count("failed"), 0)

    def test_background_preparation_checks_beyond_first_twenty(self):
        from utils import proxy as proxy_utils

        # Десять рабочих адресов временно заняты: активный пул формально есть,
        # но взять из него безопасный прокси нельзя.
        reserved_until = (models.get_now() + timedelta(hours=1)).isoformat()
        for number in range(1, 11):
            models.add_proxy(f"http://192.0.2.{number}:8080")
        conn = models.get_db()
        conn.execute(
            "UPDATE proxies SET status='working', reserved_until=?",
            (reserved_until,),
        )
        conn.commit()

        fresh = [f"http://198.51.100.{number}:8000" for number in range(1, 31)]

        def check_fresh(proxy_str, timeout=8):
            if proxy_str == "http://198.51.100.21:8000":
                return True, 95, "203.0.113.21", "http"
            return False, 0, "", ""

        with (
            patch.object(proxy_utils, "scrape_geonode_proxies", return_value=fresh),
            patch.object(proxy_utils, "scrape_gologin_proxies", return_value=[]),
            patch.object(proxy_utils, "scrape_github_lists", return_value=[]),
            patch.object(proxy_utils, "check_proxy", side_effect=check_fresh) as check_mock,
            patch.object(proxy_utils.random, "shuffle", side_effect=lambda values: None),
        ):
            from services.proxy_pool import prepare_proxy_pool
            prepare_proxy_pool(1)
            selected = models.reserve_next_working_proxy()

        self.assertEqual(selected, "http://198.51.100.21:8000")
        self.assertGreaterEqual(check_mock.call_count, 21)
        selected_row = conn.execute(
            "SELECT status, exit_ip FROM proxies WHERE proxy=?",
            (selected,),
        ).fetchone()
        self.assertEqual(selected_row["status"], "working")
        self.assertEqual(selected_row["exit_ip"], "203.0.113.21")


class EngineRegressionTests(unittest.TestCase):
    def test_vote_engine_uses_requested_server_id(self):
        from engine.voter import VoteEngine

        engine = VoteEngine(server_id="99999")

        self.assertEqual(engine.server_id, "99999")
        self.assertIn("/servers/99999/votes/new", engine.server_url)

    def test_safe_get_detects_ssl_error_by_title_and_aborts_immediately(self):
        from engine.voter import VoteEngine
        from selenium.common.exceptions import WebDriverException

        engine = VoteEngine(server_id="123")
        mock_driver = unittest.mock.MagicMock()
        mock_driver.title = "Подключение не защищено"
        mock_driver.page_source = "<html><body>err_cert_authority_invalid</body></html>"
        mock_driver.current_url = "https://all.mmotop.ru"
        engine.driver = mock_driver

        with patch.object(engine, "_random_delay") as mock_delay:
            res = engine._safe_get("https://test.url", max_retries=3)

        self.assertFalse(res)
        self.assertEqual(engine.last_navigation_error, "ssl_certificate_error")
        # should abort immediately on first attempt (1 mock get call)
        self.assertEqual(mock_driver.get.call_count, 1)

    def test_safe_get_detects_ssl_error_by_exception_and_aborts_immediately(self):
        from engine.voter import VoteEngine
        from selenium.common.exceptions import WebDriverException

        engine = VoteEngine(server_id="123")
        mock_driver = unittest.mock.MagicMock()
        mock_driver.get.side_effect = WebDriverException("net::ERR_CERT_AUTHORITY_INVALID")
        engine.driver = mock_driver

        res = engine._safe_get("https://test.url", max_retries=3)

        self.assertFalse(res)
        self.assertEqual(engine.last_navigation_error, "ssl_certificate_error")
        self.assertEqual(mock_driver.get.call_count, 1)

    def test_login_and_vote_translate_ssl_error(self):
        from engine.voter import VoteEngine

        engine = VoteEngine(server_id="123")
        with patch.object(engine, "_safe_get", return_value=False) as mock_get:
            engine.last_navigation_error = "ssl_certificate_error"
            
            res_login = engine.login("test@test.com", "pass")
            self.assertFalse(res_login)
            self.assertEqual(engine.last_login_error, "Ошибка SSL-сертификата прокси (ERR_CERT_AUTHORITY_INVALID)")

            res_vote = engine.vote("Hero")
            self.assertFalse(res_vote["success"])
            self.assertEqual(res_vote["error"], "Ошибка SSL-сертификата прокси (ERR_CERT_AUTHORITY_INVALID)")


    def test_proxy_auth_extension_uses_actual_proxy_scheme(self):
        from engine.voter import VoteEngine

        engine = VoteEngine(server_id="123")
        parsed = engine._parse_proxy_for_chromium("socks5://user:pass@1.2.3.4:1080")

        self.assertEqual(parsed["scheme"], "socks5")
        self.assertEqual(parsed["user"], "user")
        self.assertEqual(parsed["password"], "pass")
        self.assertEqual(parsed["host"], "1.2.3.4")
        self.assertEqual(parsed["port"], 1080)

    def test_run_account_keeps_verified_personal_proxy_and_does_not_retry_uncertain_submit(self):
        from engine.voter import VoteEngine
        from utils import proxy as proxy_utils

        old_use_proxy = config.USE_PROXY
        config.USE_PROXY = True
        engine = VoteEngine()
        engine._create_driver = unittest.mock.Mock()
        engine.login = unittest.mock.Mock(return_value=True)
        engine.vote = unittest.mock.Mock(return_value={
            "success": False,
            "error": "Не удалось подтвердить голос",
            "uncertain": True,
            "screenshot": "",
        })
        engine.close = unittest.mock.Mock()
        engine._capture_failure_screenshot = unittest.mock.Mock(return_value="error.png")

        try:
            with patch.object(proxy_utils, "resolve_and_verify_proxy", return_value="http://personal:8080") as resolver, \
                 patch("db.models.get_proxy_exit_ip", return_value="203.0.113.10"), \
                 patch("db.models.update_proxy_last_used"), \
                 patch("db.models.release_proxy"):
                result = engine.run_account(
                    "player@example.com", "password", "Hero",
                    proxy="http://personal:8080",
                )
        finally:
            config.USE_PROXY = old_use_proxy

        resolver.assert_called_once_with(
            "http://personal:8080", True, claim_for_vote=True
        )
        engine.vote.assert_called_once()
        self.assertTrue(result["uncertain"])
        self.assertEqual(result["proxy"], "http://personal:8080")
        self.assertEqual(result["exit_ip"], "203.0.113.10")

    def test_browser_crash_does_not_damage_proxy_score(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        self.assertFalse(engine._should_mark_proxy_failed("session not created: Chrome failed to start"))
        self.assertFalse(engine._should_mark_proxy_failed("no such window: target window already closed"))
        self.assertTrue(engine._should_mark_proxy_failed("proxy connection timeout"))

    def test_close_calls_quit_before_terminating_live_driver_processes(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        events = []
        process = unittest.mock.MagicMock(pid=43210)
        process.poll.return_value = None
        service = unittest.mock.MagicMock(process=process)
        driver = unittest.mock.MagicMock()
        driver.quit.side_effect = lambda: events.append("quit")
        engine.driver = driver
        engine._service = service

        with (
            patch.object(engine, "_register_owned_processes"),
            patch.object(engine, "_terminate_owned_processes", side_effect=lambda: events.append("terminate")),
            patch.object(engine, "_unregister_owned_processes"),
            patch.object(engine, "_cleanup_extension_dir"),
            patch.object(engine, "_release_browser_slot"),
        ):
            engine.close()

        self.assertEqual(events[:2], ["quit", "terminate"])

    def test_close_skips_quit_when_chromedriver_is_already_dead(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        process = unittest.mock.MagicMock(pid=43211)
        process.poll.return_value = 1
        service = unittest.mock.MagicMock(process=process)
        driver = unittest.mock.MagicMock()
        engine.driver = driver
        engine._service = service

        with (
            patch.object(engine, "_register_owned_processes"),
            patch.object(engine, "_terminate_owned_processes") as terminate,
            patch.object(engine, "_unregister_owned_processes"),
            patch.object(engine, "_cleanup_extension_dir"),
            patch.object(engine, "_release_browser_slot"),
        ):
            engine.close()

        driver.quit.assert_not_called()
        terminate.assert_called_once()

    def test_partial_webdriver_start_keeps_service_until_cleanup(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        service = unittest.mock.MagicMock()
        service.process = unittest.mock.MagicMock(pid=43212)

        def fail_after_service_started(*_args, **_kwargs):
            self.assertIs(engine._service, service)
            raise RuntimeError("session not created")

        with (
            patch.object(engine, "_acquire_browser_slot"),
            patch.object(engine, "_register_owned_processes"),
            patch.object(engine, "_terminate_owned_processes") as terminate,
            patch.object(engine, "_unregister_owned_processes"),
            patch.object(engine, "_cleanup_extension_dir"),
            patch.object(engine, "_release_browser_slot") as release_slot,
            patch("selenium.webdriver.chrome.service.Service", return_value=service),
            patch("selenium.webdriver.Chrome", side_effect=fail_after_service_started),
        ):
            with self.assertRaisesRegex(RuntimeError, "session not created"):
                engine._create_driver()

        terminate.assert_called_once()
        release_slot.assert_called_once()
        self.assertIsNone(engine._service)

    def test_browser_slot_serializes_two_operations_when_limit_is_one(self):
        import threading
        import time
        from engine.voter import VoteEngine

        first = VoteEngine()
        second = VoteEngine()
        events = []
        first_ready = threading.Event()
        old_semaphore = VoteEngine._browser_slots
        old_limit = config.MAX_CONCURRENT_VOTES

        def run_first():
            first._acquire_browser_slot()
            events.append("first_acquired")
            first_ready.set()
            time.sleep(0.2)
            events.append("first_releasing")
            first._release_browser_slot()

        def run_second():
            first_ready.wait(timeout=1)
            events.append("second_requested")
            second._acquire_browser_slot()
            events.append("second_acquired")
            second._release_browser_slot()

        with tempfile.TemporaryDirectory(prefix="mmovote_slots_") as temp_dir:
            VoteEngine._browser_slots = threading.BoundedSemaphore(1)
            config.MAX_CONCURRENT_VOTES = 1
            try:
                with patch("engine.voter.tempfile.gettempdir", return_value=temp_dir):
                    thread_one = threading.Thread(target=run_first)
                    thread_two = threading.Thread(target=run_second)
                    thread_one.start()
                    thread_two.start()
                    thread_one.join(timeout=2)
                    thread_two.join(timeout=2)
            finally:
                VoteEngine._browser_slots = old_semaphore
                config.MAX_CONCURRENT_VOTES = old_limit

        self.assertEqual(
            events,
            ["first_acquired", "second_requested", "first_releasing", "second_acquired"],
        )

    def test_locked_persistent_profile_falls_back_once_without_changing_proxy(self):
        from engine.voter import VoteEngine

        engine = VoteEngine()
        engine._create_driver = unittest.mock.Mock(side_effect=[
            RuntimeError("user data directory is already in use"),
            None,
        ])
        engine.close = unittest.mock.Mock()
        engine.login = unittest.mock.Mock(return_value=False)
        engine.last_login_error = "неверный пароль"
        old_use_proxy = config.USE_PROXY
        old_profiles = config.USE_PERSISTENT_PROFILES
        config.USE_PROXY = False
        config.USE_PERSISTENT_PROFILES = True
        try:
            engine.run_account("player@example.com", "password", "Hero")
        finally:
            config.USE_PROXY = old_use_proxy
            config.USE_PERSISTENT_PROFILES = old_profiles

        self.assertEqual(engine._create_driver.call_count, 2)
        self.assertEqual(
            engine._create_driver.call_args_list[1].kwargs,
            {"proxy": "", "email": "", "use_persistent_profile": False},
        )


class VoteHistoryMatchingRegressionTests(unittest.TestCase):
    def test_one_history_row_confirms_only_one_duplicate_attempt(self):
        from utils.mmotop_history import parse_vote_history_rows, match_votes_to_history

        html = """
        <table><tbody><tr>
            <td>11-08-2026 12:00:00</td><td>203.0.113.10</td>
            <td>Hero</td><td>1</td><td>активен</td>
        </tr></tbody></table>
        """
        votes = [
            {"id": 10, "voted_at": "2026-08-11T11:00:00", "nickname": "Hero", "exit_ip": "203.0.113.10"},
            {"id": 11, "voted_at": "2026-08-11T11:05:00", "nickname": "Hero", "exit_ip": "203.0.113.10"},
        ]

        matches = match_votes_to_history(votes, parse_vote_history_rows(html))

        self.assertEqual(list(matches), [10])

    def test_history_match_allows_rotating_ip_when_date_and_nickname_match(self):
        from utils.mmotop_history import parse_vote_history_rows, match_votes_to_history

        html = """
        <table><tbody><tr>
            <td>11-08-2026 12:00:00</td><td>203.0.113.99</td>
            <td>Hero</td><td>1</td><td>активен</td>
        </tr></tbody></table>
        """
        vote = {"id": 10, "voted_at": "2026-08-11T11:00:00", "nickname": "Hero", "exit_ip": "203.0.113.10"}

        matches = match_votes_to_history([vote], parse_vote_history_rows(html))

        self.assertEqual(list(matches), [10])

    def test_history_match_still_requires_correct_nickname(self):
        from utils.mmotop_history import parse_vote_history_rows, match_votes_to_history

        html = """
        <table><tbody><tr>
            <td>11-08-2026 12:00:00</td><td>203.0.113.99</td>
            <td>OtherHero</td><td>1</td><td>активен</td>
        </tr></tbody></table>
        """
        vote = {"id": 10, "voted_at": "2026-08-11T11:00:00", "nickname": "Hero", "exit_ip": "203.0.113.10"}

        matches = match_votes_to_history([vote], parse_vote_history_rows(html))

        self.assertEqual(matches, {})

    def test_exact_ip_match_has_priority_over_fallback_for_duplicate_attempts(self):
        from utils.mmotop_history import parse_vote_history_rows, match_votes_to_history

        html = """
        <table><tbody><tr>
            <td>11-08-2026 12:00:00</td><td>203.0.113.20</td>
            <td>Hero</td><td>1</td><td>активен</td>
        </tr></tbody></table>
        """
        votes = [
            {"id": 10, "voted_at": "2026-08-11T11:00:00", "nickname": "Hero", "exit_ip": "203.0.113.10"},
            {"id": 11, "voted_at": "2026-08-11T11:05:00", "nickname": "Hero", "exit_ip": "203.0.113.20"},
        ]

        matches = match_votes_to_history(votes, parse_vote_history_rows(html))

        self.assertEqual(list(matches), [11])


class BackgroundVoteVerificationRegressionTests(unittest.TestCase):
    def test_engine_error_defers_votes_instead_of_retrying_every_30_minutes(self):
        import main

        deferred = []

        class BrokenEngine:
            def _create_driver(self, **_kwargs):
                raise RuntimeError("браузер недоступен")

            def close(self):
                return None

        pending_vote = {
            "id": 91,
            "email": "player@example.com",
            "password": "secret-password",
            "proxy": "",
            "owner_tg_id": 123,
            "nickname": "Hero",
            "voted_at": "2026-08-11T10:00:00",
        }

        with (
            patch.object(config, "USE_PROXY", False),
            patch("db.models.get_unconfirmed_votes", return_value=[pending_vote]),
            patch("db.models.defer_vote_check", side_effect=lambda vote_id, *_args: deferred.append(vote_id)),
            patch("engine.voter.VoteEngine", BrokenEngine),
        ):
            result = main.verify_votes_sync()

        self.assertEqual([item['vote_id'] for item in result], [91])
        self.assertFalse(result[0]['check_ok'])
        self.assertEqual(deferred, [91])


class TelegramTextRegressionTests(unittest.TestCase):
    def test_user_start_text_is_current(self):
        from bot.handlers import build_start_text

        text = build_start_text(is_admin=False)

        self.assertIn("MMOVote Bot", text)
        self.assertIn("Личный кабинет", text)
        self.assertIn("подписк", text.lower())
        self.assertNotIn("халяв", text.lower())
        self.assertNotIn("новый чистый аккаунт", text.lower())
        self.assertNotIn("почта:пароль", text.lower())

    def test_payment_text_sends_user_to_admin_without_receipt_request(self):
        from bot.handlers import build_payment_contact_text

        text = build_payment_contact_text("Подписка на 49 слотов за 2700 голды")

        self.assertIn("Свяжитесь с администратором", text)
        self.assertIn("Подписка на 49 слотов за 2700 голды", text)
        self.assertNotIn("пришлите сюда", text.lower())
        self.assertNotIn("скриншот", text.lower())
        self.assertNotIn("документ", text.lower())

    def test_admin_contact_keyboard_has_contact_button(self):
        from bot.handlers import build_admin_contact_keyboard

        old_url = getattr(config, "ADMIN_CONTACT_URL", "")
        config.ADMIN_CONTACT_URL = "https://t.me/mmovote_admin"
        try:
            keyboard = build_admin_contact_keyboard()
        finally:
            config.ADMIN_CONTACT_URL = old_url

        button = keyboard.inline_keyboard[0][0]
        self.assertEqual(button.text, "Связаться с админом")
        self.assertEqual(button.url, "https://t.me/mmovote_admin")


    def test_sanitize_input_preserves_valid_email_underscore(self):
        from bot.handlers import sanitize_input, validate_account_input

        email = sanitize_input("my_mail@example.com")

        self.assertEqual(email, "my_mail@example.com")
        self.assertIsNone(validate_account_input(email, "secret-password", "Hero"))

    def test_parse_account_line_validates_user_account_input(self):
        from bot.handlers import parse_account_line

        parsed = parse_account_line("my_mail@example.com:secret-password:Hero")
        self.assertIsNone(parsed["error"])
        self.assertEqual(parsed["email"], "my_mail@example.com")

        invalid = parse_account_line("not-an-email:secret-password:Hero")
        self.assertIsNotNone(invalid["error"])


class TelegramVotingFlowRegressionTests(unittest.TestCase):
    def test_manual_mass_vote_uses_configured_limit_and_gather_exceptions(self):
        import inspect
        from bot import handlers

        from services import batch_voting
        source = inspect.getsource(batch_voting.run_batch)

        self.assertIn("asyncio.Semaphore(config.MAX_CONCURRENT_VOTES)", source)
        self.assertIn("return_exceptions=True", source)
        self.assertNotIn('client.send_photo', source)

    def test_single_account_vote_uses_global_and_file_locks(self):
        import inspect
        from bot import handlers

        source = inspect.getsource(handlers.handle_admin_user_vote_account_callback)

        self.assertIn("voting_lock.locked()", source)
        self.assertIn("_try_acquire_file_vote_lock", source)

    def test_voting_flow_uses_cancel_requested_flag(self):
        import inspect
        from bot import handlers
        import main

        handlers_source = inspect.getsource(handlers._run_voting_impl)
        main_source = inspect.getsource(main._scheduled_vote_impl)

        self.assertIn("voting_cancel_requested", handlers_source)
        self.assertIn("voting_cancel_requested", main_source)
        self.assertNotIn("is_cancelled=lambda: not voting_in_progress", handlers_source)

    def test_github_update_does_not_persist_token_or_move_local_changes(self):
        import inspect
        from bot import handlers

        source = inspect.getsource(handlers.update_bot_from_github)

        self.assertNotIn('"remote", "set-url"', source)
        self.assertNotIn("docker:latest", source)
        self.assertNotIn("stash push", source)
        self.assertNotIn("stash pop", source)

    def test_promo_uncertain_submission_is_not_retried(self):
        import inspect
        from bot import handlers

        source = inspect.getsource(handlers.run_promo_activation_task)

        self.assertIn('not res.get("uncertain")', source)
        self.assertIn("is_uncertain", source)


class PromoRegressionTests(TempDatabaseMixin, unittest.TestCase):
    def test_add_and_delete_promo_nick(self):
        models.init_db()
        owner_id = 999123
        models.add_user(owner_id, "Tester", trial_days=7)
        
        # Test adding nick
        nick_id = models.add_promo_nick("CoolChar", owner_id)
        self.assertGreater(nick_id, 0)
        
        # Verify it is returned
        nicks = models.get_user_promo_nicks(owner_id)
        self.assertEqual(len(nicks), 1)
        self.assertEqual(nicks[0]["nick"], "CoolChar")
        
        # Test duplicate entry raises error
        with self.assertRaises(ValueError):
            models.add_promo_nick("CoolChar", owner_id)
            
        # Test limit slots (limit is 3 for trial)
        models.add_promo_nick("CoolChar2", owner_id)
        models.add_promo_nick("CoolChar3", owner_id)
        with self.assertRaises(ValueError):
            models.add_promo_nick("CoolChar4", owner_id)
            
        # Test delete
        deleted = models.delete_promo_nick(nick_id, owner_id)
        self.assertTrue(deleted)
        self.assertEqual(len(models.get_user_promo_nicks(owner_id)), 2)

    def test_save_promo_history_and_retrieve(self):
        models.init_db()
        owner_id = 999124
        models.add_user(owner_id, "Tester2", trial_days=7)
        models.add_promo_nick("HeroPromo", owner_id)
        
        models.save_promo_history("HeroPromo", 0, "B9JRJ2Y4DDU37SM6", "http://form1", "success")
        models.save_promo_history("HeroPromo", 1, "A1B2C3D4E5F6G7H8", "http://form2", "failed", "timeout")
        
        history = models.get_promo_history_for_user(owner_id)
        self.assertEqual(len(history), 2)
        
        # Verify records (latest first)
        self.assertEqual(history[0]["nick"], "HeroPromo")
        self.assertEqual(history[0]["status"], "failed")
        self.assertEqual(history[0]["error"], "timeout")
        self.assertEqual(history[0]["tab_index"], 1)
        
        self.assertEqual(history[1]["nick"], "HeroPromo")
        self.assertEqual(history[1]["status"], "success")
        self.assertEqual(history[1]["tab_index"], 0)

    def test_promo_history_uses_msk_timestamp_and_owner_scope(self):
        models.init_db()
        first_owner = 999125
        second_owner = 999126
        models.add_user(first_owner, "TesterA", trial_days=7)
        models.add_user(second_owner, "TesterB", trial_days=7)
        nick_id = models.add_promo_nick("SharedHero", first_owner)

        with patch("db.models.get_now", return_value=datetime(2026, 6, 6, 0, 30, 0)):
            models.save_promo_history("SharedHero", 0, "B9JRJ2Y4DDU37SM6", "http://form1", "success")

        conn = models.get_db()
        row = conn.execute("SELECT sent_at FROM promo_history WHERE nick='SharedHero'").fetchone()
        self.assertTrue(str(row["sent_at"]).startswith("2026-06-06T00:30:00"))
        with patch("db.models.get_now", return_value=datetime(2026, 6, 6, 0, 30, 0)):
            self.assertEqual(len(models.get_promo_history_for_user(first_owner)), 1)

        models.delete_promo_nick(nick_id, first_owner)
        models.add_promo_nick("SharedHero", second_owner)

        with patch("db.models.get_now", return_value=datetime(2026, 6, 6, 0, 30, 0)):
            self.assertEqual(models.get_promo_history_for_user(second_owner), [])

    def test_filter_today_messages(self):
        from utils.discord_parser import filter_today_messages
        from datetime import datetime, timedelta
        from db.models import get_now
        
        now_msk = get_now()
        
        # message 1: today
        msg_today = {
            "timestamp": now_msk.isoformat() + "+03:00",
            "content": "Event #1 ABCD1234EFGH5678"
        }
        # message 2: yesterday
        msg_yesterday = {
            "timestamp": (now_msk - timedelta(days=1)).isoformat() + "+03:00",
            "content": "Event #2 IJKLMNOPQRSTUVWX"
        }
        
        filtered = filter_today_messages([msg_today, msg_yesterday])
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["content"], "Event #1 ABCD1234EFGH5678")

    def test_reset_promos_on_new_saturday_if_needed(self):
        from utils.discord_parser import reset_promos_on_new_saturday_if_needed
        from db.models import init_db, get_setting, set_setting, get_now
        from datetime import datetime
        
        init_db()
        
        # Populate old promo codes
        set_setting("promo_code_1", "OLDCODE1")
        set_setting("promo_link_1", "OLDLINK1")
        set_setting("guild_posted_code_1", "OLDPOSTED1")
        
        # Scenario 1: Today is simulated as NOT Saturday (e.g. Wednesday, weekday=2)
        mock_now = datetime(2026, 6, 3, 12, 0, 0) # 2026-06-03 is Wednesday
        with patch("db.models.get_now", return_value=mock_now), \
             patch("utils.discord_parser.get_now", return_value=mock_now):
            reset_promos_on_new_saturday_if_needed()
            
        # Values should remain unchanged
        self.assertEqual(get_setting("promo_code_1"), "OLDCODE1")
        
        # Scenario 2: Today is simulated as Saturday (2026-06-06, weekday=5), reset never performed
        mock_now_sat = datetime(2026, 6, 6, 12, 0, 0)
        with patch("db.models.get_now", return_value=mock_now_sat), \
             patch("utils.discord_parser.get_now", return_value=mock_now_sat):
            reset_promos_on_new_saturday_if_needed()
            
        # Old values should be deleted, last_promo_reset_date set to today
        self.assertEqual(get_setting("promo_code_1"), "")
        self.assertEqual(get_setting("promo_link_1"), "")
        self.assertEqual(get_setting("guild_posted_code_1"), "")
        self.assertEqual(get_setting("last_promo_reset_date"), "2026-06-06")
        
        # Populate new values
        set_setting("promo_code_1", "NEWCODE1")
        
        # Scenario 3: Saturday, but reset already performed today (last_promo_reset_date == 2026-06-06)
        with patch("db.models.get_now", return_value=mock_now_sat), \
             patch("utils.discord_parser.get_now", return_value=mock_now_sat):
            reset_promos_on_new_saturday_if_needed()
            
        # Values should NOT be deleted again (remains NEWCODE1)
        self.assertEqual(get_setting("promo_code_1"), "NEWCODE1")

    def test_submit_promo_captures_screenshot_on_insufficient_inputs(self):
        from engine.promo_voter import PromoVoterEngine
        models.init_db()
        models.add_promo_nick('Hero', 123)
        
        engine = PromoVoterEngine()
        mock_driver = unittest.mock.MagicMock()
        mock_driver.title = "Форма №1"
        mock_driver.find_elements.return_value = []
        engine.driver = mock_driver
        
        # We also mock time.sleep inside loop to run instantly
        with patch("time.sleep"), patch("os.makedirs"):
            res = engine.submit_promo("Hero", "PROMO1234", "http://yandex.form", 0)
                
            self.assertFalse(res["success"])
            self.assertIn("Найдено только 0 видимых полей ввода", res["error"])
            # Verify screenshot was saved
            mock_driver.save_screenshot.assert_called_once()

    def test_submit_promo_always_reloads_form(self):
        from engine.promo_voter import PromoVoterEngine
        models.init_db()
        models.add_promo_nick('Hero', 123)
        
        engine = PromoVoterEngine()
        engine.current_tab_index = 0
        
        mock_driver = unittest.mock.MagicMock()
        mock_driver.title = "Форма №1"
        mock_driver.current_url = "https://forms.yandex.ru/1"
        mock_driver.page_source = "Ответ записан"
        
        # Mock finding fields and submit button
        promo_field = unittest.mock.MagicMock()
        nick_field = unittest.mock.MagicMock()
        submit_btn = unittest.mock.MagicMock()
        
        def find_elements_side_effect(by, value):
            if "Textinput-Control" in value or "input" in value or "textarea" in value:
                return [promo_field, nick_field]
            return []
            
        mock_driver.find_elements.side_effect = find_elements_side_effect
        mock_driver.find_element.return_value = submit_btn
        
        engine.driver = mock_driver
        
        with patch("time.sleep"), patch("os.makedirs"):
            # Set up successful flow
            res = engine.submit_promo("Hero", "PROMO1234", "http://yandex.form", 0)
            self.assertTrue(res['success'])
            self.assertEqual(models.get_db().execute("SELECT COUNT(*) FROM promo_history WHERE status='success'").fetchone()[0], 1)
            
            # Verify driver.get (page reload) was called
            mock_driver.get.assert_called_once_with("http://yandex.form")
            # Verify execute_script was called to clear storage
            mock_driver.execute_script.assert_any_call("window.localStorage.clear(); window.sessionStorage.clear();")

    def test_submit_promo_stops_when_heading_number_differs_even_if_other_code_exists(self):
        from engine.promo_voter import PromoVoterEngine

        models.init_db()
        models.set_setting("promo_code_2", "TESTCODE00000002")
        engine = PromoVoterEngine()
        driver = unittest.mock.MagicMock()
        driver.current_url = "https://forms.yandex.ru/2"
        engine.driver = driver

        with patch.object(engine, "_detect_form_number", return_value=2), patch("time.sleep"):
            result = engine.submit_promo("Hero", "CODE_FOR_FORM_1", "https://forms.yandex.ru/2", 0)

        self.assertFalse(result["success"])
        self.assertIn("ожидалась форма №1, открылась №2", result["error"])
        driver.find_element.assert_not_called()

    def test_inspection_reads_visible_heading_before_tab_title_and_never_submits(self):
        from engine.promo_voter import PromoVoterEngine

        engine = PromoVoterEngine()
        driver = engine.driver = unittest.mock.MagicMock()
        link = "https://docs.google.com/forms/d/example/viewform"
        driver.current_url = link
        driver.title = "Промокод #5"
        heading = unittest.mock.MagicMock()
        heading.text = "Промокод #2"
        promo, nick = unittest.mock.MagicMock(), unittest.mock.MagicMock()
        driver.find_elements.side_effect = [[heading], [promo, nick]]
        rules = {"pattern": "[A-Z0-9]{16}"}
        codes = ["TESTCODE00000002"]
        driver.execute_script.side_effect = [rules, codes]

        self.assertEqual(engine.inspect_promo_form(link, codes), (2, codes, rules))
        driver.get.assert_called_once_with(link)
        driver.find_element.assert_not_called()
        promo.send_keys.assert_not_called()
        nick.send_keys.assert_not_called()
        self.assertIn("copy.validity.valid", driver.execute_script.call_args.args[0])

    def test_promo_engine_does_not_click_when_browser_rejects_filled_fields(self):
        from engine.promo_voter import PromoVoterEngine

        models.init_db()
        models.add_promo_nick("Герой", 123)
        engine = PromoVoterEngine()
        driver = engine.driver = unittest.mock.MagicMock()
        driver.current_url = "https://forms.yandex.ru/cloud/test/"
        driver.title = "Промокод #2"
        promo, nickname = unittest.mock.MagicMock(), unittest.mock.MagicMock()
        driver.find_elements.side_effect = lambda by, value: [promo, nickname] if "input" in value else []
        driver.execute_script.side_effect = lambda script, *args: False if "validity.valid" in script else None
        with patch("time.sleep"), patch("os.makedirs"), patch("db.runtime.begin_send") as begin:
            result = engine.submit_promo("Герой", "TESTCODE00000002", driver.current_url, 1)
        self.assertFalse(result["success"])
        self.assertIn("браузер отклонил", result["error"])
        promo.send_keys.assert_called_once_with("TESTCODE00000002")
        begin.assert_not_called()
        self.assertFalse(any(".click(" in call.args[0] for call in driver.execute_script.call_args_list))


class GuildPromoPostingRegressionTests(TempDatabaseMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        models.init_db()
        self._old_chat_id = config.GUILD_CHAT_ID
        self._old_thread_id = config.GUILD_THREAD_ID
        config.GUILD_CHAT_ID = -1001234567890
        config.GUILD_THREAD_ID = 42

    async def asyncTearDown(self):
        config.GUILD_CHAT_ID = self._old_chat_id
        config.GUILD_THREAD_ID = self._old_thread_id

    async def test_discord_code_uses_link_already_saved_in_database(self):
        from utils.discord_parser import get_ready_promo_forms, save_numbered_promo_messages, save_promo_value

        saved_link = "https://forms.yandex.ru/cloud/61f464ea87c543886d1adab0/"
        code = "LP4LIJK83YACF7YK"
        save_promo_value("link", 5, saved_link)
        with patch("engine.promo_voter.PromoVoterEngine") as engine:
            engine.return_value.inspect_promo_form.return_value = (5, [code], {})
            save_numbered_promo_messages([{"content": f"Форма №5 {code}"}])
        engine.return_value.inspect_promo_form.assert_called_once_with(saved_link, [code])
        self.assertEqual(get_ready_promo_forms(), [(4, code, saved_link)])

    async def test_discord_poll_retries_idempotent_guild_sync_without_new_data(self):
        from utils import discord_parser

        messages = [{
            "timestamp": "2026-08-11T09:00:00+00:00",
            "content": "Форма №1 ABCD1234EFGH5678",
        }]
        models.set_setting("promo_code_1", "ABCD1234EFGH5678")
        client = unittest.mock.MagicMock()
        sync_mock = unittest.mock.AsyncMock(return_value=0)

        with patch.dict(os.environ, {
            "DISCORD_USER_TOKEN": "test-token",
            "DISCORD_CHANNEL_ID": "123",
        }), patch.object(discord_parser, "fetch_discord_messages", return_value=messages), \
             patch.object(discord_parser, "filter_today_messages", return_value=messages), \
             patch.object(discord_parser, "sync_promos_to_guild", sync_mock):
            await discord_parser.check_discord_promos(client)

        sync_mock.assert_awaited_once_with(client, forms=[])

    async def test_sync_posts_saved_link_when_code_was_already_posted(self):
        from utils.discord_parser import sync_promos_to_guild

        models.set_setting("promo_code_5", "LP4LIJK83YACF7YK")
        models.set_setting("promo_link_5", "https://forms.yandex.ru/cloud/form-five/")
        models.set_setting("guild_posted_code_5", "LP4LIJK83YACF7YK")
        client = unittest.mock.MagicMock()
        client.send_message = unittest.mock.AsyncMock()

        posted = await sync_promos_to_guild(client)

        self.assertEqual(posted, 1)
        client.send_message.assert_awaited_once()
        sent_text = client.send_message.await_args.kwargs["text"]
        self.assertIn("https://forms.yandex.ru/cloud/form-five/", sent_text)
        self.assertNotIn("`LP4LIJK83YACF7YK`", sent_text)
        self.assertEqual(
            models.get_setting("guild_posted_link_5", ""),
            "https://forms.yandex.ru/cloud/form-five/",
        )

    async def test_new_promo_marks_code_and_link_separately(self):
        from utils.discord_parser import post_promo_to_guild

        client = unittest.mock.MagicMock()
        client.send_message = unittest.mock.AsyncMock()
        promo = "LP4LIJK83YACF7YK"
        link = "https://forms.yandex.ru/cloud/form-five/"

        posted = await post_promo_to_guild(client, 5, promo, link)

        self.assertTrue(posted)
        self.assertEqual(client.send_message.await_count, 2)
        self.assertEqual(models.get_setting("guild_posted_code_5", ""), promo)
        self.assertEqual(models.get_setting("guild_posted_link_5", ""), link)


class AdminVoteCheckRegressionTests(TempDatabaseMixin, unittest.TestCase):
    @patch("engine.voter.VoteEngine")
    def test_sync_check_admin_vote_succeeds_if_today(self, mock_vote_engine_class):
        from bot.handlers import sync_check_admin_vote
        from datetime import datetime, timedelta
        
        models.init_db()
        account_id = models.add_account("test@example.com", "pass", "Hero", owner_tg_id=123)
        acc = {
            "id": account_id,
            "email": "test@example.com",
            "password": "pass",
            "nickname": "Hero",
            "proxy": ""
        }
        
        # IP при предварительной проверке отличается от IP в истории MMOTOP.
        models.add_vote(
            account_id,
            config.SERVER_ID,
            "Hero",
            exit_ip="198.51.100.44",
        )
        
        mock_engine = mock_vote_engine_class.return_value
        mock_engine.login.return_value = True
        
        # Prepare HTML with today's vote
        today_msk = datetime.utcnow() + timedelta(hours=3)
        today_msk_str = today_msk.strftime("%d-%m-%Y")
        
        mock_engine.driver.page_source = f"""
        <table>
            <tbody>
                <tr>
                    <td>{today_msk_str} 12:00:00</td>
                    <td>127.0.0.1</td>
                    <td>Hero</td>
                    <td>1</td>
                    <td>активен</td>
                </tr>
            </tbody>
        </table>
        """
        
        old_use_proxy = config.USE_PROXY
        config.USE_PROXY = False
        try:
            res = sync_check_admin_vote(acc)
        finally:
            config.USE_PROXY = old_use_proxy
            
        self.assertTrue(res["success"])
        
        # Verify vote is marked confirmed in DB
        conn = models.get_db()
        vote = conn.execute("SELECT confirmed, error FROM votes WHERE account_id=?", (account_id,)).fetchone()
        self.assertEqual(vote["confirmed"], 1)

    @patch("engine.voter.VoteEngine")
    def test_sync_check_admin_vote_fails_if_only_old_votes(self, mock_vote_engine_class):
        from bot.handlers import sync_check_admin_vote
        from datetime import datetime, timedelta
        
        models.init_db()
        account_id = models.add_account("test@example.com", "pass", "Hero", owner_tg_id=123)
        acc = {
            "id": account_id,
            "email": "test@example.com",
            "password": "pass",
            "nickname": "Hero",
            "proxy": ""
        }
        
        # Add today's vote attempt to DB
        models.add_vote(account_id, config.SERVER_ID, "Hero")
        
        mock_engine = mock_vote_engine_class.return_value
        mock_engine.login.return_value = True
        
        # Prepare HTML with old vote (e.g. yesterday)
        yesterday_msk = datetime.utcnow() + timedelta(hours=3) - timedelta(days=1)
        yesterday_msk_str = yesterday_msk.strftime("%d-%m-%Y")
        
        mock_engine.driver.page_source = f"""
        <table>
            <tbody>
                <tr>
                    <td>{yesterday_msk_str} 12:00:00</td>
                    <td>127.0.0.1</td>
                    <td>Hero</td>
                    <td>1</td>
                    <td>активен</td>
                </tr>
            </tbody>
        </table>
        """
        
        old_use_proxy = config.USE_PROXY
        config.USE_PROXY = False
        try:
            res = sync_check_admin_vote(acc)
        finally:
            config.USE_PROXY = old_use_proxy
            
        self.assertFalse(res["success"])
        self.assertIn("пока не появился", res["error"])
        self.assertIn(yesterday_msk_str, res["details"])
        
        # Один ранний промах проверки не должен сразу объявлять голос ошибкой.
        conn = models.get_db()
        vote = conn.execute(
            "SELECT confirmed, error, status, check_count FROM votes WHERE account_id=?",
            (account_id,),
        ).fetchone()
        self.assertEqual(vote["confirmed"], 0)
        self.assertEqual(vote["error"], "")
        self.assertEqual(vote["status"], "submitted")
        self.assertEqual(vote["check_count"], 1)

    @patch("engine.voter.VoteEngine")
    def test_sync_check_admin_vote_hides_long_selenium_exception(self, mock_vote_engine_class):
        from bot.handlers import sync_check_admin_vote

        models.init_db()
        account_id = models.add_account("broken@example.com", "pass", "Hero", owner_tg_id=123)
        acc = {
            "id": account_id,
            "email": "broken@example.com",
            "password": "pass",
            "nickname": "Hero",
            "proxy": "",
        }
        models.add_vote(account_id, config.SERVER_ID, "Hero")
        mock_vote_engine_class.return_value._create_driver.side_effect = RuntimeError(
            "HTTPConnectionPool(host='localhost', port=58513): MaxRetryError "
            "https://www.selenium.dev/documentation/webdriver/troubleshooting/errors"
        )

        with patch.object(config, "USE_PROXY", False):
            result = sync_check_admin_vote(acc)

        self.assertTrue(result["technical_error"])
        self.assertEqual(result["status"], "technical_error")
        self.assertNotIn("localhost", result["error"])
        self.assertNotIn("http", result["error"])


class RuntimeShutdownRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_pyrogram_stop_runtime_error_does_not_crash_shutdown(self):
        import main

        app = unittest.mock.MagicMock()
        app.is_connected = True
        app.stop = unittest.mock.AsyncMock(
            side_effect=RuntimeError("await wasn't used with future")
        )
        old_scheduler = main.scheduler
        main.scheduler = None
        try:
            with patch.object(main.VoteEngine, "cleanup_registered_orphans") as cleanup:
                await main._stop_runtime_safely(app)
        finally:
            main.scheduler = old_scheduler

        app.stop.assert_awaited_once()
        cleanup.assert_called_once_with(include_current_owner=True)


class PromoSaturdayRegressionTests(TempDatabaseMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from utils import discord_parser as parser

        models.init_db()
        self.parser = parser
        self.clock = datetime(2026, 11, 21, 14, 50)
        self.client = unittest.mock.AsyncMock()
        self.client.send_message.return_value.id = 17
        self.worker = unittest.mock.AsyncMock(return_value=False)
        self.browser = unittest.mock.MagicMock()
        self.browser.inspect_promo_form.side_effect = lambda link, codes: (int(link.split("form-")[1][0]), codes, {})
        patches = [
            patch.object(parser, "get_now", side_effect=lambda: self.clock),
            patch.object(parser, "_auto_activation_task", None),
            patch.object(config, "ADMIN_IDS", [123]),
            patch("bot.handlers.promo_activation_in_progress", False),
            patch("bot.handlers.run_promo_activation_task", self.worker),
            patch("db.models.get_all_promo_nicks", return_value=[{"nick": "Герой"}]),
            patch("engine.promo_voter.PromoVoterEngine", return_value=self.browser),
        ]
        for mock_patch in patches:
            mock_patch.start()
            self.addCleanup(mock_patch.stop)

    def discord_messages(self, numbers):
        messages = []
        for number in numbers:
            for content in (f"TESTCODE0000000{number}", f"https://forms.yandex.ru/cloud/form-{number}/?page=1"):
                messages.append({"timestamp": f"{len(messages):02d}", "content": content})
        return messages[::-1]

    async def tick(self):
        await self.parser.maybe_start_promo_activation(self.client)
        if self.parser._auto_activation_task is not None:
            await self.parser._auto_activation_task

    def launched_numbers(self):
        return [
            [index + 1 for index, _, _ in call.kwargs["forms"]]
            for call in self.worker.await_args_list
        ]

    async def test_page_numbers_override_reactions_wait_for_four_and_launch_once(self):
        messages = self.discord_messages([1, 2, 3, 5])
        messages[0]["reactions"] = [{"emoji": {"name": "4️⃣"}}]
        self.parser.save_numbered_promo_messages(messages)
        self.assertEqual(models.get_setting("promo_code_4"), "")
        self.assertEqual(models.get_setting("promo_code_5"), "TESTCODE00000005")
        await self.tick()
        self.worker.assert_not_awaited()
        self.assertIn("Ждём №4", self.client.send_message.await_args.args[1])

        self.parser.save_numbered_promo_messages(self.discord_messages([1, 2, 3, 5, 4]))
        await self.tick()
        await self.tick()
        self.assertEqual(self.launched_numbers(), [[1, 2, 3, 4, 5]])
        self.assertEqual(models.get_setting("promo_link_4"), "https://forms.yandex.ru/cloud/form-4/?page=1")
        self.assertEqual(self.browser.inspect_promo_form.call_count, 5)
        self.client.send_message.assert_awaited_once()
        self.client.edit_message_text.assert_awaited_once()

    async def test_deadline_starts_saved_subset_then_only_late_form_after_restart(self):
        self.parser.save_numbered_promo_messages(self.discord_messages([1, 2, 3, 5]))
        self.clock = self.clock.replace(hour=15, minute=0)
        await self.tick()
        self.assertEqual(self.launched_numbers(), [[1, 2, 3, 5]])
        self.parser._auto_activation_task = None
        self.clock = self.clock.replace(hour=18, minute=15)
        await self.tick()
        self.assertEqual(self.launched_numbers(), [[1, 2, 3, 5]])

        self.parser.save_numbered_promo_messages(self.discord_messages([4]))
        await self.tick()
        await self.tick()
        self.assertEqual(self.launched_numbers(), [[1, 2, 3, 5], [4]])

    async def test_deadline_uses_saved_forms_during_discord_failure(self):
        import main

        self.parser.save_numbered_promo_messages(self.discord_messages([5]))
        self.clock = self.clock.replace(hour=15, minute=0)
        with patch.object(self.parser, "check_discord_promos", side_effect=OSError("Нет связи")):
            await main.run_promo_activation_scheduled(self.client)
        await self.parser._auto_activation_task
        self.assertEqual(self.launched_numbers(), [[5]])

    async def test_late_form_waits_for_running_batch(self):
        import asyncio

        release_worker = asyncio.Event()

        async def run_until_released(*args, **kwargs):
            await release_worker.wait()
            return False

        self.worker.side_effect = run_until_released
        self.clock = self.clock.replace(hour=15, minute=0)
        self.parser.save_numbered_promo_messages(self.discord_messages([5]))
        await self.parser.maybe_start_promo_activation(self.client)
        earlier_task = self.parser._auto_activation_task
        self.parser.save_numbered_promo_messages(self.discord_messages([4]))
        await self.parser.maybe_start_promo_activation(self.client)
        self.assertIs(self.parser._auto_activation_task, earlier_task)
        release_worker.set()
        await earlier_task
        await self.tick()
        self.assertEqual(self.launched_numbers(), [[5], [4]])

    async def test_corrected_number_preserves_success_saved_under_old_slot(self):
        self.parser.save_numbered_promo_messages(self.discord_messages([4, 5]))
        models.add_promo_nick("Герой", 123)
        models.save_promo_history(
            "Герой", 4, "TESTCODE00000004",
            "https://forms.yandex.ru/cloud/form-4/", "success",
        )
        models.save_promo_history(
            "Герой", 3, "TESTCODE00000005",
            "https://forms.yandex.ru/cloud/other-form/", "success",
        )
        self.clock = self.clock.replace(hour=15, minute=0)
        await self.tick()
        self.assertEqual(self.launched_numbers(), [[5]])

    async def test_unnumbered_ambiguous_and_legacy_values_wait_for_confirmation(self):
        models.set_setting("last_promo_reset_date", self.clock.date().isoformat())
        models.set_setting("promo_code_4", "TESTCODE00000005")
        models.set_setting("promo_link_4", "https://forms.yandex.ru/cloud/form-5/")
        models.set_setting("promo_code_4_verified", "2026-11-21:TESTCODE00000005")
        models.set_setting("promo_link_4_verified", "2026-11-21:https://forms.yandex.ru/cloud/form-5/")
        ambiguous = {"content": "UNMARKED00000004", "reactions": [
            {"emoji": {"name": "4⃣"}}, {"emoji": {"name": "5️⃣"}},
        ]}
        other = {"content": "UNMARKED00000002", "timestamp": "06"}
        unknown = {"content": "https://forms.yandex.ru/cloud/form-2/", "timestamp": "07"}
        ambiguous["timestamp"] = "05"
        self.parser.save_numbered_promo_messages(self.discord_messages([5]) + [ambiguous, other, unknown])
        ready = self.parser.get_ready_promo_forms()
        self.assertEqual([index + 1 for index, _, _ in ready], [5])
        self.assertEqual(models.get_setting("promo_code_4"), "TESTCODE00000005")

    async def test_separate_codes_are_checked_locally_and_later_candidates_need_no_second_visit(self):
        link = "https://forms.yandex.ru/cloud/form-4/"
        rules = {"pattern": "TESTCODE00000004"}
        wrong_one = {"content": "TESTCODE00000001", "timestamp": "01"}
        wrong_two = {"content": "TESTCODE00000002", "timestamp": "02"}
        self.browser.inspect_promo_form.side_effect = None
        self.browser.inspect_promo_form.return_value = (4, [], rules)
        messages = [wrong_one, wrong_two, {"content": link, "timestamp": "03"}]
        self.assertEqual(self.parser.save_numbered_promo_messages(messages), set())
        self.assertFalse(self.parser.get_ready_promo_forms())

        correct = "TESTCODE00000004"
        self.browser.validate_promo_candidates.return_value = [correct]
        messages.append({"content": correct, "timestamp": "04"})
        self.parser.save_numbered_promo_messages(messages)

        self.browser.inspect_promo_form.assert_called_once_with(link, [wrong_one["content"], wrong_two["content"]])
        self.browser.validate_promo_candidates.assert_called_once_with(rules, [correct])
        self.browser.submit_promo.assert_not_called()
        self.assertEqual(self.parser.get_ready_promo_forms(), [(3, correct, link)])

    async def test_duplicate_link_cannot_complete_two_forms_and_switch_disables_all_autostarts(self):
        self.parser.save_numbered_promo_messages(self.discord_messages([1, 2, 3, 4, 5]))
        self.parser.save_promo_value("link", 4, "https://forms.yandex.ru/cloud/form-5/")
        self.assertEqual([index + 1 for index, _, _ in self.parser.get_ready_promo_forms()], [1, 2, 3])
        await self.tick()
        self.worker.assert_not_awaited()
        self.parser.save_promo_value("link", 4, "https://forms.yandex.ru/cloud/form-4/")
        models.set_setting("promo_auto_enabled", "False")
        self.clock = self.clock.replace(hour=15, minute=0)
        await self.tick()
        self.worker.assert_not_awaited()


class PromoActivationConcurrencyRegressionTests(TempDatabaseMixin, unittest.TestCase):
    @patch("bot.handlers.run_promo_activation_task")
    @patch("bot.handlers.get_setting")
    def test_promo_run_activation_cb_does_not_preemptively_lock_flag(self, mock_get_setting, mock_run_task):
        from bot.handlers import promo_run_activation_cb
        import bot.handlers
        
        # Ensure initial state is False
        bot.handlers.promo_activation_in_progress = False
        
        # Mock get_setting to return a promo code
        mock_get_setting.return_value = "SOME_PROMO"
        
        # Mock callback query and message
        mock_callback = unittest.mock.MagicMock()
        mock_callback.from_user.id = 12345
        mock_callback.message = unittest.mock.AsyncMock()
        mock_callback.message.edit_text = unittest.mock.AsyncMock()
        mock_callback.answer = unittest.mock.AsyncMock()
        
        mock_client = unittest.mock.MagicMock()
        
        # We run the async callback
        import asyncio
        asyncio.run(promo_run_activation_cb(mock_client, mock_callback))
        
        # Assert promo_activation_in_progress is STILL False after callback finishes
        self.assertFalse(bot.handlers.promo_activation_in_progress)
        
        # Assert background task was scheduled
        mock_run_task.assert_called_once()


class PromoCacheDateInvalidationRegressionTests(TempDatabaseMixin, unittest.TestCase):
    def test_promo_cache_invalidates_on_new_date(self):
        from bot.handlers import PromoCache
        models.init_db()
        # Set at least one active promo so that it queries
        models.set_setting("promo_code_1", "SOME_PROMO")
        cache = PromoCache()

        # Simulate day 1 (June 27)
        day1 = datetime(2026, 6, 27, 14, 0, 0)
        with patch("db.models.get_now", return_value=day1):
            # We insert the database history
            conn = models.get_db()
            conn.execute(
                "INSERT INTO promo_history (nick, tab_index, promo, link, status, error, sent_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("OldNick", 0, "SOME_PROMO", "http://link", "success", "", "2026-06-27T12:00:00")
            )
            conn.commit()
            
            cache.load()
            self.assertTrue(cache.is_sent("OldNick", 0))
            self.assertFalse(cache.is_sent("NewNick", 0))
            self.assertEqual(cache.loaded_date, "2026-06-27")

        # Simulate day 2 (July 4) - next Saturday
        day2 = datetime(2026, 7, 4, 14, 0, 0)
        # Clear database history and insert new one
        conn.execute("DELETE FROM promo_history")
        conn.execute(
            "INSERT INTO promo_history (nick, tab_index, promo, link, status, error, sent_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("NewNick", 0, "SOME_PROMO", "http://link", "success", "", "2026-07-04T12:00:00")
        )
        conn.commit()
        
        with patch("db.models.get_now", return_value=day2):
            self.assertFalse(cache.is_sent("OldNick", 0))
            self.assertTrue(cache.is_sent("NewNick", 0))
            self.assertEqual(cache.loaded_date, "2026-07-04")


class PromoCacheValueAndDateRegressionTests(TempDatabaseMixin, unittest.TestCase):
    def test_promo_cache_matches_by_promo_value_across_dates(self):
        from bot.handlers import PromoCache
        import bot.handlers
        
        models.init_db()
        # Set active promo codes in settings
        models.set_setting("promo_code_1", "PROMO_A")
        models.set_setting("promo_code_2", "PROMO_B")
        
        # Add success history on an older date
        conn = models.get_db()
        conn.execute(
            "INSERT INTO promo_history (nick, tab_index, promo, link, status, error, sent_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("CharX", 0, "PROMO_A", "http://link", "success", "", "2026-07-04T12:00:00")
        )
        conn.execute(
            "INSERT INTO promo_history (nick, tab_index, promo, link, status, error, sent_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("CharY", 1, "PROMO_B", "http://link", "success", "", "2026-07-04T12:00:00")
        )
        conn.commit()
        
        cache = PromoCache()
        
        # Simulate loading on a new date (July 6)
        day_now = datetime(2026, 7, 6, 15, 0, 0)
        with patch("db.models.get_now", return_value=day_now):
            cache.load()
            
            # Should match CharX and CharY because the promo codes in history match current settings
            self.assertTrue(cache.is_sent("CharX", 0))
            self.assertTrue(cache.is_sent("CharY", 1))
            self.assertFalse(cache.is_sent("CharX", 1)) # different tab_index / promo code
            self.assertFalse(cache.is_sent("CharZ", 0)) # no history for CharZ
            
        # Simulate changing promo codes in settings
        models.set_setting("promo_code_1", "NEW_PROMO_A")
        cache.clear()
        
        with patch("db.models.get_now", return_value=day_now):
            cache.load()
            # Should NOT match CharX anymore because setting is now NEW_PROMO_A but history had PROMO_A
            self.assertFalse(cache.is_sent("CharX", 0))

    def test_uncertain_clicked_submission_is_cached_across_reload(self):
        from bot.handlers import PromoCache

        models.init_db()
        owner_id = 881124
        models.add_user(owner_id, "Tester", trial_days=7)
        models.add_promo_nick("UncertainHero", owner_id)
        models.set_setting("promo_code_1", "ABCD1234EFGH5678")
        models.save_promo_history(
            "UncertainHero", 0, "ABCD1234EFGH5678",
            "https://forms.yandex.ru/test", "uncertain", "нет страницы подтверждения",
        )

        cache = PromoCache()
        cache.load(force=True)

        self.assertTrue(cache.is_sent("UncertainHero", 0))


if __name__ == "__main__":
    unittest.main()
