"""
鸿蒙平台执行引擎。

用例动作统一走 HDC（uinput/uitest），官方 HOScrcpy Java 会话只服务
远程调试页：H.264 推流与远程实时输入，不再参与用例动作执行。
"""

import io
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any

from common.utils import compress_image_to_jpeg
from worker.actions import ActionRegistry
from worker.config import PlatformConfig
from worker.platforms import pressed_key_registry
from worker.platforms.base import PlatformManager
from worker.platforms.harmony_hdc import (
    DeviceNotFoundError,
    HarmonyError,
    HarmonyHdcWrapper,
    _find_hdc_path,
    list_devices,
)
from worker.platforms.harmony_hdc_process import stop_owned_hdc_processes
from worker.platforms.harmony_keycodes import (
    HARMONY_KEY_MAP,
    HARMONY_MODIFIER_KEY_MAP,
    resolve_harmony_key,
)
from worker.platforms.harmony_official import (
    HarmonyOfficialSession,
    HarmonyOfficialSessionManager,
)
from worker.task import Action, ActionResult, ActionStatus

logger = logging.getLogger(__name__)


class HarmonyPlatformManager(PlatformManager):
    """
    鸿蒙平台管理器。

    用例动作全部通过 HDC 注入；官方 Java 会话仅作为远程调试页的
    H.264 推流/实时输入通道，由 WS 层按连接获取租约。
    """

    # 鸿蒙没有 sidecar，因此录屏、实时窗口流和宿主机命令不加入白名单。
    MOBILE_ACTIONS: set[str] = {
        "click", "double_click", "move", "swipe", "drag", "input", "press", "screenshot", "wait",
        "start_app", "stop_app", "unlock_screen",
        "ocr_click", "ocr_input", "ocr_wait", "ocr_assert", "ocr_get_text",
        "ocr_move", "ocr_double_click", "ocr_exist", "ocr_get_position",
        "image_click", "image_wait", "image_assert", "image_double_click",
        "image_move", "image_exist", "image_get_position", "image_click_near_text",
        "ocr_click_same_row_text", "ocr_click_same_row_image",
        "ocr_check_same_row_text", "ocr_check_same_row_image",
    }
    PC_ACTIONS: set[str] = {
        "click", "double_click", "right_click", "move", "swipe", "drag", "scroll", "input", "press", "screenshot", "wait",
        "start_app", "stop_app", "unlock_screen", "activate_window",
        "ocr_click", "ocr_input", "ocr_wait", "ocr_assert", "ocr_get_text", "ocr_move", "ocr_double_click",
        "ocr_exist", "ocr_get_position", "image_click", "image_wait", "image_assert",
        "image_move", "image_double_click", "image_exist", "image_get_position", "image_click_near_text",
        "ocr_click_same_row_text", "ocr_click_same_row_image",
        "ocr_check_same_row_text", "ocr_check_same_row_image",
    }

    KEY_MAP = HARMONY_KEY_MAP
    HARMONY_SCREENSHOT_JPEG_QUALITY = 80

    def __init__(
        self,
        config: PlatformConfig,
        ocr_client=None,
        unlock_config=None,
        device_type: str = "harmony_mobile",
        official_config: dict[str, Any] | None = None,
    ):
        """
        初始化鸿蒙平台管理器。

        Args:
            config: 平台配置
            ocr_client: OCR 客户端
            unlock_config: 解锁密码配置（可选）
        """
        super().__init__(config, ocr_client)
        self._device_clients: dict[str, HarmonyHdcWrapper] = {}
        self._hdc_path: str | None = None
        self._current_device: str | None = None
        self._unlock_config = unlock_config or {}  # 解锁密码配置
        self._device_type = device_type
        self._official_sessions = HarmonyOfficialSessionManager(
            device_type,
            official_config,
        )
        self._official_sessions.set_device_lock_checker(self._is_device_locked_for_official)
        # 任务执行中的设备标记：官方会话的自动触摸唤醒（wake_stream）在此期间
        # 降级为仅请求 IDR，避免 uinput 滑动干扰自动化手势。
        self._task_busy_devices: set[str] = set()
        self._task_busy_lock = threading.Lock()
        self._official_sessions.set_wake_poke_gate(self._is_device_task_busy)
        # 冷启动兜底清理同样受任务忙门控：kill -9 设备端 uitest 守护进程会
        # 打断正在跑的用例（HDC uiInput 自动化），任务忙时跳过进程清理。
        self._official_sessions.set_device_cleanup_gate(self._is_device_task_busy)

    @property
    def platform(self) -> str:
        """平台名称。"""
        return self._device_type

    @property
    def hdc_path(self) -> str | None:
        """当前平台使用的 HDC 工具路径。"""
        return self._hdc_path

    def get_supported_actions(self) -> set[str]:
        """返回当前鸿蒙设备形态真实支持的动作。"""
        if self._device_type == "harmony_mobile":
            return set(self.MOBILE_ACTIONS)
        return set(self.PC_ACTIONS)

    def start(self) -> None:
        """
        启动鸿蒙平台。

        检查 HDC 工具是否可用。
        """
        if self._started:
            return

        # 查找 HDC 工具路径
        self._hdc_path = _find_hdc_path(None)

        if self._hdc_path is None:
            logger.warning("HDC 工具未找到，鸿蒙平台可能不可用")
        else:
            logger.info(f"HDC 工具已就绪: {self._hdc_path}")
        self._official_sessions.set_hdc_path(self._hdc_path)

        self._started = True
        logger.info("Harmony platform started")

    def stop(self) -> None:
        """
        停止鸿蒙平台。

        清理所有设备连接。
        """
        self._official_sessions.stop_all()
        # 兜底释放登记的按下键：必须在回收 hdc 进程之前执行（释放命令
        # 依赖存活的 hdc server）。stop_all 内部各会话 stop 已 flush 过
        # 一次，这里覆盖会话生命周期之外登记的残留。
        try:
            pressed_key_registry.flush_all()
        except Exception as exc:
            logger.warning(f"平台停止前兜底释放按键失败: {exc}")
        self._device_clients.clear()
        self._current_device = None
        stop_owned_hdc_processes()
        self._started = False
        logger.info("Harmony platform stopped")

    def is_available(self) -> bool:
        """
        检查平台是否可用。

        Returns:
            bool: 平台是否可用（HDC 工具存在）
        """
        return self._started and self._hdc_path is not None

    # ========== 设备服务管理 ==========

    def ensure_device_service(self, udid: str) -> tuple[str, str]:
        """
        确保设备服务可用（由 DeviceMonitor 调用）。

        Args:
            udid: 设备 UDID（序列号）

        Returns:
            tuple[str, str]: (status, message) - status 为 "online" 或 "faulty"
        """
        try:
            # 尝试获取或创建设备客户端
            client = self._device_clients.get(udid)

            if client:
                # 检查现有连接是否有效
                if client.is_online():
                    return ("online", "OK")
                else:
                    # 连接失效，移除旧的客户端；重建前设备可能已恢复可达，
                    # 先兜底释放登记的按下键（成功即清除登记）
                    pressed_key_registry.flush_serial(udid)
                    self._official_sessions.stop_session(udid)
                    del self._device_clients[udid]

            # 创建新的客户端
            client = HarmonyHdcWrapper(udid, self._hdc_path)
            self._device_clients[udid] = client

            logger.info(f"Harmony device service ready: {udid}")
            return ("online", "OK")

        except DeviceNotFoundError as e:
            logger.error(f"设备未找到: {udid}, {e}")
            return ("faulty", str(e))
        except HarmonyError as e:
            logger.error(f"设备服务初始化失败: {udid}, {e}")
            return ("faulty", str(e))
        except Exception as e:
            logger.error(f"Failed to ensure device service: {udid}, {e}")
            return ("faulty", str(e))

    @staticmethod
    def _is_locked_client(client: HarmonyHdcWrapper) -> bool:
        """查询客户端锁屏状态；查询失败时按锁屏处理。"""
        try:
            return bool(client.is_locked())
        except Exception:
            return True

    def _is_device_locked_for_official(self, udid: str) -> bool:
        """供官方会话管理器判断设备是否可启动屏幕采集。"""
        client = self._device_clients.get(udid)
        return self._is_locked_client(client) if client is not None else False

    def mark_device_busy(self, udid: str, busy: bool) -> None:
        """标记/清除设备任务执行状态（任务期间自动触摸唤醒降级为仅请求 IDR）。"""
        with self._task_busy_lock:
            if busy:
                self._task_busy_devices.add(udid)
            else:
                self._task_busy_devices.discard(udid)

    def _is_device_task_busy(self, udid: str) -> bool:
        with self._task_busy_lock:
            return udid in self._task_busy_devices

    def mark_device_faulty(self, udid: str) -> None:
        """
        标记设备为异常。

        Args:
            udid: 设备 UDID（序列号）
        """
        # 删除客户端前尽力释放登记的按下键；设备已不可达时 hold 登记
        # 保留，由设备恢复在线后的 ensure_device_service 重建分支或启动
        # sweep 补发。
        try:
            pressed_key_registry.flush_serial(udid)
        except Exception as exc:
            logger.warning(f"设备标记异常前兜底释放按键失败: {udid}, {exc}")
        if udid in self._device_clients:
            del self._device_clients[udid]
        self._official_sessions.stop_session(udid)
        if self._current_device == udid:
            self._current_device = None
        logger.info(f"Harmony device marked faulty: {udid}")

    def get_online_devices(self) -> list[str]:
        """
        获取在线设备列表。

        Returns:
            list[str]: 在线设备 UDID（序列号）列表
        """
        if not self._hdc_path:
            logger.warning("HDC 工具未找到，无法列出设备")
            return []

        try:
            devices = list_devices(self._hdc_path)
            logger.debug(f"在线鸿蒙设备: {devices}")
            return devices
        except Exception as e:
            logger.error(f"获取在线设备列表失败: {e}")
            return []

    # ========== 执行上下文管理 ==========

    def create_context(self, device_id: str | None = None, options: dict | None = None) -> Any:
        """
        创建执行上下文。

        Args:
            device_id: 设备 ID（序列号，鸿蒙平台必填）
            options: 其他选项（可选）

        Returns:
            HarmonyHdcWrapper: HDC wrapper 实例

        Raises:
            ValueError: 未提供 device_id
            DeviceNotFoundError: 创建新客户端时设备未在线
        """
        if not device_id:
            raise ValueError("鸿蒙平台必须提供 device_id")

        # 已有客户端直接复用，不再做在线探测：任务链路进入本方法前必经
        # ensure_device_service 确认在线（其内部已执行 hdc list targets）。
        # 客户端若在此后失效，第一条 HDC 命令自然报错，任务按失败收尾。
        client = self._device_clients.get(device_id)

        if client:
            logger.debug(f"使用已有的设备客户端: {device_id}")
            self._current_device = device_id
            return client

        # 创建新的客户端
        try:
            client = HarmonyHdcWrapper(device_id, self._hdc_path)
            self._device_clients[device_id] = client
            self._current_device = device_id
            logger.info(f"创建新的设备客户端: {device_id}")
            return client
        except HarmonyError as e:
            logger.error(f"创建设备客户端失败: {device_id}, {e}")
            raise

    def close_context(self, context: Any, close_session: bool = False) -> None:
        """
        关闭执行上下文。

        Args:
            context: 执行上下文（HarmonyHdcWrapper）
            close_session: 是否关闭整个会话（True=移除客户端，False=保持客户端）
        """
        if not isinstance(context, HarmonyHdcWrapper):
            logger.warning(f"无效的上下文类型: {type(context)}")
            return

        if close_session:
            # 移除客户端：先兜底释放登记的按下键（客户端删除后释放命令
            # 仍可走 registry 独立下发，但此时设备上下文已脱离平台管理）。
            serial = context.serial
            try:
                pressed_key_registry.flush_serial(serial)
            except Exception as exc:
                logger.warning(f"关闭设备会话前兜底释放按键失败: {serial}, {exc}")
            if serial in self._device_clients:
                del self._device_clients[serial]
                if self._current_device == serial:
                    self._current_device = None
                logger.info(f"关闭设备会话: {serial}")
            self._official_sessions.stop_session(serial)
        else:
            # HDC 客户端可复用；任务动作不占用官方会话租约，
            # 官方 Java 会话由远程调试 WS 和 H.264 推流按连接持有。
            logger.debug(f"保持设备客户端用于复用: {context.serial}")

    # ========== 基础操作方法 ==========

    def get_screenshot(self, context: Any) -> bytes:
        """
        通过 HDC 获取实时截图。

        截图、OCR 和失败附件不复用官方 H.264 会话的解码缓存。官方会话
        只负责 H.264 WebSocket 推流和输入控制，避免旁路解码失败或旧帧
        影响正在进行的推流。

        Args:
            context: 执行上下文（HarmonyHdcWrapper）

        Returns:
            bytes: 截图数据（JPEG 格式）
        """
        return self._get_hdc_screenshot(context)

    def _get_hdc_screenshot(self, client: HarmonyHdcWrapper) -> bytes:
        with tempfile.NamedTemporaryFile(suffix=".jpeg", delete=False) as f:
            temp_path = f.name
        try:
            if not client.screenshot(temp_path):
                raise HarmonyError("HDC 截图失败")
            with open(temp_path, "rb") as f:
                data = f.read()
            if not data:
                raise HarmonyError("HDC 截图为空")
            try:
                from PIL import Image

                with Image.open(io.BytesIO(data)) as image:
                    image.verify()
            except Exception as exc:
                raise HarmonyError(f"HDC 截图格式无效: {exc}") from exc
            # HDC snapshot_display 的原始 JPEG 质量由设备决定，统一压到与 Windows
            # sidecar 截图相同的质量，避免官方链路与回退链路输出差异过大。
            return compress_image_to_jpeg(data, quality=self.HARMONY_SCREENSHOT_JPEG_QUALITY)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def take_screenshot(self, context=None) -> bytes:
        """
        基类方法别名。

        Args:
            context: 执行上下文（可选）

        Returns:
            bytes: 截图数据
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        return self.get_screenshot(client)

    def peek_official_session(self, udid: str) -> HarmonyOfficialSession | None:
        """只读获取已存在的官方会话，不触发启动（实时注入路径用）。"""
        return self._official_sessions.get(udid)

    def acquire_official_session(
        self,
        udid: str,
        owner: str,
        cancel_event: threading.Event | None = None,
    ) -> HarmonyOfficialSession | None:
        """获取一份带生命周期租约的官方会话。

        ``cancel_event`` 透传给会话管理器做协作式取消，供 H.264 订阅在
        预算耗尽或客户端断开后放弃仍在进行的冷启动。
        """
        return self._official_sessions.acquire(
            udid,
            owner,
            cancel_event=cancel_event,
        )

    def is_device_locked(self, udid: str) -> bool:
        """查询设备锁屏状态，供实时 H.264 链路等待解锁使用。"""
        return self._official_sessions.is_device_locked(udid)

    def release_official_session(self, udid: str, owner: str) -> None:
        """释放一份官方会话租约。"""
        self._official_sessions.release(udid, owner)

    def stop_official_session_if_idle(
        self,
        udid: str,
        wait_idle_seconds: float = 0.0,
    ) -> dict:
        """平台调试页显式断开：立即停止无租约的官方会话。

        仍有任务租约时不强制停止，返回 stopped=False 交给空闲保活兜底。
        """
        return self._official_sessions.stop_session_if_idle(
            udid,
            wait_idle_seconds=wait_idle_seconds,
        )

    def stop_official_sessions(self) -> None:
        """升级或退出前立即停止本平台的 Java Bridge。"""
        self._official_sessions.stop_all()

    def _execute_hdc_action(
        self,
        client: Any,
        hdc_fn: Callable[[Any], bool],
        hdc_error: str,
    ) -> None:
        """执行 HDC 注入动作；注入失败抛 HarmonyError。

        用例动作统一走 HDC：官方会话只服务远程调试页（H.264 推流/实时
        输入），不参与任务动作，避免冷启动和会话锁拖慢用例执行。
        """
        if not hdc_fn(client):
            raise HarmonyError(hdc_error)

    def click(self, x: int, y: int, duration: int = 0, context=None) -> None:
        """
        点击屏幕坐标。

        Args:
            x: X 坐标
            y: Y 坐标
            duration: 按压时长（毫秒，0 表示单击）
            context: 执行上下文（可选）
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        self._execute_hdc_action(
            client,
            lambda c: c.long_tap(x, y, duration) if duration > 0 else c.tap(x, y),
            f"HDC 点击失败: ({x}, {y})",
        )

    def double_click(self, x: int, y: int, context=None) -> None:
        """执行双击。"""
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        self._execute_hdc_action(
            client,
            lambda c: c.double_tap(x, y),
            f"HDC 双击失败: ({x}, {y})",
        )

    def right_click(self, x: int, y: int, context=None) -> None:
        """鸿蒙右键：uitest 无鼠标右键命令，但长按（longClick）会触发
        上下文菜单，真机实测等价于右键，故用 long_tap 映射。"""
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        self._execute_hdc_action(
            client,
            lambda c: c.long_tap(x, y),
            f"HDC 右键（长按）失败: ({x}, {y})",
        )

    def swipe(self, start_x: int, start_y: int, end_x: int, end_y: int, duration: int = 500, steps: int | None = None, context=None) -> None:
        """
        滑动操作。

        Args:
            start_x: 起点 X 坐标
            start_y: 起点 Y 坐标
            end_x: 终点 X 坐标
            end_y: 终点 Y 坐标
            duration: 滑动时长（毫秒）
            steps: 步数（未使用）
            context: 执行上下文（可选）
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")

        def _hdc_swipe(c: Any) -> bool:
            distance = abs(end_x - start_x) + abs(end_y - start_y)
            speed = int(distance * 1000 / duration) if duration > 0 else 1000
            speed = max(200, min(speed, 40000))
            return c.swipe(start_x, start_y, end_x, end_y, speed)

        self._execute_hdc_action(
            client,
            _hdc_swipe,
            "HDC 滑动失败",
        )

    def drag(self, start_x: int, start_y: int, end_x: int, end_y: int, duration: int = 500, steps: int | None = None, context=None) -> None:
        """拖拽：从起点按下拖到终点再抬起。移动端与滑动等价，直接复用 swipe。"""
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        if self._device_type != "harmony_pc":
            self.swipe(start_x, start_y, end_x, end_y, duration, steps, client)
            return

        def _hdc_drag(c: Any) -> bool:
            distance = abs(end_x - start_x) + abs(end_y - start_y)
            speed = int(distance * 1000 / duration) if duration > 0 else 1000
            speed = max(200, min(speed, 40000))
            return c.swipe(start_x, start_y, end_x, end_y, speed)

        self._execute_hdc_action(
            client,
            _hdc_drag,
            "HDC 拖拽失败",
        )

    def move(self, x: int, y: int, context=None) -> None:
        """
        通过 HDC uinput 移动鼠标。

        Args:
            x: X 坐标
            y: Y 坐标
            context: 执行上下文（可选）
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        self._execute_hdc_action(
            client,
            lambda c: c.move_mouse(x, y),
            f"HDC 鼠标移动失败: ({x}, {y})",
        )

    def wheel(self, udid: str, direction: str, x: int, y: int) -> None:
        """按 udid 注入滚轮（hdc shell uinput 路径）。

        供实时指针分发器调用：官方 SDK 滚轮在部分鸿蒙 PC 设备上无效，
        统一走 uinput（官方 demo 兜底分支做法），且不依赖官方会话就绪。
        """
        client = self._device_clients.get(udid)
        if client is None:
            client = HarmonyHdcWrapper(udid, self._hdc_path)
            self._device_clients[udid] = client
        if not client.wheel(direction, x, y):
            raise HarmonyError(f"uinput 滚轮注入失败: {direction} ({x}, {y})")

    def scroll(self, x: int, y: int, direction: str = "down", amount: int = 3, context=None) -> None:
        """鸿蒙 PC 滚轮滚动（scroll action 通道）。

        与实时指针的 wheel() 一致走 uinput：官方 SDK 滚轮在部分鸿蒙 PC
        设备上无效。amount 为齿格数，uinput 单次数值固定 ±500（大值会被
        设备静默忽略），按齿数逐条注入。
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        if self._device_type != "harmony_pc":
            raise HarmonyError("鸿蒙移动端不支持滚轮滚动")

        def _hdc_scroll(c: Any) -> bool:
            for index in range(max(1, int(amount))):
                if index:
                    time.sleep(0.05)
                if not c.wheel(direction, x, y):
                    return False
            return True

        # 官方 SDK 滚轮无效机型问题，直接走 HDC uinput。
        self._execute_hdc_action(client, _hdc_scroll, "HDC 滚轮注入失败")

    def input_text(self, text: str, context=None) -> None:
        """
        输入文本。

        注意：需要先点击输入框获取焦点。

        Args:
            text: 要输入的文本
            context: 执行上下文（可选）
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        if not client.input_text(text):
            raise HarmonyError("HDC 文本输入失败")

    def input_text_at(self, x: int, y: int, text: str, context=None) -> None:
        """文本输入。

        坐标 (0, 0) 作为哨兵：前端远程输入固定发送 (0, 0)+text，表示
        "输入到当前聚焦框"，此时直接走 uitest uiInput text（焦点注入）。
        有真实坐标时与 Windows 平台行为一致：先点击聚焦，等待 0.3s 后
        再走 uitest uiInput text 往聚焦框注入；不用 inputText <x> <y>
        单步坐标注入（会把焦点重定向到坐标点，非输入框位置丢文本）。
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        # 无有效坐标（哨兵 0,0）：输入到当前聚焦框
        if x <= 0 and y <= 0:
            if not client.input_text(text):
                raise HarmonyError("HDC 文本输入失败（聚焦框）")
            return
        self.click(x, y, context=client)
        time.sleep(0.3)
        if not client.input_text(text):
            raise HarmonyError(f"HDC 文本输入失败: ({x}, {y})")

    def press(self, key: str, context=None) -> None:
        """
        按键操作，支持组合键（如 "ctrl+c"、"Control+Alt+F4"）。

        键盘注入与官方 HOScrcpy DEMO 对齐：统一走 uinput -K 通道；
        组合键在一条命令内按 "修饰键按下 -> 功能键按下并释放 ->
        修饰键反序释放" 注入。

        Args:
            key: 按键名称或组合键（"+" 分隔），也兼容数字原始键码
            context: 执行上下文（可选）

        Raises:
            ValueError: 不支持的按键或组合键中混有非修饰键
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        if not key or not key.strip():
            raise ValueError("Key is required")

        parts = [part.strip() for part in key.split("+") if part.strip()]
        if not parts:
            raise ValueError(f"Unsupported key '{key}'")

        # 组合键语义与 Windows/mac 一致：除最后一个键外都必须是修饰键。
        modifier_codes: list[int] = []
        for part in parts[:-1]:
            resolved = resolve_harmony_key(part)
            if resolved is None or resolved[0] not in HARMONY_MODIFIER_KEY_MAP:
                modifiers = ", ".join(sorted(HARMONY_MODIFIER_KEY_MAP))
                raise ValueError(
                    f"组合键 '{key}' 中的 '{part}' 不是修饰键。支持: {modifiers}"
                )
            modifier_codes.append(resolved[1])

        last_part = parts[-1]
        resolved = resolve_harmony_key(last_part)
        if resolved is not None:
            key_code = resolved[1]
        elif last_part.isdigit():
            # 纯数字按原始键码直传，保持既有行为
            key_code = int(last_part)
        else:
            supported = ", ".join(
                sorted(set(HARMONY_KEY_MAP) | set(HARMONY_MODIFIER_KEY_MAP))
            )
            raise ValueError(f"Unsupported key '{key}'. Supported: {supported}")

        if modifier_codes:
            ok = client.tap_key_combination(key_code, modifier_codes)
        else:
            ok = client.tap_key(key_code)
        if not ok:
            raise HarmonyError(f"HDC 按键失败: {key}")

    # press 序列批量注入的键间隔（毫秒）：-i 事件间隔，对齐远程前端逐键节奏
    KEY_SEQUENCE_INTERVAL_MS = 100

    def press_for_duration(self, key: str, duration_ms: int, context=None) -> None:
        """长按按键：官方 uinput -K -r 一次性完成"按下-保持-释放"。

        命令在设备端原子完成整个长按闭环，Worker 不再 key_down + sleep +
        key_up；即使 Worker 中途退出，设备侧也会完整执行并释放按键。
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        if not key or not key.strip():
            raise ValueError("Key is required")
        if duration_ms <= 0:
            raise ValueError(f"长按时长必须大于 0: {duration_ms}")

        if "+" in key:
            raise ValueError("长按只支持单个按键，组合键按普通组合键操作")

        resolved = resolve_harmony_key(key)
        if resolved is not None:
            key_code = resolved[1]
        elif key.isdigit():
            key_code = int(key)
        else:
            supported = ", ".join(sorted(set(HARMONY_KEY_MAP) | set(HARMONY_MODIFIER_KEY_MAP)))
            raise ValueError(f"Unsupported key '{key}'. Supported: {supported}")

        if not client.long_press_key(key_code, duration_ms):
            raise HarmonyError(f"HDC 长按失败: {key} ({duration_ms}ms)")

    def press_sequence(self, keys: list[str], interval_ms: int | None = None, context=None) -> None:
        """按顺序注入按键序列。

        纯单键列表合并为一条 uinput 命令批量注入（`-K -d c1 -u c1 -i t
        -d c2 -u c2 ...`）；列表中含组合键（"ctrl+s"）时无法并入单条
        命令，回退为逐键 press，保持既有组合键语义。
        """
        client = context or self._device_clients.get(self._current_device)
        if not client:
            raise HarmonyError("No device context")
        if not keys:
            raise ValueError("Key sequence is required")

        interval = interval_ms if interval_ms is not None else self.KEY_SEQUENCE_INTERVAL_MS

        codes: list[int] = []
        for key in keys:
            if "+" in key:
                # 组合键回退逐键执行（校验先行，不会出现前半段重复注入）
                super().press_sequence(keys, interval, context)
                return
            resolved = resolve_harmony_key(key)
            if resolved is not None:
                codes.append(resolved[1])
            elif key.strip().isdigit():
                # 纯数字按原始键码直传，与 press() 保持一致
                codes.append(int(key.strip()))
            else:
                supported = ", ".join(
                    sorted(set(HARMONY_KEY_MAP) | set(HARMONY_MODIFIER_KEY_MAP))
                )
                raise ValueError(f"Unsupported key '{key}'. Supported: {supported}")

        if not client.tap_keys(codes, interval):
            raise HarmonyError(f"HDC 按键序列失败: {', '.join(keys)}")

    # ========== 动作执行 ==========

    def execute_action(self, context: Any, action: Action) -> ActionResult:
        """
        执行动作。

        Args:
            context: 执行上下文（HarmonyHdcWrapper）
            action: 动作对象

        Returns:
            ActionResult: 动作执行结果
        """
        client: HarmonyHdcWrapper = context

        # 平台特有动作
        if action.action_type == "start_app":
            return self._action_start_app(client, action)
        elif action.action_type == "stop_app":
            return self._action_stop_app(client, action)
        elif action.action_type == "activate_window":
            return self._action_activate_window(client, action)
        elif action.action_type == "unlock_screen":
            # 使用 ActionRegistry 执行
            executor = ActionRegistry.get(action.action_type)
            if executor:
                return executor.execute(self, action, context)
            else:
                return ActionResult(action.number, action.action_type, ActionStatus.FAILED, error="unlock_screen executor not found")

        # 通用动作（通过 ActionRegistry）
        executor = ActionRegistry.get(action.action_type)
        if executor:
            return executor.execute(self, action, context)

        return ActionResult(action.number, action.action_type, ActionStatus.FAILED, error=f"Unsupported action: {action.action_type}")

    def _action_start_app(self, client: HarmonyHdcWrapper, action: Action) -> ActionResult:
        """
        启动应用。

        Args:
            client: HDC wrapper 实例
            action: 动作对象

        Returns:
            ActionResult: 执行结果
        """
        package = action.value
        if not package:
            return ActionResult(action.number, "start_app", ActionStatus.FAILED, error="Missing package name")

        try:
            # 检查屏幕状态
            if not client.is_screen_on():
                client.wakeup()
                time.sleep(0.5)

            # 启动应用（默认 EntryAbility）
            ability = (action.params or {}).get("ability", "EntryAbility")
            if not client.start_app(package, ability):
                raise HarmonyError(f"HDC 启动应用失败: {package}/{ability}")

            return ActionResult(action.number, "start_app", ActionStatus.SUCCESS, output=f"App started: {package}")
        except Exception as e:
            logger.error(f"start_app failed: {e}")
            return ActionResult(action.number, "start_app", ActionStatus.FAILED, error=str(e))

    def _action_stop_app(self, client: HarmonyHdcWrapper, action: Action) -> ActionResult:
        """
        停止应用。

        Args:
            client: HDC wrapper 实例
            action: 动作对象

        Returns:
            ActionResult: 执行结果
        """
        package = action.value
        if not package:
            return ActionResult(action.number, "stop_app", ActionStatus.FAILED, error="Missing package name")

        try:
            if not client.stop_app(package):
                raise HarmonyError(f"HDC 停止应用失败: {package}")
            return ActionResult(action.number, "stop_app", ActionStatus.SUCCESS, output=f"App stopped: {package}")
        except Exception as e:
            logger.error(f"stop_app failed: {e}")
            return ActionResult(action.number, "stop_app", ActionStatus.FAILED, error=str(e))

    def _action_activate_window(self, client: HarmonyHdcWrapper, action: Action) -> ActionResult:
        """通过 Bundle 名称和 Ability 名称激活鸿蒙 PC 窗口。

        参数约定：
          value  — Bundle 名称（包名），如 "com.example.app"
          name   — Ability 名称，如 "MainAbility"
        """
        action_number = getattr(action, "number", 0)
        if self._device_type != "harmony_pc":
            return ActionResult(
                action_number,
                "activate_window",
                ActionStatus.FAILED,
                error="activate_window action is only supported on Harmony PC",
            )

        bundle_name = action.value
        ability_name = action.name

        if not bundle_name or not ability_name:
            return ActionResult(
                action_number,
                "activate_window",
                ActionStatus.FAILED,
                error="value（bundle 名称）和 name（ability 名称）均为必填",
            )

        if not isinstance(bundle_name, str) or not isinstance(ability_name, str):
            return ActionResult(
                action_number,
                "activate_window",
                ActionStatus.FAILED,
                error="bundle 名称和 ability 名称必须为字符串",
            )

        try:
            if not client.activate_window(bundle_name, ability_name):
                raise HarmonyError(f"HDC 激活窗口失败: {bundle_name}/{ability_name}")
            return ActionResult(
                action_number,
                "activate_window",
                ActionStatus.SUCCESS,
                output=f"Window activated: {bundle_name}/{ability_name}",
            )
        except Exception as e:
            logger.error(f"activate_window failed: {e}")
            return ActionResult(action_number, "activate_window", ActionStatus.FAILED, error=str(e))
