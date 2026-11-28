"""Windows 桌面按键动作测试。"""

import sys
from unittest.mock import Mock, patch

import pyautogui
import pytest

import worker.platforms.windows as windows_platform
from worker.config import PlatformConfig
from worker.platforms import pressed_key_registry
from worker.platforms.windows import WindowsPlatformManager


class _FakePlatformModule:
    """pyautogui.platformModule 替身：记录按下/释放序列，可指定失败键。"""

    def __init__(self, fail_on: set[str] | None = None) -> None:
        self.downs: list[str] = []
        self.ups: list[str] = []
        self.fail_on = fail_on or set()

    def _keyDown(self, key: str) -> None:  # noqa: N802 -- 对齐 pyautogui 内部 API 命名
        if key in self.fail_on:
            raise RuntimeError(f"keyDown failed: {key}")
        self.downs.append(key)

    def _keyUp(self, key: str) -> None:  # noqa: N802 -- 对齐 pyautogui 内部 API 命名
        self.ups.append(key)


@pytest.fixture(autouse=True)
def _isolate_pressed_key_registry(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """按键登记落盘重定向到临时目录，避免测试写入 data/pressed_keys.json。"""
    monkeypatch.setattr(
        pressed_key_registry,
        "get_registry_path",
        lambda: str(tmp_path / "pressed_keys.json"),
    )
    yield
    pressed_key_registry._holds.clear()
    pressed_key_registry._inflight.clear()


def test_ctrl_alt_delete_uses_windows_send_sas() -> None:
    manager = WindowsPlatformManager(PlatformConfig())
    sas = Mock()

    with (
        patch.object(sys, "platform", "win32"),
        patch("worker.platforms.windows.ctypes.WinDLL", return_value=sas, create=True) as load,
    ):
        manager.press("ctrl+alt+delete")

    load.assert_called_once_with("sas.dll")
    sas.SendSAS.assert_called_once_with(True)


def test_windows_key_alias_uses_pyautogui_winleft(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = WindowsPlatformManager(PlatformConfig())
    fake = _FakePlatformModule()
    monkeypatch.setattr(pyautogui, "platformModule", fake)

    manager.press("win+e")

    assert fake.downs == ["winleft", "e"]
    assert fake.ups == ["e", "winleft"]


def test_windows_legacy_style_raises_with_hint() -> None:
    manager = WindowsPlatformManager(PlatformConfig())
    with pytest.raises(ValueError, match="Playwright"):
        manager.press("Control+A")


def test_windows_unknown_key_raises() -> None:
    manager = WindowsPlatformManager(PlatformConfig())
    with pytest.raises(ValueError, match="未知按键名"):
        manager.press("arrowup")


def test_windows_combo_function_key_first_rejected() -> None:
    manager = WindowsPlatformManager(PlatformConfig())
    with pytest.raises(ValueError, match="不是修饰键"):
        manager.press("a+ctrl")


def test_windows_ctrl_a_presses_and_releases_in_reverse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = WindowsPlatformManager(PlatformConfig())
    fake = _FakePlatformModule()
    monkeypatch.setattr(pyautogui, "platformModule", fake)

    manager.press("ctrl+a")

    assert fake.downs == ["ctrl", "a"]
    assert fake.ups == ["a", "ctrl"]


def test_windows_hotkey_releases_pressed_keys_when_keydown_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """组合键中途 keyDown 抛异常：finally 必须抬起已按下的修饰键。"""
    manager = WindowsPlatformManager(PlatformConfig())
    fake = _FakePlatformModule(fail_on={"a"})
    monkeypatch.setattr(pyautogui, "platformModule", fake)

    with pytest.raises(RuntimeError, match="keyDown failed: a"):
        manager.press("ctrl+a")

    assert fake.downs == ["ctrl"]  # a 未按成功
    assert fake.ups == ["ctrl"]  # 已按下的 ctrl 被兜底抬起


def test_windows_long_press_records_and_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    """长按登记（落盘）在正常释放后清除。"""
    manager = WindowsPlatformManager(PlatformConfig())
    downs: list[str] = []
    ups: list[str] = []
    monkeypatch.setattr(pyautogui, "keyDown", lambda key: downs.append(key))
    monkeypatch.setattr(pyautogui, "keyUp", lambda key: ups.append(key))
    monkeypatch.setattr(windows_platform.time, "sleep", lambda seconds: None)

    manager.press_for_duration("a", 500)

    assert downs == ["a"] and ups == ["a"]
    assert not pressed_key_registry._holds
    assert not pressed_key_registry._inflight


def test_windows_long_press_keeps_record_when_release_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """长按 finally 中 keyUp 失败：登记保留待 flush/sweep 兜底。"""
    manager = WindowsPlatformManager(PlatformConfig())
    monkeypatch.setattr(pyautogui, "keyDown", lambda key: None)

    def _broken_key_up(key: str) -> None:
        raise RuntimeError("keyUp failed")

    monkeypatch.setattr(pyautogui, "keyUp", _broken_key_up)
    monkeypatch.setattr(windows_platform.time, "sleep", lambda seconds: None)

    with pytest.raises(RuntimeError, match="keyUp failed"):
        manager.press_for_duration("a", 500)

    holds = list(pressed_key_registry._holds.values())
    assert len(holds) == 1
    assert holds[0]["kind"] == "local-windows"
    assert holds[0]["keys"] == ["a"]
