"""设备版本号一次性查询与注册上报测试。"""

import os
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from worker.config import WorkerConfig
from worker.discovery import version as version_module
from worker.discovery.version import (
    HOST_KEY,
    UNKNOWN_VERSION,
    DeviceVersionCache,
    parse_harmony_version,
    parse_windows_ver,
    query_host_version,
)
from worker.worker import Worker

WIN_VER_OUTPUT = "\r\nMicrosoft Windows [版本 10.0.26100.9711]\r\n\r\n(c) Microsoft Corporation。保留所有权利。\r\n"


def _worker(**config_kwargs) -> Worker:
    """构造只带注册上报所需属性的 Worker。"""
    worker = Worker.__new__(Worker)
    worker.config = WorkerConfig(namespace="meeting_public", **config_kwargs)
    worker.host_info = SimpleNamespace(os_type="windows")
    worker.device_versions = DeviceVersionCache()
    worker.device_monitor = None
    worker.android_devices = []
    worker.ios_devices = []
    worker.port = 8088
    return worker


def test_parse_windows_ver_extracts_full_version() -> None:
    """ver 输出取完整版本号（含修订版本），兼容中文系统与 CRLF。"""
    assert parse_windows_ver(WIN_VER_OUTPUT) == "10.0.26100.9711"
    assert (
        parse_windows_ver("Microsoft Windows [Version 10.0.19045.5965]\n(c) Microsoft Corporation.")
        == "10.0.19045.5965"
    )


def test_parse_windows_ver_without_version_returns_none() -> None:
    """ver 输出里没有版本号时视为解析失败。"""
    assert parse_windows_ver("") is None
    assert parse_windows_ver("命令行选项无效") is None


def test_parse_harmony_version_strips_trailing_sn() -> None:
    """鸿蒙软件版本去掉末尾括号内的 SN，其余内容原样保留。"""
    assert parse_harmony_version("HAD-W24 7.0.0.111(xxxx sn)\r\n") == "HAD-W24 7.0.0.111"
    assert parse_harmony_version("HAD-W24 7.0.0.111 (123ABC)") == "HAD-W24 7.0.0.111"
    assert parse_harmony_version("HAD-W24 7.0.0.111") == "HAD-W24 7.0.0.111"


@pytest.mark.parametrize("output", ["", "   ", None, "[Fail]errNum 106", "error: 106"])
def test_parse_harmony_version_failure_text_returns_none(output) -> None:
    """空输出或 param get 失败文案视为解析失败。"""
    assert parse_harmony_version(output) is None


def test_cache_queries_once_and_retries_failure() -> None:
    """查询成功后不再执行查询命令；失败不缓存，下次上报重试。"""
    cache = DeviceVersionCache()
    calls = []

    def query():
        calls.append(HOST_KEY)
        return None if len(calls) == 1 else "10.0.26100.9711"

    assert cache.get_or_query(HOST_KEY, query) is None
    assert cache.get_or_query(HOST_KEY, query) == "10.0.26100.9711"
    assert cache.get_or_query(HOST_KEY, query) == "10.0.26100.9711"
    assert len(calls) == 2


def test_host_platforms_report_host_version_once() -> None:
    """windows/web 上报宿主机系统版本，多次上报只查询一次。"""
    worker = _worker()

    with patch("worker.worker.query_host_version", return_value="10.0.26100.9711") as query:
        first = worker._build_device_versions({"windows": [], "web": []})
        second = worker._build_device_versions({"windows": []})

    assert first == {"windows": "10.0.26100.9711", "web": "10.0.26100.9711"}
    assert second == {"windows": "10.0.26100.9711"}
    query.assert_called_once_with("windows")


def test_host_platforms_report_unknown_version_when_query_fails() -> None:
    """宿主机版本查询或解析失败时上报 "-"，之后查询成功再上报真实版本。"""
    worker = _worker()

    with patch("worker.worker.query_host_version", side_effect=[None, "10.0.26100.9711"]) as query:
        failed = worker._build_device_versions({"windows": []})
        worker._build_device_versions({"windows": []})

    assert failed == {"windows": UNKNOWN_VERSION}
    assert query.call_count == 2


def test_mobile_platforms_report_version_per_device() -> None:
    """带 SN 的平台按设备上报版本号；失败的上报 "-"，后续上报补查成功后覆盖，不重复查询。"""
    worker = _worker()
    versions = {"pc-002": "HAD-W24 7.0.0.111"}

    with patch(
        "worker.worker.query_device_version",
        side_effect=lambda platform, device_id: versions.get(device_id),
    ) as query:
        first = worker._build_device_versions({"harmony_pc": ["pc-001", "pc-002"]})
        versions["pc-001"] = "HAD-W24 7.0.0.111"
        second = worker._build_device_versions({"harmony_pc": ["pc-001", "pc-002"]})

    assert first == {"harmony_pc": {"pc-001": "-", "pc-002": "HAD-W24 7.0.0.111"}}
    assert second == {"harmony_pc": {"pc-001": "HAD-W24 7.0.0.111", "pc-002": "HAD-W24 7.0.0.111"}}
    assert [call.args for call in query.call_args_list] == [
        ("harmony_pc", "pc-001"),
        ("harmony_pc", "pc-002"),
        ("harmony_pc", "pc-001"),
    ]


def test_report_devices_sends_versions_with_each_registration() -> None:
    """注册请求携带 device_versions（失败为 "-"），并随设备按命名空间拆分。"""
    worker = _worker(namespace_overrides={"harmony_pc": "meeting_av"})
    worker.device_monitor = SimpleNamespace(
        get_all_devices=lambda: {
            "android": [{"udid": "phone-001"}],
            "ios": [{"udid": "iphone-001"}],
            "harmony_mobile": [],
            "harmony_pc": [{"udid": "pc-001"}],
        }
    )
    calls = []
    worker.reporter = SimpleNamespace(
        register_env=lambda **kwargs: calls.append(kwargs) or True
    )
    reported = {
        ("android", "phone-001"): "14",
        ("harmony_pc", "pc-001"): "HAD-W24 7.0.0.111",
    }

    with (
        patch("worker.worker.HostDiscoverer.get_preferred_ip", return_value="10.0.0.1"),
        patch("worker.worker.get_all_script_versions", return_value={}),
        patch("worker.worker.query_host_version", return_value="10.0.26100.9711"),
        patch(
            "worker.worker.query_device_version",
            side_effect=lambda platform, device_id: reported.get((platform, device_id)),
        ),
    ):
        worker._report_devices()

    by_namespace = {call["namespace"]: call for call in calls}
    assert by_namespace["meeting_public"]["device_versions"] == {
        "windows": "10.0.26100.9711",
        "web": "10.0.26100.9711",
        "android": {"phone-001": "14"},
        "ios": {"iphone-001": "-"},
    }
    assert by_namespace["meeting_av"]["device_versions"] == {
        "harmony_pc": {"pc-001": "HAD-W24 7.0.0.111"}
    }


def test_query_failures_return_none_without_raising() -> None:
    """版本查询失败只返回 None（上报 "-"），不能阻断注册上报。"""
    with (
        patch.object(
            version_module.HarmonyDiscoverer,
            "get_cached_device_info",
            side_effect=RuntimeError("读取缓存异常"),
        ),
        patch.object(
            version_module.AndroidDiscoverer, "get_device_property", side_effect=RuntimeError("adb 异常")
        ),
        patch.object(
            version_module.iOSDiscoverer, "get_device_info", side_effect=RuntimeError("go-ios 异常")
        ),
        patch.object(version_module, "run_cmd", side_effect=RuntimeError("命令执行失败")),
    ):
        assert version_module.query_harmony_version("pc-001") is None
        assert version_module.query_android_version("phone-001") is None
        assert version_module.query_ios_version("iphone-001") is None
        assert version_module.query_host_version("windows") is None
        assert version_module.query_host_version("macos") is None


def test_unknown_os_version_values_are_not_reported() -> None:
    """设备未返回系统版本（空值 / Unknown）时视为查询失败。"""
    ios_info = SimpleNamespace(os_version="Unknown")
    with (
        patch.object(version_module.AndroidDiscoverer, "get_device_property", return_value=""),
        patch.object(version_module.iOSDiscoverer, "get_device_info", return_value=ios_info),
    ):
        assert version_module.query_android_version("phone-001") is None
        assert version_module.query_ios_version("iphone-001") is None


@pytest.mark.skipif(os.name != "nt", reason="ver 为 Windows 命令")
def test_windows_host_version_comes_from_ver() -> None:
    """Windows 宿主机版本来自 ver 输出，形如 10.0.26100.9711。"""
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:\.\d+)?", query_host_version("windows"))
