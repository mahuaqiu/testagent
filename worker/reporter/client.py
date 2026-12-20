"""
平台上报客户端。
"""

import base64
import logging

import httpx

from worker.config import WorkerConfig

logger = logging.getLogger(__name__)


class Reporter:
    """
    平台上报客户端。

    负责向配置平台上报 Worker 状态和设备注册信息。
    """

    def __init__(self, config: WorkerConfig):
        """
        初始化上报客户端。

        Args:
            config: Worker 配置
        """
        self.config = config
        self.platform_api = config.platform_api
        self.worker_id = config.id

        self._client = httpx.Client(timeout=10.0,trust_env=False)
        self._enabled = bool(self.platform_api)

        if not self._enabled:
            logger.warning("Platform API not configured, reporting disabled")

    @property
    def enabled(self) -> bool:
        """上报是否启用。"""
        return self._enabled

    def register_env(
        self,
        ip: str,
        port: int,
        devices: dict[str, list[str]],
        namespace: str,
        version: str | None = None,
        config_version: str | None = None,
        scripts: dict[str, str] | None = None,
        device_versions: dict[str, str | dict[str, str]] | None = None,
    ) -> bool:
        """
        调用设备注册接口（新格式）。

        Args:
            ip: 机器 IP 地址
            port: 机器端口
            devices: 设备列表，key 为 device_type，value 为 device_sn 列表
            version: 机器版本（可选）
            config_version: 配置版本（可选）
            scripts: 脚本版本信息（可选）
            device_versions: 设备系统版本号（可选），宿主机平台为版本字符串，
                带 SN 的平台为 {device_id: 版本号}

        Returns:
            bool: 注册是否成功
        """
        if not self._enabled:
            logger.debug("Reporting disabled, skipping env register")
            return True

        try:
            url = f"{self.platform_api}/api/core/env/register"
            payload = {
                "ip": ip,
                "port": str(port),
                "namespace": namespace,
                "version": version,
                "devices": devices,
                "config_version": config_version,
                "scripts": scripts or {},
                "device_versions": device_versions or {},
            }

            response = self._client.post(
                url,
                json=payload,
            )
            response.raise_for_status()

            result = response.json()
            if result.get("status") == "success":
                logger.info(f"Env register sent successfully to {url}")
                return True
            else:
                logger.error(f"Env register failed: {result.get('result', 'Unknown error')}")
                return False

        except httpx.HTTPStatusError as e:
            logger.error(f"Failed to register env (HTTP {e.response.status_code}): {e}")
            return False

        except Exception as e:
            logger.error(f"Failed to register env: {e}")
            return False

    def report_screenshot(
        self,
        ip: str,
        device_type: str,
        device_sn: str | None,
        namespace: str,
        thumbnail: bytes,
        width: int,
        height: int,
    ) -> bool:
        """
        上报设备画面缩略图（设备列表「缩略图模式」）。

        thumbnail 必须是执行机侧压好的小图（见 worker/reporter/thumbnail.py），平台只存不缩。
        设备按注册接口同一套物理身份定位；平台侧同一设备 2 小时内只保存一次，
        间隔内的上报返回 skipped，不算失败。

        Args:
            ip: 机器 IP 地址
            device_type: 设备类型（windows/web/mac/android/ios/harmony_mobile/harmony_pc）
            device_sn: 设备 SN（移动端必填，宿主机平台传 None）
            namespace: 设备注册的命名空间
            thumbnail: JPEG 缩略图字节
            width: 缩略图宽度（像素）
            height: 缩略图高度（像素）

        Returns:
            bool: 平台是否收到（包括被平台节流丢弃）
        """
        if not self._enabled:
            logger.debug("Reporting disabled, skipping screenshot report")
            return True

        try:
            url = f"{self.platform_api}/api/core/env/screenshot/worker"
            payload = {
                "ip": ip,
                "device_type": device_type,
                "device_sn": device_sn,
                "namespace": namespace,
                "image": "data:image/jpeg;base64," + base64.b64encode(thumbnail).decode("ascii"),
                "width": width,
                "height": height,
            }

            response = self._client.post(
                url,
                json=payload,
            )
            response.raise_for_status()
            result = response.json()
            logger.info(
                "平台已响应缩略图上报："
                f"status={result.get('status', 'unknown')} device={device_type}/{device_sn or '-'} "
                f"ip={ip} namespace={namespace} size={width}x{height} bytes={len(thumbnail)}"
            )
            return True

        except httpx.HTTPStatusError as e:
            body = e.response.text[:300].replace("\r", " ").replace("\n", " ")
            logger.warning(
                "平台拒绝缩略图上报："
                f"HTTP {e.response.status_code} device={device_type}/{device_sn or '-'} "
                f"ip={ip} namespace={namespace} response={body}"
            )
        except Exception as e:
            logger.warning(
                "缩略图上报请求失败："
                f"device={device_type}/{device_sn or '-'} ip={ip} namespace={namespace} error={e}"
            )
        return False

    def close(self):
        """关闭客户端连接。"""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
