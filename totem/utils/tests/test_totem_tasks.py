from unittest.mock import MagicMock, patch

import pytest

from totem.utils.management.commands import totem_tasks


class TestTotemTasks:
    def test_messaging_only_mode_runs_messaging_notifications(self):
        command = totem_tasks.Command()
        parser = command.create_parser("manage.py", "totem_tasks")
        options = parser.parse_args(["--messaging-only"])

        with patch.object(totem_tasks, "run_tasks_impl") as run_tasks:
            command._doit(options.messaging_only)

        run_tasks.assert_called_once_with([totem_tasks.messaging_tasks])

    def test_general_task_list_does_not_run_messaging_notifications(self):
        assert totem_tasks.messaging_tasks not in totem_tasks.ALL_TASKS

    def test_run_tasks_continues_after_failure(self):
        error = RuntimeError("boom")
        failing = MagicMock(side_effect=error, __qualname__="failing")
        after = MagicMock()
        with (
            patch.object(totem_tasks.sentry_sdk, "capture_exception") as capture,
            pytest.raises(totem_tasks.TasksFailed, match="failing"),
        ):
            totem_tasks.run_tasks_impl([[failing, after]])
        after.assert_called_once()
        capture.assert_called_once_with(error)
