from unittest.mock import MagicMock, patch

import pytest

from totem.utils.management.commands import totem_tasks


class TestTotemTasks:
    def test_general_task_list_matches_existing_scheduled_tasks(self):
        assert totem_tasks.ALL_TASKS == [
            totem_tasks.space_tasks,
            totem_tasks.email_tasks,
            totem_tasks.notification_tasks,
            totem_tasks.user_tasks,
            totem_tasks.room_tasks,
        ]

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
