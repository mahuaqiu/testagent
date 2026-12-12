"""paste 动作执行器测试：按平台分流到 input_text 或剪贴板粘贴。"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from worker.actions import ActionRegistry
from worker.config import PlatformConfig
from worker.platforms.android import AndroidPlatformManager
from worker.task import Action, ActionStatus


class RecordingPlatform:
    """记录 input_text / press 调用的最小平台桩。"""

    def __init__(self, platform: str):
        self.platform = platform
        self.input_calls: list[str] = []
        self.press_calls: list[str] = []

    def input_text(self, text, context=None):
        self.input_calls.append(text)

    def press(self, key, context=None):
        self.press_calls.append(key)


def _execute(platform, payload: dict):
    return ActionRegistry.get("paste").execute(platform, Action.from_dict(payload))


def test_android_paste_routes_to_input_text() -> None:
    """Android 没有系统级 Ctrl+V：paste 走 input_text，不注入组合键。"""
    platform = RecordingPlatform("android")

    result = _execute(platform, {"action_type": "paste", "text": "hello world"})

    assert result.status == ActionStatus.SUCCESS
    assert platform.input_calls == ["hello world"]
    assert platform.press_calls == []


def test_windows_paste_routes_to_input_text() -> None:
    """Windows 保持既有行为：走 input_text。"""
    platform = RecordingPlatform("windows")

    result = _execute(platform, {"action_type": "paste", "text": "hello world"})

    assert result.status == ActionStatus.SUCCESS
    assert platform.input_calls == ["hello world"]
    assert platform.press_calls == []


def test_other_platforms_keep_clipboard_paste(monkeypatch) -> None:
    """未走 input_text 的平台（如 Web）保持原剪贴板 + Ctrl+V 路径不变。"""
    copied: list[str] = []
    fake_pyperclip = SimpleNamespace(copy=copied.append, paste=lambda: "原内容")
    monkeypatch.setattr("worker.actions.coordinate.pyperclip", fake_pyperclip)
    platform = RecordingPlatform("web")

    result = _execute(platform, {"action_type": "paste", "text": "hello world"})

    assert result.status == ActionStatus.SUCCESS
    assert platform.input_calls == []
    assert platform.press_calls == ["ctrl+v"]
    # 粘贴后恢复原剪贴板内容
    assert copied == ["hello world", "原内容"]


def test_paste_requires_text() -> None:
    result = _execute(RecordingPlatform("android"), {"action_type": "paste"})

    assert result.status == ActionStatus.FAILED
    assert result.error == "text is required for paste"


def test_android_paste_reports_input_failure() -> None:
    platform = RecordingPlatform("android")
    platform.input_text = MagicMock(side_effect=RuntimeError("No device context"))

    result = _execute(platform, {"action_type": "paste", "text": "hello"})

    assert result.status == ActionStatus.FAILED
    assert "文本输入失败" in result.error
    assert "No device context" in result.error


def test_android_input_text_uses_uiautomator2_send_keys() -> None:
    """Android 的 input_text 经 uiautomator2 send_keys 注入当前聚焦输入框。"""
    manager = AndroidPlatformManager(PlatformConfig())
    device = MagicMock()

    manager.input_text("你好", device)

    device.send_keys.assert_called_once_with("你好")
