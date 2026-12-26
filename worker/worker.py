"""
Worker 主服务。

负责管理设备发现、平台管理器、任务调度、平台上报等核心功能。
"""

import base64
import json
import logging
import os
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from common.ocr_client import OCRClient
from common.packaging import get_base_dir
from common.request_context import get_request_id
from common.utils import compress_image_to_jpeg
from worker.actions.base import take_last_screen
from worker.actions.spec import ActionCancelledError, ActionTimedOutError, ExecutionControl
from worker.config import PlatformConfig, WorkerConfig
from worker.device_monitor import DeviceMonitor
from worker.devices.models import DeviceRecord
from worker.discovery.android import AndroidDeviceInfo, AndroidDiscoverer
from worker.discovery.host import HostDiscoverer, HostInfo
from worker.discovery.ios import iOSDeviceInfo, iOSDiscoverer
from worker.discovery.version import (
    HOST_KEY,
    HOST_PLATFORMS,
    UNKNOWN_VERSION,
    DeviceVersionCache,
    query_device_version,
    query_host_version,
)
from worker.platforms.android import AndroidPlatformManager
from worker.platforms.base import PlatformManager
from worker.platforms.harmony import HarmonyPlatformManager
from worker.platforms.ios import iOSPlatformManager
from worker.platforms.keymap import parse_press_value
from worker.platforms.mac import MacPlatformManager
from worker.platforms.web import WebPlatformManager
from worker.platforms.windows import WindowsPlatformManager
from worker.reporter import Reporter
from worker.reporter.thumbnail import ThumbnailReporter
from worker.runtime import WorkerRuntime
from worker.task import ActionResult, ActionStatus, Task, TaskResult, TaskStatus
from worker.task.service import REMOTE_EXECUTION_DOMAIN
from worker.tools import get_all_script_versions

logger = logging.getLogger(__name__)


def _is_long_press_action(action: Any) -> bool:
    """判断 background 异步是否有意义：仅长按类动作（click_duration>0）。

    press 的长按语义与 PressAction 共用 parse_press_value：单个按键（字符串或
    单元素列表）且非组合键才算长按；组合键与多键列表不支持长按。
    """
    duration = getattr(action, "click_duration", None) or 0
    if duration <= 0:
        return False
    if action.action_type == "press":
        keys = parse_press_value(getattr(action, "value", None))
        if keys is None or len(keys) > 1:
            return False
        return "+" not in keys[0]
    return True


@dataclass
class WorkerStatus:
    """Worker 状态。"""

    status: str  # online / busy / offline
    started_at: datetime
    supported_platforms: list[str]


class Worker:
    """
    Worker 主服务。

    管理设备发现、平台管理器、任务执行、平台上报。
    """

    # 截图后的缩略图上报器：未配置平台地址时为 None，不上报
    thumbnail_reporter: ThumbnailReporter | None = None

    def __init__(self, config: WorkerConfig, log_path: str | None = None):
        """
        初始化 Worker。

        Args:
            config: Worker 配置
            log_path: 实际使用的日志文件路径
        """
        self.config = config
        self.worker_id = config.id
        self.port = config.port
        self.log_path = log_path  # 存储实际日志路径

        # 状态
        self._status = "offline"
        self._started = False
        self._started_at: datetime | None = None

        # 宿主机信息
        self.host_info: HostInfo | None = None
        self.supported_platforms: list[str] = []

        # 设备信息
        self.android_devices: list[AndroidDeviceInfo] = []
        self.ios_devices: list[iOSDeviceInfo] = []

        # 设备版本号缓存：Worker 生命周期内每台设备只查询一次，上报沿用缓存
        self.device_versions = DeviceVersionCache()

        # 平台管理器
        self.platform_managers: dict[str, PlatformManager] = {}
        self.android_manager: AndroidPlatformManager | None = None
        self.ios_manager: iOSPlatformManager | None = None
        self.harmony_mobile_manager: HarmonyPlatformManager | None = None
        self.harmony_pc_manager: HarmonyPlatformManager | None = None

        # 任务调度器
        self.runtime = WorkerRuntime(
            self._execute_task_callback,
            result_retention_hours=self.config.task_retention_hours,
            artifact_retention_hours=self.config.artifact_retention_days * 24,
            cleanup_interval_hours=self.config.cleanup_interval_hours,
        )
        self.scheduler = self.runtime.scheduler
        self.device_registry = self.runtime.device_registry
        self.artifact_service = self.runtime.artifact_service

        # 任务存储（异步任务管理）

        # 上报客户端
        self.reporter: Reporter | None = None

        # OCR 客户端
        self.ocr_client: OCRClient | None = None

        # 后台线程
        self._device_monitor_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        # 设备监控
        self.device_monitor: DeviceMonitor | None = None

        # 缓存清理状态文件路径
        self._cache_clear_status_file = os.path.join(
            get_base_dir(), "data", "cache_clear_status.json"
        )

    @property
    def status(self) -> str:
        if self._status == "offline":
            return self._status
        return "busy" if self.runtime.active_count > 0 else "online"

    def start(self) -> None:
        """启动 Worker。"""
        if self._started:
            logger.warning("Worker already started")
            return

        logger.info(f"Starting Worker {self.worker_id}...")

        # 1. 发现宿主机环境（只获取主机信息，不发现设备）
        self.host_info = HostDiscoverer.discover()
        self.supported_platforms = HostDiscoverer.get_supported_platforms()
        logger.info(f"Host: {self.host_info.hostname} ({self.host_info.os_type})")
        logger.info(f"Supported platforms: {self.supported_platforms}")

        # 2. 初始化 OCR 客户端
        self._init_ocr_client()

        # 3. 初始化平台管理器
        self._init_platform_managers()

        # 4. 启动移动端平台管理器（必须在设备发现之前，否则 GoIOSClient 未初始化）
        for platform in ("android", "ios", "harmony_mobile", "harmony_pc"):
            # 根据开关跳过
            if platform == "android" and not self.config.discover_android_devices:
                continue
            if platform == "ios" and not self.config.discover_ios_devices:
                continue
            if platform == "harmony_mobile" and not self.config.discover_harmony_mobile_devices:
                continue
            if platform == "harmony_pc" and not self.config.discover_harmony_pc_devices:
                continue

            manager = self.platform_managers.get(platform)
            if manager:
                try:
                    manager.start()
                    # iOS platform 设置 agent 就绪回调
                    if platform == "ios" and self.device_monitor:
                        manager.set_on_agent_ready(self.device_monitor.trigger_check)
                except Exception as e:
                    logger.error(f"Failed to start {platform} platform: {e}")

        # Worker 每次启动时重启一次 HDC server，避免沿用异常的服务状态。
        self._restart_harmony_hdc_server()

        # 上次进程强杀/崩溃遗留的按键按下登记（落盘）：重启 hdc server 后
        # 统一补发释放并清理；设备离线的保留待下次启动重试。
        try:
            from worker.platforms import pressed_key_registry

            pressed_key_registry.sweep_pending()
        except Exception as e:
            logger.warning(f"启动 sweep 补发按键释放失败: {e}")

        # 5. 发现移动设备（现在 GoIOSClient 已初始化）
        if self.host_info.os_type == "windows":
            self._discover_mobile_devices()

        # 6. 初始化上报客户端
        self._init_reporter()

        # 7. 启动设备监控（定期上报由 DeviceMonitor 负责）
        if self.device_monitor:
            self.device_monitor.start()

        self.runtime.start()
        self._status = "online"
        self._started = True
        self._started_at = datetime.now()

        logger.info(f"Worker {self.worker_id} started, supported platforms: {self.supported_platforms}")

    def stop(self) -> None:
        """停止 Worker。"""
        if not self._started:
            # 启动过程可能已经创建 HDC，但尚未来得及将 Worker 标记为 started。
            # 即使处于半初始化状态，也必须回收本项目登记的 HDC。
            try:
                from worker.platforms import pressed_key_registry

                pressed_key_registry.flush_all()
            except Exception as e:
                logger.warning(f"停止前兜底释放按键失败: {e}")
            try:
                from worker.platforms.harmony_hdc_process import stop_owned_hdc_processes
                stop_owned_hdc_processes()
            except Exception as e:
                logger.warning(f"清理项目启动的 HDC 失败: {e}")
            return

        logger.info(f"Stopping Worker {self.worker_id}...")

        # 先停止任务服务，确保执行中的任务释放资源租约
        self.runtime.stop()

        # background=true 的命令属于宿主机独立进程，不随 Worker 生命周期回收。

        # 关闭所有 ScreenManager
        from worker.screen.manager import close_all_screen_managers
        close_all_screen_managers()

        # 优雅关闭 Windows sidecar：必须在进程退出前完成，否则 sidecar 会在写入
        # 已关闭的管道时 abort（每次 Worker 重启产生一条 WER 崩溃记录）
        try:
            from worker.screen.windows_sidecar import close_all_windows_sidecar_managers

            close_all_windows_sidecar_managers()
        except Exception as e:
            logger.warning(f"停止 Worker 时关闭 Windows sidecar 失败: {e}")

        # 停止设备监控
        if self.device_monitor:
            self.device_monitor.stop()

        # 停止平台管理器
        for platform, manager in self.platform_managers.items():
            try:
                manager.stop()
            except Exception as e:
                logger.error(f"Failed to stop {platform} platform: {e}\n{traceback.format_exc()}")

        # 即使 Harmony 平台未启用，WebSocket 或性能路径也可能创建过 HDC 客户端。
        # 统一在 Worker 生命周期结束时回收本项目登记的 HDC。兜底释放登记的
        # 按下键必须先于本步骤：释放命令依赖存活的 hdc server。
        try:
            from worker.platforms import pressed_key_registry

            released = pressed_key_registry.flush_all()
            if released:
                logger.info(f"Worker 停止前兜底释放按键 {released} 个")
        except Exception as e:
            logger.warning(f"停止前兜底释放按键失败: {e}")
        try:
            from worker.platforms.harmony_hdc_process import stop_owned_hdc_processes
            stop_owned_hdc_processes()
        except Exception as e:
            logger.warning(f"清理项目启动的 HDC 失败: {e}")

        # 关闭上报客户端
        if self.reporter:
            self.reporter.close()

        # 关闭 OCR 客户端
        if self.ocr_client:
            self.ocr_client.close()

        self._status = "offline"
        self._started = False

        logger.info(f"Worker {self.worker_id} stopped")

    def stop_harmony_official_sessions(self) -> None:
        """升级前关闭鸿蒙推流和官方 Java Bridge，释放被安装器占用的文件。"""
        try:
            from worker.screen.manager import close_all_screen_managers

            close_all_screen_managers()
        except Exception as e:
            logger.warning(f"升级前关闭鸿蒙推流帧源失败: {e}")

        for platform in ("harmony_mobile", "harmony_pc"):
            manager = self.platform_managers.get(platform)
            if manager and hasattr(manager, "stop_official_sessions"):
                try:
                    manager.stop_official_sessions()
                except Exception as e:
                    logger.warning(f"升级前关闭{platform}官方 Java Bridge 失败: {e}")

    def _restart_harmony_hdc_server(self) -> None:
        """Worker 启动时重启一次 HDC server。"""
        from worker.platforms.harmony_hdc import restart_hdc_server

        for harmony_manager in (self.harmony_mobile_manager, self.harmony_pc_manager):
            hdc_path = harmony_manager.hdc_path if harmony_manager else None
            if not hdc_path:
                continue
            result = restart_hdc_server(hdc_path)
            if result.exit_code != 0:
                logger.error(
                    "Worker 启动时 HDC server 重启失败: path=%s, stdout=%r, stderr=%r",
                    hdc_path,
                    result.output,
                    result.error,
                )
            return

    def _sync_device_registry(self, monitor_devices: dict[str, Any] | None = None) -> None:
        """将发现器和监控器快照同步为统一设备事实。"""
        records: dict[str, list[DeviceRecord]] = {
            "android": [],
            "ios": [],
            "harmony_mobile": [],
            "harmony_pc": [],
        }
        for device in self.android_devices:
            records["android"].append(DeviceRecord(
                device_id=device.udid, platform="android", name=device.name,
                model=device.model, os_version=device.os_version,
                connection_status="connected", metadata=device.to_dict(),
            ))
        for device in self.ios_devices:
            records["ios"].append(DeviceRecord(
                device_id=device.udid, platform="ios", name=device.name,
                model=device.model, os_version=device.os_version,
                connection_status="connected", metadata=device.to_dict(),
            ))
        snapshot = monitor_devices
        if snapshot is None and self.device_monitor:
            snapshot = self.device_monitor.get_all_devices()
        if snapshot:
            for platform in ("android", "ios", "harmony_mobile", "harmony_pc"):
                records[platform] = self.device_registry.merge_monitor_snapshot(
                    platform,
                    records[platform],
                    snapshot.get(platform, []),
                    snapshot.get(f"faulty_{platform}", []),
                )

        for platform, values in records.items():
            if values or snapshot is not None:
                self.device_registry.replace_platform(platform, values)
            if snapshot:
                faulty = snapshot.get(f"faulty_{platform}", [])
                for item in faulty:
                    device_id = item.get("udid") or item.get("device_id")
                    if device_id:
                        self.device_registry.update_status(
                            platform,
                            device_id,
                            service_status="unavailable",
                            health_status="unhealthy",
                        )

    def _discover_mobile_devices(self) -> None:
        """发现移动设备。"""
        # Android 设备
        if self.config.discover_android_devices:
            if AndroidDiscoverer.check_adb_available():
                self.android_devices = AndroidDiscoverer.discover()
                logger.info(f"Found {len(self.android_devices)} Android devices")
                self._sync_device_registry()
            else:
                logger.warning("ADB not available, skipping Android device discovery")
        else:
            logger.info("Android device discovery disabled")

        # iOS 设备
        if self.config.discover_ios_devices:
            if iOSDiscoverer.check_go_ios_available():
                self.ios_devices = iOSDiscoverer.discover()
                logger.info(f"Found {len(self.ios_devices)} iOS devices")
                self._sync_device_registry()
            else:
                logger.warning("go-ios not available, skipping iOS device discovery")
        else:
            logger.info("iOS device discovery disabled")

    def _init_ocr_client(self) -> None:
        """初始化 OCR 客户端。"""
        try:
            self.ocr_client = OCRClient(
                base_url=self.config.ocr_service,
            )
            logger.info(f"OCR client initialized: {self.config.ocr_service}")
        except Exception as e:
            logger.warning(f"Failed to initialize OCR client: {e}\n{traceback.format_exc()}")

    def _init_platform_managers(self) -> None:
        """初始化平台管理器。"""
        unlock_config = self.config.unlock  # 获取解锁密码配置

        for platform in self.supported_platforms:
            # Android/iOS/Harmony 平台根据开关跳过初始化
            if platform == "android" and not self.config.discover_android_devices:
                logger.info("Android platform skipped: discover_android_devices=false")
                continue
            if platform == "ios" and not self.config.discover_ios_devices:
                logger.info("iOS platform skipped: discover_ios_devices=false")
                continue
            if platform == "harmony_mobile" and not self.config.discover_harmony_mobile_devices:
                logger.info("Harmony mobile platform skipped: discover_harmony_mobile_devices=false")
                continue
            if platform == "harmony_pc" and not self.config.discover_harmony_pc_devices:
                logger.info("Harmony PC platform skipped: discover_harmony_pc_devices=false")
                continue

            platform_config = PlatformConfig.from_dict(
                self.config.get_platform_config(platform)
            )

            try:
                if platform == "web":
                    manager = WebPlatformManager(platform_config, self.ocr_client)
                elif platform == "android":
                    manager = AndroidPlatformManager(platform_config, self.ocr_client, unlock_config)
                    self.android_manager = manager
                elif platform == "ios":
                    manager = iOSPlatformManager(
                        platform_config,
                        self.ocr_client,
                        unlock_config,
                        busy_checker=lambda device_id: self.scheduler.is_busy("ios", device_id),
                    )
                    self.ios_manager = manager
                elif platform in ("harmony_mobile", "harmony_pc"):
                    manager = HarmonyPlatformManager(
                        platform_config,
                        self.ocr_client,
                        unlock_config,
                        device_type=platform,
                        official_config=self.config.harmony_official,
                    )
                    if platform == "harmony_mobile":
                        self.harmony_mobile_manager = manager
                    else:
                        self.harmony_pc_manager = manager
                elif platform == "windows":
                    manager = WindowsPlatformManager(platform_config, self.ocr_client)
                elif platform == "mac":
                    manager = MacPlatformManager(platform_config, self.ocr_client)
                else:
                    continue

                self.platform_managers[platform] = manager
                logger.info(f"Platform manager initialized: {platform}")

            except Exception as e:
                logger.error(f"Failed to initialize {platform} platform: {e}\n{traceback.format_exc()}")

        # 初始化设备监控（始终创建，用于定期上报）
        self.device_monitor = DeviceMonitor(self.config)
        self.device_monitor.set_platform_managers(
            android_manager=self.android_manager,
            ios_manager=self.ios_manager,
            harmony_mobile_manager=self.harmony_mobile_manager,
            harmony_pc_manager=self.harmony_pc_manager,
        )
        self.device_monitor.on_device_change = self._on_device_change
        self.device_monitor.on_device_discovery = self._sync_device_registry

        # 设置帧捕获失败回调（仅移动端）
        if (
            self.config.discover_android_devices
            or self.config.discover_ios_devices
            or self.config.discover_harmony_mobile_devices
            or self.config.discover_harmony_pc_devices
        ):
            from worker.screen.manager import set_capture_failed_callback
            set_capture_failed_callback(self._on_capture_failed)

    def _init_reporter(self) -> None:
        """初始化上报客户端。"""
        if self.config.platform_api:
            self.reporter = Reporter(self.config)
            self.thumbnail_reporter = ThumbnailReporter(
                report=self.reporter.report_screenshot,
                ip_of=lambda: HostDiscoverer.get_preferred_ip(self.config.ip),
            )
            logger.info(f"Reporter initialized: {self.config.platform_api}")

    def _report_devices(self) -> None:
        """
        使用新格式上报设备信息。

        用于定期上报和设备变化时上报。
        调用 POST /api/core/env/register 接口。
        """
        if not self.reporter:
            return

        # 获取设备信息 - 从 DeviceMonitor 获取最新的设备状态
        if self.device_monitor:
            devices = self.device_monitor.get_all_devices()
            # 使用 set 去重，防止重复上报
            android_udids = list(set([d["udid"] for d in devices.get("android", [])]))
            ios_udids = list(set([d["udid"] for d in devices.get("ios", [])]))
            harmony_mobile_udids = list(set([d["udid"] for d in devices.get("harmony_mobile", [])]))
            harmony_pc_udids = list(set([d["udid"] for d in devices.get("harmony_pc", [])]))
        else:
            # DeviceMonitor 未启动时，使用启动时发现的设备列表
            android_udids = [d.udid for d in self.android_devices]
            ios_udids = [d.udid for d in self.ios_devices]
            harmony_mobile_udids = []
            harmony_pc_udids = []

        # 获取本机 IP
        ip = HostDiscoverer.get_preferred_ip(self.config.ip)

        device_ids = {
            "android": android_udids,
            "ios": ios_udids,
            "harmony_mobile": harmony_mobile_udids,
            "harmony_pc": harmony_pc_udids,
        }

        # 同一 Worker 可以将不同平台或具体设备注册到不同命名空间。
        for namespace, devices_payload in self._build_registration_payloads(device_ids).items():
            self.reporter.register_env(
                ip=ip,
                port=self.port,
                devices=devices_payload,
                namespace=namespace,
                version=self._get_version(),
                config_version=self.config.config_version,
                scripts=get_all_script_versions(),
                device_versions=self._build_device_versions(devices_payload),
            )

    def _build_registration_payloads(
        self,
        device_ids: dict[str, list[str]],
    ) -> dict[str, dict[str, list[str]]]:
        """按设备实际命名空间拆分平台注册请求。"""
        payloads: dict[str, dict[str, list[str]]] = {}

        def add(namespace: str, platform: str, device_id: str | None = None) -> None:
            payload = payloads.setdefault(namespace, {})
            values = payload.setdefault(platform, [])
            if device_id and device_id not in values:
                values.append(device_id)

        if self.host_info:
            if self.host_info.os_type == "windows":
                namespace = self.config.get_namespace("windows")
                add(namespace, "windows")
                # Web 由 Windows Worker 提供，始终随 Windows 设备归属注册。
                add(namespace, "web")
            elif self.host_info.os_type == "macos":
                add(self.config.get_namespace("mac"), "mac")

        for platform, ids in device_ids.items():
            for device_id in ids:
                add(self.config.get_namespace(platform, device_id), platform, device_id)

        return payloads

    def _get_host_version(self) -> str | None:
        """获取宿主机系统版本（Worker 生命周期内只查询一次）。"""
        os_type = self.host_info.os_type if self.host_info else HostDiscoverer.get_os_type()
        return self.device_versions.get_or_query(
            HOST_KEY, lambda: query_host_version(os_type)
        )

    def _get_device_version(self, platform: str, device_id: str) -> str | None:
        """获取设备版本号（Worker 生命周期内每台设备只查询一次）。"""
        return self.device_versions.get_or_query(
            (platform, device_id),
            lambda: query_device_version(platform, device_id),
        )

    def _build_device_versions(
        self,
        devices_payload: dict[str, list[str]],
    ) -> dict[str, str | dict[str, str]]:
        """汇总注册请求内各设备的版本号，结构与 device_namespaces 一致。

        宿主机平台（windows/web/mac）为宿主机系统版本字符串；带 SN 的平台为
        {device_id: 版本号}。查询或解析失败的上报 UNKNOWN_VERSION。
        """
        versions: dict[str, str | dict[str, str]] = {}
        for platform, device_ids in devices_payload.items():
            if platform in HOST_PLATFORMS:
                versions[platform] = self._get_host_version() or UNKNOWN_VERSION
            else:
                versions[platform] = {
                    device_id: self._get_device_version(platform, device_id) or UNKNOWN_VERSION
                    for device_id in device_ids
                }
        return versions

    def _stop_device_monitor(self) -> None:
        """停止设备监控线程。"""
        self._stop_event.set()
        if self._device_monitor_thread:
            self._device_monitor_thread.join(timeout=5)
        logger.info("Device monitor stopped")

    def _on_device_change(self, devices: dict) -> None:
        """设备状态变更回调。"""
        logger.info(f"Device status changed: {devices}")
        self._sync_device_registry(devices)
        # 设备变化时重新上报
        self._report_devices()

    def _on_capture_failed(self, device_id: str) -> None:
        """帧捕获失败回调（由 ScreenManager 调用）。"""
        logger.warning(f"Frame capture failed for device: {device_id}")

        if not self.device_monitor:
            return

        # 处理带前缀的 device_id（如 "ios/9f39664c476539deff6d5f425e4bb4a53457cc24"）
        # ScreenManager 的 device_id 可能包含平台前缀
        if "/" in device_id:
            platform_prefix, udid = device_id.split("/", 1)
            platform = platform_prefix.lower()
        else:
            # 旧格式：纯 UDID，根据格式判断平台
            # iOS 设备 UDID 格式：00008120-001E0CA601800032（8-4-4-4-12）
            # Android 设备 UDID：通常是纯字母数字或短格式
            udid = device_id
            is_ios = "-" in udid and len(udid) == 36
            platform = "ios" if is_ios else "android"

        self.device_monitor.mark_device_offline(platform, udid)

    # ========== API 方法 ==========

    def _get_version(self) -> str | None:
        """
        获取版本号。

        Returns:
            str | None: 版本号，非 EXE 运行时返回 None
        """
        try:
            from worker._version import VERSION

            return VERSION
        except ImportError:
            return None

    def get_status(self) -> WorkerStatus:
        """获取 Worker 状态。"""
        return WorkerStatus(
            status=self.status,
            started_at=self._started_at or datetime.now(),
            supported_platforms=self.supported_platforms,
        )

    def get_worker_devices(self) -> dict[str, Any]:
        """获取 Worker 状态和设备信息。"""
        devices = self.device_registry.grouped()

        # 使用配置的 IP 或自动获取
        ip = HostDiscoverer.get_preferred_ip(self.config.ip)

        visible_devices = {
            "windows": [],
            "web": [],
            "mac": [],
            "android": [d for d in devices.get("android", []) if d.get("connection_status") != "disconnected"],
            "ios": [d for d in devices.get("ios", []) if d.get("connection_status") != "disconnected"],
            "harmony_mobile": devices.get("harmony_mobile", []),
            "harmony_pc": devices.get("harmony_pc", []),
        }

        device_namespaces: dict[str, str | dict[str, str]] = {}
        if self.host_info:
            if self.host_info.os_type == "windows":
                windows_namespace = self.config.get_namespace("windows")
                device_namespaces["windows"] = windows_namespace
                device_namespaces["web"] = windows_namespace
            elif self.host_info.os_type == "macos":
                device_namespaces["mac"] = self.config.get_namespace("mac")

        for platform in ("android", "ios", "harmony_mobile", "harmony_pc"):
            device_namespaces[platform] = {
                device_id: self.config.get_namespace(platform, device_id)
                for item in visible_devices[platform]
                if (device_id := item.get("udid") or item.get("device_id"))
            }

        return {
            "status": self.status,
            "started_at": self._started_at,
            "supported_platforms": self.supported_platforms,
            "ip": ip,
            "port": self.port,
            "version": self._get_version(),
            "devices": visible_devices,
            "faulty_devices": {
                "android": devices.get("faulty_android", []),
                "ios": devices.get("faulty_ios", []),
                "harmony_mobile": devices.get("faulty_harmony_mobile", []),
                "harmony_pc": devices.get("faulty_harmony_pc", []),
            },
            "device_namespaces": device_namespaces,
            "config_version": self.config.config_version,
            "scripts": get_all_script_versions(),
        }

    def refresh_devices(self) -> dict[str, Any]:
        """刷新设备列表并返回最新的 Worker 状态和设备信息。"""
        self._discover_mobile_devices()
        return self.get_worker_devices()

    def _validate_task(self, task: Task, manager: PlatformManager) -> TaskResult | None:
        """
        验证任务。

        Args:
            task: 任务对象
            manager: 平台管理器

        Returns:
            TaskResult | None: 验证失败返回错误结果，通过返回 None
        """
        request_id = get_request_id()
        host_command_only = bool(task.actions) and all(
            action.action_type == "cmd_exec" for action in task.actions
        )

        # 1. 平台支持验证
        if task.platform not in self.supported_platforms:
            return TaskResult(
                task_id=task.task_id,
                request_id=request_id,
                status=TaskStatus.FAILED,
                platform=task.platform,
                error=f"Platform not supported: {task.platform}",
            )

        # 2. device_id 验证（移动端必填）
        if not host_command_only and task.platform in ["android", "ios", "harmony_mobile", "harmony_pc"]:
            if not task.device_id:
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.FAILED,
                    platform=task.platform,
                    error=f"device_id is required for {task.platform} platform",
                )

            # 验证设备是否连接
            device_monitor = getattr(self, "device_monitor", None)
            if task.platform == "harmony_pc":
                # 鸿蒙 PC 任务直接使用 DeviceMonitor 的内存发现结果，
                # 包括物理连接但 HDC 服务暂不可用的设备；不以注册表快照拦截解锁。
                if device_monitor:
                    get_known_device_ids = getattr(
                        device_monitor, "get_known_device_ids", None
                    )
                    if get_known_device_ids:
                        device_ids = get_known_device_ids(task.platform)
                    else:
                        device_ids = device_monitor.get_online_devices(task.platform)
                else:
                    device_clients = getattr(manager, "_device_clients", {})
                    device_ids = list(device_clients)
            else:
                registry = getattr(self, "device_registry", None)
                if registry is not None:
                    device_ids = [
                        d.device_id
                        for d in registry.list(task.platform)
                        if d.connection_status != "disconnected"
                    ]
                elif device_monitor:
                    device_ids = device_monitor.get_online_devices(task.platform)
                else:
                    device_ids = []

            if task.device_id not in device_ids:
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.FAILED,
                    platform=task.platform,
                    error=f"Device not found: {task.device_id}",
                )

        # 3. action_type 验证
        supported_actions = manager.get_supported_actions()
        for i, action in enumerate(task.actions):
            action_type = action.action_type
            if action_type == "cmd_exec" and host_command_only:
                continue
            if action_type not in supported_actions:
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.FAILED,
                    platform=task.platform,
                    error=f"Action not supported: {action_type} on {task.platform}",
                )

        return None

    def _needs_context(self, task: Task) -> bool:
        """
        检查任务是否需要创建 context。

        以下情况不需要 context：
        1. 任务只有 stop_app 动作
        2. 任务中所有动作都不需要 context（如 get_token）
        3. 任务包含 start_app 动作（由 start_app 自己创建 context）
        """
        if not task.actions:
            return True

        from worker.actions import ActionRegistry

        # 如果任务只有 stop_app，则不需要 context
        if all(a.action_type == "stop_app" for a in task.actions):
            return False

        # 如果任务包含 start_app，不预先创建 context（由 start_app 自己创建）
        if any(a.action_type == "start_app" for a in task.actions):
            return False

        # 检查所有动作是否都不需要 context
        # 如果都不需要 context，则不需要创建 context
        all_no_context = True
        for action in task.actions:
            executor = ActionRegistry.get(action.action_type)
            # 如果动作在 Registry 中且有 requires_context 属性
            if executor is not None:
                if executor.requires_context:
                    all_no_context = False
                    break
            # 如果动作不在 Registry 中（如平台特有动作），默认需要 context
            else:
                all_no_context = False
                break

        # 如果所有动作都不需要 context，不创建 context
        if all_no_context:
            return False

        return True

    def _needs_auto_start(self, task: Task) -> bool:
        """
        检查是否需要在执行任务前自动启动平台。

        以下情况不需要自动启动：
        1. 任务包含 start_app 动作（由 start_app 自己控制）
        2. 任务包含 stop_app 动作（不需要启动平台）
        3. 任务中所有动作都不需要 context（如 get_token）
        """
        if not task.actions:
            return True

        # 鸿蒙任意动作都先启动平台，随后由任务入口后台预热官方视频会话。
        # 这样屏锁、Shell、按键等动作执行期间可以并行完成 Java/设备通道启动。
        if task.platform in ("harmony_mobile", "harmony_pc") and task.device_id:
            return True

        from worker.actions import ActionRegistry

        # 如果任务包含 start_app 或 stop_app，则不需要自动启动
        for action in task.actions:
            if action.action_type in ["start_app", "stop_app"]:
                return False

        # 检查所有动作是否都不需要 context
        # 如果都不需要 context，则不需要启动平台
        all_no_context = True
        for action in task.actions:
            executor = ActionRegistry.get(action.action_type)
            # 如果动作在 Registry 中且有 requires_context 属性
            if executor is not None:
                if executor.requires_context:
                    all_no_context = False
                    break
            # 如果动作不在 Registry 中（如平台特有动作），默认需要 context
            else:
                all_no_context = False
                break

        # 如果所有动作都不需要 context，不启动平台
        if all_no_context:
            return False

        return True

    def _get_cache_clear_status(self) -> dict[str, Any]:
        """获取缓存清理状态。

        Returns:
            Dict 包含 last_clear_timestamp 字段
        """
        if not os.path.exists(self._cache_clear_status_file):
            return {"last_clear_timestamp": 0}

        try:
            with open(self._cache_clear_status_file, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"last_clear_timestamp": 0}

    def _save_cache_clear_status(self, status: dict[str, Any]) -> None:
        """保存缓存清理状态。"""
        try:
            os.makedirs(os.path.dirname(self._cache_clear_status_file), exist_ok=True)
            with open(self._cache_clear_status_file, "w", encoding="utf-8") as f:
                json.dump(status, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"Failed to save cache clear status: {e}")

    def _check_and_clear_web_data(self) -> None:
        """检查并清理 Web 平台数据。

        触发条件：
        - 缓存清理功能已启用
        - 距离上次清理超过固定间隔
        - 当前状态为 idle（无任务执行）或 clear_on_idle 为 false
        """
        # 获取 Web 平台配置
        web_config = self.config.platforms.get("web")
        if not web_config:
            return

        # 检查是否仅在空闲时清理
        clear_on_idle = True
        if clear_on_idle and self.status != "online":
            logger.debug("Not idle, skip cache clear check")
            return

        # 检查时间间隔
        interval_seconds = 24 * 3600

        status = self._get_cache_clear_status()
        last_clear = status.get("last_clear_timestamp", 0)
        now = time.time()

        if now - last_clear < interval_seconds:
            logger.debug(f"Cache clear interval not reached: {now - last_clear}s < {interval_seconds}s")
            return

        # 获取 Web 平台管理器
        manager = self.platform_managers.get("web")
        if not manager:
            logger.warning("Web platform manager not available")
            return

        # 检查 Web 平台是否已启动
        if not manager.is_available():
            logger.debug("Web platform not started, skip data clear")
            return

        # 执行清理
        try:
            manager.clear_browser_data()
            # 更新清理时间
            self._save_cache_clear_status({
                "last_clear_timestamp": now,
                "last_clear_time": datetime.now().isoformat()
            })
        except Exception as e:
            logger.warning(f"Failed to clear web data: {e}")

    def _execute_task(
        self,
        task: Task,
        *,
        cancel_event: threading.Event | None = None,
    ) -> TaskResult:
        """
        执行任务。

        Args:
            task: 任务对象

        Returns:
            TaskResult: 任务结果
        """
        platform = task.platform
        logger.info(
            f"Task started: task_id={task.task_id}, platform={platform}, "
            f"device_id={task.device_id}"
        )

        # 统一获取 request_id，避免在异常分支中重复调用
        request_id = get_request_id()

        # 获取平台管理器
        manager = self.platform_managers.get(platform)
        if not manager:
            return TaskResult(
                task_id=task.task_id,
                request_id=request_id,
                status=TaskStatus.FAILED,
                platform=platform,
                error=f"Platform manager not available: {platform}",
            )

        # 前置验证
        validation_result = self._validate_task(task, manager)
        if validation_result:
            return validation_result

        harmony_service_ready = False

        # 鸿蒙移动端动作可使用官方会话；鸿蒙 PC task action 固定走 HDC，
        # task 接口不主动预热 Java。官方会话仅由实际动作或 WebSocket 按需启动。
        if platform in ("harmony_mobile", "harmony_pc") and task.device_id:
            status, message = manager.ensure_device_service(task.device_id)
            if status != "online":
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.FAILED,
                    platform=platform,
                    error=f"Device service not available: {message}",
                )
            harmony_service_ready = True
            if self.device_monitor:
                self.device_monitor.mark_device_online(platform, task.device_id)

        # 设备命令类动作需要确保设备服务可用，即使执行器声明 requires_context=False。
        # 因为这些动作依赖 _current_device 和 client 来执行命令
        needs_device_service = (
            platform in ("ios", "android", "harmony_mobile", "harmony_pc")
            and task.device_id
            and any(
                a.action_type in ("start_app", "stop_app")
                or (platform == "harmony_pc" and a.action_type == "activate_window")
                for a in task.actions
            )
        )

        # 启动平台（如果未启动）
        needs_auto_start = self._needs_auto_start(task) or needs_device_service
        if needs_auto_start and not manager.is_available():
            try:
                manager.start()
            except Exception as e:
                exc_type, exc_value, exc_tb = sys.exc_info()
                line_no = exc_tb.tb_lineno if exc_tb else "unknown"
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.FAILED,
                    platform=platform,
                    error=f"Line {line_no}: Failed to start platform: {e}",
                )

        context = None
        # 任务执行期间标记设备忙：官方会话的自动触摸唤醒（wake_stream）在此
        # 期间降级为仅请求 IDR，避免 uinput 滑动干扰自动化手势。手动远程
        # 操作不打此标记。
        mark_busy = getattr(manager, "mark_device_busy", None)
        device_busy_marked = False
        if callable(mark_busy) and task.device_id:
            mark_busy(task.device_id, True)
            device_busy_marked = True
        try:
            # 检查是否只需要关闭会话（stop_app 动作不需要 context）
            needs_context = self._needs_context(task)

            # 创建执行上下文
            if needs_context or needs_device_service:
                try:
                    # 移动端：确保设备服务可用（启动 WDA/u2）
                    if (
                        platform in ("ios", "android", "harmony_mobile", "harmony_pc")
                        and task.device_id
                        and not (platform in ("harmony_mobile", "harmony_pc") and harmony_service_ready)
                    ):
                        status, message = manager.ensure_device_service(task.device_id)
                        if status != "online":
                            return TaskResult(
                                task_id=task.task_id,
                                request_id=request_id,
                                status=TaskStatus.FAILED,
                                platform=platform,
                                error=f"Device service not available: {message}",
                            )
                        # 服务启动成功，通知 device_monitor 更新设备状态
                        if self.device_monitor:
                            self.device_monitor.mark_device_online(platform, task.device_id)

                    context = manager.create_context(device_id=task.device_id, options=task.metadata)
                except Exception as e:
                    exc_type, exc_value, exc_tb = sys.exc_info()
                    line_no = exc_tb.tb_lineno if exc_tb else "unknown"
                    # create_context 失败也要有系统截图：系统级截图不依赖
                    # Playwright/设备连接，浏览器已关闭时仍然可用，便于报告诊断
                    error_screenshot, error_artifacts = self._capture_error_screenshot(manager, task)
                    return TaskResult(
                        task_id=task.task_id,
                        request_id=request_id,
                        status=TaskStatus.FAILED,
                        platform=platform,
                        error=f"Line {line_no}: Failed to create context: {e}",
                        error_screenshot=error_screenshot,
                        artifacts=error_artifacts,
                    )

            # 执行动作列表
            result = self._execute_actions(manager, context, task, cancel_event=cancel_event)

            return result

        except Exception as e:
            exc_type, exc_value, exc_tb = sys.exc_info()
            line_no = exc_tb.tb_lineno if exc_tb else "unknown"
            return TaskResult(
                task_id=task.task_id,
                request_id=request_id,
                status=TaskStatus.FAILED,
                platform=platform,
                error=f"Line {line_no}: {e}",
            )

        finally:
            # 检查是否需要清理 Web 数据
            self._check_and_clear_web_data()

            # 清理执行上下文（不关闭会话，保持资源复用）
            if context is not None:
                try:
                    manager.close_context(context, close_session=False)
                except Exception as e:
                    logger.warning(f"Failed to close context: {e}\n{traceback.format_exc()}")

            if device_busy_marked and callable(mark_busy):
                try:
                    mark_busy(task.device_id, False)
                except Exception as exc:
                    logger.warning(
                        f"清除设备任务忙标记失败: device_id={task.device_id}, {exc}"
                    )
    def _capture_error_screenshot(
        self,
        manager: PlatformManager,
        task: Task,
        context: Any = None,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """失败时抓取系统级截图并保存为 artifact，供报告诊断。

        任何异常都被捕获并记录警告，截图失败不影响任务结果返回。

        Returns:
            (error_screenshot base64 或 None, artifacts 列表)
        """
        error_screenshot = None
        error_artifacts: list[dict[str, Any]] = []
        try:
            screenshot_bytes = manager.get_screenshot(context)
            if not screenshot_bytes:
                # 平台返回空截图（如 sidecar 失败、浏览器无法截图）：
                # 不生成空 base64，也不保存无效 artifact
                logger.warning("Failed to get error screenshot: platform returned empty screenshot")
                return None, []
            # 压缩为 JPEG q=80，减少传输体积（返回给调用方查看）
            compressed = compress_image_to_jpeg(screenshot_bytes, quality=80)
            error_screenshot = base64.b64encode(compressed).decode("utf-8")
            reference = self.artifact_service.save_bytes(
                task.task_id, compressed, artifact_type="error_screenshot",
                mime_type="image/jpeg", extension="jpg",
            )
            error_artifacts.append(reference.to_dict())
            self._report_thumbnail(task, screenshot_bytes)
        except Exception as e:
            logger.warning(f"Failed to get error screenshot: {e}\n{traceback.format_exc()}")
        return error_screenshot, error_artifacts

    def _run_background_action(
        self,
        manager: PlatformManager,
        context: Any,
        action: Any,
        task_id: str,
        index: int,
    ) -> None:
        """后台线程执行长按动作；失败仅记日志，不回传任务结果。

        与 cmd_exec 的 background 语义一致：不纳入任务取消和 Worker 生命周期。
        鸿蒙长按走官方 uinput -K -r 单条命令，设备端自行完成整个长按闭环，
        即使 Worker 中途退出按键也会正常释放。
        """
        try:
            result = manager.execute_action(context, action)
            if result.status == ActionStatus.FAILED:
                logger.warning(
                    "Background long press failed: task_id=%s action=%d type=%s error=%s",
                    task_id, index, action.action_type, result.error,
                )
            else:
                logger.info(
                    "Background long press finished: task_id=%s action=%d type=%s output=%s",
                    task_id, index, action.action_type, result.output,
                )
        except Exception as exc:  # noqa: BLE001 - 后台线程兜底，异常只记日志
            logger.warning(
                "Background long press raised: task_id=%s action=%d type=%s error=%s",
                task_id, index, action.action_type, exc,
            )

    def _report_thumbnail(self, task: Task, image_bytes: bytes) -> None:
        """
        把任务里截到的整屏画面异步上报给平台设备列表（压缩、上传都在后台线程，见 reporter/thumbnail.py）。

        画面来源有三处：截图动作、失败截图、识别类动作为找目标截的整屏图（任务结束时统一上报）。
        上报是顺带的事：这里不抛异常，不改任务结果；未配置平台地址时什么都不做。
        """
        reporter = self.thumbnail_reporter
        if reporter is None or not image_bytes:
            return
        try:
            device_type = task.platform
            # Web 截图不上报：web 设备与 windows 是同一台宿主机，桌面画面由 windows 平台报就够了
            if device_type == "web":
                return
            # 带 SN 的平台（android/ios/鸿蒙）device_id 就是注册用的 SN；宿主机平台没有 SN
            device_sn = None if device_type in HOST_PLATFORMS else task.device_id
            namespace = self.config.get_namespace(device_type, device_sn)
            reporter.report_async(
                device_type=device_type,
                device_sn=device_sn,
                namespace=namespace,
                image_bytes=image_bytes,
            )
        except Exception as e:
            logger.warning(f"Failed to report screenshot thumbnail: {e}")

    def _attach_action_artifacts(self, task: Task, result: ActionResult) -> list[dict[str, Any]]:
        """登记动作产生的截图和录屏文件。"""
        references: list[dict[str, Any]] = []
        if result.screenshot:
            try:
                data = base64.b64decode(result.screenshot, validate=True)
                reference = self.artifact_service.save_bytes(
                    task.task_id, data, artifact_type="screenshot",
                    mime_type="image/jpeg", extension="jpg", action_number=result.number,
                )
                references.append(reference.to_dict())
                self._report_thumbnail(task, data)
            except Exception as exc:
                logger.warning(f"Failed to persist action screenshot: {exc}")
        if result.action_type == "stop_recording" and result.output and os.path.isfile(result.output):
            try:
                reference = self.artifact_service.save_file(
                    task.task_id, result.output, artifact_type="recording",
                    mime_type="video/mp4", extension="mp4", action_number=result.number,
                )
                references.append(reference.to_dict())
            except Exception as exc:
                logger.warning(f"Failed to persist recording artifact: {exc}")
        result.artifacts.extend(references)
        return references

    def _execute_actions(
        self,
        manager: PlatformManager,
        context: Any,
        task: Task,
        cancel_event: threading.Event | None = None,
    ) -> TaskResult:
        """
        执行动作列表。

        Args:
            manager: 平台管理器
            context: 执行上下文
            task: 任务对象
            cancel_event: 取消信号（可选）

        Returns:
            TaskResult: 任务结果
        """
        try:
            return self._run_actions(manager, context, task, cancel_event=cancel_event)
        finally:
            # OCR、图像识别类动作为找目标截的整屏图也算操作截图：任务不管怎么结束
            # （成功、失败、取消、超时）都把最后一屏交给缩略图上报，是否在节流期内由上报器判断
            self._report_thumbnail(task, take_last_screen())

    def _run_actions(
        self,
        manager: PlatformManager,
        context: Any,
        task: Task,
        cancel_event: threading.Event | None = None,
    ) -> TaskResult:
        """动作循环本体；外面包一层缩略图上报的是 _execute_actions。"""
        started_at = datetime.now()
        started_monotonic = time.monotonic()
        # 生效的总超时由 TaskService 按同步/异步语义算好（同步任务封顶硬上限）；
        # 脱离任务服务单独调用时按同步语义计算
        timeout_ms = task.effective_timeout_ms or task.config.resolve_timeout_ms(hard_limit=True)
        if task.config.timeout != timeout_ms:
            timeout_error = f"Task timeout after {timeout_ms}ms (requested {task.config.timeout}ms)"
        else:
            timeout_error = f"Task timeout after {timeout_ms}ms"
        # 截止时间与 TaskService 看门狗共用（提交时起算，前置校验、启动平台、
        # 创建上下文的耗时都算在总超时内）；脱离任务服务单独调用时从现在起算
        deadline = task.deadline_monotonic or (started_monotonic + timeout_ms / 1000)
        actions_results = []
        request_id = get_request_id()  # 获取 request_id

        for i, action in enumerate(task.actions):
            # 取消和总超时检查点：动作执行前先结束任务，避免继续占用设备。
            if cancel_event and cancel_event.is_set():
                logger.info(f"Task cancelled at action {i}: task_id={task.task_id}")
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.CANCELLED,
                    platform=task.platform,
                    started_at=started_at,
                    finished_at=datetime.now(),
                    actions=actions_results,
                    error="Task cancelled by user",
                )

            if deadline is not None and time.monotonic() >= deadline:
                logger.warning(f"Task timeout before action {i}: task_id={task.task_id}")
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.TIMEOUT,
                    platform=task.platform,
                    started_at=started_at,
                    finished_at=datetime.now(),
                    actions=actions_results,
                    error=timeout_error,
                )
            # 运行时标记：任务卡死时看门狗据此在日志里指出卡在哪个动作
            task.current_action = f"action[{i}] {action.action_type}"
            action_started = time.monotonic()
            # background 后台异步：仅长按类动作（click_duration>0；press 须为
            # 单个非组合键）与 cmd_exec 有意义——异步只有在长按时才有意义，
            # 普通点击/按键传 background 显式判失败（结果与普通动作失败一致，
            # 走共享失败收尾）。长按动作派发到后台线程后立即返回 SUCCESS，任务
            # 继续执行后续动作；设备端命令自行完成"按下-保持-释放"闭环，后台
            # 失败仅记日志、不回传任务结果（对齐 cmd_exec 后台语义：不纳入任务
            # 取消和 Worker 生命周期）。
            result: ActionResult | None = None
            if action.background and action.action_type != "cmd_exec":
                if not _is_long_press_action(action):
                    result = ActionResult(
                        number=i,
                        action_type=action.action_type,
                        status=ActionStatus.FAILED,
                        error=(
                            "background=true 仅对长按动作（click_duration>0，"
                            "press 为单个非组合键）或 cmd_exec 生效"
                        ),
                    )
                    logger.info(
                        "Background rejected for non-long-press action: task_id=%s action=%d type=%s",
                        task.task_id, i, action.action_type,
                    )
                else:
                    # 脱离任务取消与动作截止时间约束，由设备端命令原子完成长按
                    action.execution_control = None
                    threading.Thread(
                        target=self._run_background_action,
                        args=(manager, context, action, task.task_id, i),
                        daemon=True,
                        name=f"bg-action-{task.task_id}-{i}",
                    ).start()
                    logger.info(
                        "Long press dispatched in background: task_id=%s action=%d type=%s duration=%sms",
                        task.task_id, i, action.action_type, action.click_duration,
                    )
                    result = ActionResult(
                        number=i,
                        action_type=action.action_type,
                        status=ActionStatus.SUCCESS,
                        output=f"Long press dispatched in background for {action.click_duration}ms",
                    )
            configured_action_timeout = (
                action.timeout if action.timeout_explicit else task.config.action_timeout
            )
            action_timeout_ms = (
                configured_action_timeout
                if configured_action_timeout and configured_action_timeout > 0
                else timeout_ms
            )
            if action.timeout_explicit and action_timeout_ms > timeout_ms:
                # 多半是参数传错（如把秒当毫秒）：动作窗口不可能超过任务总超时
                logger.warning(
                    f"Action timeout exceeds task timeout, capped: task_id={task.task_id}, "
                    f"action={i}, type={action.action_type}, "
                    f"action_timeout={action.timeout}ms, task_timeout={timeout_ms}ms"
                )
            action_deadline = (
                action_started + action_timeout_ms / 1000
                if action_timeout_ms and action_timeout_ms > 0
                else deadline
            )
            if deadline is not None:
                action_deadline = min(action_deadline, deadline) if action_deadline else deadline
            # 截止时间仅注入给真正要执行的动作；background 派发/拒绝的动作
            # 保持 None，后台线程确定性地脱离任务取消与超时约束。
            if result is None:
                action.execution_control = ExecutionControl(
                    deadline_monotonic=action_deadline,
                    cancel_event=cancel_event or threading.Event(),
                )
            if result is None:
                try:
                    result = manager.execute_action(context, action)
                    action.execution_control.checkpoint()
                except ActionCancelledError as exc:
                    return TaskResult(
                        task_id=task.task_id, request_id=request_id,
                        status=TaskStatus.CANCELLED, platform=task.platform,
                        started_at=started_at, finished_at=datetime.now(),
                        actions=actions_results, error=str(exc),
                    )
                except ActionTimedOutError:
                    if result is None:
                        # 动作到截止时间没交回结果：补一张失败截图，否则报告里
                        # 只有一行超时文案，看不到超时时的屏幕
                        error_screenshot, error_artifacts = self._capture_error_screenshot(
                            manager, task, context=context
                        )
                        result = ActionResult(
                            number=i,
                            action_type=action.action_type,
                            status=ActionStatus.FAILED,
                            error=f"Action timeout after {action_timeout_ms}ms",
                        )
                        result.duration_ms = int((time.monotonic() - action_started) * 1000)
                        result.request_id = request_id
                        actions_results.append(result)
                        return TaskResult(
                            task_id=task.task_id, request_id=request_id,
                            status=TaskStatus.TIMEOUT, platform=task.platform,
                            started_at=started_at, finished_at=datetime.now(),
                            actions=actions_results, error=result.error,
                            error_screenshot=error_screenshot,
                            artifacts=[
                                artifact
                                for action_result in actions_results
                                for artifact in action_result.artifacts
                            ] + error_artifacts,
                        )
                    # 动作已自行返回终态（如断言轮询最后一轮超出窗口后按 FAILED 收尾），
                    # 保留动作自身结果，不把单个动作超预算升级为整个任务 TIMEOUT；
                    # 任务整体超时由动作后的 deadline 检查兜底。
                finally:
                    action.execution_control = None
            if result.duration_ms <= 0:
                result.duration_ms = int((time.monotonic() - action_started) * 1000)
            result.number = i
            result.request_id = request_id  # 填充 request_id
            self._attach_action_artifacts(task, result)
            actions_results.append(result)

            if deadline is not None and time.monotonic() >= deadline:
                logger.warning(f"Task timeout after action {i}: task_id={task.task_id}")
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.TIMEOUT,
                    platform=task.platform,
                    started_at=started_at,
                    finished_at=datetime.now(),
                    actions=actions_results,
                    error=timeout_error,
                )

            if cancel_event and cancel_event.is_set():
                logger.info(f"Task cancelled after action {i}: task_id={task.task_id}")
                return TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,
                    status=TaskStatus.CANCELLED,
                    platform=task.platform,
                    started_at=started_at,
                    finished_at=datetime.now(),
                    actions=actions_results,
                    error="Task cancelled by user",
                )

            # 如果动作返回了新的 context（如 start_app），更新后续动作使用的 context
            if result.context is not None:
                context = result.context
                logger.debug(f"Context updated after action {i}: {action.action_type}")

            # 记录动作执行结果
            logger.debug(
                f"Action result: number={i}, type={action.action_type}, "
                f"status={result.status}, duration={result.duration_ms}ms"
            )

            # 全局动作间隔延迟：如果不是最后一个 action，且当前和下一个 action 都不是 wait，则等待
            if i < len(task.actions) - 1:
                current_is_wait = action.action_type == "wait"
                next_action = task.actions[i + 1]
                next_is_wait = next_action.action_type == "wait"
                if not current_is_wait and not next_is_wait:
                    if cancel_event is not None:
                        if cancel_event.wait(self.config.action_step_delay):
                            return TaskResult(task_id=task.task_id, request_id=request_id, status=TaskStatus.CANCELLED, platform=task.platform, started_at=started_at, finished_at=datetime.now(), actions=actions_results, error="Task cancelled by user")

            # 如果动作失败且未配置继续，停止执行
            if result.status != ActionStatus.SUCCESS and not task.metadata.get("continue_on_error"):
                logger.warning(
                    f"Action failed: number={i}, type={action.action_type}, "
                    f"error={result.error}"
                )

                # 获取失败截图
                error_screenshot, error_artifacts = self._capture_error_screenshot(
                    manager, task, context=context
                )

                failed_result = TaskResult(
                    task_id=task.task_id,
                    request_id=request_id,  # 填充 request_id
                    status=TaskStatus.FAILED,
                    platform=task.platform,
                    started_at=started_at,
                    finished_at=datetime.now(),
                    actions=actions_results,
                    error=result.error,
                    error_type=result.error_type,
                    error_screenshot=error_screenshot,
                    artifacts=[artifact for action_result in actions_results for artifact in action_result.artifacts] + error_artifacts,
                )

                # 打印结果（排除截图的 base64 数据）
                log_dict = failed_result.to_dict()
                if log_dict.get('error_screenshot'):
                    log_dict['error_screenshot'] = '<base64_data>'
                if log_dict.get('actions'):
                    for ar in log_dict['actions']:
                        if ar.get('screenshot'):
                            ar['screenshot'] = '<base64_data>'
                        if ar.get('region_screenshot'):
                            ar['region_screenshot'] = '<base64_data>'
                logger.info(f"Task failed: {log_dict}")

                return failed_result

        task.current_action = None
        result = TaskResult(
            task_id=task.task_id,
            request_id=request_id,  # 填充 request_id
            status=TaskStatus.SUCCESS,
            platform=task.platform,
            started_at=started_at,
            finished_at=datetime.now(),
            actions=actions_results,
            artifacts=[artifact for action_result in actions_results for artifact in action_result.artifacts],
        )

        # 打印结果（排除截图的 base64 数据）
        log_dict = result.to_dict()
        if log_dict.get('actions'):
            for ar in log_dict['actions']:
                if ar.get('screenshot'):
                    ar['screenshot'] = '<base64_data>'
                if ar.get('region_screenshot'):
                    ar['region_screenshot'] = '<base64_data>'
        logger.info(f"Task completed: {log_dict}")

        return result

    # ========== 同步/异步执行方法 ==========

    def _execute_task_callback(self, task: Task, cancel_event: threading.Event) -> TaskResult:
        return self._execute_task(task, cancel_event=cancel_event)

    def execute_sync(
        self,
        platform: str,
        actions: list[dict[str, Any]],
        device_id: str | None = None,
        window: dict[str, Any] | None = None,
        execution_domain: str = "task",
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        task = Task.create(
            platform=platform,
            actions=actions,
            device_id=device_id,
            metadata={"window": window} if window else None,
            execution_domain=execution_domain,
            generate_id=False,
            config=config,
        )
        result = self.runtime.task_service.execute_sync(
            task,
            request_id=get_request_id(),
        )
        return result.to_dict(include_task_id=False)

    def execute_remote_sync(
        self,
        platform: str,
        actions: list[dict[str, Any]],
        device_id: str | None = None,
        window: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """执行远程桌面操作，使用独立于普通用例的资源域。"""
        return self.execute_sync(
            platform,
            actions,
            device_id=device_id,
            window=window,
            execution_domain=REMOTE_EXECUTION_DOMAIN,
        )

    def execute_async(
        self,
        platform: str,
        actions: list[dict[str, Any]],
        device_id: str | None = None,
        window: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> tuple[str, str, str | None]:
        task = Task.create(
            platform=platform,
            actions=actions,
            device_id=device_id,
            metadata={"window": window} if window else None,
            generate_id=True,
            config=config,
        )
        task_id, status = self.runtime.task_service.submit_async(
            task,
            request_id=get_request_id(),
            idempotency_key=idempotency_key,
        )
        return task_id, status, self.runtime.task_service.get_request_id(task_id)

    def get_task_result(self, task_id: str) -> dict[str, Any] | None:
        return self.runtime.task_service.get(task_id)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        return self.runtime.task_service.cancel(task_id)

