from datetime import datetime, timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from db import models
from tests.test_regressions import TempDatabaseMixin


class ManualVoteStatusTests(TempDatabaseMixin, IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        models.init_db()
        self.now = datetime(2026, 12, 3, 18, 0)

    async def test_manual_start_ignores_legacy_pause_settings_and_launches_immediately(self):
        from bot.handlers import start_voting

        models.set_setting("mmotop_vote_pause", "2099-01-01T00:00:00|старая пауза")
        models.set_setting("mmotop_login_pause_until", "2099-01-01T00:00:00")
        client = AsyncMock()
        callback = MagicMock()
        callback.message.chat.id = 123
        callback.message.id = 17
        callback.answer = AsyncMock()
        with (
            patch("db.models.get_now", return_value=datetime(2026, 12, 3, 23, 56)),
            patch("bot.handlers.get_now", return_value=datetime(2026, 12, 3, 23, 56)),
            patch("bot.handlers.get_active_accounts", return_value=[{"id": 1}, {"id": 2}]),
            patch("bot.handlers._try_acquire_file_vote_lock", return_value=1234) as acquire,
            patch("bot.handlers.run_voting_async", AsyncMock()),
        ):
            await start_voting(client, callback)
        acquire.assert_called_once()
        callback.answer.assert_awaited_once()

    async def test_timeout_updating_progress_does_not_lose_result_or_lock(self):
        from bot import handlers
        from bot.manual_vote_status import KEY_PREFIX, remember_start

        client = AsyncMock()
        client.edit_message_text.side_effect = [TimeoutError(), None]
        results = [{"success": False, "skipped": True}, {"success": False, "uncertain": True}]
        remember_start(123, 17, 2)
        with (
            patch("db.models.get_now", return_value=self.now),
            patch.object(handlers, "voting_in_progress", True),
            patch.object(handlers, "voting_file_lock_fd", 1234),
            patch.object(handlers, "voting_cancel_requested", False),
            patch.object(handlers, "_release_file_vote_lock") as release,
            patch.object(handlers, "_run_voting_impl", AsyncMock(return_value=results)) as run,
        ):
            await handlers.run_voting_async(client, 123, [{"id": 1}, {"id": 2}], 17, self.now.date())
            self.assertFalse(handlers.voting_in_progress)
        release.assert_called_once_with(1234)
        run.assert_awaited_once()
        args = client.edit_message_text.await_args.args
        self.assertEqual(args[:2], (123, 17))
        self.assertIn("Отправлено на сверку: 0", args[2])
        self.assertIn("Отложено или пропущено: 1", args[2])
        self.assertIn("Ответ не получен, ждут сверки: 1", args[2])
        self.assertFalse(models.get_setting(f"{KEY_PREFIX}123:17"))

    async def test_recovery_closes_interrupted_message_without_starting_voting(self):
        from bot import manual_vote_status

        client = AsyncMock()
        manual_vote_status.remember_start(123, 17, 20)
        with patch.object(manual_vote_status, "_instance_id", "другой-запуск"):
            await manual_vote_status.restore_statuses(client)
        args = client.edit_message_text.await_args.args
        self.assertEqual(args[:2], (123, 17))
        self.assertIn("прерван перезапуском", args[2])
        self.assertFalse(models.get_setting(f"{manual_vote_status.KEY_PREFIX}123:17"))

    async def test_result_remains_available_after_telegram_failure(self):
        from bot import manual_vote_status

        client = AsyncMock()
        client.edit_message_text.side_effect = [TimeoutError(), None]
        result = "🏁 Ручной запуск завершён"
        await manual_vote_status.finish_status(client, 123, 17, result)
        self.assertTrue(models.get_setting(f"{manual_vote_status.KEY_PREFIX}123:17"))
        await manual_vote_status.restore_statuses(client)
        self.assertEqual(client.edit_message_text.await_args.args[:3], (123, 17, result))
        self.assertFalse(models.get_setting(f"{manual_vote_status.KEY_PREFIX}123:17"))

    async def test_report_failure_cannot_replace_real_task_result(self):
        from services.batch_voting import run_batch

        with (
            patch("db.models.get_now", return_value=self.now + timedelta(minutes=5)),
            patch("services.batch_voting.publish_vote_updates", AsyncMock(side_effect=TimeoutError())),
            patch("services.batch_voting.run_vote", return_value={"success": True}),
        ):
            result = await run_batch(AsyncMock(), [{"id": 1}])
        self.assertEqual(result, [{"success": True}])
