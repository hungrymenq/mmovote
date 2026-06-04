import os
import tempfile
import unittest
from datetime import timedelta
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

    def test_get_unconfirmed_votes_decrypts_password_and_skips_errors(self):
        models.init_db()
        account_id = models.add_account(
            "player@example.com",
            "secret-password",
            "Hero",
            owner_tg_id=123,
        )
        old_time = (models.get_now() - timedelta(hours=2)).isoformat()
        good_vote_id = models.add_vote(account_id, config.SERVER_ID, "Hero")
        error_vote_id = models.add_vote(account_id, config.SERVER_ID, "Hero", error="network failed")
        already_vote_id = models.add_vote(account_id, config.SERVER_ID, "Hero", already_voted=True)

        conn = models.get_db()
        conn.execute("UPDATE votes SET voted_at=? WHERE id IN (?, ?, ?)", (old_time, good_vote_id, error_vote_id, already_vote_id))
        conn.commit()

        votes = models.get_unconfirmed_votes()

        self.assertEqual([v["id"] for v in votes], [good_vote_id])
        self.assertEqual(votes[0]["password"], "secret-password")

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
        self.assertEqual(updated["votes_total"], 1)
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


class ProxyRegressionTests(unittest.TestCase):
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


class EngineRegressionTests(unittest.TestCase):
    def test_vote_engine_uses_requested_server_id(self):
        from engine.voter import VoteEngine

        engine = VoteEngine(server_id="99999")

        self.assertEqual(engine.server_id, "99999")
        self.assertIn("/servers/99999/votes/new", engine.server_url)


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


if __name__ == "__main__":
    unittest.main()
