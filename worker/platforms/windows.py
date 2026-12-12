"""
Windows 桌面平台执行引擎。

基于 pyautogui 实现，支持 OCR/图像识别定位。
支持窗口级截图（通过 title 或 class 定位窗口）。
"""

import base64
import ctypes
import io
import logging
import subprocess  # 用于 CalledProcessError 异常类型
import sys
import time
from dataclasses import dataclass
from typing import Any

from common.utils import run_cmd
from worker.screen.monitor_utils import ensure_process_dpi_awareness

# DPI 感知必须在 import pyautogui 之前声明：mouseinfo/pyautogui 导入时会抢先
# 调用系统级 SetProcessDPIAware()，之后 per-monitor v2 永远设置失败，
# 非 100% 缩放/多屏混合 DPI 的被控机上注入坐标会系统性偏移。
ensure_process_dpi_awareness()

import pyautogui  # noqa: E402  (必须在 DPI 声明之后导入)
import pyperclip  # noqa: E402

from worker.actions import ActionRegistry  # noqa: E402
from worker.actions.spec import ActionCancelledError, ActionTimedOutError  # noqa: E402
from worker.config import PlatformConfig  # noqa: E402
from worker.platforms.base import PlatformManager  # noqa: E402
from worker.platforms.keymap import parse_key_combo, to_pyautogui_win, validate_combo  # noqa: E402
from worker.platforms.pressed_key_registry import LOCAL_SERIAL, clear, record_hold  # noqa: E402
from worker.task import Action, ActionResult, ActionStatus  # noqa: E402
from worker.tools import get_tools_dir  # noqa: E402

logger = logging.getLogger(__name__)

# Windows 滚轮最小单位：120 wheel delta = 1 齿格
_WHEEL_DELTA = 120

# 设置 pyautogui 参数
# 禁用 FAILSAFE：自动化测试场景中，鼠标可能因上次操作停留在角落，
# 该机制会阻止后续操作，干扰正常执行
pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.1


@dataclass
class WindowsContext:
    """Windows 执行上下文（窗口绑定按上下文隔离）。

    窗口绑定曾保存为平台管理器的共享实例字段，remote 域与 task 域
    并发执行时会互相清掉对方的绑定导致点击错位；绑定随上下文传递后
    各执行域互不影响。
    """

    window_handle: int | None = None
    window_rect: tuple[int, int, int, int] | None = None


class WindowsPlatformManager(PlatformManager):
    """
    Windows 桌面平台管理器。

    使用 pyautogui 控制 Windows 桌面，支持 OCR/图像识别定位。
    """

    # Windows 平台特有动作
    SUPPORTED_ACTIONS: set[str] = {
        "start_app", "stop_app", "set_resolution", "set_volume", "audio_device",
        "set_dpi", "restore_dpi", "set_orientation", "restore_orientation",
        "right_click", "move", "paste", "scroll", "activate_window", "close_window",
        "start_recording", "stop_recording",
    }

    def __init__(self, config: PlatformConfig, ocr_client=None):
        super().__init__(config, ocr_client)
        self.timeout = config.timeout
        self._current_monitor: int = 1  # 当前操作的显示器：1=主屏幕，2=副屏幕
        # 窗口绑定参数（任务级别）
        self._window_handle: int | None = None  # 绑定的窗口句柄
        self._window_rect: tuple[int, int, int, int] | None = None  # 窗口矩形 (left, top, right, bottom)

    @property
    def platform(self) -> str:
        return "windows"

    # ========== 生命周期管理 ==========

    def start(self) -> None:
        """启动 Windows 平台。"""
        if self._started:
            return
        self._started = True
        logger.info("Windows platform started")

    def stop(self) -> None:
        """停止 Windows 平台。"""
        self._contexts.clear()
        self._started = False
        logger.info("Windows platform stopped")

    def is_available(self) -> bool:
        """检查平台是否可用。"""
        return self._started

    # ========== 上下文管理 ==========

    def create_context(self, device_id: str | None = None, options: dict | None = None) -> Any:
        """创建桌面上下文，解析窗口绑定参数（绑定随上下文返回，不写共享字段）。"""
        logger.info("Windows context created")

        context = WindowsContext()

        # 解析窗口绑定参数
        if options:
            window_info = options.get("window")
            if window_info:
                from worker.platforms.win_utils import find_window_handle, get_window_rect
                context.window_handle = find_window_handle(
                    title=window_info.get("title"),
                    class_name=window_info.get("class"),  # API 使用 alias "class"
                )
                if context.window_handle:
                    context.window_rect = get_window_rect(context.window_handle)
                    logger.info(
                        f"Window bound: handle={context.window_handle}, rect={context.window_rect}"
                    )
                else:
                    logger.error("Window not found, fallback to fullscreen screenshot")

        return context

    def close_context(self, context: Any, close_session: bool = False) -> None:
        """关闭桌面上下文。

        窗口绑定随上下文对象持有，无需清理共享状态；保留共享字段的
        清理仅为兼容手工构造的旧调用方式。
        """
        if not isinstance(context, WindowsContext):
            self._window_handle = None
            self._window_rect = None
        logger.info("Windows context closed")

    def _resolve_window_binding(
        self, context: Any = None
    ) -> tuple[int | None, tuple[int, int, int, int] | None]:
        """解析当前生效的窗口绑定：优先上下文，回退共享字段（兼容旧调用）。"""
        if isinstance(context, WindowsContext):
            if context.window_handle or context.window_rect:
                return context.window_handle, context.window_rect
            return None, None
        handle = getattr(context, "window_handle", None)
        rect = getattr(context, "window_rect", None)
        if handle or rect:
            return handle, rect
        return self._window_handle, self._window_rect

    # ========== 基础能力实现 ==========

    def _convert_to_global_coords(
        self, x: int, y: int, context: Any = None
    ) -> tuple[int, int]:
        """将截图相对坐标转换为全局坐标。

        窗口模式：窗口相对坐标 + 窗口位置偏移 = 全局坐标
        全屏模式：使用显示器坐标转换（convert_to_global_coords）

        Args:
            x: 截图相对 X 坐标
            y: 截图相对 Y 坐标
            context: 执行上下文（携带窗口绑定）

        Returns:
            Tuple[int, int]: 全局坐标 (global_x, global_y)
        """
        window_handle, window_rect = self._resolve_window_binding(context)
        if window_rect:
            # 窗口模式：窗口相对坐标 + 窗口左上角偏移
            global_x = x + window_rect[0]
            global_y = y + window_rect[1]
        else:
            # 全屏模式：使用显示器坐标转换
            from worker.screen.monitor_utils import convert_to_global_coords
            global_x, global_y = convert_to_global_coords(x, y, self._current_monitor)
        return global_x, global_y

    def click(self, x: int, y: int, duration: int = 0, context: Any = None) -> None:
        """点击指定坐标，支持长按。

        Args:
            x: X 坐标（窗口/截图相对坐标）
            y: Y 坐标（窗口/截图相对坐标）
            duration: 点击持续时间（毫秒），0=普通点击，>0=长按
            context: 执行上下文

        Note:
            自动将窗口/截图相对坐标转换为全局坐标。
        """
        global_x, global_y = self._convert_to_global_coords(x, y, context)

        if duration > 0:
            duration_sec = duration / 1000.0
            pyautogui.moveTo(global_x, global_y)
            pyautogui.mouseDown()
            pyautogui.mouseUp(duration=duration_sec)
            logger.info(f"Long click at ({x}, {y}) -> global ({global_x}, {global_y}) for {duration}ms")
        else:
            pyautogui.click(global_x, global_y)
            logger.info(f"Click at ({x}, {y}) -> global ({global_x}, {global_y})")

    def right_click(self, x: int, y: int, context: Any = None) -> None:
        """右键点击指定坐标。

        Note:
            自动将窗口/截图相对坐标转换为全局坐标。
        """
        global_x, global_y = self._convert_to_global_coords(x, y, context)
        pyautogui.rightClick(global_x, global_y)
        logger.info(f"Right click at ({x}, {y}) -> global ({global_x}, {global_y})")

    def double_click(self, x: int, y: int, context: Any = None) -> None:
        """双击指定坐标。

        Note:
            自动将窗口/截图相对坐标转换为全局坐标。
        """
        global_x, global_y = self._convert_to_global_coords(x, y, context)
        pyautogui.doubleClick(global_x, global_y)
        logger.debug(f"Double click at ({x}, {y}) -> global ({global_x}, {global_y})")

    def move(self, x: int, y: int, context: Any = None, monitor: int | None = None) -> None:
        """移动鼠标到指定坐标。

        Args:
            monitor: 目标显示器（None 时沿用实例当前显示器），实时指针流路径使用
        """
        if monitor is not None:
            global_x, global_y = self._convert_to_global_coords_with_monitor(x, y, monitor, context)
        else:
            global_x, global_y = self._convert_to_global_coords(x, y, context)
        pyautogui.moveTo(global_x, global_y)
        logger.debug(f"Move to ({x}, {y}) -> global ({global_x}, {global_y})")

    # ========== 实时指针流原语（浏览器 WS 逐事件调用） ==========

    def mouse_down(
        self, x: int, y: int, button: str = "left", monitor: int | None = None, context: Any = None
    ) -> None:
        """在指定坐标按下鼠标按键。

        Args:
            x, y: 截图相对坐标（与推流/meta 像素空间一致）
            button: left / right / middle
            monitor: 目标显示器（None 时沿用实例当前显示器）
        """
        global_x, global_y = self._convert_to_global_coords_with_monitor(x, y, monitor, context)
        pyautogui.moveTo(global_x, global_y)
        pyautogui.mouseDown(button=button.lower())
        logger.debug(f"Mouse down {button} at ({x}, {y}) -> global ({global_x}, {global_y})")

    def mouse_up(
        self, x: int, y: int, button: str = "left", monitor: int | None = None, context: Any = None
    ) -> None:
        """在指定坐标抬起鼠标按键。"""
        global_x, global_y = self._convert_to_global_coords_with_monitor(x, y, monitor, context)
        pyautogui.moveTo(global_x, global_y)
        pyautogui.mouseUp(button=button.lower())
        logger.debug(f"Mouse up {button} at ({x}, {y}) -> global ({global_x}, {global_y})")

    def scroll(
        self, x: int, y: int, direction: str = "down", amount: int = 3, monitor: int | None = None, context: Any = None
    ) -> None:
        """在指定坐标滚动滚轮。

        amount 的单位是齿格（notch）；Windows 的 wheel delta 规定 120=1 齿格，
        而 pyautogui 在 win32 上把 clicks 原样作为 dwData 传给 mouse_event，
        不做 WHEEL_DELTA 换算，必须在这里乘上，否则肉眼不可见。
        """
        global_x, global_y = self._convert_to_global_coords_with_monitor(x, y, monitor, context)
        clicks = max(1, int(amount)) * _WHEEL_DELTA
        pyautogui.moveTo(global_x, global_y)
        pyautogui.scroll(clicks if direction.lower() == "up" else -clicks)
        logger.debug(
            f"Scroll {direction} x{amount} at ({x}, {y}) -> global ({global_x}, {global_y}), wheel delta {clicks if direction.lower() == 'up' else -clicks}"
        )

    def _convert_to_global_coords_with_monitor(
        self, x: int, y: int, monitor: int | None, context: Any = None
    ) -> tuple[int, int]:
        """窗口绑定优先；全屏模式允许调用方显式指定显示器（避免共享实例字段的并发竞态）。"""
        window_handle, window_rect = self._resolve_window_binding(context)
        if window_rect:
            return x + window_rect[0], y + window_rect[1]
        from worker.screen.monitor_utils import convert_to_global_coords
        return convert_to_global_coords(x, y, monitor or self._current_monitor)

    def input_text(self, text: str, context: Any = None) -> None:
        """输入文本：字母和数字直接注入，其他字符使用剪贴板。"""
        if text.isascii() and text.isalnum():
            pyautogui.write(text, interval=0.01)
            return
        pyperclip.copy(text)
        self._hotkey_safely(['ctrl', 'v'])

    def swipe(self, start_x: int, start_y: int, end_x: int, end_y: int,
              duration: int = 500, steps: int | None = None, context: Any = None) -> None:
        """滑动/拖拽。

        Args:
            start_x: 起始 X 坐标
            start_y: 起始 Y 坐标
            end_x: 结束 X 坐标
            end_y: 结束 Y 坐标
            duration: 滑动持续时间（毫秒），默认 500ms
            steps: 滑动步数（pyautogui 不支持，参数忽略）
            context: 执行上下文

        Note:
            pyautogui 不支持 steps 参数，始终使用 duration 控制滑动时间。
            自动将窗口/截图相对坐标转换为全局坐标。
        """
        global_start_x, global_start_y = self._convert_to_global_coords(start_x, start_y, context)
        global_end_x, global_end_y = self._convert_to_global_coords(end_x, end_y, context)

        duration_sec = duration / 1000.0
        pyautogui.moveTo(global_start_x, global_start_y)
        pyautogui.mouseDown()
        pyautogui.moveTo(global_end_x, global_end_y, duration=duration_sec)
        pyautogui.mouseUp()
        logger.debug(f"Swipe from ({start_x}, {start_y}) to ({end_x}, {end_y}) -> global ({global_start_x}, {global_start_y}) to ({global_end_x}, {global_end_y})")

    def press(self, key: str, context: Any = None) -> None:
        """按键。统一 pyautogui 风格，支持组合键，如 "ctrl+c"。"""
        parts = parse_key_combo(key)
        validate_combo(parts)

        # Ctrl+Alt+Delete 是 Windows 安全注意序列，普通 SendInput/pyautogui
        # 注入会被 Winlogon 丢弃，必须通过系统 SendSAS 接口触发。
        if len(parts) == 3 and set(parts) == {"ctrl", "alt", "delete"}:
            self._send_secure_attention_sequence()
            return

        keys = [to_pyautogui_win(part) for part in parts]
        if len(keys) > 1:
            self._hotkey_safely(keys)
        else:
            pyautogui.press(keys[0])

    @staticmethod
    def _hotkey_safely(keys: list[str]) -> None:
        """组合键按下/释放，finally 保证已按下的键全部抬起。

        pyautogui.hotkey 内部无 try/finally（先全部 _keyDown 再倒序 _keyUp），
        中途异常会残留按下的修饰键。这里用 hotkey 同款底层原语复刻其行为
        并补 finally；不走公开 keyDown/keyUp 是为了避开 PAUSE 停顿，保持
        组合键节奏与 hotkey 一致。
        """
        platform_module = pyautogui.platformModule
        pressed: list[str] = []
        try:
            for key in keys:
                platform_module._keyDown(key)
                pressed.append(key)
        finally:
            for key in reversed(pressed):
                try:
                    platform_module._keyUp(key)
                except Exception as exc:
                    logger.warning(f"组合键释放失败: {key}, {exc}")

    def press_for_duration(self, key: str, duration_ms: int, context: Any = None) -> None:
        """保持按键按下指定时间，结束时始终释放已按下的键。

        长按全程登记（可保持按下操作落盘）：进程被 kill 时 finally 不执行，
        键会残留在被控机输入栈——worker 重启后的 sweep 用 keyUp 补发。
        """
        parts = parse_key_combo(key)
        validate_combo(parts)
        if len(parts) != 1:
            raise ValueError("长按只支持单个按键，组合键按普通组合键操作")

        native_key = to_pyautogui_win(parts[0])
        token = record_hold("local-windows", LOCAL_SERIAL, keys=[native_key])
        pressed = False
        try:
            pyautogui.keyDown(native_key)
            pressed = True
            time.sleep(duration_ms / 1000)
        finally:
            if pressed:
                try:
                    pyautogui.keyUp(native_key)
                except Exception as exc:
                    # 释放失败：异常照原行为上抛（跳过 clear），登记保留给
                    # flush/sweep 兜底补发
                    logger.warning(f"长按释放失败，保留登记待兜底释放: {native_key}, {exc}")
                    raise
                clear(token)
            else:
                clear(token)

    @staticmethod
    def _send_secure_attention_sequence() -> None:
        """触发 Windows Ctrl+Alt+Delete 安全注意序列。"""
        if not sys.platform.startswith("win"):
            raise RuntimeError("SendSAS 仅支持 Windows")

        try:
            sas = ctypes.WinDLL("sas.dll")
            send_sas = sas.SendSAS
            send_sas.argtypes = [ctypes.c_bool]
            send_sas.restype = None
            # Worker 运行在当前交互用户会话时使用 TRUE，让 Winlogon 将 SAS
            # 投递到当前用户会话。若系统策略禁止软件触发 SAS，调用会失败。
            send_sas(True)
        except (AttributeError, OSError, ctypes.ArgumentError) as exc:
            raise RuntimeError(
                "无法发送 Ctrl+Alt+Delete：请确认 Worker 运行在交互用户会话，"
                "并允许 Windows 软件触发安全注意序列"
            ) from exc

        logger.info("Sent Windows secure attention sequence (Ctrl+Alt+Delete)")

    def take_screenshot(self, context: Any = None) -> bytes:
        """获取截图，sidecar 失败时使用同一坐标基准的桌面截图。"""
        device_id = getattr(self, "_current_device", None) or "windows"
        monitor = getattr(self, "_current_monitor", 1) or 1
        window_handle, window_rect = self._resolve_window_binding(context)
        try:
            from worker.screen.windows_sidecar import get_windows_sidecar_manager

            manager = get_windows_sidecar_manager(f"windows/{device_id}/{monitor}", monitor=monitor)
            if window_handle and window_rect:
                return self._take_window_screenshot(manager, monitor, window_rect)
            screenshot = manager.get_frame_jpeg()
            if not screenshot:
                raise RuntimeError("sidecar returned an empty screenshot")
            return screenshot
        except Exception as exc:
            logger.error("Sidecar screenshot failed, fallback to desktop capture: %s", exc)
            return self._take_desktop_screenshot(monitor, window_rect)

    def _take_window_screenshot(
        self, manager: Any, monitor: int, window_rect: tuple[int, int, int, int]
    ) -> bytes:
        """获取窗口截图并校验原始帧，失败时由调用方执行窗口区域 fallback。"""
        from PIL import Image

        from worker.screen.monitor_utils import get_monitor_offset

        data = manager.get_frame_raw_with_meta()
        bgra_b64 = data.get("bgra_b64")
        width = int(data.get("width", 0))
        height = int(data.get("height", 0))
        if not bgra_b64 or width <= 0 or height <= 0:
            raise RuntimeError("sidecar raw snapshot is empty")

        bgra_bytes = base64.b64decode(bgra_b64, validate=True)
        expected_size = width * height * 4
        if len(bgra_bytes) != expected_size:
            raise RuntimeError(
                f"sidecar raw snapshot has invalid size: expected={expected_size}, actual={len(bgra_bytes)}"
            )
        image = Image.frombuffer("RGBA", (width, height), bgra_bytes, "raw", "BGRA", 0, 1)

        offset_x, offset_y = get_monitor_offset(monitor)
        left, top, right, bottom = window_rect
        crop_box = (
            max(0, left - offset_x),
            max(0, top - offset_y),
            min(width, right - offset_x),
            min(height, bottom - offset_y),
        )
        if crop_box[2] <= crop_box[0] or crop_box[3] <= crop_box[1]:
            raise RuntimeError(f"window is outside captured monitor: rect={window_rect}")

        image = image.crop(crop_box)
        if image.mode != "RGB":
            image = image.convert("RGB")
        return self._image_to_png(image)

    def _take_desktop_screenshot(
        self,
        monitor: int,
        window_rect: tuple[int, int, int, int] | None = None,
    ) -> bytes:
        """按当前窗口或显示器范围获取桌面截图，保持截图与坐标基准一致。"""
        from PIL import ImageGrab

        from worker.screen.monitor_utils import get_mapped_monitor_index

        if window_rect is None:
            _, window_rect = self._resolve_window_binding(None)
        if window_rect:
            bbox = window_rect
        else:
            _, monitor_config = get_mapped_monitor_index(monitor)
            bbox = (
                monitor_config["left"],
                monitor_config["top"],
                monitor_config["left"] + monitor_config["width"],
                monitor_config["top"] + monitor_config["height"],
            )

        left, top, right, bottom = bbox
        if right <= left or bottom <= top:
            raise RuntimeError(f"invalid desktop screenshot region: {bbox}")

        try:
            image = ImageGrab.grab(bbox=bbox, all_screens=True)
        except Exception:
            if window_rect or monitor != 1:
                raise
            logger.warning("全屏桌面区域截图失败，尝试 pyautogui 主屏截图")
            image = pyautogui.screenshot()
        return self._image_to_png(image)

    @staticmethod
    def _image_to_png(image: Any) -> bytes:
        """将桌面图像编码为 PNG，并拒绝空图像。"""
        if image.width <= 0 or image.height <= 0:
            raise RuntimeError(f"desktop screenshot is empty: size={image.size}")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        result = buffer.getvalue()
        if not result:
            raise RuntimeError("desktop screenshot encoded to empty data")
        return result

    def get_screenshot(self, context: Any) -> bytes:
        """获取当前屏幕截图（兼容旧接口）。"""
        return self.take_screenshot(context)

    # ========== 动作执行 ==========

    def execute_action(self, context: Any, action: Action) -> ActionResult:
        """执行动作。"""
        start_time = time.time()

        try:
            # 平台特有动作
            if action.action_type == "start_app":
                result = self._action_start_app(action)
            elif action.action_type == "stop_app":
                result = self._action_stop_app(action)
            elif action.action_type == "set_resolution":
                result = self._action_set_resolution(action)
            elif action.action_type == "set_dpi":
                result = self._action_set_dpi(action)
            elif action.action_type == "restore_dpi":
                result = self._action_restore_dpi(action)
            elif action.action_type == "set_orientation":
                result = self._action_set_orientation(action)
            elif action.action_type == "restore_orientation":
                result = self._action_restore_orientation(action)
            elif action.action_type == "set_volume":
                result = self._action_set_volume(action)
            elif action.action_type == "audio_device":
                result = self._action_audio_device(action)
            else:
                # 使用 ActionRegistry 执行通用动作
                executor = ActionRegistry.get(action.action_type)
                if executor:
                    result = executor.execute(self, action, context)
                else:
                    result = ActionResult(
                        number=0,
                        action_type=action.action_type,
                        status=ActionStatus.FAILED,
                        error=f"Unknown action type: {action.action_type}",
                    )

            duration_ms = int((time.time() - start_time) * 1000)
            result.duration_ms = duration_ms
            return result

        except (ActionCancelledError, ActionTimedOutError):
            # 取消和超时必须交回任务层处理（映射为 CANCELLED/TIMEOUT），
            # 吞成普通 FAILED 会把任务结果伪装成动作失败。
            raise
        except Exception as e:
            duration_ms = int((time.time() - start_time) * 1000)
            return ActionResult(
                number=0,
                action_type=action.action_type,
                status=ActionStatus.FAILED,
                duration_ms=duration_ms,
                error=str(e),
                error_type="其他",
            )

    # ========== 平台特有动作实现 ==========

    def _action_start_app(self, action: Action) -> ActionResult:
        """启动应用。"""
        app_path = action.app_path or action.value
        if not app_path:
            return ActionResult(
                number=0,
                action_type="start_app",
                status=ActionStatus.FAILED,
                error="app_path is required",
            )

        # 构建 PowerShell 脚本路径
        tools_dir = get_tools_dir()
        script_path = f"{tools_dir}/start_app.ps1"

        # 构建 PowerShell 命令
        restart_param = "$true" if action.restart else "$false"
        # 转义路径中的特殊字符（如空格）
        escaped_path = app_path.replace("'", "''")
        cmd = f"powershell -ExecutionPolicy Bypass -File \"{script_path}\" -AppPath \"{escaped_path}\" -Restart {restart_param}"

        try:
            result = run_cmd(cmd, shell=True, timeout=10)

            if result.returncode == 0:
                output_msg = result.stdout.strip() if result.stdout else f"Started: {app_path}"
                return ActionResult(
                    number=0,
                    action_type="start_app",
                    status=ActionStatus.SUCCESS,
                    output=output_msg,
                )
            else:
                error_msg = result.stderr.strip() if result.stderr else f"Script failed with exit code {result.returncode}"
                return ActionResult(
                    number=0,
                    action_type="start_app",
                    status=ActionStatus.FAILED,
                    error=error_msg,
                )

        except Exception as e:
            return ActionResult(
                number=0,
                action_type="start_app",
                status=ActionStatus.FAILED,
                error=str(e),
            )

    def _action_stop_app(self, action: Action) -> ActionResult:
        """关闭应用。"""
        app_name = action.value
        if not app_name:
            return ActionResult(
                number=0,
                action_type="stop_app",
                status=ActionStatus.FAILED,
                error="app_name is required",
            )

        try:
            run_cmd(["taskkill", "/IM", app_name, "/F"], check=True)
            return ActionResult(
                number=0,
                action_type="stop_app",
                status=ActionStatus.SUCCESS,
                output=f"Stopped: {app_name}",
            )
        except subprocess.CalledProcessError as e:
            return ActionResult(
                number=0,
                action_type="stop_app",
                status=ActionStatus.FAILED,
                error=f"Failed to stop app: {e}",
            )

    @staticmethod
    def _win_control_submodule(name: str) -> Any:
        """取 win_control 的子模块（display/audio），未安装或缺子模块时抛 ImportError。

        display/audio 不是真实的子模块文件，而是 .pyd 初始化时挂在 win_control 模块
        对象上的属性。Nuitka 打包后 .pyd 被按 win_control.win_control 加载，它注册的
        模块名随之变成 win_control.win_control.display，`from win_control.display
        import ...` 会 ModuleNotFoundError（源码运行时碰巧可用），所以只能 import
        win_control 后按属性访问。
        """
        try:
            import win_control
        except ImportError as e:
            raise ImportError(f"win-control module not installed: {e}") from e
        try:
            return getattr(win_control, name)
        except AttributeError:
            raise ImportError(f"win-control module has no '{name}' submodule") from None

    def _action_set_resolution(self, action: Action) -> ActionResult:
        """设置显示器分辨率。"""
        width = action.width
        height = action.height
        if not width or not height:
            return ActionResult(
                number=0,
                action_type="set_resolution",
                status=ActionStatus.FAILED,
                error="width and height are required",
            )

        try:
            display = self._win_control_submodule("display")
            monitor_index = action.monitor_index
            display.set_resolution(width, height, monitor_index)
            # 分辨率变化后所有显示器几何信息失效，必须刷新缓存，
            # 否则后续点击会按旧几何换算导致错位。
            from worker.screen.monitor_utils import invalidate_monitors_cache
            invalidate_monitors_cache()
            monitor_desc = f"monitor {monitor_index}" if monitor_index else "primary monitor"
            return ActionResult(
                number=0,
                action_type="set_resolution",
                status=ActionStatus.SUCCESS,
                output=f"Resolution set to {width}x{height} on {monitor_desc}",
            )
        except ImportError as e:
            # 注意：import 失败时 display 尚未绑定，ImportError 分支必须在前
            return ActionResult(
                number=0,
                action_type="set_resolution",
                status=ActionStatus.FAILED,
                error=str(e),
            )
        except display.DisplayError as e:
            return ActionResult(
                number=0,
                action_type="set_resolution",
                status=ActionStatus.FAILED,
                error=f"Failed to set resolution: {e}",
            )

    def _action_set_dpi(self, action: Action) -> ActionResult:
        """设置 DPI 缩放百分比（value 传缩放百分比，仅支持系统档位：100/125/150/175/200/225/250/300/350/400/450/500）。"""
        scale = action.value
        if scale is None:
            return ActionResult(
                number=0,
                action_type="set_dpi",
                status=ActionStatus.FAILED,
                error="value (scale percent) is required",
            )

        try:
            scale_int = int(scale)
        except (TypeError, ValueError):
            scale_int = None
        if scale_int is None or scale_int < 100 or scale_int > 500:
            return ActionResult(
                number=0,
                action_type="set_dpi",
                status=ActionStatus.FAILED,
                error="scale must be an integer between 100 and 500",
            )

        try:
            display = self._win_control_submodule("display")
            monitor_index = action.monitor_index
            display.set_dpi(scale_int, monitor_index)
            # 缩放变化后所有显示器几何信息失效，必须刷新缓存，
            # 否则后续点击会按旧几何换算导致错位。
            from worker.screen.monitor_utils import invalidate_monitors_cache
            invalidate_monitors_cache()
            monitor_desc = f"monitor {monitor_index}" if monitor_index else "primary monitor"
            return ActionResult(
                number=0,
                action_type="set_dpi",
                status=ActionStatus.SUCCESS,
                output=f"DPI scale set to {scale_int}% on {monitor_desc}",
            )
        except ImportError as e:
            return ActionResult(
                number=0,
                action_type="set_dpi",
                status=ActionStatus.FAILED,
                error=str(e),
            )
        except display.DisplayError as e:
            return ActionResult(
                number=0,
                action_type="set_dpi",
                status=ActionStatus.FAILED,
                error=f"Failed to set DPI scale: {e}",
            )

    def _action_restore_dpi(self, action: Action) -> ActionResult:
        """恢复 DPI 缩放为 100%。"""
        try:
            display = self._win_control_submodule("display")
            monitor_index = action.monitor_index
            display.restore_dpi(monitor_index)
            # 缩放变化后所有显示器几何信息失效，必须刷新缓存。
            from worker.screen.monitor_utils import invalidate_monitors_cache
            invalidate_monitors_cache()
            monitor_desc = f"monitor {monitor_index}" if monitor_index else "primary monitor"
            return ActionResult(
                number=0,
                action_type="restore_dpi",
                status=ActionStatus.SUCCESS,
                output=f"DPI scale restored to 100% on {monitor_desc}",
            )
        except ImportError as e:
            return ActionResult(
                number=0,
                action_type="restore_dpi",
                status=ActionStatus.FAILED,
                error=str(e),
            )
        except display.DisplayError as e:
            return ActionResult(
                number=0,
                action_type="restore_dpi",
                status=ActionStatus.FAILED,
                error=f"Failed to restore DPI scale: {e}",
            )

    def _action_set_orientation(self, action: Action) -> ActionResult:
        """设置显示方向（value 传角度：0/90/180/270 度）。"""
        degrees = action.value
        if degrees is None:
            return ActionResult(
                number=0,
                action_type="set_orientation",
                status=ActionStatus.FAILED,
                error="value (degrees) is required",
            )

        try:
            degrees_int = int(degrees)
        except (TypeError, ValueError):
            degrees_int = None
        if degrees_int not in (0, 90, 180, 270):
            return ActionResult(
                number=0,
                action_type="set_orientation",
                status=ActionStatus.FAILED,
                error="degrees must be one of 0, 90, 180, 270",
            )

        try:
            display = self._win_control_submodule("display")
            monitor_index = action.monitor_index
            display.set_orientation(degrees_int, monitor_index)
            # 方向变化后所有显示器几何信息失效，必须刷新缓存，
            # 否则后续点击会按旧几何换算导致错位。
            from worker.screen.monitor_utils import invalidate_monitors_cache
            invalidate_monitors_cache()
            monitor_desc = f"monitor {monitor_index}" if monitor_index else "primary monitor"
            return ActionResult(
                number=0,
                action_type="set_orientation",
                status=ActionStatus.SUCCESS,
                output=f"Orientation set to {degrees_int} degrees on {monitor_desc}",
            )
        except ImportError as e:
            return ActionResult(
                number=0,
                action_type="set_orientation",
                status=ActionStatus.FAILED,
                error=str(e),
            )
        except display.DisplayError as e:
            return ActionResult(
                number=0,
                action_type="set_orientation",
                status=ActionStatus.FAILED,
                error=f"Failed to set orientation: {e}",
            )

    def _action_restore_orientation(self, action: Action) -> ActionResult:
        """恢复显示方向为 0 度（横屏）。"""
        try:
            display = self._win_control_submodule("display")
            monitor_index = action.monitor_index
            display.restore_orientation(monitor_index)
            # 方向变化后所有显示器几何信息失效，必须刷新缓存。
            from worker.screen.monitor_utils import invalidate_monitors_cache
            invalidate_monitors_cache()
            monitor_desc = f"monitor {monitor_index}" if monitor_index else "primary monitor"
            return ActionResult(
                number=0,
                action_type="restore_orientation",
                status=ActionStatus.SUCCESS,
                output=f"Orientation restored to 0 degrees on {monitor_desc}",
            )
        except ImportError as e:
            return ActionResult(
                number=0,
                action_type="restore_orientation",
                status=ActionStatus.FAILED,
                error=str(e),
            )
        except display.DisplayError as e:
            return ActionResult(
                number=0,
                action_type="restore_orientation",
                status=ActionStatus.FAILED,
                error=f"Failed to restore orientation: {e}",
            )

    def _action_set_volume(self, action: Action) -> ActionResult:
        """设置系统音量。"""
        volume = action.value
        if volume is None:
            return ActionResult(
                number=0,
                action_type="set_volume",
                status=ActionStatus.FAILED,
                error="volume value is required",
            )

        try:
            volume_int = int(volume)
            if volume_int < 0 or volume_int > 100:
                return ActionResult(
                    number=0,
                    action_type="set_volume",
                    status=ActionStatus.FAILED,
                    error="volume must be between 0 and 100",
                )

            audio = self._win_control_submodule("audio")
            audio.set_volume(volume_int)
            return ActionResult(
                number=0,
                action_type="set_volume",
                status=ActionStatus.SUCCESS,
                output=f"Volume set to {volume_int}",
            )
        except ImportError as e:
            return ActionResult(
                number=0,
                action_type="set_volume",
                status=ActionStatus.FAILED,
                error=str(e),
            )
        except audio.AudioError as e:
            return ActionResult(
                number=0,
                action_type="set_volume",
                status=ActionStatus.FAILED,
                error=f"Failed to set volume: {e}",
            )

    def _action_audio_device(self, action: Action) -> ActionResult:
        """启用/停用音频设备。"""
        device = action.device
        state = action.state
        if not device or not state:
            return ActionResult(
                number=0,
                action_type="audio_device",
                status=ActionStatus.FAILED,
                error="device and state are required",
            )

        if state not in ("enable", "disabled"):
            return ActionResult(
                number=0,
                action_type="audio_device",
                status=ActionStatus.FAILED,
                error="state must be 'enable' or 'disabled'",
            )

        try:
            audio = self._win_control_submodule("audio")
            if state == "enable":
                audio.enable_device(device)
                output = f"Device '{device}' enabled"
            else:
                audio.disable_device(device)
                output = f"Device '{device}' disabled"

            return ActionResult(
                number=0,
                action_type="audio_device",
                status=ActionStatus.SUCCESS,
                output=output,
            )
        except ImportError as e:
            return ActionResult(
                number=0,
                action_type="audio_device",
                status=ActionStatus.FAILED,
                error=str(e),
            )
        except audio.AudioError as e:
            return ActionResult(
                number=0,
                action_type="audio_device",
                status=ActionStatus.FAILED,
                error=f"Failed to change device state: {e}",
            )
