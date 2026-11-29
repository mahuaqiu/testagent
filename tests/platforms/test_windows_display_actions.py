"""Windows 显示控制动作测试（set_dpi/restore_dpi/set_orientation/restore_orientation）。

win_control 是 C 扩展，统一通过 sys.modules 注入 mock 隔离；
DisplayError 需为真实异常类，动作内 `except DisplayError` 才能命中。
"""

import sys
from unittest import mock

import pytest

from worker.config import PlatformConfig
from worker.platforms.windows import WindowsPlatformManager
from worker.task import Action, ActionStatus


class FakeDisplayError(Exception):
    """替代 win_control.display.DisplayError 的真实异常类。"""


@pytest.fixture
def platform() -> WindowsPlatformManager:
    return WindowsPlatformManager(PlatformConfig())


@pytest.fixture
def fake_display(monkeypatch):
    """注入 mock 的 win_control.display 模块，返回 (module, invalidate_mock)。"""
    module = mock.MagicMock()
    module.DisplayError = FakeDisplayError
    for name in ("set_dpi", "restore_dpi", "set_orientation", "restore_orientation"):
        setattr(module, name, mock.MagicMock())

    monkeypatch.setitem(sys.modules, "win_control", mock.MagicMock(display=module))
    monkeypatch.setitem(sys.modules, "win_control.display", module)

    invalidate = mock.MagicMock()
    monkeypatch.setattr("worker.screen.monitor_utils.invalidate_monitors_cache", invalidate)
    return module, invalidate


def test_set_dpi_success(platform, fake_display):
    module, invalidate = fake_display
    action = Action(action_type="set_dpi", scale=125)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    assert "125%" in result.output
    module.set_dpi.assert_called_once_with(125, None)
    invalidate.assert_called_once()


def test_set_dpi_with_monitor_index(platform, fake_display):
    module, _ = fake_display
    action = Action(action_type="set_dpi", scale=150, monitor_index=1)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    module.set_dpi.assert_called_once_with(150, 1)


@pytest.mark.parametrize("scale", [None, 50, 999, "abc"])
def test_set_dpi_invalid_scale(platform, fake_display, scale):
    module, _ = fake_display
    action = Action(action_type="set_dpi", scale=scale)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    module.set_dpi.assert_not_called()


def test_set_dpi_display_error(platform, fake_display):
    module, _ = fake_display
    module.set_dpi.side_effect = FakeDisplayError("缩放比例 110 不受支持")
    action = Action(action_type="set_dpi", scale=110)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    assert "Failed to set DPI scale" in result.error


def test_restore_dpi_success(platform, fake_display):
    module, invalidate = fake_display
    action = Action(action_type="restore_dpi")

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    assert "100%" in result.output
    module.restore_dpi.assert_called_once_with(None)
    invalidate.assert_called_once()


def test_restore_dpi_display_error(platform, fake_display):
    module, _ = fake_display
    module.restore_dpi.side_effect = FakeDisplayError("boom")

    result = platform.execute_action(mock.MagicMock(), Action(action_type="restore_dpi"))

    assert result.status == ActionStatus.FAILED
    assert "Failed to restore DPI scale" in result.error


def test_set_orientation_success(platform, fake_display):
    module, invalidate = fake_display
    action = Action(action_type="set_orientation", degrees=90)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    assert "90 degrees" in result.output
    module.set_orientation.assert_called_once_with(90, None)
    invalidate.assert_called_once()


@pytest.mark.parametrize("degrees", [None, 45, -90, "abc"])
def test_set_orientation_invalid_degrees(platform, fake_display, degrees):
    module, _ = fake_display
    action = Action(action_type="set_orientation", degrees=degrees)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    module.set_orientation.assert_not_called()


def test_set_orientation_display_error(platform, fake_display):
    module, _ = fake_display
    module.set_orientation.side_effect = FakeDisplayError("SetDisplayConfig 失败")

    result = platform.execute_action(
        mock.MagicMock(), Action(action_type="set_orientation", degrees=270)
    )

    assert result.status == ActionStatus.FAILED
    assert "Failed to set orientation" in result.error


def test_restore_orientation_success(platform, fake_display):
    module, invalidate = fake_display
    action = Action(action_type="restore_orientation", monitor_index=1)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    module.restore_orientation.assert_called_once_with(1)
    invalidate.assert_called_once()


def test_restore_orientation_display_error(platform, fake_display):
    module, _ = fake_display
    module.restore_orientation.side_effect = FakeDisplayError("boom")

    result = platform.execute_action(mock.MagicMock(), Action(action_type="restore_orientation"))

    assert result.status == ActionStatus.FAILED
    assert "Failed to restore orientation" in result.error


@pytest.mark.parametrize(
    "action_type, kwargs, func_name",
    [
        ("set_dpi", {"scale": 100}, "set_dpi"),
        ("restore_dpi", {}, "restore_dpi"),
        ("set_orientation", {"degrees": 0}, "set_orientation"),
        ("restore_orientation", {}, "restore_orientation"),
    ],
)
def test_win_control_not_installed(platform, monkeypatch, action_type, kwargs, func_name):
    """未安装 win-control 时统一返回 FAILED + 明确错误信息。"""
    monkeypatch.setitem(sys.modules, "win_control", None)
    monkeypatch.setitem(sys.modules, "win_control.display", None)

    result = platform.execute_action(mock.MagicMock(), Action(action_type=action_type, **kwargs))

    assert result.status == ActionStatus.FAILED
    assert result.error == "win-control module not installed"
