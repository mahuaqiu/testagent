"""
任务结果模型。
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class TaskStatus(str, Enum):
    """任务状态。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class ActionStatus(str, Enum):
    """动作状态。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class ActionResult:
    """单个动作执行结果。"""

    number: int  # 动作在任务列表中的序号（第几个动作）
    action_type: str
    status: ActionStatus
    request_id: str | None = None  # request-id
    duration_ms: int = 0
    output: str | None = None
    error: str | None = None
    error_type: str | None = None  # 失败类型（8 词词汇表，见 worker/actions/failure.py）
    screenshot: str | None = None  # base64 或文件路径
    context: Any = None  # 执行后更新的 context（如 start_app 后返回新 page）
    # cmd_exec 专用字段
    exit_code: int | None = None  # 命令退出码
    stdout: str | None = None     # 标准输出
    stderr: str | None = None     # 标准错误
    # OCR 失败时的信息
    ocr_info: list[dict[str, Any]] | None = None  # OCR 识别信息列表
    diagnostic: dict[str, Any] | None = None  # 查找失败原因与匹配分数
    # 区域截图（same_row 等使用裁剪区域时，附带裁剪后的小图）
    region_screenshot: str | None = None  # base64，失败时的裁剪区域截图
    # 点击类动作时间戳
    timestamp: int | None = None  # 点击动作执行时的时间戳（毫秒级）
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ActionResult":
        """从字典创建。"""
        return cls(
            number=data.get("number", 0),
            action_type=data.get("action_type", ""),
            status=ActionStatus(data.get("status", "pending")),
            request_id=data.get("request_id"),
            duration_ms=data.get("duration_ms", 0),
            output=data.get("output"),
            error=data.get("error"),
            error_type=data.get("error_type"),
            screenshot=data.get("screenshot"),
            context=data.get("context"),
            exit_code=data.get("exit_code"),
            stdout=data.get("stdout"),
            stderr=data.get("stderr"),
            ocr_info=data.get("ocr_info"),
            diagnostic=data.get("diagnostic"),
            region_screenshot=data.get("region_screenshot"),
            timestamp=data.get("timestamp"),
            artifacts=data.get("artifacts", []),
        )

    def to_dict(self) -> dict[str, Any]:
        """转换为字典。"""
        result = {
            "number": self.number,
            "action_type": self.action_type,
            "status": self.status.value,
            "duration_ms": self.duration_ms,
        }
        if self.request_id is not None:
            result["request_id"] = self.request_id
        if self.output is not None:
            result["output"] = self.output
        if self.error is not None:
            result["error"] = self.error
        if self.error_type is not None:
            result["error_type"] = self.error_type
        if self.screenshot is not None:
            result["screenshot"] = self.screenshot
        if self.exit_code is not None:
            result["exit_code"] = self.exit_code
        if self.stdout is not None:
            result["stdout"] = self.stdout
        if self.stderr is not None:
            result["stderr"] = self.stderr
        if self.ocr_info is not None:
            result["ocr_info"] = self.ocr_info
        if self.diagnostic is not None:
            result["diagnostic"] = self.diagnostic
        if self.region_screenshot is not None:
            result["region_screenshot"] = self.region_screenshot
        if self.timestamp is not None:
            result["timestamp"] = self.timestamp
        if self.artifacts:
            result["artifacts"] = self.artifacts
        # context 不需要序列化到结果中
        return result


@dataclass
class TaskResult:
    """任务执行结果。"""

    task_id: str | None = None  # 可选，同步执行不生成 task_id
    request_id: str | None = None  # request-id
    status: TaskStatus = TaskStatus.PENDING
    platform: str = ""

    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int = 0

    actions: list[ActionResult] = field(default_factory=list)

    error: str | None = None
    error_type: str | None = None  # 首个失败动作的失败类型（见 worker/actions/failure.py）
    error_screenshot: str | None = None  # 失败截图（base64 编码）
    metadata: dict[str, Any] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def success(self) -> bool:
        """任务是否成功。"""
        return self.status == TaskStatus.SUCCESS

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskResult":
        """从字典创建。"""
        return cls(
            task_id=data.get("task_id", ""),
            request_id=data.get("request_id"),
            status=TaskStatus(data.get("status", "pending")),
            platform=data.get("platform", ""),
            started_at=datetime.fromisoformat(data["started_at"]) if data.get("started_at") else None,
            finished_at=datetime.fromisoformat(data["finished_at"]) if data.get("finished_at") else None,
            duration_ms=data.get("duration_ms", 0),
            actions=[ActionResult.from_dict(a) for a in data.get("actions", [])],
            error=data.get("error"),
            error_type=data.get("error_type"),
            error_screenshot=data.get("error_screenshot"),
            metadata=data.get("metadata", {}),
            artifacts=data.get("artifacts", []),
        )

    def to_dict(self, include_task_id: bool = True) -> dict[str, Any]:
        """转换为字典。

        Args:
            include_task_id: 是否包含 task_id 字段，默认 True
        """
        result = {
            "status": self.status.value,
            "platform": self.platform,
            "duration_ms": self.duration_ms,
            "actions": [a.to_dict() for a in self.actions],
            "metadata": self.metadata,
        }
        if self.artifacts:
            result["artifacts"] = self.artifacts

        # task_id 可选输出
        if include_task_id and self.task_id:
            result["task_id"] = self.task_id

        # request_id 可选输出
        if self.request_id is not None:
            result["request_id"] = self.request_id

        if self.started_at is not None:
            result["started_at"] = self.started_at.isoformat()
        if self.finished_at is not None:
            result["finished_at"] = self.finished_at.isoformat()
        if self.error is not None:
            result["error"] = self.error
        if self.error_type is not None:
            result["error_type"] = self.error_type
        if self.error_screenshot is not None:
            result["error_screenshot"] = self.error_screenshot

        return result
