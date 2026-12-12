"""Nuitka 打包环境下 uiautomator2 资源定位补丁测试。

背景：uiautomator2 通过 importlib.resources 定位 u2.jar / 输入法 APK，Nuitka 下
拿到的不是 pathlib.Path，adbutils.sync.push 上传时报 "Invalid src type"。
"""

import contextlib
import pathlib

from common import packaging


def _u2_resource_modules():
    """按名导入了 with_package_resource 的三个 uiautomator2 模块。"""
    from uiautomator2 import _input as u2_input
    from uiautomator2 import core as u2_core
    from uiautomator2 import utils as u2_utils

    return u2_utils, u2_core, u2_input


def _isolate(monkeypatch) -> None:
    """重置补丁状态，并把三个模块的 with_package_resource 交给 monkeypatch 在测试后还原。"""
    monkeypatch.setattr(packaging, "_uiautomator2_resource_shim", None)
    for module in _u2_resource_modules():
        monkeypatch.setattr(module, "with_package_resource", module.with_package_resource)


class _NuitkaLikeResource:
    """模拟 Nuitka 的 nuitka_resource_reader_files：实现了 __fspath__，但不是 pathlib.Path。"""

    def __init__(self, path: pathlib.Path) -> None:
        self._path = str(path)

    def __fspath__(self) -> str:
        return self._path


def test_shim_converts_non_path_resource_for_all_importers(monkeypatch) -> None:
    """core/_input 按名导入 with_package_resource，三个模块都要拿到返回 Path 的版本。"""
    _isolate(monkeypatch)
    u2_utils, u2_core, u2_input = _u2_resource_modules()
    real_file = pathlib.Path(u2_utils.__file__)

    @contextlib.contextmanager
    def fake_with_package_resource(filename: str):
        yield _NuitkaLikeResource(real_file)

    for module in (u2_utils, u2_core, u2_input):
        monkeypatch.setattr(module, "with_package_resource", fake_with_package_resource)

    assert packaging.install_uiautomator2_resource_shim() is True

    for module in (u2_utils, u2_core, u2_input):
        with module.with_package_resource("assets/u2.jar") as resource:
            assert isinstance(resource, pathlib.Path)
            assert resource == real_file

    # 幂等：重复安装不叠加包裹
    assert packaging.install_uiautomator2_resource_shim() is False


def test_shim_keeps_real_resource_usable(monkeypatch) -> None:
    """普通 Python 环境下补丁保持原行为：仍能定位到真实的 u2.jar。"""
    _isolate(monkeypatch)
    u2_utils, u2_core, u2_input = _u2_resource_modules()

    assert packaging.install_uiautomator2_resource_shim() is True

    for module in (u2_utils, u2_core, u2_input):
        with module.with_package_resource("assets/u2.jar") as resource:
            assert isinstance(resource, pathlib.Path)
            assert resource.is_file()
