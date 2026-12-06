"""
Android 设备发现模块。

通过 ADB 发现连接到本机的 Android 设备。
"""

import logging
import platform
import re
from dataclasses import dataclass, replace
from pathlib import Path

from common.utils import run_cmd
from worker.discovery.device_info_cache import DeviceInfoCache

logger = logging.getLogger(__name__)

# 缓存找到的 ADB 路径
_ADB_PATH: str | None = None


def _find_adb_path() -> str | None:
    """
    查找 ADB 可执行文件路径。

    优先级：
    1. 系统 PATH 中的 adb
    2. tools/adb 目录下的 adb（打包环境）

    Returns:
        str | None: ADB 可执行文件路径，找不到则返回 None
    """
    global _ADB_PATH

    # 如果已经找到，直接返回缓存
    if _ADB_PATH:
        return _ADB_PATH

    # 1. 尝试系统 PATH 中的 adb
    try:
        result = run_cmd(
            ["adb", "version"],
            timeout=5
        )
        if result.returncode == 0:
            _ADB_PATH = "adb"  # 使用系统 PATH
            return _ADB_PATH
    except Exception:
        pass

    # 2. 尝试 tools/adb 目录
    # 获取项目根目录（discovery 目录的上两级）
    project_root = Path(__file__).parent.parent.parent
    tools_adb_dir = project_root / "tools" / "adb"

    if platform.system().lower() == "windows":
        adb_exe = tools_adb_dir / "adb.exe"
    else:
        adb_exe = tools_adb_dir / "adb"

    if adb_exe.exists():
        _ADB_PATH = str(adb_exe)
        return _ADB_PATH

    # 找不到
    return None


def get_adb_cmd(*args: str) -> list[str]:
    """
    构造 ADB 命令列表。

    Args:
        *args: ADB 命令参数

    Returns:
        List[str]: 完整的 ADB 命令列表
    """
    adb_path = _find_adb_path()
    if not adb_path:
        raise RuntimeError("ADB not found in system PATH or tools/adb directory")

    return [adb_path] + list(args)


@dataclass
class AndroidDeviceInfo:
    """Android 设备信息。"""

    udid: str
    name: str
    model: str
    brand: str
    manufacturer: str
    os_version: str
    sdk_version: int
    resolution: str
    density: int
    cpu_abi: str
    status: str  # online / offline / unauthorized

    def is_complete(self) -> bool:
        """设备信息是否完整可缓存。

        任一产品属性未取到（getprop 失败时回退为 Unknown）说明本次查询不可靠：
        不缓存，留待下轮巡检重新查询。分辨率只用于展示，不参与判断。
        """
        return self.sdk_version > 0 and all(
            value not in ("", "Unknown")
            for value in (self.name, self.model, self.brand, self.manufacturer, self.os_version, self.cpu_abi)
        )

    def to_dict(self) -> dict:
        """转换为字典。"""
        return {
            "platform": "android",
            "udid": self.udid,
            "name": self.name,
            "model": self.model,
            "brand": self.brand,
            "manufacturer": self.manufacturer,
            "os_version": self.os_version,
            "sdk_version": self.sdk_version,
            "resolution": self.resolution,
            "density": self.density,
            "cpu_abi": self.cpu_abi,
            "status": self.status,
        }


class AndroidDiscoverer:
    """Android 设备发现器。

    设备信息（型号、系统版本等）按 UDID 缓存：每台设备只在首次发现时查询一次，
    之后的巡检只跑 adb devices 判断连接状态，只有新设备（新 UDID）才会查询设备信息。
    """

    # UDID -> 首次发现时查询到的完整设备信息
    _info_cache = DeviceInfoCache()

    @staticmethod
    def check_adb_available() -> bool:
        """检查 ADB 是否可用。"""
        return _find_adb_path() is not None

    @staticmethod
    def list_devices() -> list[str]:
        """
        获取已连接的设备 UDID 列表。

        Returns:
            List[str]: 设备 UDID 列表
        """
        try:
            result = run_cmd(
                get_adb_cmd("devices"),
                timeout=10
            )

            devices = []
            lines = result.stdout.strip().split("\n")[1:]  # 跳过 "List of devices attached" 行

            for line in lines:
                line = line.strip()
                if not line:
                    continue

                parts = line.split("\t")
                if len(parts) >= 2:
                    udid = parts[0]
                    status = parts[1]
                    if status == "device":  # 只返回在线设备
                        devices.append(udid)

            return devices
        except Exception:
            return []

    @staticmethod
    def list_all_devices() -> list[tuple[str, str]]:
        """
        获取所有设备及其状态。

        Returns:
            List[tuple[str, str]]: (udid, status) 列表
        """
        try:
            result = run_cmd(
                get_adb_cmd("devices"),
                timeout=10
            )

            devices = []
            lines = result.stdout.strip().split("\n")[1:]

            for line in lines:
                line = line.strip()
                if not line:
                    continue

                parts = line.split("\t")
                if len(parts) >= 2:
                    udid = parts[0]
                    status = parts[1]
                    devices.append((udid, status))

            return devices
        except Exception:
            return []

    @staticmethod
    def get_device_property(udid: str, prop: str) -> str:
        """
        获取设备属性。

        Args:
            udid: 设备 UDID
            prop: 属性名称

        Returns:
            str: 属性值
        """
        try:
            result = run_cmd(
                get_adb_cmd("-s", udid, "shell", "getprop", prop),
                timeout=10
            )
            return result.stdout.strip()
        except Exception:
            return ""

    @classmethod
    def get_device_info(cls, udid: str, status: str = "online") -> AndroidDeviceInfo | None:
        """
        获取设备详细信息。

        已缓存完整信息的在线设备直接返回缓存，不执行查询命令；首次发现或上次
        信息不完整的设备才查询设备，查到完整信息后写入缓存。

        Args:
            udid: 设备 UDID
            status: 设备状态（adb devices 输出的状态列）

        Returns:
            AndroidDeviceInfo | None: 设备信息
        """
        if status != "device":
            # 离线或未授权设备，只返回基本信息
            return AndroidDeviceInfo(
                udid=udid,
                name="Unknown",
                model="Unknown",
                brand="Unknown",
                manufacturer="Unknown",
                os_version="Unknown",
                sdk_version=0,
                resolution="Unknown",
                density=0,
                cpu_abi="Unknown",
                status="offline" if status == "offline" else status,
            )

        cached = cls.get_cached_device_info(udid)
        if cached is not None:
            return replace(cached, status="online")

        try:
            # 获取设备属性
            model = AndroidDiscoverer.get_device_property(udid, "ro.product.model")
            brand = AndroidDiscoverer.get_device_property(udid, "ro.product.brand")
            manufacturer = AndroidDiscoverer.get_device_property(udid, "ro.product.manufacturer")
            os_version = AndroidDiscoverer.get_device_property(udid, "ro.build.version.release")
            sdk_version_str = AndroidDiscoverer.get_device_property(udid, "ro.build.version.sdk")
            cpu_abi = AndroidDiscoverer.get_device_property(udid, "ro.product.cpu.abi")
            density_str = AndroidDiscoverer.get_device_property(udid, "ro.sf.lcd_density")
            # 获取设备名称（优先使用 display_name，否则组合 brand + model）
            display_name = AndroidDiscoverer.get_device_property(udid, "ro.product.display_name")
            if display_name:
                name = display_name
            else:
                name = f"{brand} {model}" if brand and model else model or "Unknown"

            # 获取分辨率
            resolution = AndroidDiscoverer.get_resolution(udid)

            info = AndroidDeviceInfo(
                udid=udid,
                name=name or "Unknown",
                model=model or "Unknown",
                brand=brand or "Unknown",
                manufacturer=manufacturer or "Unknown",
                os_version=os_version or "Unknown",
                sdk_version=int(sdk_version_str) if sdk_version_str.isdigit() else 0,
                resolution=resolution,
                density=int(density_str) if density_str.isdigit() else 0,
                cpu_abi=cpu_abi or "Unknown",
                status="online",
            )
        except Exception:
            return None

        if cls._info_cache.remember(udid, info):
            logger.info(f"Android 设备 [{udid}] 信息已缓存，后续巡检不再查询设备信息")
        return info

    @classmethod
    def get_cached_device_info(cls, udid: str) -> AndroidDeviceInfo | None:
        """返回已缓存的设备信息，不执行任何查询；未缓存返回 None。"""
        return cls._info_cache.get(udid)

    @staticmethod
    def get_resolution(udid: str) -> str:
        """
        获取设备分辨率。

        Args:
            udid: 设备 UDID

        Returns:
            str: 分辨率字符串，如 "1080x2400"
        """
        try:
            result = run_cmd(
                get_adb_cmd("-s", udid, "shell", "wm", "size"),
                timeout=10
            )

            # 输出格式: Physical size: 1080x2400
            match = re.search(r"(\d+x\d+)", result.stdout)
            if match:
                return match.group(1)
        except Exception:
            pass

        return "Unknown"

    @classmethod
    def discover(cls) -> list[AndroidDeviceInfo]:
        """
        发现所有 Android 设备。

        Returns:
            List[AndroidDeviceInfo]: 设备信息列表
        """
        if not cls.check_adb_available():
            return []

        devices = []
        all_devices = cls.list_all_devices()

        for udid, status in all_devices:
            info = cls.get_device_info(udid, status)
            if info:
                devices.append(info)

        return devices

    @classmethod
    def discover_device(cls, udid: str) -> AndroidDeviceInfo | None:
        """
        发现指定设备。

        Args:
            udid: 设备 UDID

        Returns:
            AndroidDeviceInfo | None: 设备信息
        """
        all_devices = cls.list_all_devices()

        for device_udid, status in all_devices:
            if device_udid == udid:
                return cls.get_device_info(udid, status)

        return None
