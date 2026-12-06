"""设备信息缓存。"""

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)


class DeviceInfoCache:
    """按 UDID 缓存首次发现时查询到的设备信息，Worker 生命周期内有效。

    设备信息（型号、系统版本等）是设备不变量：每台设备只在首次发现时查询一次，
    之后的巡检直接复用缓存，只有新 UDID 才会执行设备信息查询命令。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._infos: dict[str, Any] = {}

    def get(self, udid: str) -> Any | None:
        """返回已缓存的设备信息，未缓存返回 None。"""
        with self._lock:
            return self._infos.get(udid)

    def remember(self, udid: str, info: Any) -> bool:
        """缓存信息完整的设备，返回是否已缓存。

        信息不完整（info.is_complete() 为假）说明本次查询不可靠：不缓存，
        留待下轮巡检重新查询。
        """
        if not info.is_complete():
            return False
        with self._lock:
            self._infos.setdefault(udid, info)
        return True

    def clear(self) -> None:
        """清空缓存。"""
        with self._lock:
            self._infos.clear()
