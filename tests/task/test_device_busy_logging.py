"""设备忙（409）日志：拒绝任务前记录谁占着资源、占了多久、卡在哪。"""

import threading

import pytest

from worker.scheduling.scheduler import ResourceScheduler
from worker.storage.database import Database
from worker.task.result import TaskResult, TaskStatus
from worker.task.service import TaskService
from worker.task.sqlite_repository import SQLiteTaskRepository
from worker.task.task import Task


def make_task(task_id, *, action_types=("wait",), config=None):
    task = Task.create(
        platform="web",
        actions=[{"action_type": action_type, "value": "x"} for action_type in action_types],
        generate_id=False,
        config=config,
    )
    task.task_id = task_id
    return task


def test_scheduler_get_lease_returns_occupant():
    scheduler = ResourceScheduler()
    assert scheduler.get_lease("platform:web") is None

    lease = scheduler.try_acquire_key("platform:web", "task-1")

    assert scheduler.get_lease("platform:web") == lease
    scheduler.release_lease(lease)
    assert scheduler.get_lease("platform:web") is None


def test_device_busy_logs_occupant_details(tmp_path, caplog):
    started = threading.Event()
    release = threading.Event()

    def callback(task, cancel_event):
        if task.task_id == "task-1":
            task.current_action = "action[0] wait"
            started.set()
            release.wait(5)
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    database = Database(tmp_path / "worker.db")
    service = TaskService(
        SQLiteTaskRepository(database), ResourceScheduler(), callback
    )
    caplog.set_level("WARNING")
    try:
        service.submit_async(make_task(task_id="task-1", config={"timeout": 20000}))
        assert started.wait(1)

        with pytest.raises(Exception) as exc_info:
            service.submit_async(
                make_task(task_id="task-2", action_types=("click",)), request_id="req-2"
            )
    finally:
        release.set()
        service.shutdown()

    assert getattr(exc_info.value, "code", None) == "DEVICE_BUSY"
    assert getattr(exc_info.value, "task_id", None) == "task-1"
    busy_logs = [record.getMessage() for record in caplog.records if "拒绝任务(409)" in record.getMessage()]
    assert len(busy_logs) == 1
    message = busy_logs[0]
    assert "resource=platform:web" in message
    assert "busy_task_id=task-1" in message
    assert "busy_stuck_at=action[0] wait" in message
    assert "busy_for=" in message and "watchdog_in=" in message
    assert "request_id=req-2" in message and "actions=['click']" in message


def test_rejected_request_carries_occupant_task_id(tmp_path):
    """响应里的 busy_task_id 与日志一致，调用方不用翻日志也能知道被谁挡住。"""

    def callback(task, cancel_event):
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    database = Database(tmp_path / "worker.db")
    service = TaskService(SQLiteTaskRepository(database), ResourceScheduler(), callback)
    task = Task(task_id="t", platform="web", actions=[])
    lease = service.scheduler.try_acquire_key("platform:web", "occupant")
    try:
        with pytest.raises(Exception) as exc_info:
            service.submit_async(task)
    finally:
        service.scheduler.release_lease(lease)
        service.shutdown()

    assert getattr(exc_info.value, "details", None) == {"busy_task_id": "occupant"}
