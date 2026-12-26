"""
任务模型。
"""

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from worker.constants import TASK_HARD_TIMEOUT_MS
from worker.task.action import Action

logger = logging.getLogger(__name__)


def request_fingerprint(task: "Task") -> str:
    """生成不受本地 task_id 和创建时间影响的请求指纹。

    幂等键命中时必须用该指纹比较请求是否相同：重试方通常会生成新的
    task_id，按原始 JSON（含 task_id）比较会把相同请求误判为冲突。
    """
    payload = task.to_dict()
    payload.pop("task_id", None)
    payload.pop("created_at", None)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def positive_timeout_ms(requested: Any) -> int | None:
    """把请求的总超时规整为正整数毫秒；0/负数/非数字返回 None。"""
    try:
        value = int(requested)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


@dataclass
class TaskConfig:
    """任务配置。"""

    timeout: int = TASK_HARD_TIMEOUT_MS  # 请求的总超时时间(ms)；实际生效值见 resolve_timeout_ms
    action_timeout: int = 30000     # 单个动作超时(ms)
    screenshot_on_error: bool = True
    slow_motion: int = 0            # 慢动作延迟(ms)
    retry_count: int = 0            # 失败重试次数

    # from_dict 认识的键;平台侧拼错键名时告警,不再静默回退默认值
    KNOWN_KEYS = {"timeout", "action_timeout", "screenshot_on_error", "slow_motion", "retry_count"}

    def resolve_timeout_ms(self, *, hard_limit: bool) -> int:
        """计算实际生效的任务总超时（毫秒）。

        hard_limit=True（同步任务）：请求值收敛到硬上限内，同步任务占用资源
            不会超过 TASK_HARD_TIMEOUT_MS。
        hard_limit=False（异步任务）：按请求值执行，长任务（如平台下发的耗时
            命令）不受硬上限约束。
        两种模式下 0/负数/非数字都按默认值 TASK_HARD_TIMEOUT_MS 执行。
        """
        value = positive_timeout_ms(self.timeout)
        if value is None:
            return TASK_HARD_TIMEOUT_MS
        return min(value, TASK_HARD_TIMEOUT_MS) if hard_limit else value

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskConfig":
        """从字典创建。"""
        unknown = set(data) - cls.KNOWN_KEYS
        if unknown:
            logger.warning("TaskConfig 忽略未知配置键: %s", sorted(unknown))
        requested_timeout = data.get("timeout", TASK_HARD_TIMEOUT_MS)
        if positive_timeout_ms(requested_timeout) is None:
            logger.warning(
                "任务总超时配置无效，按默认值执行: config.timeout=%s, 默认值=%dms",
                requested_timeout, TASK_HARD_TIMEOUT_MS,
            )
        return cls(
            timeout=requested_timeout,
            action_timeout=data.get("action_timeout", 30000),
            screenshot_on_error=data.get("screenshot_on_error", True),
            slow_motion=data.get("slow_motion", 0),
            retry_count=data.get("retry_count", 0),
        )


@dataclass
class Task:
    """
    任务模型。

    表示一个待执行的自动化测试任务。
    """

    task_id: str
    platform: str                          # web / android / ios / windows / mac
    actions: list[Action]
    device_id: str | None = None        # 移动设备 UDID
    user_id: str | None = None          # 用户标识
    config: TaskConfig = field(default_factory=TaskConfig)
    callback_url: str | None = None     # 回调地址
    created_at: datetime = field(default_factory=datetime.now)
    priority: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    execution_domain: str = "task"  # 普通用例或远程操作执行域

    # 运行时注入，不参与请求序列化：TaskService 提交时统一起算的任务硬截止
    # （monotonic 秒）和实际生效的总超时（毫秒），动作循环的协作式超时与
    # 看门狗共用同一个截止时间。
    deadline_monotonic: float | None = field(default=None, repr=False)
    effective_timeout_ms: int | None = field(default=None, repr=False)
    # 运行时标记：当前正在执行的动作（"action[序号] 类型"），任务卡死时据此定位卡点。
    current_action: str | None = field(default=None, repr=False)

    @classmethod
    def create(
        cls,
        platform: str,
        actions: list[dict[str, Any]],
        device_id: str | None = None,
        user_id: str | None = None,
        config: dict[str, Any] | None = None,
        callback_url: str | None = None,
        priority: int = 0,
        metadata: dict[str, Any] | None = None,
        generate_id: bool = True,
        execution_domain: str = "task",
    ) -> "Task":
        """
        创建任务。

        Args:
            platform: 目标平台
            actions: 动作列表
            device_id: 设备 ID
            user_id: 用户 ID
            config: 任务配置
            callback_url: 回调地址
            priority: 优先级
            metadata: 元数据
            generate_id: 是否生成 task_id（同步执行时不生成）
            execution_domain: 执行域，task 为普通用例，remote 为远程操作

        Returns:
            Task: 任务对象
        """
        if generate_id:
            task_id = f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{str(uuid.uuid4())[:8]}"
        else:
            task_id = ""

        action_list = [Action.from_dict(a) for a in actions]

        task_config = TaskConfig.from_dict(config) if config else TaskConfig()

        return cls(
            task_id=task_id,
            platform=platform,
            actions=action_list,
            device_id=device_id,
            user_id=user_id,
            config=task_config,
            callback_url=callback_url,
            priority=priority,
            metadata=metadata or {},
            execution_domain=execution_domain,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        """从字典创建任务。"""
        return cls(
            task_id=data.get("task_id", str(uuid.uuid4())[:8]),
            platform=data.get("platform", ""),
            actions=[Action.from_dict(a) for a in data.get("actions", [])],
            device_id=data.get("device_id"),
            user_id=data.get("user_id"),
            config=TaskConfig.from_dict(data.get("config", {})),
            callback_url=data.get("callback_url"),
            created_at=datetime.fromisoformat(data["created_at"]) if data.get("created_at") else datetime.now(),
            priority=data.get("priority", 0),
            metadata=data.get("metadata", {}),
            execution_domain=data.get("execution_domain", "task"),
        )

    def to_dict(self) -> dict[str, Any]:
        """转换为字典。"""
        return {
            "task_id": self.task_id,
            "platform": self.platform,
            "actions": [a.to_dict() for a in self.actions],
            "device_id": self.device_id,
            "user_id": self.user_id,
            "config": {
                "timeout": self.config.timeout,
                "action_timeout": self.config.action_timeout,
                "screenshot_on_error": self.config.screenshot_on_error,
                "slow_motion": self.config.slow_motion,
                "retry_count": self.config.retry_count,
            },
            "callback_url": self.callback_url,
            "created_at": self.created_at.isoformat(),
            "priority": self.priority,
            "metadata": self.metadata,
            "execution_domain": self.execution_domain,
        }
