"""
鸿蒙设备发现模块。

通过 HDC 发现连接到本机的鸿蒙设备。
"""

import logging
from dataclasses import dataclass, replace

from worker.discovery.device_info_cache import DeviceInfoCache
from worker.platforms.harmony_hdc import (
    HarmonyHdcWrapper,
    HdcTarget,
    _find_hdc_path,
    list_target_info,
)

logger = logging.getLogger(__name__)

# param get 失败时退出码仍为 0，只在输出里带失败文案（如 errNum 106）
_PARAM_FAILURE_MARKERS = ("fail", "error", "errnum")


def is_param_value(value: str) -> bool:
    """判断 param get 是否取到有效取值（非空且不是失败文案）。"""
    lowered = (value or "").lower()
    return bool(lowered) and not any(marker in lowered for marker in _PARAM_FAILURE_MARKERS)


@dataclass
class HarmonyDeviceInfo:
    """鸿蒙设备信息。"""

    udid: str
    name: str
    model: str
    sys_version: str
    sdk_version: str
    display_size: tuple
    status: str
    device_category: str = "unknown"
    connection_type: str = "unknown"
    connection_status: str = "ready"
    capabilities: tuple[str, ...] = ()

    def is_complete(self) -> bool:
        """设备信息是否完整可缓存。

        形态未知或任一产品参数未取到，说明本次查询不可靠：不缓存，
        留待下轮巡检重新查询。分辨率只用于展示，不参与判断。
        """
        return self.device_category != "unknown" and all(
            is_param_value(value)
            for value in (self.name, self.model, self.sys_version, self.sdk_version)
        )

    def to_dict(self) -> dict:
        """转换为字典。"""
        platform = (
            "harmony_mobile"
            if self.device_category == "mobile"
            else "harmony_pc"
            if self.device_category == "pc"
            else "unknown"
        )
        return {
            "platform": platform,
            "udid": self.udid,
            "name": self.name,
            "model": self.model,
            "sys_version": self.sys_version,
            "sdk_version": self.sdk_version,
            "display_size": self.display_size,
            "status": self.status,
            "device_category": self.device_category,
            "connection_type": self.connection_type,
            "connection_status": self.connection_status,
            "capabilities": list(self.capabilities),
        }


class HarmonyDiscoverer:
    """鸿蒙设备发现器。

    设备信息（型号、系统版本等）按 UDID 缓存：每台设备只在首次发现时查询一次，
    之后的巡检直接复用缓存，只有新设备（新 UDID）才会执行设备信息查询命令。
    """

    # UDID -> 首次发现时查询到的完整设备信息
    _info_cache = DeviceInfoCache()

    @staticmethod
    def check_hdc_available(configured_path: str | None = None) -> bool:
        """检查 HDC 是否可用。"""
        return _find_hdc_path(configured_path) is not None

    @staticmethod
    def list_devices(configured_path: str | None = None) -> list[str]:
        """
        获取已连接的设备 UDID 列表。

        Returns:
            List[str]: 设备 UDID 列表
        """
        try:
            return [target.udid for target in list_target_info(configured_path)]
        except Exception as e:
            logger.warning(f"获取鸿蒙设备列表失败: {e}")
            return []

    @classmethod
    def get_device_info(
        cls,
        udid: str,
        configured_path: str | None = None,
        target: HdcTarget | None = None,
    ) -> HarmonyDeviceInfo | None:
        """
        获取设备详细信息。

        已缓存完整信息的设备直接返回缓存（连接状态取本次 target），不执行查询命令；
        首次发现或上次信息不完整的设备才查询设备，查到完整信息后写入缓存。

        Args:
            udid: 设备 UDID
            configured_path: HDC 工具路径（可选）
            target: 本次 list targets 得到的连接信息（可选）

        Returns:
            HarmonyDeviceInfo | None: 设备信息
        """
        connection_type = target.connection_type if target else "unknown"
        connection_status = target.status if target else "ready"
        cached = cls.get_cached_device_info(udid)
        if cached is not None:
            return replace(
                cached,
                connection_type=connection_type,
                connection_status=connection_status,
            )

        try:
            client = HarmonyHdcWrapper(udid, _find_hdc_path(configured_path))
            device_category = client.device_category()
            capabilities = (
                ("touch", "keyboard", "screenshot")
                if device_category == "mobile"
                else ("mouse", "keyboard", "screenshot")
                if device_category == "pc"
                else ("screenshot",)
            )
            info = HarmonyDeviceInfo(
                udid=udid,
                name=client.product_name(),
                model=client.model(),
                sys_version=client.sys_version(),
                sdk_version=client.sdk_version(),
                display_size=client.display_size(),
                status="online",
                device_category=device_category,
                connection_type=connection_type,
                connection_status=connection_status,
                capabilities=capabilities,
            )
        except Exception as e:
            logger.warning(f"获取设备 [{udid}] 信息失败: {e}")
            return None

        if cls._info_cache.remember(udid, info):
            logger.info(f"鸿蒙设备 [{udid}] 信息已缓存，后续巡检不再查询设备信息")
        return info

    @classmethod
    def get_cached_device_info(cls, udid: str) -> HarmonyDeviceInfo | None:
        """返回已缓存的设备信息，不执行任何查询；未缓存返回 None。"""
        return cls._info_cache.get(udid)

    @classmethod
    def discover(cls, configured_path: str | None = None) -> list[HarmonyDeviceInfo]:
        """
        发现所有鸿蒙设备。

        Returns:
            List[HarmonyDeviceInfo]: 设备信息列表
        """
        if not cls.check_hdc_available(configured_path):
            logger.warning("HDC 工具不可用")
            return []

        devices = []
        for target in list_target_info(configured_path):
            info = cls.get_device_info(target.udid, configured_path, target)
            if info:
                devices.append(info)

        logger.info(f"发现 {len(devices)} 台鸿蒙设备")
        return devices

    @classmethod
    def discover_device(
        cls, udid: str, configured_path: str | None = None
    ) -> HarmonyDeviceInfo | None:
        """
        发现指定设备。

        Args:
            udid: 设备 UDID

        Returns:
            HarmonyDeviceInfo | None: 设备信息
        """
        # 检查设备是否在列表中
        targets = list_target_info(configured_path)
        target = next((item for item in targets if item.udid == udid), None)
        if target is None:
            logger.warning(f"设备 [{udid}] 未在线")
            return None

        return cls.get_device_info(udid, configured_path, target)
