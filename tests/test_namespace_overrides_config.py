"""namespace_overrides 的界面合并与 YAML 块写入。"""

import yaml

from worker.config import WorkerConfig, merge_namespace_overrides, update_namespace_overrides_block

TEMPLATE = """\
# Worker Configuration File
worker:
  id: null                          # Auto-generated, or specify manually
  namespace: meeting_public         # Namespace for categorizing Workers
  # Uses namespace by default; supports platform overrides (android) and device-specific overrides (android/serial).
  # namespace_overrides:
  #   android: meeting_app
  discover_android_devices: false   # Enable Android device discovery

external_services:
  platform_api: "http://192.168.0.99:8000"
"""


def test_merge_writes_shown_platform_and_device_rows() -> None:
    """界面上填了值的行写入规则，留空的行不产生键。"""
    merged = merge_namespace_overrides(
        {},
        {"android": "meeting_app", "harmony_pc": ""},
        {("android", "device-001"): "meeting_gamma", ("android", "device-002"): ""},
    )

    assert merged == {"android": "meeting_app", "android/device-001": "meeting_gamma"}


def test_merge_drops_stale_rules_of_shown_platforms() -> None:
    """已展示的平台以界面为准，旧规则没有对应的行就不保留。"""
    merged = merge_namespace_overrides(
        {"android": "old", "android/gone": "old", "harmony_pc": "meeting_av"},
        {"android": ""},
        {},
    )

    assert merged == {"harmony_pc": "meeting_av"}


def test_merge_keeps_unshown_platforms_and_unknown_keys() -> None:
    """未展示的平台、无法识别的键原样保留，其设备行即使有值也不写入。"""
    merged = merge_namespace_overrides(
        {"ios": "meeting_ios", "ios/device-9": "x", "web": "meeting_web", "android/old": "old"},
        {"android": "meeting_app"},
        {("ios", "device-9"): "changed"},
    )

    assert merged == {
        "ios": "meeting_ios",
        "ios/device-9": "x",
        "web": "meeting_web",
        "android": "meeting_app",
    }


def test_block_leaves_file_unchanged_when_nothing_to_write() -> None:
    assert update_namespace_overrides_block(TEMPLATE, {}) == TEMPLATE


def test_block_inserts_after_namespace_line_and_keeps_comments() -> None:
    updated = update_namespace_overrides_block(
        TEMPLATE, {"android": "meeting_app", "android/serial-001": "meeting_gamma"}
    )

    assert updated == TEMPLATE.replace(
        "  namespace: meeting_public         # Namespace for categorizing Workers\n",
        "  namespace: meeting_public         # Namespace for categorizing Workers\n"
        "  namespace_overrides:\n"
        "    android: meeting_app\n"
        "    android/serial-001: meeting_gamma\n",
    )


def test_block_replaces_existing_block_and_keeps_neighbours() -> None:
    original = (
        "# Worker Configuration File\n"
        "worker:\n"
        "  namespace: meeting_public\n"
        "  namespace_overrides:\n"
        "    android: meeting_app\n"
        "    android/old: meeting_old\n"
        "  # Enable Android device discovery\n"
        "  discover_android_devices: false\n"
        "\n"
        "external_services:\n"
        "  platform_api: http://10.0.0.1:8000\n"
    )

    updated = update_namespace_overrides_block(original, {"harmony_pc": "meeting_av"})

    assert updated == (
        "# Worker Configuration File\n"
        "worker:\n"
        "  namespace: meeting_public\n"
        "  namespace_overrides:\n"
        "    harmony_pc: meeting_av\n"
        "  # Enable Android device discovery\n"
        "  discover_android_devices: false\n"
        "\n"
        "external_services:\n"
        "  platform_api: http://10.0.0.1:8000\n"
    )


def test_block_removes_existing_block_when_rules_cleared() -> None:
    original = (
        "worker:\n"
        "  namespace: meeting_public\n"
        "  namespace_overrides:\n"
        "    android: meeting_app\n"
        "  discover_android_devices: false\n"
    )

    assert update_namespace_overrides_block(original, {}) == (
        "worker:\n"
        "  namespace: meeting_public\n"
        "  discover_android_devices: false\n"
    )


def test_block_replaces_inline_empty_mapping() -> None:
    original = "worker:\n  namespace: meeting_public\n  namespace_overrides: {}\n  port: 8088\n"

    updated = update_namespace_overrides_block(original, {"ios": "meeting_ios"})

    assert updated == "worker:\n  namespace: meeting_public\n  namespace_overrides:\n    ios: meeting_ios\n  port: 8088\n"


def test_block_output_loads_back_into_worker_config(tmp_path) -> None:
    """写出的块能被正常解析，并按设备级 → 平台级 → 默认解析命名空间。"""
    overrides = {"android": "meeting_app", "android/serial 01": "中 文: x"}
    updated = update_namespace_overrides_block(TEMPLATE, overrides)
    config_path = tmp_path / "worker.yaml"
    config_path.write_text(updated, encoding="utf-8")

    data = yaml.safe_load(updated)
    assert data["worker"]["namespace_overrides"] == overrides
    assert data["external_services"]["platform_api"] == "http://192.168.0.99:8000"

    config = WorkerConfig.from_yaml(str(config_path))
    assert config.get_namespace("windows") == "meeting_public"
    assert config.get_namespace("android", "device-002") == "meeting_app"
    assert config.get_namespace("android", "serial 01") == "中 文: x"


def test_block_ignores_content_without_worker_section() -> None:
    original = "external_services:\n  platform_api: http://10.0.0.1:8000\n"

    assert update_namespace_overrides_block(original, {"android": "meeting_app"}) == original
