"""
Action 执行器基类。

定义所有 Action 需要实现的接口。
"""

import base64
import io
import logging
import time
from abc import ABC, abstractmethod
from contextvars import ContextVar
from typing import TYPE_CHECKING

from PIL import Image

from worker.task import Action, ActionResult, ActionStatus

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from worker.platforms.base import PlatformManager

# 当前任务里执行器最近截到的一张整屏画面（只存引用，不拷贝）。
# OCR、图像识别类动作为了找目标都会截整屏，但动作结果只在失败时带回局部图；
# Worker 在任务结束时取走它上报设备画面缩略图（见 Worker._execute_actions）。
_last_screen: ContextVar[bytes | None] = ContextVar("worker_last_screen", default=None)


def capture_screen(platform: "PlatformManager", context: object | None = None) -> bytes:
    """执行器截整屏的统一入口：截到的图同时记为当前任务最近一屏。"""
    data = platform.take_screenshot(context)
    _last_screen.set(data)
    return data


def take_last_screen() -> bytes | None:
    """取走当前任务最近一屏（取后清空）；任务里没截过图返回 None。"""
    data = _last_screen.get()
    _last_screen.set(None)
    return data


def _get_timestamp() -> int:
    """获取当前时间戳（毫秒）。

    接口返回的时间戳要求为毫秒级，所有 ActionResult.timestamp 统一使用本函数。
    """
    return int(time.time() * 1000)


def _image_to_base64(img: "Image.Image") -> str:
    """将 PIL Image 转换为 base64 字符串。"""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _region_b64(screenshot_bytes: bytes | None, has_region: bool) -> str | None:
    """当 action 使用了 region 裁剪时，将裁剪后的截图字节转为 base64；否则返回 None。"""
    if not has_region or not screenshot_bytes:
        return None
    return base64.b64encode(screenshot_bytes).decode("ascii")


def _parse_row_tolerance(row_tolerance) -> tuple[int, int]:
    """解析 row_tolerance 参数，返回 (top_px, bottom_px)。

    支持两种写法：
    - 整数：上下各扩展相同像素，如 25 → (25, 25)
    - 列表/元组 [top, bottom]：分别指定上下方向，如 [25, 0] → (25, 0)
    """
    default = 25
    if row_tolerance is None:
        return default, default
    if isinstance(row_tolerance, (list, tuple)) and len(row_tolerance) >= 2:
        return int(row_tolerance[0]), int(row_tolerance[1])
    try:
        v = int(row_tolerance)
        return v, v
    except (TypeError, ValueError):
        return default, default


class ActionExecutor(ABC):
    """
    Action 执行器抽象基类。

    所有动作执行器都需要继承此类并实现 execute 方法。
    动作执行器负责协调平台能力完成特定动作，不关心具体平台的实现细节。
    """

    # Action 名称（子类必须覆盖）
    name: str = ""

    # 是否需要有效的 context（默认需要，start_app 等不需要）
    requires_context: bool = True

    # 是否需要 OCR 客户端
    requires_ocr: bool = False

    @abstractmethod
    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        """
        执行动作。

        Args:
            platform: 平台管理器（提供基础能力）
            action: 动作参数
            context: 执行上下文（可选，某些平台可能需要）

        Returns:
            ActionResult: 动作执行结果
        """
        pass

    def _set_level(self, platform: "PlatformManager", action: Action) -> str:
        """
        设置执行层级和显示器。

        对于 Web 平台，根据 action.level 决定使用 Playwright 还是系统级操作。
        根据 action.monitor 决定截取哪个显示器（多显示器场景）。

        Args:
            platform: 平台管理器
            action: 动作参数

        Returns:
            执行层级字符串
        """
        level = action.level if hasattr(action, 'level') else "browser"
        monitor = action.monitor if hasattr(action, 'monitor') else 1

        # Web 平台：设置 level 和 monitor
        if hasattr(platform, '_current_level'):
            platform._current_level = level
            if hasattr(platform, '_current_monitor'):
                platform._current_monitor = monitor
            logger.info(f"_set_level: level='{level}', monitor={monitor}")

        # Windows/Mac 平台：只设置 monitor（没有 level 属性）
        elif hasattr(platform, '_current_monitor'):
            platform._current_monitor = monitor
            logger.info(f"_set_monitor: monitor={monitor}")

        return level

    def _apply_offset(self, x: int, y: int, offset: dict | None) -> tuple[int, int]:
        """
        应用偏移量。

        Args:
            x: 原始 X 坐标
            y: 原始 Y 坐标
            offset: 偏移量 {"x": 10, "y": 5}

        Returns:
            tuple[int, int]: 偏移后的坐标
        """
        if offset:
            x += offset.get("x", 0)
            y += offset.get("y", 0)
        return (x, y)

    def _crop_region(self, image_bytes: bytes, region: list[int]) -> bytes:
        """
        按 region [x1, y1, x2, y2] 裁剪图像。

        Args:
            image_bytes: 原始图像数据
            region: 操作区域 [x1, y1, x2, y2]

        Returns:
            bytes: 裁剪后的图像数据

        Raises:
            ValueError: region 无效
        """
        # 验证 region 格式
        if len(region) != 4:
            raise ValueError(f"Invalid region: {region}, must have exactly 4 elements [x1, y1, x2, y2]")
        if not all(isinstance(v, int) for v in region):
            raise ValueError(f"Invalid region: {region}, all values must be integers")
        if any(v < 0 for v in region):
            raise ValueError(f"Invalid region: {region}, coordinates must be non-negative")

        x1, y1, x2, y2 = region
        if x1 >= x2 or y1 >= y2:
            raise ValueError(f"Invalid region: {region}, x1 must be < x2 and y1 must be < y2")

        img = Image.open(io.BytesIO(image_bytes))
        img_width, img_height = img.size

        # 将 region 限制在图像边界内
        x1 = min(x1, img_width)
        y1 = min(y1, img_height)
        x2 = min(x2, img_width)
        y2 = min(y2, img_height)

        # PIL.crop 使用 (left, upper, right, lower) 即 (x1, y1, x2, y2)
        cropped = img.crop((x1, y1, x2, y2))
        buf = io.BytesIO()
        cropped.save(buf, format=img.format or "PNG")
        return buf.getvalue()

    def _offset_position(self, position: tuple[int, int], region: list[int]) -> tuple[int, int]:
        """
        将相对于裁剪区域的坐标转换为全局坐标。

        Args:
            position: 相对坐标 (x, y)
            region: 操作区域 [x1, y1, x2, y2]

        Returns:
            tuple[int, int]: 全局坐标 (x+x1, y+y1)
        """
        x1, y1, _, _ = region
        return (position[0] + x1, position[1] + y1)


class BaseActionExecutor(ActionExecutor):
    """
    基础 Action 执行器。

    提供一些通用的辅助方法，子类可以继承以减少重复代码。
    """

    def _check_ocr_client(self, platform: "PlatformManager") -> ActionResult | None:
        """
        检查 OCR 客户端是否可用。

        Returns:
            如果不可用返回错误 ActionResult，否则返回 None
        """
        if not platform.ocr_client:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="OCR client not available",
            )
        return None

    @staticmethod
    def _wait(action: Action, seconds: float) -> None:
        """等待并遵守 Worker 注入的动作截止时间。"""
        if action.execution_control:
            action.execution_control.wait(seconds)
        else:
            import time
            time.sleep(seconds)

    # 断言轮询间隔（秒）：ocr_assert/image_assert 显式传入 timeout 时每隔该时间复查一次
    ASSERT_POLL_INTERVAL = 1.0
    # 轮询间隔边界容差（秒）：Windows time.monotonic 用 GetTickCount64（精度 15.6ms），
    # remaining 恰好卡在间隔边界 +1e-13 级浮点残差时，若返回≈0 的等待值，
    # ExecutionControl.wait 会立即返回造成循环无等待空转（时钟冻结期内 remaining
    # 不再变化，退出条件永不触发）。残差视为窗口耗尽。
    ASSERT_POLL_EPSILON = 1e-6

    def _next_assert_poll_wait(self, action: Action) -> float | None:
        """
        断言轮询调度：返回下一轮检查前的等待秒数，返回 None 表示结束轮询。

        仅当请求显式传入 timeout 时启用轮询，timeout 即轮询窗口；
        未显式传入时保持单次截图、立即判定的断言语义。
        窗口以 Worker 注入的动作截止时间为准：剩余时间不足 1 个轮询间隔时
        停止轮询。最后一轮检查自身若超出预算越过截止时间，调度层会保留动作
        已返回的 FAILED 结果而不升级为任务级 TIMEOUT（见 Worker._execute_actions）。

        Raises:
            ActionTimedOutError: 动作截止时间已到（由调用方捕获并按断言失败返回）。
        """
        if not action.timeout_explicit or action.execution_control is None:
            return None
        remaining = action.execution_control.remaining_seconds()
        if remaining is None:
            return None
        if remaining <= self.ASSERT_POLL_INTERVAL + self.ASSERT_POLL_EPSILON:
            return None
        return min(self.ASSERT_POLL_INTERVAL, remaining - self.ASSERT_POLL_INTERVAL)

    def _get_last_ocr_info(self, platform: "PlatformManager") -> list | None:
        """
        获取最后一次 OCR 调用的 ocr_info。

        Args:
            platform: 平台管理器

        Returns:
            list | None: ocr_info 列表，如果没有则返回 None
        """
        if platform.ocr_client:
            ocr_info = platform.ocr_client.get_last_ocr_info()
            if ocr_info:
                return ocr_info
        return None

    def _get_last_failure(self, platform: "PlatformManager") -> dict | None:
        """
        获取最后一次 OCR/Image 调用的失败诊断。

        Args:
            platform: 平台管理器

        Returns:
            dict | None: 失败/未命中诊断为 None 时返回 None
        """
        if platform.ocr_client and hasattr(platform.ocr_client, "get_last_failure"):
            return platform.ocr_client.get_last_failure()
        return None

    def _find_text_position(
        self,
        platform: "PlatformManager",
        image_bytes: bytes,
        text: str,
        match_mode: str = "exact",
        index: int = 0
    ) -> tuple[int, int] | None:
        """
        在图像中查找文字位置。

        OCR 服务端自动处理匹配策略：精确匹配 → 模糊匹配。
        正则匹配通过 "reg_" 前缀标识。

        Args:
            platform: 平台管理器
            image_bytes: 图像数据
            text: 目标文字
            match_mode: 匹配模式（regex 需添加 reg_ 前缀，其他直接透传）
            index: 选择第几个匹配结果

        Returns:
            文字中心坐标 (x, y)，未找到返回 None
        """
        # 处理正则模式：添加 reg_ 前缀
        actual_text = text
        if match_mode == "regex" and not text.startswith("reg_"):
            actual_text = f"reg_{text}"
        return platform._find_text_position(image_bytes, actual_text, "exact", index)

    def _find_image_position(
        self,
        platform: "PlatformManager",
        source_bytes: bytes,
        template_base64: str,
        threshold: float = 0.9,
        index: int = 0,
        check_color: bool = True,
    ) -> tuple[int, int] | None:
        """
        在源图像中查找模板图像位置。

        Args:
            platform: 平台管理器
            source_bytes: 源图像数据
            template_base64: 模板图像 base64 编码
            threshold: 匹配阈值
            index: 选择第几个匹配结果
            check_color: 是否执行颜色校验，False 时只用灰度相似度判定

        Returns:
            匹配中心坐标 (x, y)，未找到返回 None
        """
        position = platform._find_image_position(
            source_bytes, template_base64, threshold, index, check_color=check_color
        )

        # 图像匹配失败时打一行可读摘要（与报告文案同源，不再倾倒原始响应）
        if position is None and platform.ocr_client:
            failure = self._get_last_failure(platform) or {}
            logger.warning(
                f"Image match failed: threshold={threshold}, index={index}, "
                f"color={'on' if check_color else 'off'}, "
                f"reason={failure.get('not_found_reason')}, best={failure.get('best_confidence')}, "
                f"error={failure.get('error')}"
            )

        return position

    def _find_text_with_fallback(
        self,
        platform: "PlatformManager",
        image_bytes: bytes,
        text: str,
        index: int = 0,
        match_mode: str = "exact"
    ) -> tuple[int, int] | None:
        """
        使用统一匹配策略查找文字位置。

        OCR 服务端自动处理匹配策略：精确匹配 → 模糊匹配。
        正则匹配通过 "reg_" 前缀标识。

        Args:
            platform: 平台管理器
            image_bytes: 图像数据
            text: 目标文字
            index: 选择第几个匹配结果
            match_mode: 匹配模式（regex 需添加 reg_ 前缀，其他直接透传）

        Returns:
            文字中心坐标 (x, y)，未找到返回 None
        """
        # 处理正则模式：添加 reg_ 前缀
        actual_text = text
        if match_mode == "regex" and not text.startswith("reg_"):
            actual_text = f"reg_{text}"
        # 直接透传给 OCR 服务端，服务端自动处理精确→模糊降级匹配
        position = platform._find_text_position(image_bytes, actual_text, "exact", index)

        # OCR 查找失败时打一行可读摘要（识别条数即可判断"没识别到"还是"识别了但不对"）
        if position is None and platform.ocr_client:
            failure = self._get_last_failure(platform) or {}
            logger.warning(
                f"OCR find text failed: target=\"{text}\", "
                f"reason={failure.get('not_found_reason')}, error={failure.get('error')}"
            )

        return position

    def _smart_wait_before_loop(self, timeout_ms: int) -> int:
        """
        智能等待策略：计算循环等待前的固定等待时间（向下取整）。

        如果 timeout >= 5 秒，先固定等待 timeout/2 时间（取整），然后再开始循环识别。
        这样可以减少不必要的 OCR/图像识别调用。

        Args:
            timeout_ms: 超时时间（毫秒）

        Returns:
            固定等待时间（秒，整数）
        """
        timeout_sec = timeout_ms / 1000
        if timeout_sec >= 5:
            # 向下取整：5秒→2秒，8秒→4秒，10秒→5秒
            return int(timeout_sec // 2)
        return 0

    def _smart_wait_with_check(
        self,
        timeout_ms: int,
        check_func: callable,
        check_interval: int = 3,
        pre_wait_threshold: int = 6,
        action: Action | None = None,
    ) -> tuple[bool, float]:
        """
        智能等待策略（带中间检查）：在固定等待期间定期检查目标是否出现。

        如果固定等待时间超过阈值，则在等待期间每隔一定时间检查一次。
        这样既减少了不必要的识别调用，又能提前发现目标。

        Args:
            timeout_ms: 总超时时间（毫秒）
            check_func: 检查函数，返回 True 表示目标已出现
            check_interval: 检查间隔（秒），默认 3 秒
            pre_wait_threshold: 固定等待阈值（秒），超过此值才进行中间检查，默认 6 秒

        Returns:
            tuple[bool, float]: (是否已找到目标, 已消耗的时间秒数)
        """
        import time

        pre_wait = self._smart_wait_before_loop(timeout_ms)

        # 如果固定等待时间不超过阈值，直接等待
        if pre_wait <= pre_wait_threshold:
            if pre_wait > 0:
                self._wait(action, pre_wait) if action else time.sleep(pre_wait)
            return (False, pre_wait)

        # 固定等待超过阈值，每 check_interval 秒检查一次
        elapsed = 0.0
        while elapsed < pre_wait:
            sleep_time = min(check_interval, pre_wait - elapsed)
            self._wait(action, sleep_time) if action else time.sleep(sleep_time)
            elapsed += sleep_time

            # 检查目标是否出现
            if check_func():
                return (True, elapsed)

        return (False, pre_wait)

    def _check_texts_in_ocr_result(
        self,
        platform: "PlatformManager",
        texts: list[str],
        match_mode: str = "exact",
        ocr_results: list | None = None,
    ) -> tuple[list[str], list[str]]:
        """
        在 OCR 缓存结果中批量检查多个文字是否存在（不重新调用 OCR）。

        Args:
            platform: 平台管理器
            texts: 待检查的文字列表
            match_mode: 匹配模式
            ocr_results: 直接传入的识别结果（recognize 返回值），并发任务
                共享 OCR 客户端时优先使用，避免读取"最后一次"缓存

        Returns:
            tuple[list[str], list[str]]: (found_texts, not_found_texts)
        """
        found = []
        not_found = []

        for text in texts:
            # 处理正则模式
            actual_text = text
            if match_mode == "regex" and not text.startswith("reg_"):
                actual_text = f"reg_{text}"

            # 在 OCR 结果中查找（不调用 OCR 服务）
            position = platform._find_text_position_cached(
                actual_text, match_mode, 0, ocr_results=ocr_results
            )

            if position:
                found.append(text)
            else:
                not_found.append(text)

        return (found, not_found)
