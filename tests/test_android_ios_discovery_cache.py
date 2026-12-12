"""Android / iOS 设备信息一次性查询缓存测试。"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from worker.discovery.android import AndroidDiscoverer
from worker.discovery.device_info_cache import DeviceInfoCache
from worker.discovery.ios import iOSDiscoverer
from worker.discovery.version import query_android_version, query_ios_version

ANDROID_PROPS = {
    "ro.product.model": "Pixel 8",
    "ro.product.brand": "google",
    "ro.product.manufacturer": "Google",
    "ro.build.version.release": "14",
    "ro.build.version.sdk": "34",
    "ro.product.cpu.abi": "arm64-v8a",
    "ro.sf.lcd_density": "420",
    "ro.product.display_name": "Pixel 8",
}
# get_device_info 对每台设备执行的 getprop 条数
ANDROID_GETPROP_PER_PROBE = len(ANDROID_PROPS)


class FakeGoIOS:
    """记录调用的假 go-ios 客户端。"""

    def __init__(self):
        self.list_calls = 0
        self.info_calls = []
        self.devices = [{"udid": "iphone-001"}]
        self.infos = {
            "iphone-001": {
                "name": "测试机",
                "model": "iPhone14,5",
                "version": "17.5.1",
                "build_version": "22F76",
            }
        }

    def list_devices(self):
        self.list_calls += 1
        return list(self.devices)

    def get_device_info(self, udid):
        self.info_calls.append(udid)
        return self.infos.get(udid)


@pytest.fixture(autouse=True)
def empty_caches(monkeypatch):
    """设备信息缓存是进程级状态，每个用例换上空的独立缓存，结束后自动还原。"""
    monkeypatch.setattr(AndroidDiscoverer, "_info_cache", DeviceInfoCache())
    monkeypatch.setattr(iOSDiscoverer, "_info_cache", DeviceInfoCache())


@pytest.fixture
def adb(empty_caches):
    """替换真实 adb：adb_rows 为 adb devices 的输出，getprop_calls 记录设备信息查询。"""
    fake = SimpleNamespace(
        adb_rows=[("phone-001", "device")],
        props=dict(ANDROID_PROPS),
        getprop_calls=[],
        size_calls=[],
        getprop_error=None,
    )

    def list_all_devices():
        return list(fake.adb_rows)

    def get_device_property(udid, prop):
        fake.getprop_calls.append((udid, prop))
        if fake.getprop_error:
            raise fake.getprop_error
        return fake.props.get(prop, "")

    def get_resolution(udid):
        fake.size_calls.append(udid)
        return "1080x2400"

    with (
        patch.object(AndroidDiscoverer, "check_adb_available", staticmethod(lambda: True)),
        patch.object(AndroidDiscoverer, "list_all_devices", staticmethod(list_all_devices)),
        patch.object(AndroidDiscoverer, "get_device_property", staticmethod(get_device_property)),
        patch.object(AndroidDiscoverer, "get_resolution", staticmethod(get_resolution)),
    ):
        yield fake


@pytest.fixture
def go_ios(empty_caches):
    """替换真实 go-ios 客户端。"""
    fake = FakeGoIOS()
    with patch.object(iOSDiscoverer, "_go_ios_client", fake):
        yield fake


# ========== Android ==========


def test_android_discover_queries_known_device_only_once(adb):
    """首次发现查询一次设备信息，之后的巡检 discover 不再执行 getprop / wm size。"""
    first = AndroidDiscoverer.discover()
    second = AndroidDiscoverer.discover()

    assert [info.udid for info in first] == ["phone-001"]
    assert (first[0].model, first[0].os_version, first[0].sdk_version) == ("Pixel 8", "14", 34)
    assert second == first
    assert len(adb.getprop_calls) == ANDROID_GETPROP_PER_PROBE
    assert adb.size_calls == ["phone-001"]


def test_android_discover_only_queries_new_devices(adb):
    """只有新出现的 UDID 才查询设备信息。"""
    AndroidDiscoverer.discover()
    adb.adb_rows.append(("phone-002", "device"))

    devices = AndroidDiscoverer.discover()

    assert [info.udid for info in devices] == ["phone-001", "phone-002"]
    queried = {udid for udid, _prop in adb.getprop_calls[ANDROID_GETPROP_PER_PROBE:]}
    assert queried == {"phone-002"}
    assert adb.size_calls == ["phone-001", "phone-002"]


def test_android_connection_status_still_comes_from_adb_devices(adb):
    """连接/授权状态每轮照跑 adb devices 实时获取，不受缓存影响，也不触发设备查询。"""
    AndroidDiscoverer.discover()

    adb.adb_rows = [("phone-001", "unauthorized")]
    unauthorized = AndroidDiscoverer.discover()
    adb.adb_rows = [("phone-001", "offline")]
    offline = AndroidDiscoverer.discover()
    adb.adb_rows = []
    assert AndroidDiscoverer.discover() == []
    adb.adb_rows = [("phone-001", "device")]
    online = AndroidDiscoverer.discover()

    assert unauthorized[0].status == "unauthorized"
    assert offline[0].status == "offline"
    assert (online[0].status, online[0].model) == ("online", "Pixel 8")
    assert len(adb.getprop_calls) == ANDROID_GETPROP_PER_PROBE


@pytest.mark.parametrize(
    "missing_prop",
    ["ro.build.version.release", "ro.product.model", "ro.build.version.sdk", "ro.product.cpu.abi"],
)
def test_android_incomplete_info_is_requeried_next_round(adb, missing_prop):
    """有属性未取到时不缓存，下轮巡检重新查询，直到信息完整。"""
    adb.props[missing_prop] = ""
    AndroidDiscoverer.discover()

    assert AndroidDiscoverer.get_cached_device_info("phone-001") is None

    adb.props[missing_prop] = ANDROID_PROPS[missing_prop]
    info = AndroidDiscoverer.discover()[0]

    assert len(adb.getprop_calls) == 2 * ANDROID_GETPROP_PER_PROBE
    assert info.is_complete()
    assert AndroidDiscoverer.get_cached_device_info("phone-001") is not None


def test_android_failed_probe_is_retried_next_round(adb):
    """设备查询失败不缓存，下轮巡检重试。"""
    adb.getprop_error = RuntimeError("device offline")
    assert AndroidDiscoverer.discover() == []

    adb.getprop_error = None
    assert [info.udid for info in AndroidDiscoverer.discover()] == ["phone-001"]
    assert AndroidDiscoverer.get_cached_device_info("phone-001") is not None


def test_android_version_report_reuses_discovery_result_without_querying(adb):
    """版本号上报复用发现流程的查询结果，不会额外执行 getprop。"""
    assert query_android_version("phone-001") is None

    AndroidDiscoverer.discover()
    AndroidDiscoverer.discover()

    assert query_android_version("phone-001") == "14"
    assert query_android_version("phone-999") is None
    assert len(adb.getprop_calls) == ANDROID_GETPROP_PER_PROBE


# ========== iOS ==========


def test_ios_discover_queries_known_device_only_once(go_ios):
    """首次发现查询一次设备信息，之后的巡检只跑 go-ios list。"""
    first = iOSDiscoverer.discover()
    second = iOSDiscoverer.discover()

    assert [info.udid for info in first] == ["iphone-001"]
    assert (first[0].model, first[0].os_version) == ("iPhone 13", "17.5.1")
    assert second == first
    assert go_ios.list_calls == 2
    assert go_ios.info_calls == ["iphone-001"]


def test_ios_discover_only_queries_new_devices(go_ios):
    """只有新出现的 UDID 才查询设备信息。"""
    iOSDiscoverer.discover()
    go_ios.devices.append({"udid": "iphone-002"})
    go_ios.infos["iphone-002"] = {
        "name": "备用机",
        "model": "iPhone15,2",
        "version": "18.1",
        "build_version": "22B83",
    }

    devices = iOSDiscoverer.discover()

    assert [info.udid for info in devices] == ["iphone-001", "iphone-002"]
    assert go_ios.info_calls == ["iphone-001", "iphone-002"]


@pytest.mark.parametrize("incomplete", [{"version": ""}, {"version": "Unknown"}, {"model": "Unknown"}])
def test_ios_incomplete_info_is_requeried_next_round(go_ios, incomplete):
    """机型或系统版本未取到时不缓存，下轮巡检重新查询，直到信息完整。"""
    go_ios.infos["iphone-001"] = incomplete
    iOSDiscoverer.discover()

    assert iOSDiscoverer.get_cached_device_info("iphone-001") is None

    go_ios.infos["iphone-001"] = FakeGoIOS().infos["iphone-001"]
    info = iOSDiscoverer.discover()[0]

    assert go_ios.info_calls == ["iphone-001", "iphone-001"]
    assert info.is_complete()
    assert iOSDiscoverer.get_cached_device_info("iphone-001") is not None


def test_ios_failed_info_is_retried_next_round(go_ios):
    """go-ios 未返回设备信息时不缓存，下轮巡检重试。"""
    go_ios.infos["iphone-001"] = None
    assert iOSDiscoverer.discover() == []

    go_ios.infos["iphone-001"] = FakeGoIOS().infos["iphone-001"]
    assert [info.udid for info in iOSDiscoverer.discover()] == ["iphone-001"]
    assert iOSDiscoverer.get_cached_device_info("iphone-001") is not None


def test_ios_version_report_reuses_discovery_result_without_querying(go_ios):
    """版本号上报复用发现流程的查询结果，不会额外执行 go-ios info。"""
    assert query_ios_version("iphone-001") is None

    iOSDiscoverer.discover()
    iOSDiscoverer.discover()

    assert query_ios_version("iphone-001") == "17.5.1"
    assert query_ios_version("iphone-999") is None
    assert go_ios.info_calls == ["iphone-001"]
