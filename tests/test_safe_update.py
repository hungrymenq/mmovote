"""Локальные проверки обновления проекта без GitHub, Docker и Telegram."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, mock_open, patch


def git_result(stdout="", returncode=0):
    return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)


class SafeUpdateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from bot import handlers

        self.handlers = handlers
        self.client = Mock()
        self.callback = SimpleNamespace(
            message=SimpleNamespace(chat=SimpleNamespace(id=10), id=12, edit_text=AsyncMock()),
            answer=AsyncMock(),
        )

    async def run_local_update(self, results):
        with (
            patch.object(self.handlers.subprocess, "run", side_effect=results) as git,
            patch.object(self.handlers.os.path, "exists", return_value=False),
            patch.object(self.handlers, "restart_bot", new_callable=AsyncMock) as restart,
        ):
            await self.handlers.update_bot_from_github(self.client, self.callback)
        return [call.args[0][1:] for call in git.call_args_list], restart

    def updated_text(self):
        return self.callback.message.edit_text.await_args.args[0]

    async def test_changes_stop_before_starting_docker_or_any_git_write(self):
        with (
            patch.object(self.handlers.subprocess, "run", return_value=git_result(" M bot/handlers.py\n")) as git,
            patch.object(self.handlers.os.path, "exists", return_value=True) as docker_exists,
        ):
            await self.handlers.update_bot_from_github(self.client, self.callback)

        self.assertIn("локальные изменения", self.updated_text())
        self.assertEqual(git.call_args.args[0][1:], ["--no-optional-locks", "status", "--porcelain"])
        git.assert_called_once()
        docker_exists.assert_not_called()

    async def test_missing_upstream_has_explanation_and_preserves_files(self):
        commands, restart = await self.run_local_update([git_result(), git_result(returncode=1)])
        self.assertIn("не настроена удалённая ветка", self.updated_text())
        self.assertEqual(commands[-1], ["rev-parse", "--verify", "@{upstream}"])
        restart.assert_not_awaited()

    async def test_clean_update_uses_fast_forward_and_restarts_only_after_head_changes(self):
        commands, restart = await self.run_local_update([
            git_result(), git_result("upstream"), git_result("до"), git_result(), git_result("после"),
        ])
        self.assertEqual(commands[-2], ["pull", "--ff-only"])
        self.assertFalse(any(command[0] == "stash" for command in commands))
        restart.assert_awaited_once_with(self.client, self.callback)

    async def test_no_new_version_leaves_running_bot_alone(self):
        commands, restart = await self.run_local_update([
            git_result(), git_result("upstream"),
            git_result("одинаково"), git_result(), git_result("одинаково"),
        ])
        self.assertIn("актуальная версия", self.updated_text())
        self.assertEqual(commands[-2], ["pull", "--ff-only"])
        restart.assert_not_awaited()

    async def test_docker_rechecks_project_without_stash_or_stopping_bot_early(self):
        def response(status, body):
            result = Mock(status=status)
            result.read.return_value = json.dumps(body).encode()
            return result

        host = "/home/test/mmovote"
        project_root = str(Path(self.handlers.__file__).resolve().parent.parent)
        responses = [
            response(200, {"Mounts": [{"Type": "bind", "Source": host, "Destination": project_root}]}),
            response(200, {}), response(201, {"Id": "test-helper"}), response(204, {}),
        ]
        with (
            patch.object(self.handlers.subprocess, "run", side_effect=[git_result(), git_result("upstream")]),
            patch.object(self.handlers.os.path, "exists", return_value=True),
            patch("http.client.HTTPConnection.request") as request,
            patch("http.client.HTTPConnection.getresponse", side_effect=responses),
            patch("http.client.HTTPConnection.close"),
            patch("builtins.open", mock_open()),
            patch.object(self.handlers, "_clean_shutdown", new_callable=AsyncMock) as stop,
            patch.object(self.handlers.os, "_exit") as exit_process,
        ):
            await self.handlers.update_bot_from_github(self.client, self.callback)
        create = next(call for call in request.call_args_list if call.args[1] == "/containers/create")
        script = json.loads(create.args[2])["Cmd"][-1]
        before_pull = script.split("git pull", 1)[0]
        self.assertIn('git --no-optional-locks status --porcelain', before_pull)
        self.assertIn('git rev-parse --verify "@{upstream}"', before_pull)
        self.assertIn('git pull --ff-only && docker compose', script)
        self.assertNotIn('git stash push', script)
        self.assertNotIn('git stash pop', script)
        stop.assert_not_awaited()
        exit_process.assert_not_called()
