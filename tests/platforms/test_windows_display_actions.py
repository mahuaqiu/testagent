"""Windows 系统控制动作测试（分辨率/DPI/方向/音量/音频设备）。

win_control 是 C 扩展，统一通过 sys.modules 注入 mock 隔离；
DisplayError/AudioError 需为真实异常类，动作内 `except ...` 才能命中。

只注入 win_control 根模块、不注入 win_control.display/audio：display/audio 是 .pyd
初始化时挂在 win_control 模块对象上的属性而非真实子模块文件，Nuitka 打包后
`from win_control.display import ...` 会 ModuleNotFoundError，动作必须 import win_control
后按属性访问。
"""

import importlib
import sys
from unittest import mock

import pytest

from worker.config import PlatformConfig
from worker.platforms.windows import WindowsPlatformManager
from worker.task import Action, ActionStatus


class FakeDisplayError(Exception):
    """替代 win_control.display.DisplayError 的真实异常类。"""


class FakeAudioError(Exception):
    """替代 win_control.audio.AudioError 的真实异常类。"""


def _inject_win_control(monkeypatch, submodule: str, module) -> None:
    """只注册 win_control 根模块，并确保 <submodule> 不在 sys.modules 里。"""
    monkeypatch.setitem(sys.modules, "win_control", mock.MagicMock(**{submodule: module}))
    monkeypatch.delitem(sys.modules, f"win_control.{submodule}", raising=False)


@pytest.fixture
def platform() -> WindowsPlatformManager:
    return WindowsPlatformManager(PlatformConfig())


@pytest.fixture
def fake_display(monkeypatch):
    """注入 mock 的 win_control.display，返回 (module, invalidate_mock)。"""
    module = mock.MagicMock()
    module.DisplayError = FakeDisplayError
    for name in ("set_resolution", "set_dpi", "restore_dpi", "set_orientation", "restore_orientation"):
        setattr(module, name, mock.MagicMock())

    _inject_win_control(monkeypatch, "display", module)

    invalidate = mock.MagicMock()
    monkeypatch.setattr("worker.screen.monitor_utils.invalidate_monitors_cache", invalidate)
    return module, invalidate


@pytest.fixture
def fake_audio(monkeypatch):
    """注入 mock 的 win_control.audio，返回 module。"""
    module = mock.MagicMock()
    module.AudioError = FakeAudioError
    for name in ("set_volume", "enable_device", "disable_device"):
        setattr(module, name, mock.MagicMock())

    _inject_win_control(monkeypatch, "audio", module)
    return module


def test_set_resolution_success(platform, fake_display):
    display, invalidate = fake_display
    action = Action(action_type="set_resolution", width=1920, height=1080, monitor_index=1)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    assert "1920x1080" in result.output
    display.set_resolution.assert_called_once_with(1920, 1080, 1)
    invalidate.assert_called_once()


@pytest.mark.parametrize(
    "action",
    [
        Action(action_type="set_resolution"),
        Action(action_type="set_resolution", width=1920),
    ],
)
def test_set_resolution_requires_width_and_height(platform, fake_display, action):
    display, invalidate = fake_display

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    assert result.error == "width and height are required"
    display.set_resolution.assert_not_called()
    invalidate.assert_not_called()


def test_set_resolution_display_error(platform, fake_display):
    display, _ = fake_display
    display.set_resolution.side_effect = FakeDisplayError("不支持该分辨率")

    action = Action(action_type="set_resolution", width=1920, height=1080)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    assert "Failed to set resolution" in result.error


def test_set_dpi_success(platform, fake_display):
    module, invalidate = fake_display
    action = Action(action_type="set_dpi", value=125)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    assert "125%" in result.output
    module.set_dpi.assert_called_once_with(125, None)
    invalidate.assert_called_once()


def test_set_dpi_with_monitor_index(platform, fake_display):
    module, _ = fake_display
    action = Action(action_type="set_dpi", value=150, monitor_index=1)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    module.set_dpi.assert_called_once_with(150, 1)


@pytest.mark.parametrize("value", [None, 50, 999, "abc"])
def test_set_dpi_invalid_scale(platform, fake_display, value):
    module, _ = fake_display
    action = Action(action_type="set_dpi", value=value)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    module.set_dpi.assert_not_called()


def test_set_dpi_display_error(platform, fake_display):
    module, _ = fake_display
    module.set_dpi.side_effect = FakeDisplayError("缩放比例 110 不受支持")
    action = Action(action_type="set_dpi", value=110)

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
    action = Action(action_type="set_orientation", value=90)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    assert "90 degrees" in result.output
    module.set_orientation.assert_called_once_with(90, None)
    invalidate.assert_called_once()


@pytest.mark.parametrize("value", [None, 45, -90, "abc"])
def test_set_orientation_invalid_degrees(platform, fake_display, value):
    module, _ = fake_display
    action = Action(action_type="set_orientation", value=value)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    module.set_orientation.assert_not_called()


def test_set_orientation_display_error(platform, fake_display):
    module, _ = fake_display
    module.set_orientation.side_effect = FakeDisplayError("SetDisplayConfig 失败")

    result = platform.execute_action(
        mock.MagicMock(), Action(action_type="set_orientation", value=270)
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


def test_set_volume_success(platform, fake_audio):
    action = Action(action_type="set_volume", value=35)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    assert "35" in result.output
    fake_audio.set_volume.assert_called_once_with(35)


@pytest.mark.parametrize("value", [None, -1, 101, "loud"])
def test_set_volume_invalid_value(platform, fake_audio, value):
    action = Action(action_type="set_volume", value=value)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    fake_audio.set_volume.assert_not_called()


def test_set_volume_audio_error(platform, fake_audio):
    fake_audio.set_volume.side_effect = FakeAudioError("音量设置失败")
    action = Action(action_type="set_volume", value=35)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    assert "Failed to set volume" in result.error


@pytest.mark.parametrize(
    "state, expected_call",
    [("enable", "enable_device"), ("disabled", "disable_device")],
)
def test_audio_device_success(platform, fake_audio, state, expected_call):
    action = Action(action_type="audio_device", device="扬声器", state=state)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.SUCCESS
    assert "扬声器" in result.output
    getattr(fake_audio, expected_call).assert_called_once_with("扬声器")


@pytest.mark.parametrize(
    "action",
    [
        Action(action_type="audio_device"),
        Action(action_type="audio_device", device="扬声器"),
        Action(action_type="audio_device", state="enable"),
        Action(action_type="audio_device", device="扬声器", state="on"),
    ],
)
def test_audio_device_invalid_params(platform, fake_audio, action):
    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    fake_audio.enable_device.assert_not_called()
    fake_audio.disable_device.assert_not_called()


def test_audio_device_error(platform, fake_audio):
    fake_audio.enable_device.side_effect = FakeAudioError("设备被占用")
    action = Action(action_type="audio_device", device="扬声器", state="enable")

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    assert "Failed to change device state" in result.error


@pytest.mark.parametrize(
    "make_action",
    [
        lambda: Action(action_type="set_resolution", width=1920, height=1080),
        lambda: Action(action_type="set_dpi", value=100),
        lambda: Action(action_type="restore_dpi"),
        lambda: Action(action_type="set_orientation", value=0),
        lambda: Action(action_type="restore_orientation"),
    ],
)
def test_display_submodule_reached_by_attribute_not_from_import(platform, fake_display, make_action):
    """回归：子模块不能通过 `from win_control.display import ...` 拿到。

    Nuitka 打包后 display 是 .pyd 内的虚拟子模块，sys.modules 里没有
    win_control.display，from-import 报 ModuleNotFoundError，会被误报成
    "win-control module not installed"；动作必须 import win_control 后按属性访问。
    """
    with pytest.raises(ImportError):
        importlib.import_module("win_control.display")

    result = platform.execute_action(mock.MagicMock(), make_action())

    assert result.status == ActionStatus.SUCCESS


def test_audio_submodule_reached_by_attribute_not_from_import(platform, fake_audio):
    with pytest.raises(ImportError):
        importlib.import_module("win_control.audio")

    result = platform.execute_action(mock.MagicMock(), Action(action_type="set_volume", value=20))

    assert result.status == ActionStatus.SUCCESS


@pytest.mark.parametrize(
    "action",
    [
        Action(action_type="set_resolution", width=1920, height=1080),
        Action(action_type="set_dpi", value=100),
        Action(action_type="restore_dpi"),
        Action(action_type="set_orientation", value=0),
        Action(action_type="restore_orientation"),
        Action(action_type="set_volume", value=20),
        Action(action_type="audio_device", device="扬声器", state="enable"),
    ],
)
def test_win_control_not_installed(platform, monkeypatch, action):
    """未安装 win-control 时统一返回 FAILED + 明确错误信息（带原始异常，避免误诊）。"""
    monkeypatch.setitem(sys.modules, "win_control", None)
    monkeypatch.delitem(sys.modules, "win_control.display", raising=False)
    monkeypatch.delitem(sys.modules, "win_control.audio", raising=False)

    result = platform.execute_action(mock.MagicMock(), action)

    assert result.status == ActionStatus.FAILED
    assert result.error.startswith("win-control module not installed")
    assert "win_control" in result.error
