"""设置窗口「命名空间归属」的界面测试（离屏运行，不显示真实窗口）。"""

import os

import pytest
import yaml
from PyQt5.QtCore import QPoint
from PyQt5.QtWidgets import QApplication, QMessageBox, QPushButton

import common.autostart
import worker.config
import worker.settings_window
from worker.settings_window import NAMESPACE_SECTION_MAX_HEIGHT, SettingsWindow

BASE_CONFIG = """\
worker:
  namespace: meeting_public         # Namespace for categorizing Workers
  discover_android_devices: true
  discover_harmony_pc_devices: false
external_services:
  platform_api: http://192.168.0.99:8000
  ocr_service: http://192.168.0.99:9021
"""
BOTH_CONFIG = BASE_CONFIG.replace(
    "  discover_harmony_pc_devices: false\n", "  discover_harmony_pc_devices: true\n"
)
ANDROID_DEVICES = {"android": [{"udid": "device-001", "name": "Pixel 6", "model": ""}, {"udid": "device-002"}]}
BOTH_DEVICES = dict(ANDROID_DEVICES, harmony_pc=[])


@pytest.fixture(scope="session")
def app():
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    return QApplication.instance() or QApplication([])


@pytest.fixture
def open_settings(tmp_path, monkeypatch, app):
    """打开设置窗口：配置落在 tmp_path，弹窗和开机自启的数据库读写都被屏蔽。"""
    config_path = tmp_path / "worker.yaml"
    monkeypatch.setattr(worker.config, "get_user_config_path", lambda: str(config_path))
    monkeypatch.setattr(worker.config, "load_log_level", lambda: "INFO")
    monkeypatch.setattr(worker.config, "save_log_level", lambda level: None)
    monkeypatch.setattr(common.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(common.autostart, "set_enabled", lambda enabled: None)
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: QMessageBox.Ok)

    def open(config_text: str = BASE_CONFIG, devices=None):
        config_path.write_text(config_text, encoding="utf-8")
        provider = (lambda: devices) if devices is not None else None
        return SettingsWindow(device_provider=provider), config_path

    return open


def visible_device_keys(window, platform):
    """归属区里某个平台显示出来的设备行。"""
    assert not window._namespace_groups[platform].isHidden()
    return [key for key in window._device_ns_inputs if key[0] == platform]


def save_button_bottom(window) -> int:
    button = next(b for b in window.findChildren(QPushButton) if b.text() == "保存并重启")
    return button.mapTo(window, QPoint(0, button.height())).y()


def test_checked_platforms_show_platform_and_device_rows(open_settings) -> None:
    """只有勾选的平台显示归属行，设备行来自设备快照，占位文字显示沿用的默认值。"""
    window, _ = open_settings(devices=dict(ANDROID_DEVICES, ios=[{"udid": "ios-001"}]))

    assert window._shown_platforms() == ["android"]
    assert window._namespace_groups["android"].isHidden() is False
    assert window._namespace_groups["ios"].isHidden()
    assert visible_device_keys(window, "android") == [("android", "device-001"), ("android", "device-002")]
    assert window._platform_ns_inputs["android"].placeholderText() == "同默认：meeting_public"
    assert window._device_ns_inputs[("android", "device-002")].placeholderText() == "同默认：meeting_public"
    assert window.namespace_scroll.minimumHeight() < NAMESPACE_SECTION_MAX_HEIGHT
    assert window.namespace_hint.text() == "留空沿用上一级（平台用默认，设备用所属平台）"


def test_no_platform_checked_shows_only_guidance(open_settings) -> None:
    config_text = BASE_CONFIG.replace("  discover_android_devices: true\n", "  discover_android_devices: false\n")
    window, _ = open_settings(config_text)

    assert window._shown_platforms() == []
    assert all(group.isHidden() for group in window._namespace_groups.values())
    assert window.namespace_scroll.minimumHeight() == 0
    assert window.namespace_hint.text() == "勾选上方「设备发现」后可为对应平台或设备指定"


def test_unchecking_platform_hides_rows_and_keeps_typed_values(open_settings) -> None:
    """取消勾选隐藏归属行，重新勾选后已填内容还在，设备行的占位文字跟随平台值。"""
    window, _ = open_settings(devices={"android": [{"udid": "device-001"}]})
    window._platform_ns_inputs["android"].setText("  meeting_app  ")

    window.discover_android_checkbox.setChecked(False)
    assert window._namespace_groups["android"].isHidden()
    assert window.namespace_scroll.minimumHeight() == 0

    window.discover_android_checkbox.setChecked(True)
    assert window._namespace_groups["android"].isHidden() is False
    assert window._platform_ns_inputs["android"].text() == "  meeting_app  "
    assert window._ns_values["platforms"]["android"] == "meeting_app"
    assert window._device_ns_inputs[("android", "device-001")].placeholderText() == "同平台：meeting_app"


def test_placeholders_follow_default_namespace(open_settings) -> None:
    window, _ = open_settings(devices={"android": [{"udid": "device-001"}]})

    window.namespace_input.setText("meeting_private")

    assert window._platform_ns_inputs["android"].placeholderText() == "同默认：meeting_private"
    assert window._device_ns_inputs[("android", "device-001")].placeholderText() == "同默认：meeting_private"


def test_disconnected_devices_are_listed_only_with_existing_rule(open_settings) -> None:
    """已断开且没有规则的设备不显示；有规则的即使没连上也要显示，否则无法清除。"""
    config_text = BASE_CONFIG.replace(
        "  discover_android_devices: true\n",
        "  namespace_overrides:\n"
        "    android/old-device: meeting_old\n"
        "  discover_android_devices: true\n",
    )
    window, _ = open_settings(
        config_text,
        devices={
            "android": [
                {"udid": "ghost", "connection_status": "disconnected"},
                {"udid": "device-001", "connection_status": "connected"},
            ]
        },
    )

    assert visible_device_keys(window, "android") == [("android", "device-001"), ("android", "old-device")]
    assert window._device_ns_inputs[("android", "old-device")].text() == "meeting_old"


def test_many_devices_scroll_inside_a_capped_section(open_settings) -> None:
    """设备多时归属区高度封顶，在区内滚动，而不是把窗口越撑越高。"""
    devices = {"android": [{"udid": f"device-{index:03d}", "name": "很长很长的设备名称"} for index in range(9)]}
    window, _ = open_settings(devices=devices)

    assert len(window._device_ns_inputs) == 9
    assert window.namespace_body.sizeHint().height() > NAMESPACE_SECTION_MAX_HEIGHT
    assert window.namespace_scroll.minimumHeight() == NAMESPACE_SECTION_MAX_HEIGHT
    assert window.namespace_scroll.maximumHeight() == NAMESPACE_SECTION_MAX_HEIGHT


def test_device_provider_failure_is_ignored(tmp_path, open_settings) -> None:
    config_path = tmp_path / "worker.yaml"
    config_path.write_text(BASE_CONFIG, encoding="utf-8")

    def broken_provider():
        raise RuntimeError("worker stopped")

    window = SettingsWindow(device_provider=broken_provider)

    assert window._devices == {}
    assert visible_device_keys(window, "android") == []


def test_save_writes_overrides_and_keeps_comments_and_hidden_rules(open_settings) -> None:
    """保存写入归属规则，留空的行不产生键，未勾选平台的规则和原有注释都保留。"""
    config_text = BASE_CONFIG.replace(
        "  discover_android_devices: true\n",
        "  namespace_overrides:\n"
        "    harmony_pc: meeting_av\n"
        "    android/old-device: meeting_old\n"
        "  discover_android_devices: true\n",
    )
    window, config_path = open_settings(config_text, devices=ANDROID_DEVICES)
    window._platform_ns_inputs["android"].setText("meeting_app")
    window._device_ns_inputs[("android", "device-001")].setText("meeting_gamma")
    # device-002 留空；old-device 此刻没连上，把它的旧规则清掉。
    window._device_ns_inputs[("android", "old-device")].setText("")

    window._on_save()

    saved = config_path.read_text(encoding="utf-8")
    assert yaml.safe_load(saved)["worker"]["namespace_overrides"] == {
        "android": "meeting_app",
        "android/device-001": "meeting_gamma",
        "harmony_pc": "meeting_av",
    }
    assert "# Namespace for categorizing Workers" in saved


def test_fallback_save_writes_overrides_into_new_config(open_settings) -> None:
    """配置文件为空时走整体重建分支，归属规则同样写入。"""
    window, config_path = open_settings("")
    window.platform_api_input.setText("http://10.0.0.1:8000")
    window.ocr_service_input.setText("http://10.0.0.1:9021")
    window.discover_android_checkbox.setChecked(True)
    window._platform_ns_inputs["android"].setText("meeting_app")

    window._on_save()

    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["worker"]["namespace_overrides"] == {"android": "meeting_app"}


def test_toggling_platform_while_visible_keeps_section_height(open_settings, monkeypatch, app) -> None:
    """窗口显示期间切换勾选：归属区高度跟着内容变化，不会塌成 0，保存按钮始终在窗口内。"""
    monkeypatch.setattr(worker.settings_window, "_available_screen_height", lambda: 5000)
    window, _ = open_settings(BOTH_CONFIG, devices=BOTH_DEVICES)
    window.show()
    app.processEvents()
    full_height = window.namespace_scroll.minimumHeight()

    assert full_height == window.namespace_body.sizeHint().height()
    assert save_button_bottom(window) <= window.height()

    window.discover_harmony_pc_checkbox.setChecked(False)
    app.processEvents()

    assert window._namespace_groups["harmony_pc"].isHidden()
    assert 0 < window.namespace_scroll.minimumHeight() < full_height
    assert save_button_bottom(window) <= window.height()

    window.discover_harmony_pc_checkbox.setChecked(True)
    app.processEvents()

    assert window.namespace_scroll.minimumHeight() == full_height
    assert save_button_bottom(window) <= window.height()
    window.close()


@pytest.mark.parametrize("screen_height", [600, 728])
def test_window_never_grows_past_the_screen(open_settings, monkeypatch, app, screen_height) -> None:
    """屏幕不够高时收紧归属区并在区内滚动，窗口（含保存按钮）不超出屏幕。"""
    monkeypatch.setattr(worker.settings_window, "_available_screen_height", lambda: screen_height)
    window, _ = open_settings(BOTH_CONFIG, devices=BOTH_DEVICES)
    window.show()
    app.processEvents()

    assert window.height() <= screen_height
    assert save_button_bottom(window) <= window.height()
    if window.namespace_scroll.minimumHeight() < window.namespace_body.sizeHint().height():
        assert window.namespace_scroll.verticalScrollBar().maximum() > 0
    window.close()
