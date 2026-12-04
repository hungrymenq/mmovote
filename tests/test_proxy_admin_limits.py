"""Проверки ограничения базы и ручной диагностики без сетевых запросов."""
import asyncio
from datetime import datetime
from threading import Event
import unittest
from unittest.mock import AsyncMock, Mock, patch

from db import models
from tests.test_regressions import TempDatabaseMixin


class AutoProxyStorageTests(TempDatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        for path, value in (
            ("db.models.get_now", Mock(return_value=datetime(2026, 12, 3, 12))),
            ("config.PROXY_PREPARE_LIMIT", 0),
        ):
            patcher = patch(path, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_full_database_does_not_download_new_lists_or_delete_existing_rows(self):
        from services.proxy_pool import prepare_proxy_pool

        addresses = {"http://192.0.2.10:80", "http://192.0.2.11:80"}
        for address in addresses:
            models.add_proxy(address)
        with (
            patch("services.proxy_pool.AUTO_PROXY_STORAGE_LIMIT", 2),
            patch("utils.proxy.scrape_github_lists") as github,
            patch("utils.proxy.scrape_geonode_proxies") as geonode,
            patch("utils.proxy.check_proxy") as check,
        ):
            prepare_proxy_pool(1)
        github.assert_not_called()
        geonode.assert_not_called()
        check.assert_not_called()
        self.assertEqual({row["proxy"] for row in models.get_proxies()}, addresses)

    def test_insert_counts_remaining_capacity_after_other_writer_and_ignores_duplicates(self):
        from services.proxy_pool import prepare_proxy_pool

        existing = "http://192.0.2.10:80"
        other_writer = "http://192.0.2.11:80"
        first_new = "http://192.0.2.12:80"
        models.add_proxy(existing)

        def download():
            try:
                models.add_proxy(other_writer)
                return [existing, first_new, "http://192.0.2.13:80"]
            finally:
                models.close_db()

        with (
            patch("services.proxy_pool.AUTO_PROXY_STORAGE_LIMIT", 3),
            patch("utils.proxy.scrape_github_lists", side_effect=download),
            patch("utils.proxy.scrape_geonode_proxies", return_value=["http://192.0.2.14:80"]),
            patch("utils.proxy.check_proxy") as check,
        ):
            prepare_proxy_pool(1)
        check.assert_not_called()
        self.assertEqual({row["proxy"] for row in models.get_proxies()}, {existing, other_writer, first_new})


class ProxyAdminLimitsTests(TempDatabaseMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        models.init_db()

    def make_callback(self, data):
        callback = Mock(data=data)
        callback.answer = AsyncMock()
        callback.message.edit_text = AsyncMock()
        return callback

    async def test_menu_reads_counts_without_loading_proxy_records(self):
        from bot.handlers import show_admin_proxies

        models.add_proxy("http://192.0.2.1:80")
        callback = self.make_callback("admin_proxies")
        with patch("bot.handlers.get_proxies", side_effect=AssertionError("Не загружать список")):
            await show_admin_proxies(Mock(), callback)
        text = callback.message.edit_text.await_args.args[0]
        self.assertIn("Всего: `1`", text)
        self.assertIn("Не проверено: `1`", text)

    async def test_legacy_button_checks_no_more_than_50_new_and_preserves_failed_records(self):
        from bot.handlers import handle_check_all_proxies

        for number in range(1, 54):
            models.add_proxy(f"http://192.0.2.{number}:80")
        conn = models.get_db()
        conn.execute("UPDATE proxies SET status='failed' WHERE id=1")
        conn.execute("UPDATE proxies SET status='working' WHERE id=2")
        conn.commit()
        callback = self.make_callback("check_all_proxies")
        with patch("utils.proxy.check_proxy_http_bin", return_value=(False, 0, "", "")) as check:
            await handle_check_all_proxies(Mock(), callback)
        self.assertEqual(check.call_count, 50)
        checked = {call.args[0] for call in check.call_args_list}
        self.assertNotIn("http://192.0.2.1:80", checked)
        self.assertNotIn("http://192.0.2.2:80", checked)
        self.assertEqual(
            dict(conn.execute("SELECT status,COUNT(*) FROM proxies GROUP BY status")),
            {"failed": 51, "working": 1, "untested": 1},
        )
        self.assertIn("Проверено 50 из 50", callback.message.edit_text.await_args.args[0])

    async def test_second_check_is_rejected_and_finishing_message_has_a_fallback(self):
        from bot.handlers import handle_check_all_proxies

        models.add_proxy("http://192.0.2.1:80")
        first = self.make_callback("check_new_proxies")
        second = self.make_callback("check_new_proxies")
        first.message.edit_text.side_effect = [None, RuntimeError("Сообщение удалено")]
        client = Mock()
        client.send_message = AsyncMock()
        started = Event()
        release = Event()

        def check(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError("Тест не освободил проверку")
            return True, 10, "", "http"

        with patch("utils.proxy.check_proxy_http_bin", side_effect=check) as check_call:
            task = asyncio.create_task(handle_check_all_proxies(client, first))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                await handle_check_all_proxies(client, second)
                second.answer.assert_awaited_once_with("Проверка прокси уже выполняется.", show_alert=True)
            finally:
                release.set()
                await task
        check_call.assert_called_once()
        client.send_message.assert_awaited_once()
        self.assertIn("Проверка прокси завершена", client.send_message.await_args.args[1])
