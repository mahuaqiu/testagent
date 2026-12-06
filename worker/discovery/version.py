"""
设备版本号查询模块。

Worker 生命周期内每台设备（含宿主机）只查询一次，之后周期上报沿用缓存，不再
重复执行查询命令：宿主机版本在首次上报时查询一次；移动设备的版本复用设备
发现流程首次发现时的查询结果，本身不执行命令。查询或解析失败时上报
UNKNOWN_VERSION（"-"），下次上报重试。
"""

import logging
import platform
import re
import threading
from collections.abc import Callable

from common.utils import run_cmd
from worker.discovery.android import AndroidDiscoverer
from worker.discovery.harmony import HarmonyDiscoverer, is_param_value
from worker.discovery.ios import iOSDiscoverer

logger = logging.getLogger(__name__)

# 宿主机平台：版本号取宿主机系统版本（Web 由 Windows Worker 提供，与 Windows 相同）
HOST_PLATFORMS = ("windows", "web", "mac")

# 宿主机版本缓存键，与设备 (platform, device_id) 键区分
HOST_KEY = ("host", "os")

# 查询或解析失败时上报的占位版本号
UNKNOWN_VERSION = "-"


def parse_windows_ver(output: str) -> str | None:
    """
    从 ver 命令输出提取版本号。

    Args:
        output: ver 命令输出

    Returns:
        str | None: 版本号，如 "Microsoft Windows [Version 10.0.26100.9711]" -> "10.0.26100.9711"；
            输出里没有版本号时返回 None
    """
    match = re.search(r"\d+(?:\.\d+){2,3}", output or "")
    return match.group(0) if match else None


def parse_harmony_version(output: str) -> str | None:
    """
    规范化 const.product.software.version 的输出，去掉末尾括号内的 SN。

    Args:
        output: param get const.product.software.version 的输出

    Returns:
        str | None: 版本号，如 "HAD-W24 7.0.0.111(xxxx sn)" -> "HAD-W24 7.0.0.111"；
            空输出或失败文案返回 None
    """
    if not is_param_value(output):
        return None
    version = re.sub(r"\s*\([^()]*\)\s*$", "", output.strip())
    return version or None


def query_host_version(os_type: str) -> str | None:
    """
    查询宿主机系统版本。

    Args:
        os_type: 宿主机系统类型（windows / macos）

    Returns:
        str | None: 版本号，Windows 为 ver 输出中的版本（如 10.0.26100.9711），
            macOS 为产品版本（如 15.1）；查询失败返回 None
    """
    try:
        if os_type == "windows":
            return parse_windows_ver(run_cmd("ver", shell=True, timeout=10).stdout)
        if os_type == "macos":
            version = run_cmd(["sw_vers", "-productVersion"], timeout=5).stdout.strip()
            return version or platform.mac_ver()[0] or None
    except Exception:
        logger.warning(f"查询宿主机 [{os_type}] 系统版本失败", exc_info=True)
    return None


def query_harmony_version(udid: str) -> str | None:
    """
    读取鸿蒙设备软件版本（const.product.software.version，去掉末尾 SN）。

    复用设备发现流程首次发现时的查询结果，本身不执行任何命令；设备尚未被
    发现或发现时信息不完整则返回 None，由后续巡检补全后再上报。

    Args:
        udid: 设备 UDID

    Returns:
        str | None: 版本号，如 "HAD-W24 7.0.0.111"；未取到返回 None
    """
    try:
        info = HarmonyDiscoverer.get_cached_device_info(udid)
        return parse_harmony_version(info.sys_version) if info else None
    except Exception as e:
        logger.warning(f"读取鸿蒙设备 [{udid}] 版本号失败: {e}")
    return None


def _cached_os_version(info) -> str | None:
    """从缓存的设备信息取系统版本；未缓存或未取到（Unknown）返回 None。"""
    version = (info.os_version if info else "").strip()
    return version if version and version != "Unknown" else None


def query_android_version(udid: str) -> str | None:
    """
    读取 Android 设备系统版本（ro.build.version.release）。

    复用设备发现流程首次发现时的查询结果，本身不执行任何命令；设备尚未被
    发现或发现时信息不完整则返回 None，由后续巡检补全后再上报。

    Args:
        udid: 设备 UDID

    Returns:
        str | None: 版本号，如 "14"；未取到返回 None
    """
    try:
        return _cached_os_version(AndroidDiscoverer.get_cached_device_info(udid))
    except Exception as e:
        logger.warning(f"读取 Android 设备 [{udid}] 版本号失败: {e}")
    return None


def query_ios_version(udid: str) -> str | None:
    """
    读取 iOS 设备系统版本（go-ios 读取的 ProductVersion）。

    复用设备发现流程首次发现时的查询结果，本身不执行任何命令；设备尚未被
    发现或发现时信息不完整则返回 None，由后续巡检补全后再上报。

    Args:
        udid: 设备 UDID

    Returns:
        str | None: 版本号，如 "17.5.1"；未取到返回 None
    """
    try:
        return _cached_os_version(iOSDiscoverer.get_cached_device_info(udid))
    except Exception as e:
        logger.warning(f"读取 iOS 设备 [{udid}] 版本号失败: {e}")
    return None


def query_device_version(platform: str, device_id: str) -> str | None:
    """
    读取移动/鸿蒙设备系统版本（复用设备发现流程的查询结果）。

    Args:
        platform: 设备平台（android / ios / harmony_mobile / harmony_pc）
        device_id: 设备 UDID

    Returns:
        str | None: 版本号；不支持的平台或未取到返回 None
    """
    if platform in ("harmony_mobile", "harmony_pc"):
        return query_harmony_version(device_id)
    if platform == "android":
        return query_android_version(device_id)
    if platform == "ios":
        return query_ios_version(device_id)
    return None


class DeviceVersionCache:
    """设备版本号一次性缓存：同一键只查询一次，查询成功后不再执行查询命令。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._versions: dict[tuple[str, str], str] = {}

    def get_or_query(self, key: tuple[str, str], query: Callable[[], str | None]) -> str | None:
        """
        返回缓存的版本号，未缓存时执行 query 查询一次。

        查询失败不缓存，下次上报时重试；查询期间持锁，并发上报不会重复查询。

        Args:
            key: 缓存键，宿主机为 HOST_KEY，设备为 (platform, device_id)
            query: 版本号查询函数

        Returns:
            str | None: 版本号，查询失败返回 None
        """
        with self._lock:
            if key not in self._versions:
                version = query()
                if version:
                    self._versions[key] = version
            return self._versions.get(key)
