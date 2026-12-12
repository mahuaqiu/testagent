"""移动平台 execute_action 对空 context 的处理：透传给执行器，不做提前拦截。

背景：Android/iOS 曾在 execute_action 入口拦截空 context 并报
"Device context is invalid" / "WDA context is invalid"。任务只含不需要
context 的动作（如纯 wait）时不会创建 context，会被误杀，而其它平台正常。
"""

from unittest.mock import MagicMock

import pytest

from worker.config import PlatformConfig
from worker.platforms.android import AndroidPlatformManager
from worker.platforms.ios import iOSPlatformManager
from worker.task import Action, ActionStatus

_MOBILE_MANAGERS = [AndroidPlatformManager, iOSPlatformManager]


@pytest.mark.parametrize("manager_cls", _MOBILE_MANAGERS)
def test_actions_without_context_requirement_pass_through(manager_cls) -> None:
    """纯 wait 任务不创建 context：动作照常执行，不再被 context 拦截。"""
    result = manager_cls(PlatformConfig()).execute_action(None, Action(action_type="wait", time=0))

    assert result.status == ActionStatus.SUCCESS


@pytest.mark.parametrize("manager_cls", _MOBILE_MANAGERS)
def test_device_actions_without_any_device_report_no_device_context(manager_cls) -> None:
    """没有任何设备连接：由平台方法报 No device context，而不是入口拦截。"""
    result = manager_cls(PlatformConfig()).execute_action(None, Action(action_type="click", x=1, y=2))

    assert result.status == ActionStatus.FAILED
    assert result.error == "No device context"


def test_android_device_actions_fall_back_to_current_device() -> None:
    """context 为空但设备在线：回退到 _current_device 执行。"""
    manager = AndroidPlatformManager(PlatformConfig())
    device = MagicMock()
    manager._device_clients["dev1"] = device
    manager._current_device = "dev1"

    result = manager.execute_action(None, Action(action_type="click", x=10, y=20))

    assert result.status == ActionStatus.SUCCESS
    device.click.assert_called_once_with(10, 20)


def test_ios_device_actions_fall_back_to_current_device() -> None:
    """context 为空但设备在线：回退到 _current_device 执行。"""
    manager = iOSPlatformManager(PlatformConfig())
    client = MagicMock()
    client.press_button.return_value = True
    manager._device_clients["dev1"] = client
    manager._current_device = "dev1"

    result = manager.execute_action(None, Action(action_type="press", value="home"))

    assert result.status == ActionStatus.SUCCESS
    client.press_button.assert_called_once_with("home")


@pytest.mark.parametrize("manager_cls", _MOBILE_MANAGERS)
def test_start_app_without_device_fails_clearly(manager_cls) -> None:
    """start_app 在没有设备时显式失败，不再静默返回成功。"""
    result = manager_cls(PlatformConfig()).execute_action(None, Action(action_type="start_app", value="com.demo"))

    assert result.status == ActionStatus.FAILED
    assert result.error == "No device context"
