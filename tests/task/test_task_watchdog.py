"""TaskService 看门狗：执行线程到点不返回时强制收尾，不等线程。"""

import threading
import time

import pytest

from worker.constants import TASK_HARD_TIMEOUT_MS
from worker.scheduling.scheduler import ResourceScheduler
from worker.storage.database import Database
from worker.task.result import TaskResult, TaskStatus
from worker.task.service import HOST_COMMAND_RESOURCE_KEY, TaskService
from worker.task.sqlite_repository import SQLiteTaskRepository
from worker.task.task import Task


def make_service(tmp_path, callback):
    database = Database(tmp_path / "worker.db")
    repository = SQLiteTaskRepository(database)
    return TaskService(repository, ResourceScheduler(), callback), repository


def make_task(platform="web", task_id="task-1", *, action_types=("wait",), config=None, device_id=None):
    task = Task.create(
        platform=platform,
        actions=[{"action_type": action_type, "value": "x"} for action_type in action_types],
        generate_id=False,
        config=config,
    )
    task.task_id = task_id
    task.device_id = device_id
    return task


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_watchdog_force_terminates_stuck_task_and_releases_resource(tmp_path, caplog):
    """执行线程卡死不返回：到点由看门狗落 timeout、释放租约，后续任务不再 409。"""
    release = threading.Event()

    def callback(task, cancel_event):
        if task.task_id == "stuck":
            task.current_action = "action[0] cmd_exec"
            release.wait(10)
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    service, repository = make_service(tmp_path, callback)
    caplog.set_level("WARNING")
    stuck = make_task(
        platform="windows", task_id="stuck", action_types=("cmd_exec",), config={"timeout": 300}
    )

    try:
        service.submit_async(stuck, request_id="req-stuck")
        assert wait_until(lambda: service.get("stuck")["status"] == "timeout"), "看门狗没有到点强制结束任务"

        result = service.get("stuck")
        assert result["status"] == TaskStatus.TIMEOUT.value
        assert result["metadata"]["watchdog"] is True
        assert "forced by watchdog" in result["error"] and "action[0] cmd_exec" in result["error"]
        assert result["request_id"] == "req-stuck"
        assert repository.get("stuck")["result"].status == TaskStatus.TIMEOUT
        assert service.scheduler.get_busy_task_id_by_key(HOST_COMMAND_RESOURCE_KEY) is None
        assert service.active_count() == 0

        # 同一资源在卡死线程还没返回时就已可用
        assert service.execute_sync(
            make_task(platform="windows", task_id="next", action_types=("cmd_exec",))
        ).status == TaskStatus.SUCCESS
    finally:
        release.set()
    service.shutdown()

    assert wait_until(lambda: "结果丢弃" in caplog.text), "卡死线程迟到的结果没有被丢弃"
    assert service.get("stuck")["status"] == TaskStatus.TIMEOUT.value
    watchdog_logs = [record for record in caplog.records if "看门狗强制终止" in record.getMessage()]
    assert len(watchdog_logs) == 1 and watchdog_logs[0].levelname == "WARNING"
    assert all(
        fragment in watchdog_logs[0].getMessage()
        for fragment in (
            "task_id=stuck", "resource=host:command", "卡在=action[0] cmd_exec", "生效超时=300ms",
        )
    )
    assert "看门狗已释放资源" in caplog.text


def test_stuck_command_task_does_not_block_other_platforms(tmp_path):
    """卡死的命令任务只占着命令域：其它平台/设备的任务照常并行，不受牵连。"""
    release = threading.Event()

    def callback(task, cancel_event):
        if task.task_id == "stuck-cmd":
            release.wait(10)
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    service, _ = make_service(tmp_path, callback)
    stuck = make_task(
        platform="windows", task_id="stuck-cmd", action_types=("cmd_exec",), config={"timeout": 800}
    )
    try:
        service.submit_async(stuck)
        # 卡死期间，其它平台/设备的任务正常跑完
        assert service.execute_sync(
            make_task(platform="android", task_id="android-1", device_id="sn-1")
        ).status == TaskStatus.SUCCESS
        assert service.execute_sync(
            make_task(platform="harmony_pc", task_id="harmony-1", action_types=("cmd_exec",), device_id="sn-9")
        ).status == TaskStatus.SUCCESS
        assert service.active_count() >= 1, "卡死任务应当还在，上面两个任务是并行跑完的"

        assert wait_until(lambda: service.get("stuck-cmd")["status"] == "timeout")
        # 看门狗收尾后命令域恢复可用
        assert service.execute_sync(
            make_task(platform="windows", task_id="cmd-2", action_types=("cmd_exec",))
        ).status == TaskStatus.SUCCESS
    finally:
        release.set()
        service.shutdown()


def test_execute_sync_returns_when_execution_thread_hangs(tmp_path):
    """同步执行等待的是看门狗和执行线程中先完成的一方，线程卡死也有界返回。"""
    release = threading.Event()

    def callback(task, cancel_event):
        release.wait(10)
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    service, _ = make_service(tmp_path, callback)
    try:
        started = time.monotonic()
        result = service.execute_sync(make_task(task_id="hang", config={"timeout": 200}))
        elapsed = time.monotonic() - started
    finally:
        release.set()
    service.shutdown()

    assert result.status == TaskStatus.TIMEOUT
    assert elapsed < 5.0


def test_watchdog_result_reports_pre_action_stage(tmp_path):
    """卡在动作循环之前（如启动平台、创建上下文）时日志同样指出阶段。"""
    release = threading.Event()

    def callback(task, cancel_event):
        release.wait(10)
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    service, _ = make_service(tmp_path, callback)
    try:
        service.submit_async(make_task(task_id="pre", config={"timeout": 200}))
        assert wait_until(lambda: service.get("pre")["status"] == "timeout")
    finally:
        release.set()
    service.shutdown()

    assert "stuck at 动作循环之前" in service.get("pre")["error"]


def test_cancel_after_watchdog_reports_terminal_status(tmp_path):
    release = threading.Event()

    def callback(task, cancel_event):
        release.wait(10)
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    service, _ = make_service(tmp_path, callback)
    try:
        service.submit_async(make_task(task_id="stuck", config={"timeout": 200}))
        assert wait_until(lambda: service.get("stuck")["status"] == "timeout")
        # 看门狗收尾后不能再把终态改回 cancelling/running
        assert service.cancel("stuck")["status"] == "timeout"
        assert service.get("stuck")["status"] == "timeout"
    finally:
        release.set()
    service.shutdown()


def test_well_behaved_task_finishes_before_watchdog(tmp_path, caplog):
    def callback(task, cancel_event):
        time.sleep(0.05)
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    service, _ = make_service(tmp_path, callback)
    caplog.set_level("WARNING")
    result = service.execute_sync(make_task(task_id="normal", config={"timeout": 5000}))
    service.shutdown()

    assert result.status == TaskStatus.SUCCESS
    assert "看门狗" not in caplog.text


def test_sync_task_timeout_is_capped_at_hard_limit(tmp_path, caplog):
    """同步任务总超时传错（如 3000 秒）：按 125 秒硬上限执行并告警。"""
    seen: dict = {}

    def callback(task, cancel_event):
        seen["effective"] = task.effective_timeout_ms
        seen["remaining"] = task.deadline_monotonic - time.monotonic()
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    service, _ = make_service(tmp_path, callback)
    caplog.set_level("WARNING")
    task = make_task(task_id="sync-cap", config={"timeout": 3000 * 1000})
    try:
        service.execute_sync(task)
    finally:
        service.shutdown()

    assert task.config.timeout == 3000 * 1000  # 请求值原样保留，便于排查
    assert seen["effective"] == TASK_HARD_TIMEOUT_MS == 125_000
    assert 0 < seen["remaining"] <= 125
    assert "同步任务总超时超过硬上限" in caplog.text and "config.timeout=3000000ms" in caplog.text


def test_async_task_keeps_requested_timeout_beyond_hard_limit(tmp_path, caplog):
    """异步任务（平台下发命令）不受 125 秒硬上限约束，按请求的超时执行。"""
    seen: dict = {}

    def callback(task, cancel_event):
        seen["effective"] = task.effective_timeout_ms
        seen["remaining"] = task.deadline_monotonic - time.monotonic()
        return TaskResult(status=TaskStatus.SUCCESS, platform=task.platform)

    service, _ = make_service(tmp_path, callback)
    caplog.set_level("WARNING")
    try:
        service.submit_async(make_task(task_id="async-long", config={"timeout": 600 * 1000}))
        assert wait_until(lambda: "effective" in seen)
    finally:
        service.shutdown()

    assert seen["effective"] == 600_000
    assert seen["remaining"] > 590
    assert "硬上限" not in caplog.text


@pytest.mark.parametrize("requested", [0, -1, "abc", None])
def test_invalid_timeout_falls_back_to_default_for_both_modes(caplog, requested):
    """0/负数/非数字不再表示"不限制"：同步、异步都按默认 125 秒执行并告警。"""
    caplog.set_level("WARNING")
    task = Task.create(platform="web", actions=[], config={"timeout": requested})

    assert task.config.timeout == requested
    assert task.config.resolve_timeout_ms(hard_limit=True) == TASK_HARD_TIMEOUT_MS
    assert task.config.resolve_timeout_ms(hard_limit=False) == TASK_HARD_TIMEOUT_MS
    assert "按默认值执行" in caplog.text and f"config.timeout={requested}" in caplog.text


def test_default_task_timeout_is_hard_limit(caplog):
    caplog.set_level("WARNING")
    task = Task.create(platform="web", actions=[])

    assert task.config.resolve_timeout_ms(hard_limit=True) == TASK_HARD_TIMEOUT_MS
    assert task.config.resolve_timeout_ms(hard_limit=False) == TASK_HARD_TIMEOUT_MS
    assert not [record for record in caplog.records if record.levelname == "WARNING"]


def test_requested_timeout_within_hard_limit_is_respected(caplog):
    caplog.set_level("WARNING")
    task = Task.create(platform="web", actions=[], config={"timeout": 60000})

    assert task.config.resolve_timeout_ms(hard_limit=True) == 60000
    assert task.config.resolve_timeout_ms(hard_limit=False) == 60000
    assert not [record for record in caplog.records if record.levelname == "WARNING"]
