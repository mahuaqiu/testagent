"""
坐标类 Action 执行器。

包含所有基于坐标的动作：click, input, swipe, press, screenshot, wait。
"""

import base64
import logging
import time
from typing import TYPE_CHECKING

from common.utils import compress_image_to_jpeg
from worker.actions.base import BaseActionExecutor, _get_timestamp
from worker.task import Action, ActionResult, ActionStatus

if TYPE_CHECKING:
    from worker.platforms.base import PlatformManager

# pyperclip 用于剪贴板操作（PasteAction）
try:
    import pyperclip
    PYPERCLIP_AVAILABLE = True
except ImportError:
    PYPERCLIP_AVAILABLE = False

logger = logging.getLogger(__name__)


class ClickAction(BaseActionExecutor):
    """坐标点击。"""

    name = "click"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if action.x is None or action.y is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="x and y coordinates are required",
            )

        # 获取点击持续时间（毫秒）
        click_duration = action.click_duration or 0

        platform.click(action.x, action.y, duration=click_duration, context=context)

        if click_duration > 0:
            output = f"Long clicked at ({action.x}, {action.y}) for {click_duration}ms"
        else:
            output = f"Clicked at ({action.x}, {action.y})"

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=output,
            timestamp=_get_timestamp(),
        )


class RightClickAction(BaseActionExecutor):
    """右键点击。"""

    name = "right_click"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if action.x is None or action.y is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="x and y coordinates are required",
            )

        platform.right_click(action.x, action.y, context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Right clicked at ({action.x}, {action.y})",
            timestamp=_get_timestamp(),
        )


class DoubleClickAction(BaseActionExecutor):
    """坐标双击。"""

    name = "double_click"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if action.x is None or action.y is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="x and y coordinates are required",
            )

        # 应用偏移
        x, y = self._apply_offset(action.x, action.y, action.offset)

        platform.double_click(x, y, context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Double clicked at ({x}, {y})",
            timestamp=_get_timestamp(),
        )


class MoveAction(BaseActionExecutor):
    """坐标移动。"""

    name = "move"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if action.x is None or action.y is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="x and y coordinates are required",
            )

        # 应用偏移
        x, y = self._apply_offset(action.x, action.y, action.offset)

        try:
            platform.move(x, y, context)
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.SUCCESS,
                output=f"Moved to ({x}, {y})",
            )
        except NotImplementedError as e:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=str(e),
            )


class InputAction(BaseActionExecutor):
    """坐标输入。"""

    name = "input"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if action.x is None or action.y is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="x and y coordinates are required",
            )

        if action.text:
            platform.input_text_at(action.x, action.y, action.text, context)
        else:
            platform.click(action.x, action.y, duration=0, context=context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Input at ({action.x}, {action.y})",
            timestamp=_get_timestamp(),
        )


class PasteAction(BaseActionExecutor):
    """剪贴板粘贴（直接 Ctrl+V，不点击坐标）。"""

    name = "paste"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if not action.text:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="text is required for paste",
            )

        # Windows/Android 走平台 input_text：Windows 统一用剪贴板粘贴（输入法开启时
        # 按键注入会被输入法截获丢字）；Android 没有系统级 Ctrl+V，文本经 uiautomator2
        # 注入当前聚焦输入框。
        if getattr(platform, "platform", "") in ("windows", "android"):
            try:
                platform.input_text(action.text, context)
            except Exception as e:
                return ActionResult(
                    number=0,
                    action_type=self.name,
                    status=ActionStatus.FAILED,
                    error=f"文本输入失败: {e}",
                )
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.SUCCESS,
                output="已输入文本",
                timestamp=_get_timestamp(),
            )

        # 非 Windows 平台保留原剪贴板粘贴路径。
        if not PYPERCLIP_AVAILABLE:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="pyperclip not available",
            )

        # 使用剪贴板粘贴（增加异常处理）
        try:
            original_clipboard = pyperclip.paste()
        except Exception:
            original_clipboard = ""

        try:
            pyperclip.copy(action.text)
            platform.press("ctrl+v", context)
        except Exception as e:
            # 粘贴失败时返回错误
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=f"Clipboard operation failed: {e}",
            )
        finally:
            # 恢复原始剪贴板内容（恢复失败不影响主流程）
            try:
                pyperclip.copy(original_clipboard)
            except Exception:
                pass

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Pasted at ({action.x}, {action.y})",
            timestamp=_get_timestamp(),
        )


class DragAction(BaseActionExecutor):
    """拖拽（与 swipe 功能相同，语义化命名）。"""

    name = "drag"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if action.x is None or action.y is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="Start coordinates are required",
            )

        end_x = action.end_x if action.end_x is not None else action.x
        end_y = action.end_y if action.end_y is not None else action.y
        duration = action.duration or 500  # 默认 500ms
        steps = action.steps  # 默认由平台决定

        platform.drag(action.x, action.y, end_x, end_y, duration=duration, steps=steps, context=context)

        if steps is not None:
            output = f"Dragged from ({action.x}, {action.y}) to ({end_x}, {end_y}) with steps={steps}"
        else:
            output = f"Dragged from ({action.x}, {action.y}) to ({end_x}, {end_y}) in {duration}ms"

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=output,
        )


class SwipeAction(BaseActionExecutor):
    """滑动/拖拽。"""

    name = "swipe"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if action.x is None or action.y is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="Start coordinates are required",
            )

        end_x = action.end_x if action.end_x is not None else action.x
        end_y = action.end_y if action.end_y is not None else action.y
        duration = action.duration or 500  # 默认 500ms
        steps = action.steps  # 默认由平台决定

        platform.swipe(action.x, action.y, end_x, end_y, duration=duration, steps=steps, context=context)

        if steps is not None:
            output = f"Swiped from ({action.x}, {action.y}) to ({end_x}, {end_y}) with steps={steps}"
        else:
            output = f"Swiped from ({action.x}, {action.y}) to ({end_x}, {end_y}) in {duration}ms"

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=output,
        )


class ScrollAction(BaseActionExecutor):
    """滚轮滚动（Windows / Web / 鸿蒙 PC）。

    value 复用为滚动齿格数（notch）：正数向下滚、负数向上滚，默认 3 齿。
    Windows 1 齿 = 120 wheel delta，鸿蒙 1 齿 = 一条 uinput ±500 注入，
    Web 1 齿 ≈ 120px。
    """

    name = "scroll"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        if action.x is None or action.y is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="Coordinates are required",
            )

        ticks = int(action.value) if action.value is not None else 3
        amount = max(1, abs(ticks))
        direction = "down" if ticks >= 0 else "up"

        platform.scroll(action.x, action.y, direction=direction, amount=amount, context=context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Scrolled {direction} x{amount} at ({action.x}, {action.y})",
        )


class PressAction(BaseActionExecutor):
    """按键。"""

    name = "press"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 延迟导入避免模块循环：worker.platforms 包初始化会导入依赖 worker.actions 的平台模块
        from worker.platforms.keymap import parse_press_value

        keys = parse_press_value(action.value)
        if keys is None:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="press 的 value 必须是按键名字符串或非空按键名数组",
            )

        click_duration = max(0, action.click_duration or 0)
        is_sequence = len(keys) > 1
        long_press = not is_sequence and click_duration > 0 and "+" not in keys[0]
        if is_sequence and click_duration > 0:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=(
                    "press 按键列表不支持长按：click_duration 仅对单个按键生效"
                    "（单个按键可写成字符串或单元素列表）"
                ),
            )
        if is_sequence:
            # 列表按键由平台决定注入方式：鸿蒙合并为一条 uinput 批量命令，
            # 其余平台默认逐键执行（行为不变）
            platform.press_sequence(keys, context=context)
        elif long_press:
            # 单元素列表与字符串等价，都按单个按键长按
            platform.press_for_duration(keys[0], click_duration, context)
        else:
            platform.press(keys[0], context)

        if is_sequence:
            output = f"Processed press sequence: {', '.join(keys)}"
        elif long_press:
            output = f"Long pressed: {keys[0]} for {click_duration}ms"
        else:
            output = f"Pressed: {keys[0]}"

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=output,
        )


class ScreenshotAction(BaseActionExecutor):
    """截图。"""

    name = "screenshot"

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 设置 monitor 参数（Windows 平台专用）
        if hasattr(platform, "_current_monitor"):
            platform._current_monitor = action.monitor if action.monitor is not None else 1


        screenshot = platform.take_screenshot(context)
        # 压缩为 JPEG q=80，减少传输体积（返回给调用方查看）
        compressed = compress_image_to_jpeg(screenshot, quality=80)
        screenshot_base64 = base64.b64encode(compressed).decode("utf-8")

        name = action.value or "screenshot"

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=name,
            screenshot=screenshot_base64,
        )


class WaitAction(BaseActionExecutor):
    """固定等待。"""

    name = "wait"
    requires_context = False

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # time 参数（秒）优先，其次是 wait（毫秒），最后是 value
        control = action.execution_control
        if action.time is not None:
            wait_time_sec = action.time
            if control:
                control.wait(wait_time_sec)
            else:
                time.sleep(wait_time_sec)
            wait_time_ms = wait_time_sec * 1000
        else:
            wait_time_ms = action.wait or int(action.value or 1000)
            if control:
                control.wait(wait_time_ms / 1000.0)
            else:
                time.sleep(wait_time_ms / 1000.0)
            wait_time_sec = wait_time_ms / 1000

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Waited {wait_time_sec}s",
        )

