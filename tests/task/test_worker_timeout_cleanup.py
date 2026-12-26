"""Worker 动作循环的超时收尾：动作到点没交回结果时也要有失败截图。"""

import base64
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from common.utils import compress_image_to_jpeg
from worker.actions.spec import ActionTimedOutError
from worker.task import ActionStatus, Task, TaskStatus
from worker.worker import Worker

_PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _make_worker() -> Worker:
    worker = Worker.__new__(Worker)
    worker.config = SimpleNamespace(action_step_delay=0)
    worker.artifact_service = MagicMock()
    worker.artifact_service.save_bytes.return_value.to_dict.return_value = {"id": "art-1"}
    return worker


class _TimingOutManager:
    """execute_action 在截止时间抛出超时且没有交回结果。"""

    context = SimpleNamespace()

    def execute_action(self, context, action):
        raise ActionTimedOutError("Task timeout")

    def get_screenshot(self, context) -> bytes:
        return _PNG_1PX


def test_action_timeout_without_result_carries_error_screenshot():
    """以前这条路直接返回裸 TIMEOUT：报告里只有一行超时文案，没有截图。"""
    task = Task.create(platform="test", actions=[{"action_type": "wait", "value": 5000}])

    result = _make_worker()._execute_actions(_TimingOutManager(), _TimingOutManager.context, task)

    assert result.status == TaskStatus.TIMEOUT
    assert result.error == "Action timeout after 30000ms"
    assert result.actions[-1].status == ActionStatus.FAILED
    assert base64.b64decode(result.error_screenshot) == compress_image_to_jpeg(_PNG_1PX, quality=80)
    assert {"id": "art-1"} in result.artifacts


class _RecordingManager:
    """记录动作拿到的截止时间，动作本身立即成功。"""

    context = SimpleNamespace()

    def __init__(self) -> None:
        self.remaining: list[float | None] = []

    def execute_action(self, context, action):
        self.remaining.append(action.execution_control.remaining_seconds())
        from worker.task import ActionResult

        return ActionResult(number=0, action_type=action.action_type, status=ActionStatus.SUCCESS)

    def get_screenshot(self, context) -> bytes:
        return _PNG_1PX


def test_action_timeout_above_task_timeout_is_capped_with_warning(caplog):
    """动作 timeout 传错（如 3000 秒）：不可能超过任务总超时，并留下告警。"""
    caplog.set_level("WARNING")
    task = Task.create(
        platform="test",
        actions=[{"action_type": "cmd_exec", "value": "echo", "timeout": 3000 * 1000}],
        config={"timeout": 60000},
    )
    manager = _RecordingManager()

    result = _make_worker()._execute_actions(manager, manager.context, task)

    assert result.status == TaskStatus.SUCCESS
    assert 0 < manager.remaining[0] <= 60
    warning = next(record.getMessage() for record in caplog.records if "Action timeout exceeds task timeout" in record.getMessage())
    assert "action_timeout=3000000ms" in warning and "task_timeout=60000ms" in warning


def test_task_uses_deadline_set_by_task_service():
    """截止时间与看门狗共用：动作循环沿用任务服务提交时起算的截止时间，不重新计时。"""
    task = Task.create(platform="test", actions=[{"action_type": "wait", "value": 1}])
    task.deadline_monotonic = time.monotonic() + 0.5  # 比如前置步骤已经花掉了一部分预算
    manager = _RecordingManager()

    _make_worker()._execute_actions(manager, manager.context, task)

    assert 0 < manager.remaining[0] <= 0.5


def test_running_action_marker_tracks_current_action():
    """current_action 始终指向正在执行的动作，看门狗日志据此指出卡在哪一步。"""
    task = Task.create(
        platform="test",
        actions=[{"action_type": "wait", "value": 1}, {"action_type": "click", "x": 1, "y": 2}],
    )
    manager = _RecordingManager()
    seen: list[str | None] = []
    inner = manager.execute_action

    def execute_action(context, action):
        seen.append(task.current_action)
        return inner(context, action)

    manager.execute_action = execute_action

    result = _make_worker()._execute_actions(manager, manager.context, task)

    assert result.status == TaskStatus.SUCCESS
    assert seen == ["action[0] wait", "action[1] click"]
    assert task.current_action is None
