"""Worker 任务生命周期服务。"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from common.request_context import reset_request_id, set_request_id
from worker.constants import TASK_HARD_TIMEOUT_MS
from worker.errors import IdempotencyConflictError, TaskConflictError, TaskNotFoundError, WorkerError
from worker.scheduling.models import ResourceLease
from worker.scheduling.scheduler import ResourceScheduler
from worker.task.repository import TaskRepository
from worker.task.result import TaskResult, TaskStatus
from worker.task.task import Task, positive_timeout_ms, request_fingerprint

logger = logging.getLogger(__name__)

HOST_COMMAND_RESOURCE_KEY = "host:command"
REMOTE_EXECUTION_DOMAIN = "remote"
# 共享物理输入设备的桌面平台：task/remote 两个域必须串行执行
DESKTOP_PLATFORMS = {"windows", "mac"}

TERMINAL_STATUSES = {
    TaskStatus.SUCCESS.value,
    TaskStatus.FAILED.value,
    TaskStatus.CANCELLED.value,
    TaskStatus.TIMEOUT.value,
    "interrupted",
}


@dataclass
class TaskHandle:
    """进程内运行任务句柄。"""

    task: Task
    request_id: str | None
    lease: ResourceLease
    cancel_event: threading.Event = field(default_factory=threading.Event)
    # 执行线程和看门狗谁先收尾谁写入；execute_sync 只等它，不依赖执行线程返回
    future: Future = field(default_factory=Future)
    deadline_monotonic: float = 0.0
    watchdog: threading.Timer | None = None
    # 收尾互斥：执行线程、看门狗、cancel 三方只有第一个到的一方落终态
    finalized: bool = False
    finish_lock: threading.Lock = field(default_factory=threading.Lock)


class TaskService:
    """统一处理同步和异步任务。

    每个任务在各自的守护线程里执行，并带一个到点强制收尾的看门狗：执行线程
    超过截止时间仍没返回时，看门狗直接落终态、释放资源租约、唤醒同步等待方，
    不再等线程。线程按任务独立，卡死的线程只占着它自己这个资源的这一轮，其它
    平台/设备上的任务照常并行。

    截止时间即任务总超时：同步任务受硬上限约束（见 TASK_HARD_TIMEOUT_MS），
    异步任务按请求值执行。
    """

    def __init__(
        self,
        repository: TaskRepository,
        scheduler: ResourceScheduler,
        execute_callback: Callable[[Task, threading.Event], TaskResult],
        *,
        result_retention_hours: int = 1,
        max_workers: int = 16,
    ):
        """
        Args:
            max_workers: 兼容旧调用保留。任务改由独立线程执行后不再限制并发，
                同时运行的任务数由资源租约（每个资源键一个任务）约束。
        """
        self.repository = repository
        self.scheduler = scheduler
        self.execute_callback = execute_callback
        self.retention = timedelta(hours=max(1, result_retention_hours))
        self._lock = threading.RLock()
        self._handles: dict[str, TaskHandle] = {}
        self._stopping = False

    def submit_async(
        self,
        task: Task,
        *,
        request_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[str, str]:
        """接受异步任务并立即返回。

        异步任务按请求的总超时执行，不受同步任务的 125 秒硬上限约束
        （平台下发的耗时命令走这里）。
        """
        return self._submit(
            task, request_id=request_id, idempotency_key=idempotency_key, hard_timeout=False
        )

    def _submit(
        self,
        task: Task,
        *,
        request_id: str | None,
        idempotency_key: str | None,
        hard_timeout: bool,
    ) -> tuple[str, str]:
        """校验、占资源并拉起任务；hard_timeout 区分同步与异步的超时语义。"""
        with self._lock:
            if self._stopping:
                raise RuntimeError("Worker is stopping")

            request_json = request_fingerprint(task)
            existing = (
                self.repository.get_by_idempotency(idempotency_key)
                if idempotency_key
                else None
            )
            if existing:
                if request_fingerprint(existing["task"]) != request_json:
                    raise IdempotencyConflictError(idempotency_key or "")
                return existing["task"].task_id, self._status_value(existing["status"])

            lease_key = self._resource_key_for_task(task)
            lease = self.scheduler.try_acquire_key(lease_key, task.task_id)
            if lease is None:
                self._log_resource_busy(task, lease_key, request_id)
                raise TaskConflictError(
                    task_id=self.scheduler.get_busy_task_id_by_key(lease_key)
                )
            try:
                self.repository.create(
                    task,
                    request_id=request_id,
                    status=TaskStatus.RUNNING,
                    idempotency_key=idempotency_key,
                    expires_at=datetime.now() + self.retention,
                )
            except Exception:
                self.scheduler.release_lease(lease, "create_failed")
                raise

            try:
                self._start_task(task, lease, request_id, hard_timeout=hard_timeout)
            except Exception:
                # 线程没拉起来：释放租约并把记录落成失败，不能留下永远 busy 的资源
                # 或永远 running 的任务
                self._finalize(
                    TaskHandle(task=task, request_id=request_id, lease=lease),
                    TaskResult(
                        task_id=task.task_id,
                        request_id=request_id,
                        status=TaskStatus.FAILED,
                        platform=task.platform,
                        error="Failed to start task thread",
                    ),
                    reason="start_failed",
                )
                raise
            return task.task_id, TaskStatus.RUNNING.value

    def execute_sync(self, task: Task, *, request_id: str | None = None) -> TaskResult:
        """同步任务复用异步执行入口，等执行线程或看门狗先完成的一方。

        同步任务的总超时受硬上限约束：调用方的 HTTP 读超时到期就不再等响应，
        任务再占着资源只会让后续请求一直 409。
        """
        if not task.task_id:
            task.task_id = f"sync_{uuid.uuid4().hex}"
        task_id, _ = self._submit(task, request_id=request_id, idempotency_key=None, hard_timeout=True)
        with self._lock:
            handle = self._handles.get(task_id)
        if handle is None:
            row = self.repository.get(task_id)
            if row and row.get("result"):
                return row["result"]
            raise RuntimeError(f"Task handle unavailable: {task_id}")
        return handle.future.result()

    def get(self, task_id: str) -> dict[str, Any] | None:
        """幂等查询任务，不删除结果。"""
        row = self.repository.get(task_id)
        if row is None:
            return None
        result: TaskResult | None = row.get("result")
        if result is not None:
            return result.to_dict(include_task_id=True)
        return {
            "task_id": task_id,
            "status": self._status_value(row["status"]),
            "request_id": row.get("request_id"),
        }

    def get_request_id(self, task_id: str) -> str | None:
        """返回任务首次提交时绑定的 request-id。"""
        row = self.repository.get(task_id)
        return row.get("request_id") if row else None

    def cancel(self, task_id: str) -> dict[str, Any]:
        """请求取消任务，资源释放后才进入 cancelled。"""
        with self._lock:
            row = self.repository.get(task_id)
            if row is None:
                raise TaskNotFoundError(task_id)
            status = self._status_value(row["status"])
            if status in TERMINAL_STATUSES:
                return {"task_id": task_id, "status": status}
            handle = self._handles.get(task_id)
            if handle is None:
                # 没有运行句柄的任务永远等不到自然结束（如 Worker 重启残留），
                # 直接标记为 cancelled，避免状态永久卡在 running。
                self.repository.update_status(
                    task_id,
                    TaskStatus.CANCELLED,
                    result=TaskResult(
                        task_id=task_id,
                        request_id=row.get("request_id"),
                        status=TaskStatus.CANCELLED,
                        platform=row.get("platform", ""),
                        error="Task cancelled without running handle",
                    ),
                )
                return {"task_id": task_id, "status": TaskStatus.CANCELLED.value}

        # 有运行句柄：和收尾互斥，避免在落终态的瞬间把状态改回 running
        with handle.finish_lock:
            if handle.finalized:
                # 刚被看门狗或执行线程收尾，按仓库里的终态返回
                row = self.repository.get(task_id)
                final_status = self._status_value(row["status"]) if row else TaskStatus.RUNNING.value
                return {"task_id": task_id, "status": final_status}
            handle.cancel_event.set()
            self.repository.update_status(task_id, TaskStatus.RUNNING, cancel_requested=True)
            return {"task_id": task_id, "status": "cancelling"}

    def shutdown(self, timeout: float | None = None) -> None:
        """停止接受任务并等待现有任务结束。

        Args:
            timeout: 最长等待秒数；None 表示等到全部结束。超时后不再等待仍在
                执行的任务：执行线程是守护线程，进程退出时随之结束，未落终态
                的任务由下次启动的恢复逻辑标记为 interrupted。
        """
        with self._lock:
            self._stopping = True
            for handle in self._handles.values():
                handle.cancel_event.set()
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                active_task_ids = tuple(self._handles)
            if not active_task_ids or (deadline is not None and time.monotonic() >= deadline):
                break
            time.sleep(0.05)
        if not active_task_ids:
            return
        logger.warning(
            "Task shutdown timed out after %.1fs, abandoning task(s): %s",
            timeout,
            ",".join(active_task_ids),
        )
        # Worker 随后会关闭数据库：停掉这些任务的看门狗，避免其在关闭后继续写库
        with self._lock:
            for task_id in active_task_ids:
                handle = self._handles.get(task_id)
                if handle is not None and handle.watchdog is not None:
                    handle.watchdog.cancel()

    def cleanup_expired(self) -> int:
        """清理过期任务。"""
        return self.repository.cleanup_expired()

    def active_count(self) -> int:
        """返回活动任务数。"""
        with self._lock:
            return len(self._handles)

    def _start_task(
        self, task: Task, lease: ResourceLease, request_id: str | None, *, hard_timeout: bool
    ) -> None:
        """登记句柄并拉起执行线程和看门狗（调用方持有 _lock）。"""
        handle = TaskHandle(task=task, request_id=request_id, lease=lease)
        timeout_ms = task.config.resolve_timeout_ms(hard_limit=hard_timeout)
        if hard_timeout and (positive_timeout_ms(task.config.timeout) or 0) > TASK_HARD_TIMEOUT_MS:
            logger.warning(
                "同步任务总超时超过硬上限，按硬上限执行: task_id=%s, platform=%s, "
                "config.timeout=%sms, 生效值=%dms",
                task.task_id, task.platform, task.config.timeout, timeout_ms,
            )
        timeout_sec = timeout_ms / 1000
        # 协作式超时（动作循环）与看门狗共用同一个截止时间，从提交时刻起算
        handle.deadline_monotonic = time.monotonic() + timeout_sec
        task.deadline_monotonic = handle.deadline_monotonic
        task.effective_timeout_ms = timeout_ms
        handle.watchdog = threading.Timer(
            timeout_sec, self._on_watchdog_timeout, args=(handle,)
        )
        handle.watchdog.daemon = True
        handle.watchdog.name = f"worker-watchdog-{task.task_id}"
        thread = threading.Thread(
            target=self._run, args=(handle,),
            name=f"worker-task-{task.task_id}", daemon=True,
        )
        self._handles[task.task_id] = handle
        try:
            handle.watchdog.start()
            thread.start()
        except Exception:
            self._handles.pop(task.task_id, None)
            handle.watchdog.cancel()
            raise

    def _run(self, handle: TaskHandle) -> None:
        task = handle.task
        request_id_token = (
            set_request_id(handle.request_id) if handle.request_id else None
        )
        try:
            if handle.cancel_event.is_set():
                result = TaskResult(
                    task_id=task.task_id,
                    request_id=handle.request_id,
                    status=TaskStatus.CANCELLED,
                    platform=task.platform,
                    error="Task cancelled by user",
                )
            else:
                result = self.execute_callback(task, handle.cancel_event)
                result.task_id = task.task_id
                result.request_id = handle.request_id or result.request_id
                if handle.cancel_event.is_set() and result.status == TaskStatus.SUCCESS:
                    result.status = TaskStatus.CANCELLED
                    result.error = "Task cancelled by user"
        except Exception as exc:
            logger.exception("Task execution failed: task_id=%s", task.task_id)
            result = TaskResult(
                task_id=task.task_id,
                request_id=handle.request_id,
                status=TaskStatus.FAILED,
                platform=task.platform,
                error=str(exc),
            )
        finally:
            try:
                if not self._finalize(handle, result, reason="task_finished"):
                    logger.warning(
                        "任务线程在看门狗强制收尾之后才返回，结果丢弃: task_id=%s, status=%s, error=%s",
                        task.task_id, result.status.value, result.error,
                    )
            finally:
                if request_id_token is not None:
                    reset_request_id(request_id_token)

    def _on_watchdog_timeout(self, handle: TaskHandle) -> None:
        """到点强制收尾，不依赖执行线程返回。"""
        if handle.finalized:
            return
        task = handle.task
        # 执行线程若还在跑：让它在下一个检查点停下，不再执行后面的动作
        handle.cancel_event.set()
        timeout_ms = task.effective_timeout_ms or task.config.resolve_timeout_ms(hard_limit=True)
        stuck_at = task.current_action or "动作循环之前（前置校验/启动平台/创建上下文）"
        requested_note = (
            f", 请求值={task.config.timeout}ms" if task.config.timeout != timeout_ms else ""
        )
        logger.warning(
            "任务超时未结束，看门狗强制终止: task_id=%s, request_id=%s, platform=%s, "
            "device_id=%s, resource=%s, 生效超时=%dms%s, 已运行=%.1fs, 卡在=%s",
            task.task_id, handle.request_id, task.platform, task.device_id,
            handle.lease.resource_key, timeout_ms, requested_note,
            time.monotonic() - (handle.deadline_monotonic - timeout_ms / 1000), stuck_at,
        )
        now = datetime.now()
        result = TaskResult(
            task_id=task.task_id,
            request_id=handle.request_id,
            status=TaskStatus.TIMEOUT,
            platform=task.platform,
            started_at=now - timedelta(milliseconds=timeout_ms),
            finished_at=now,
            duration_ms=timeout_ms,
            error=(
                f"Task timeout after {timeout_ms}ms (forced by watchdog: execution thread "
                f"did not return, stuck at {stuck_at})"
            ),
            metadata={"watchdog": True, "stuck_at": stuck_at},
        )
        if self._finalize(handle, result, reason="watchdog_timeout"):
            logger.warning(
                "看门狗已释放资源，不再等待执行线程: task_id=%s, resource=%s",
                task.task_id, handle.lease.resource_key,
            )

    def _finalize(self, handle: TaskHandle, result: TaskResult, *, reason: str) -> bool:
        """落终态、释放租约并唤醒同步等待方；重复收尾只有第一次生效。"""
        task = handle.task
        with handle.finish_lock:
            if handle.finalized:
                return False
            handle.finalized = True
            if handle.watchdog is not None:
                handle.watchdog.cancel()
            # 先释放租约再落库：落库慢或失败都不能让资源一直 busy
            self.scheduler.release_lease(handle.lease, reason)
            try:
                # 先落结果再弹句柄：execute_sync 的兜底查询依赖
                # "句柄不在 ⇒ 结果已在仓库中" 这一顺序，反过来会出现
                # 极快完成的任务被误报 "Task handle unavailable"。
                self.repository.update_status(task.task_id, result.status, result=result)
            except Exception:
                logger.exception(
                    "写入任务终态失败: task_id=%s, status=%s",
                    task.task_id, result.status.value,
                )
            finally:
                # 落库成败都要唤醒同步等待方，否则 execute_sync 永远等下去
                handle.future.set_result(result)
            with self._lock:
                self._handles.pop(task.task_id, None)
        return True

    def _log_resource_busy(self, task: Task, lease_key: str, request_id: str | None) -> None:
        """返回 409 前落日志：谁占着资源、占了多久、卡在哪，便于定位"设备一直忙"。"""
        busy_lease = self.scheduler.get_lease(lease_key)
        busy_task_id = busy_lease.task_id if busy_lease else None
        with self._lock:
            busy_handle = self._handles.get(busy_task_id) if busy_task_id else None
        busy_for = (
            (datetime.now() - busy_lease.acquired_at).total_seconds() if busy_lease else None
        )
        # 占用任务自己的看门狗还有多久到点：到点即强制释放，这里能看到还要等多久
        watchdog_in = (
            max(0.0, busy_handle.deadline_monotonic - time.monotonic()) if busy_handle else None
        )
        logger.warning(
            "资源忙，拒绝任务(409): resource=%s, busy_task_id=%s, busy_for=%s, "
            "busy_stuck_at=%s, watchdog_in=%s, rejected: request_id=%s, platform=%s, "
            "device_id=%s, actions=%s",
            lease_key, busy_task_id,
            f"{busy_for:.1f}s" if busy_for is not None else "unknown",
            busy_handle.task.current_action if busy_handle else None,
            f"{watchdog_in:.1f}s" if watchdog_in is not None else None,
            request_id, task.platform, task.device_id,
            [action.action_type for action in task.actions],
        )

    @staticmethod
    def _status_value(status: Any) -> str:
        return status.value if isinstance(status, TaskStatus) else str(status)

    @staticmethod
    def _resource_key_for_task(task: Task) -> str:
        """为任务选择资源域。

        普通用例、远程操作和宿主机命令属于不同执行域。带设备 SN 的
        ``cmd_exec`` 使用设备级命令锁，避免同一 Worker 上不同设备互相影响。
        """
        from worker.scheduling.models import resource_key

        action_types = {action.action_type for action in task.actions}
        if action_types == {"cmd_exec"}:
            if task.platform in ("android", "ios", "harmony_mobile", "harmony_pc") and task.device_id:
                return f"command:{task.platform}:{task.device_id}"
            return HOST_COMMAND_RESOURCE_KEY
        if "cmd_exec" in action_types:
            raise WorkerError(
                code="INVALID_TASK_ACTIONS",
                message="cmd_exec cannot be mixed with platform actions",
                http_status=400,
            )
        if task.platform in DESKTOP_PLATFORMS:
            # 桌面平台共享物理鼠标/键盘：task 域与 remote 域统一使用相同
            # 资源键（忽略设备 ID），保证两个域在任何情况下都互斥，
            # 避免同时驱动同一台机器的输入设备导致动作互相干扰。
            return f"platform:{task.platform}"
        if task.execution_domain == REMOTE_EXECUTION_DOMAIN:
            if task.device_id:
                return f"remote:{task.platform}:{task.device_id}"
            return f"remote:{task.platform}"
        return resource_key(task.platform, task.device_id)
