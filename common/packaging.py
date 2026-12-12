"""
打包环境检测工具模块。

支持 Nuitka 打包方式。
"""

import contextlib
import logging
import os
import pathlib
import sys

logger = logging.getLogger(__name__)

# 已安装的 uiautomator2 资源定位补丁（None 表示未安装）
_uiautomator2_resource_shim = None


def is_packaged():
    """检测是否在 Nuitka 打包环境中。

    检测逻辑：
    1. Nuitka 打包后会设置 sys.__compiled__ 属性（字符串类型）
    2. 直接使用 getattr 读取全局变量 sys.__compiled__
    3. 额外检查 sys.executable 名称作为后备

    Returns:
        bool: True 表示打包环境，False 表示普通 Python 环境
    """
    # 直接读取 sys.__compiled__（Nuitka 打包后是字符串）
    compiled = getattr(sys, '__compiled__', None)
    if compiled is not None:
        return True

    # 后备检测：检查 executable 名称
    exe_name = os.path.basename(sys.executable).lower()
    if exe_name not in ('python.exe', 'python', 'python3', 'pythonw.exe'):
        return True

    return False


def _resolve_packaged_dir():
    """解析打包环境的应用目录。"""
    return os.path.dirname(sys.executable)


def get_app_dir():
    """获取应用目录（打包环境为 exe 所在目录，开发环境为当前工作目录）。"""
    if is_packaged():
        return _resolve_packaged_dir()
    return os.getcwd()


def get_base_dir():
    """获取项目根目录（打包环境为 exe 所在目录，开发环境为项目根目录）。"""
    if is_packaged():
        return _resolve_packaged_dir()
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def install_uiautomator2_resource_shim() -> bool:
    """让 uiautomator2 定位包内资源（u2.jar、输入法 APK）时返回 pathlib.Path。

    uiautomator2 用 importlib.resources 的 files()/as_file() 取资源路径。Nuitka
    打包后拿到的是 nuitka_resource_reader_files 对象：实现了 __fspath__ 但不是
    pathlib.Path，而 adbutils.sync.push 只接受 Path/str/bytes，首次向设备上传
    u2.jar 时抛 "Invalid src type"，Android 设备服务无法就绪（设备上已有同
    版本 jar 时不走上传，所以只在首次连接暴露）。

    Returns:
        bool: 本次调用是否安装了补丁（已安装时返回 False）
    """
    global _uiautomator2_resource_shim

    from uiautomator2 import utils as u2_utils

    original = u2_utils.with_package_resource
    if original is _uiautomator2_resource_shim:
        return False

    @contextlib.contextmanager
    def with_package_resource_path(filename: str):
        with original(filename) as resource:
            yield pathlib.Path(os.fspath(resource))

    # core/_input 通过 `from uiautomator2.utils import with_package_resource` 按名
    # 导入，只改 utils 模块不影响它们，需要逐模块重绑定
    for module in (
        u2_utils,
        sys.modules.get("uiautomator2.core"),
        sys.modules.get("uiautomator2._input"),
    ):
        if module is not None and getattr(module, "with_package_resource", None) is original:
            module.with_package_resource = with_package_resource_path

    _uiautomator2_resource_shim = with_package_resource_path
    return True
