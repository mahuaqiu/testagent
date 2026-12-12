"""鸿蒙设备信息一次性查询缓存测试。"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from worker.discovery import harmony as harmony_module
from worker.discovery.device_info_cache import DeviceInfoCache
from worker.discovery.harmony import HarmonyDiscoverer, is_param_value
from worker.discovery.version import query_harmony_version
from worker.platforms.harmony_hdc import DeviceNotFoundError, HdcTarget

SOFTWARE_VERSION_CMD = "param get const.product.software.version"

DEFAULT_VALUES = {
    "device_category": "pc",
    "product_name": "HAD-W24",
    "model": "HAD-W24",
    "sys_version": "HAD-W24 7.0.0.111(xxxx sn)",
    "sdk_version": "18",
    "display_size": (1920, 1080),
}


class FakeHdcClient:
    """记录 shell 命令的假 HDC 客户端，每个实例代表一次设备信息查询。"""

    def __init__(self, serial, values=None):
        self.serial = serial
        self.values = DEFAULT_VALUES | (values or {})
        self.shell_commands = []

    def _shell(self, command, key):
        self.shell_commands.append(command)
        return self.values[key]

    def device_category(self):
        return self._shell("param get const.product.devicetype", "device_category")

    def product_name(self):
        return self._shell("param get const.product.name", "product_name")

    def model(self):
        return self._shell("param get const.product.model", "model")

    def sys_version(self):
        return self._shell(SOFTWARE_VERSION_CMD, "sys_version")

    def sdk_version(self):
        return self._shell("param get const.ohos.apiversion", "sdk_version")

    def display_size(self):
        self.shell_commands.append("hidumper -s 10 -a screen")
        return self.values["display_size"]


def _target(udid, connection_type="USB", status="Connected"):
    return HdcTarget(udid=udid, connection_type=connection_type, status=status)


@pytest.fixture(autouse=True)
def isolated_discovery(monkeypatch):
    """每个用例独享空的设备信息缓存，并替换真实 HDC 客户端。

    返回的 harness.clients 为已创建的客户端（每个代表一次设备信息查询），
    harness.profiles 可按 UDID 指定不完整的返回值。
    """
    monkeypatch.setattr(HarmonyDiscoverer, "_info_cache", DeviceInfoCache())
    harness = SimpleNamespace(clients=[], profiles={})

    def create_client(serial, hdc_path=None):
        client = FakeHdcClient(serial, harness.profiles.get(serial))
        harness.clients.append(client)
        return client

    monkeypatch.setattr(harmony_module, "HarmonyHdcWrapper", create_client)
    monkeypatch.setattr(harmony_module, "_find_hdc_path", lambda configured_path=None: "hdc")
    yield harness


def test_device_info_is_queried_once_per_device(isolated_discovery):
    """同一设备多次发现只查询一次，连接状态仍取每次 list targets 的结果。"""
    first = HarmonyDiscoverer.get_device_info("pc-001", target=_target("pc-001"))
    second = HarmonyDiscoverer.get_device_info("pc-001", target=_target("pc-001"))
    third = HarmonyDiscoverer.get_device_info(
        "pc-001", target=_target("pc-001", connection_type="WIFI", status="Ready")
    )

    (client,) = isolated_discovery.clients
    assert client.shell_commands.count(SOFTWARE_VERSION_CMD) == 1
    assert second == first
    assert (third.sys_version, third.model) == (first.sys_version, first.model)
    assert (third.connection_type, third.connection_status) == ("WIFI", "Ready")


def test_discover_only_queries_new_devices(isolated_discovery):
    """巡检只对新出现的 UDID 查询设备信息，已有设备不再查询。"""
    targets = [_target("pc-001"), _target("pc-002")]
    with patch.object(harmony_module, "list_target_info", return_value=targets) as list_targets:
        HarmonyDiscoverer.discover()
        HarmonyDiscoverer.discover()
        list_targets.return_value = targets + [_target("pc-003")]
        devices = HarmonyDiscoverer.discover()

    assert list_targets.call_count == 3
    assert [client.serial for client in isolated_discovery.clients] == ["pc-001", "pc-002", "pc-003"]
    assert [device.udid for device in devices] == ["pc-001", "pc-002", "pc-003"]


@pytest.mark.parametrize(
    "incomplete",
    [
        {"device_category": "unknown"},
        {"sys_version": ""},
        {"sys_version": "[Fail]errNum 106"},
        {"model": ""},
    ],
)
def test_incomplete_info_is_requeried_next_round(isolated_discovery, incomplete):
    """形态未知或有参数未取到时不缓存，下轮巡检重新查询，直到信息完整。"""
    isolated_discovery.profiles["pc-001"] = incomplete
    HarmonyDiscoverer.get_device_info("pc-001", target=_target("pc-001"))

    assert HarmonyDiscoverer.get_cached_device_info("pc-001") is None

    del isolated_discovery.profiles["pc-001"]
    info = HarmonyDiscoverer.get_device_info("pc-001", target=_target("pc-001"))

    assert [client.serial for client in isolated_discovery.clients] == ["pc-001", "pc-001"]
    assert info.is_complete()
    assert HarmonyDiscoverer.get_cached_device_info("pc-001") is not None


def test_failed_probe_is_retried_next_round(isolated_discovery, monkeypatch):
    """设备查询失败（如瞬间离线）不缓存，下轮巡检重试。"""
    real_create = harmony_module.HarmonyHdcWrapper
    attempts = []

    def flaky_create(serial, hdc_path=None):
        attempts.append(serial)
        if len(attempts) == 1:
            raise DeviceNotFoundError(f"设备 [{serial}] 未在线")
        return real_create(serial, hdc_path)

    monkeypatch.setattr(harmony_module, "HarmonyHdcWrapper", flaky_create)

    assert HarmonyDiscoverer.get_device_info("pc-001", target=_target("pc-001")) is None
    assert HarmonyDiscoverer.get_device_info("pc-001", target=_target("pc-001")) is not None
    assert len(attempts) == 2


def test_version_report_reuses_discovery_result_without_querying(isolated_discovery):
    """版本号上报复用发现流程的查询结果：整条链路该命令每台设备只执行一次。"""
    with patch.object(harmony_module, "list_target_info", return_value=[_target("pc-001")]):
        HarmonyDiscoverer.discover()
        HarmonyDiscoverer.discover()
        HarmonyDiscoverer.discover()

    assert query_harmony_version("pc-001") == "HAD-W24 7.0.0.111"
    assert query_harmony_version("pc-001") == "HAD-W24 7.0.0.111"
    # 尚未发现的设备不会由版本上报触发查询，等巡检发现后再取
    assert query_harmony_version("pc-999") is None

    (client,) = isolated_discovery.clients
    assert client.shell_commands.count(SOFTWARE_VERSION_CMD) == 1


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("HAD-W24", True),
        ("", False),
        (None, False),
        ("[Fail]errNum 106", False),
        ("error: 106", False),
    ],
)
def test_is_param_value_rejects_failure_text(value, valid):
    assert is_param_value(value) is valid
