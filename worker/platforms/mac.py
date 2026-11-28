"""
Mac 桌面平台执行引擎。

基于 pyautogui 实现，支持 OCR/图像识别定位。
"""

import io
import logging
import subprocess  # 用于 CalledProcessError 异常类型
import time
from typing import Any

import pyautogui
import pyperclip

from common.utils import run_cmd
from worker.actions import ActionRegistry
from worker.config import PlatformConfig
from worker.platforms.base import PlatformManager
from worker.platforms.keymap import parse_key_combo, to_pyautogui_mac, validate_combo
from worker.platforms.pressed_key_registry import LOCAL_SERIAL, clear, record_hold
from worker.task import Action, ActionResult, ActionStatus
from worker.tools import get_tools_dir

logger = logging.getLogger(__name__)

# 设置 pyautogui 参数
# 禁用 FAILSAFE：自动化测试场景中，鼠标可能因上次操作停留在角落，
# 该机制会阻止后续操作，干扰正常执行
pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.1


class MacPlatformManager(PlatformManager):
    """
    Mac 桌面平台管理器。

    使用 pyautogui 控制 macOS 桌面，支持 OCR/图像识别定位。
    """

    # Mac 平台特有动作（activate_window 仅 class 模式：按应用名激活）
    SUPPORTED_ACTIONS: set[str] = {"start_app", "stop_app", "activate_window"}

    def __init__(self, config: PlatformConfig, ocr_client=None):
        super().__init__(config, ocr_client)
        self.timeout = config.timeout

    @property
    def platform(self) -> str:
        return "mac"

    # ========== 生命周期管理 ==========

    def start(self) -> None:
        """启动 Mac 平台。"""
        if self._started:
            return
        self._started = True
        logger.info("Mac platform started")

    def stop(self) -> None:
        """停止 Mac 平台。"""
        self._contexts.clear()
        self._started = False
        logger.info("Mac platform stopped")

    def is_available(self) -> bool:
        """检查平台是否可用。"""
        return self._started

    # ========== 上下文管理 ==========

    def create_context(self, device_id: str | None = None, options: dict | None = None) -> Any:
        """创建桌面上下文（Mac 不需要特殊上下文）。"""
        logger.info("Mac context created (no-op)")
        return None

    def close_context(self, context: Any, close_session: bool = False) -> None:
        """关闭桌面上下文（Mac 不需要）。"""
        logger.info("Mac context closed (no-op)")

    # ========== 基础能力实现 ==========

    def click(self, x: int, y: int, duration: int = 0, context: Any = None) -> None:
        """点击指定坐标，支持长按。

        Args:
            x: X 坐标
            y: Y 坐标
            duration: 点击持续时间（毫秒），0=普通点击，>0=长按
            context: 执行上下文
        """
        if duration > 0:
            duration_sec = duration / 1000.0
            pyautogui.moveTo(x, y)
            pyautogui.mouseDown()
            pyautogui.mouseUp(duration=duration_sec)
            logger.debug(f"Long click at ({x}, {y}) for {duration}ms")
        else:
            pyautogui.click(x, y)

    def double_click(self, x: int, y: int, context: Any = None) -> None:
        """双击指定坐标。"""
        pyautogui.doubleClick(x, y)

    def move(self, x: int, y: int, context: Any = None) -> None:
        """移动鼠标到指定坐标。"""
        pyautogui.moveTo(x, y)

    def input_text(self, text: str, context: Any = None) -> None:
        """输入文本（使用剪贴板粘贴，支持特殊字符）。"""
        pyperclip.copy(text)
        self._hotkey_safely(['command', 'v'])

    def swipe(self, start_x: int, start_y: int, end_x: int, end_y: int,
              duration: int = 500, steps: int | None = None, context: Any = None) -> None:
        """滑动/拖拽。

        Args:
            start_x: 走始 X 坐标
            start_y: 起始 Y 坐标
            end_x: 结束 X 坐标
            end_y: 结束 Y 坐标
            duration: 滑动持续时间（毫秒），默认 500ms
            steps: 滑动步数（pyautogui 不支持，参数忽略）
            context: 执行上下文

        Note:
            pyautogui 不支持 steps 参数，始终使用 duration 控制滑动时间。
        """
        duration_sec = duration / 1000.0
        pyautogui.moveTo(start_x, start_y)
        pyautogui.mouseDown()
        pyautogui.moveTo(end_x, end_y, duration=duration_sec)
        pyautogui.mouseUp()

    def press(self, key: str, context: Any = None) -> None:
        """按键。统一 pyautogui 风格，支持组合键；ctrl/win 自动按 command 注入。"""
        parts = parse_key_combo(key)
        validate_combo(parts)
        keys = [to_pyautogui_mac(part) for part in parts]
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
        键会残留在本机输入栈——worker 重启后的 sweep 用 keyUp 补发。
        """
        parts = parse_key_combo(key)
        validate_combo(parts)
        if len(parts) != 1:
            raise ValueError("长按只支持单个按键，组合键按普通组合键操作")

        native_key = to_pyautogui_mac(parts[0])
        token = record_hold("local-mac", LOCAL_SERIAL, keys=[native_key])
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

    def take_screenshot(self, context: Any = None) -> bytes:
        """获取截图（使用 pyautogui）。"""
        try:
            screenshot = pyautogui.screenshot()
            buffer = io.BytesIO()
            screenshot.save(buffer, format="PNG")
            return buffer.getvalue()
        except Exception as e:
            logger.error(f"Screenshot failed: {e}")
            return b""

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

        # 构建 Shell 脚本路径
        tools_dir = get_tools_dir()
        script_path = f"{tools_dir}/start_app.sh"

        # 构建 Shell 命令
        restart_flag = "-r" if action.restart else ""
        # 转义路径中的特殊字符
        escaped_path = app_path.replace("'", "'\"'\"'")
        cmd = f"bash \"{script_path}\" -a \"{escaped_path}\" {restart_flag}"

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
            run_cmd(
                ["osascript", "-e", f'tell app "{app_name}" to quit'],
                check=True,
            )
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
