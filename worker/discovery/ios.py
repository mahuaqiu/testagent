"""
iOS 设备发现模块。

使用 go-ios 发现 iOS 设备。
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from worker.discovery.device_info_cache import DeviceInfoCache

if TYPE_CHECKING:
    from worker.platforms.go_ios_client import GoIOSClient

logger = logging.getLogger(__name__)


# iOS 设备型号映射
IOS_DEVICE_MODELS = {
    "iPhone10,1": "iPhone 8",
    "iPhone10,2": "iPhone 8 Plus",
    "iPhone10,3": "iPhone X",
    "iPhone10,4": "iPhone 8",
    "iPhone10,5": "iPhone 8 Plus",
    "iPhone10,6": "iPhone X",
    "iPhone14,2": "iPhone 13 Pro",
    "iPhone14,3": "iPhone 13 Pro Max",
    "iPhone14,4": "iPhone 13 mini",
    "iPhone14,5": "iPhone 13",
    "iPhone15,2": "iPhone 14 Pro",
    "iPhone15,3": "iPhone 14 Pro Max",
    "iPhone15,4": "iPhone 14",
    "iPhone15,5": "iPhone 14 Plus",
    "iPhone16,1": "iPhone 15 Pro",
    "iPhone16,2": "iPhone 15 Pro Max",
    "iPhone16,3": "iPhone 15",
    "iPhone16,4": "iPhone 15 Plus",
}

# 设备分辨率映射
IOS_RESOLUTION_MAP = {
    "iPhone10,1": "750x1334",   # iPhone 8
    "iPhone10,2": "1080x1920",  # iPhone 8 Plus
    "iPhone10,3": "1125x2436",  # iPhone X
    "iPhone10,4": "750x1334",   # iPhone 8 (GSM)
    "iPhone10,5": "1080x1920",  # iPhone 8 Plus (GSM)
    "iPhone10,6": "1125x2436",  # iPhone X (GSM)
    "iPhone14,2": "1170x2532",
    "iPhone14,3": "1284x2778",
    "iPhone14,4": "1080x2340",
    "iPhone14,5": "1170x2532",
    "iPhone15,2": "1179x2556",
    "iPhone15,3": "1290x2796",
    "iPhone15,4": "1170x2532",
    "iPhone15,5": "1284x2778",
    "iPhone16,1": "1179x2556",
    "iPhone16,2": "1290x2796",
    "iPhone16,3": "1170x2532",
    "iPhone16,4": "1284x2778",
}


@dataclass
class iOSDeviceInfo:  # noqa: N801 -- iOS 为 Apple 品牌大小写
    """iOS 设备信息。"""
    udid: str
    name: str
    model: str
    product_type: str
    os_version: str
    build_version: str
    resolution: str
    status: str

    def is_complete(self) -> bool:
        """设备信息是否完整可缓存。

        机型或系统版本未取到（go-ios 未返回时回退为 Unknown）说明本次查询不可靠：
        不缓存，留待下轮巡检重新查询。分辨率由机型表推断，不参与判断。
        """
        return all(value not in ("", "Unknown") for value in (self.product_type, self.os_version))

    def to_dict(self) -> dict:
        """转换为字典。"""
        return {
            "platform": "ios",
            "udid": self.udid,
            "name": self.name,
            "model": self.model,
            "product_type": self.product_type,
            "os_version": self.os_version,
            "build_version": self.build_version,
            "resolution": self.resolution,
            "status": self.status,
        }


class iOSDiscoverer:  # noqa: N801 -- iOS 为 Apple 品牌大小写
    """iOS 设备发现器。

    设备信息（机型、系统版本等）按 UDID 缓存：每台设备只在首次发现时查询一次，
    之后的巡检只跑 go-ios list 判断连接状态，只有新设备（新 UDID）才会查询设备信息。
    """

    _go_ios_client: Optional["GoIOSClient"] = None

    # UDID -> 首次发现时查询到的完整设备信息
    _info_cache = DeviceInfoCache()

    @classmethod
    def set_go_ios_client(cls, client: "GoIOSClient") -> None:
        """设置 GoIOSClient 实例。"""
        cls._go_ios_client = client

    @staticmethod
    def check_go_ios_available() -> bool:
        """检查 go-ios 是否可用。"""
        try:
            from worker.platforms.go_ios_client import GoIOSClient  # noqa: F401 -- 可用性探测
            return True
        except ImportError:
            return False

    @staticmethod
    def list_devices() -> list[str]:
        """获取设备 UDID 列表。"""
        if not iOSDiscoverer._go_ios_client:
            logger.warning("GoIOSClient not initialized")
            return []
        try:
            devices = iOSDiscoverer._go_ios_client.list_devices()
            return [d["udid"] for d in devices if d["udid"]]
        except Exception as e:
            logger.error(f"Failed to list iOS devices: {e}")
            return []

    @staticmethod
    def get_resolution_by_model(product_type: str) -> str:
        """根据设备型号推断分辨率。"""
        return IOS_RESOLUTION_MAP.get(product_type, "Unknown")

    @classmethod
    def get_device_info(cls, udid: str, status: str = "online") -> iOSDeviceInfo | None:
        """
        获取设备详细信息。

        已缓存完整信息的在线设备直接返回缓存，不执行查询；首次发现或上次信息
        不完整的设备才查询设备，查到完整信息后写入缓存。
        """
        if status == "offline":
            return iOSDeviceInfo(
                udid=udid,
                name="Unknown",
                model="Unknown",
                product_type="Unknown",
                os_version="Unknown",
                build_version="Unknown",
                resolution="Unknown",
                status="offline",
            )

        if not iOSDiscoverer._go_ios_client:
            return None

        cached = cls.get_cached_device_info(udid)
        if cached is not None:
            return cached

        try:
            info = iOSDiscoverer._go_ios_client.get_device_info(udid)
            if not info:
                return None
            product_type = info.get("model", "Unknown")
            device_info = iOSDeviceInfo(
                udid=udid,
                name=info.get("name", "Unknown"),
                model=IOS_DEVICE_MODELS.get(product_type, product_type),
                product_type=product_type,
                os_version=info.get("version", "Unknown"),
                build_version=info.get("build_version", "Unknown"),
                resolution=iOSDiscoverer.get_resolution_by_model(product_type),
                status="online",
            )
        except Exception as e:
            logger.error(f"Failed to get device info for {udid}: {e}")
            return None

        if cls._info_cache.remember(udid, device_info):
            logger.info(f"iOS 设备 [{udid}] 信息已缓存，后续巡检不再查询设备信息")
        return device_info

    @classmethod
    def get_cached_device_info(cls, udid: str) -> iOSDeviceInfo | None:
        """返回已缓存的设备信息，不执行任何查询；未缓存返回 None。"""
        return cls._info_cache.get(udid)

    @classmethod
    def discover(cls) -> list[iOSDeviceInfo]:
        """发现所有 iOS 设备。"""
        if not cls._go_ios_client:
            logger.warning("GoIOSClient not initialized, skipping iOS discovery")
            return []

        try:
            devices = cls._go_ios_client.list_devices()
            logger.info(f"iOSDiscoverer: list_devices returned {len(devices)} devices")
            result = []
            for d in devices:
                udid = d["udid"]
                if udid:
                    info = cls.get_device_info(udid)
                    if info:
                        logger.info(f"iOSDiscoverer: found device {udid} ({info.model}, iOS {info.os_version})")
                        result.append(info)
            return result
        except Exception as e:
            logger.error(f"Failed to discover iOS devices: {e}")
            return []

    @classmethod
    def discover_device(cls, udid: str) -> iOSDeviceInfo | None:
        """发现指定设备。"""
        return cls.get_device_info(udid)
