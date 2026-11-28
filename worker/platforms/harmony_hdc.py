"""
鸿蒙 HDC 命令封装模块。

提供鸿蒙设备 HDC 命令的封装，参考 hmnextauto 项目实现。
"""

import logging
import os
import re
import subprocess
import threading
import time
import uuid
import weakref
from dataclasses import dataclass

import psutil

from common.packaging import get_base_dir
from common.utils import popen_cmd, run_cmd
from worker.platforms import pressed_key_registry
from worker.platforms.harmony_hdc_process import (
    _normalise_path,
    capture_hdc_processes_before_launch,
    cleanup_stale_records,
    register_launched_processes,
    register_process,
)
from worker.platforms.harmony_keycodes import HARMONY_KEY_MAP

logger = logging.getLogger(__name__)

_HDC_RESTART_LOCK = threading.Lock()
# 设备级截图锁：WeakValueDictionary 保证设备移除后锁不会在映射中长期堆积；
# 使用中的锁被 with 语句强引用，并发调用仍能拿到同一把锁。
_SCREENSHOT_LOCKS: "weakref.WeakValueDictionary[str, threading.Lock]" = (
    weakref.WeakValueDictionary()
)
_SCREENSHOT_LOCKS_LOCK = threading.Lock()


def _get_screenshot_lock(serial: str) -> threading.Lock:
    """获取设备级截图锁，避免并发截图读写同一个远端文件。"""
    with _SCREENSHOT_LOCKS_LOCK:
        lock = _SCREENSHOT_LOCKS.get(serial)
        if lock is None:
            lock = threading.Lock()
            _SCREENSHOT_LOCKS[serial] = lock
        return lock


def _get_screenshot_remote_path(serial: str) -> str:
    """生成每台设备固定的远端截图路径，避免反复创建临时文件。"""
    serial_key = uuid.uuid5(uuid.NAMESPACE_URL, serial or "unknown-device").hex
    return f"/data/local/tmp/zq_worker_screenshot_{serial_key}.jpeg"


def classify_harmony_device(properties: dict[str, str]) -> str:
    """按属性优先级和规范值判断鸿蒙设备形态。"""
    mobile_values = {"phone", "tablet", "watch", "wearable", "mobile"}
    pc_values = {"pc", "desktop", "laptop", "notebook", "computer", "2in1", "2-in-1"}
    for key in (
        "const.product.devicetype",
        "const.product.type",
        "const.product.device_type",
        "const.product.form",
        "const.product.family",
    ):
        value = properties.get(key, "").strip().lower().replace("_", "-")
        if value in mobile_values:
            return "mobile"
        if value in pc_values:
            return "pc"
    return "unknown"


def parse_harmony_display_size(output: str) -> tuple[int, int]:
    """从不同版本的 hidumper 窗口信息中解析屏幕宽高。"""
    patterns = (
        # 手机 RenderService 输出：activeMode: 1260x2720, refreshrate=120
        r"activeMode\s*[:=]\s*(\d+)\s*[xX*×]\s*(\d+)",
        # PC 真机输出：render resolution=3120x2080
        r"render\s+resolution\s*[:=]\s*(\d+)\s*[xX*×]\s*(\d+)",
        r"(?:screen)?width\s*[:=]\s*(\d+).*?(?:screen)?height\s*[:=]\s*(\d+)",
        r"(?:resolution|display(?:\s+\d+)?)?\s*[:=]?\s*(\d+)\s*[xX*×]\s*(\d+)",
        r"(?:bounds|rect)\s*[:=]\s*[\[(]\s*0\s*[, ]+\s*0\s*[, ]+\s*(\d+)\s*[, ]+\s*(\d+)\s*[\])]",
    )
    for pattern in patterns:
        match = re.search(pattern, output, re.IGNORECASE | re.DOTALL)
        if not match:
            continue
        width, height = int(match.group(1)), int(match.group(2))
        if width > 0 and height > 0:
            return (width, height)
    return (0, 0)


def parse_harmony_screen_state(output: str) -> str:
    """解析 RenderService screen 输出中的屏幕电源状态。"""
    match = re.search(r"powerStatus\s*=\s*POWER_STATUS_([A-Z_]+)", output, re.IGNORECASE)
    if match:
        state = match.group(1).upper()
        if state == "ON":
            return "AWAKE"
        if state == "OFF":
            return "SLEEP"
    upper = output.upper()
    for state in ("AWAKE", "INACTIVE", "SLEEP"):
        if state in upper:
            return state
    return "UNKNOWN"


def parse_harmony_interactive_state(output: str) -> int | None:
    """解析 ScreenlockService 输出中的交互状态值，无法判断返回 None。

    真机实测（Mate 60 Pro）：0 = 非交互（AOD 息屏时钟亮屏但合成触摸
    被忽略），2 = 可交互（锁屏界面，触摸有效）。
    多用户 dump 同一字段出现多行时取 userId 最大的条目（活跃用户）。
    """
    matches = list(HARMONY_INTERACTIVE_STATE_PATTERN.finditer(output))
    if not matches:
        return None
    chosen = _pick_active_user_row(matches, "interactiveState")
    try:
        return int(chosen.group("value"))
    except ValueError:
        return None


def parse_harmony_lock_state(output: str) -> bool | None:
    """解析 hidumper ScreenlockService 输出中的锁屏状态，无法判断返回 None。

    多用户 dump 同一字段会出现多行（每个用户一行），取 userId 最大的
    条目（即活跃用户）的锁屏状态。
    """
    matches = list(HARMONY_LOCK_STATE_PATTERN.finditer(output))
    if not matches:
        return None
    chosen = _pick_active_user_row(matches, "screenLocked")
    return chosen.group("value").lower() in ("true", "yes", "locked", "on", "1")


# ScreenlockService 字段行：字段名 + 值 + 行尾剩余内容。多用户 dump 的
# 行尾描述列是 userId（如 "* screenLocked \tfalse\t\t101"）。
HARMONY_INTERACTIVE_STATE_PATTERN = re.compile(
    r"interactiveState\s*(?:\*\s*)?(?P<value>-?\d+)(?P<trailing>[^\n]*)",
    re.IGNORECASE,
)
HARMONY_LOCK_STATE_PATTERN = re.compile(
    r"(?:is\s*)?(?:screen[_\s]?(?:locked|lock[_\s]?state|lock[_\s]?status)|"
    r"lock[_\s]?(?:state|status))\b\s*[:=]?\s*"
    r"(?P<value>true|false|yes|no|locked|unlocked|on|off|1|0)"
    r"(?P<trailing>[^\n]*)",
    re.IGNORECASE,
)


def _pick_active_user_row(matches: list[re.Match[str]], field_label: str) -> re.Match[str]:
    """同一字段出现多行时，取行尾 userId 最大的条目（活跃用户）。

    多用户设备的 ScreenlockService dump 会对每个用户各输出一行
    screenLocked/interactiveState，行尾附带 userId；re.search 默认取
    第一行，可能读到非活跃用户（如 userId=100 的后台用户）的状态。
    行尾没有数字（单用户/旧版本格式）时保持第一行，与历史行为一致。
    """
    if len(matches) == 1:
        return matches[0]

    user_rows = []
    for match in matches:
        numbers = re.findall(r"\d+", match.group("trailing") or "")
        if numbers:
            user_rows.append((int(numbers[-1]), match))
    if not user_rows:
        return matches[0]

    active_user_id, active_row = max(user_rows, key=lambda item: item[0])
    logger.info(
        "ScreenlockService 多用户 dump: %s 共 %d 行，取 userId=%d (活跃用户) 的条目",
        field_label,
        len(matches),
        active_user_id,
    )
    return active_row


# ============================================================================
# 数据类和异常类
# ============================================================================


@dataclass
class CommandResult:
    """命令执行结果。"""

    output: str
    error: str
    exit_code: int


@dataclass
class HdcTarget:
    """HDC target 连接信息。"""

    udid: str
    connection_type: str = "unknown"
    status: str = "unknown"
    detail: str = ""

    @property
    def is_ready(self) -> bool:
        """判断 target 是否处于可执行状态。

        真机 HDC 输出的状态列是 Connected（如华为 MateBook 2in1），
        部分版本/模拟器是 Ready，两者都视为可用。
        """
        return self.status.lower() in {"ready", "connected"}


class HarmonyError(Exception):
    """鸿蒙设备相关异常基类。"""

    pass


class DeviceNotFoundError(HarmonyError):
    """设备未找到异常。"""

    pass


class HdcCommandError(HarmonyError):
    """HDC 命令执行失败异常。"""

    pass


# ============================================================================
# 命令执行基础方法
# ============================================================================


# 允许在疑似瞬态失败（timeout / connection reset 等）时自动重试的命令。
# 只保留只读或幂等操作：动作类命令（如 uitest uiInput、power-shell suspend）
# 可能已在设备侧实际生效，超时重试会把同一动作执行两次。
_HDC_RETRYABLE_SHELL_TOKENS = frozenset({
    "hidumper", "snapshot_display", "ps", "netstat", "top", "cat", "ls",
    "free", "df", "date", "id", "md5sum", "stat",
})
_HDC_RETRYABLE_SHELL_PAIRS = frozenset({
    ("settings", "get"),
    ("param", "get"),
    ("uitest", "dumplayout"),
    ("uitest", "uidump"),
    ("aa", "dump"),
})
_HDC_RETRYABLE_HDC_TOKENS = frozenset({"tlist", "tconn", "wait", "list"})
_HDC_RETRYABLE_HDC_PAIRS = frozenset({
    ("list", "targets"),
    ("fport", "ls"),
    ("file", "recv"),
})


def _is_readonly_hdc_command(args: list[str]) -> bool:
    """判断 HDC 命令是否只读/幂等，仅这类命令允许瞬态失败自动重试。"""
    tokens = list(args)
    # 跳过 -t <serial> 等带值全局选项
    while len(tokens) >= 2 and tokens[0] in ("-t", "-c"):
        tokens = tokens[2:]
    if not tokens:
        return False
    first = tokens[0].lower()
    if first == "shell":
        # shell 命令串可能复合（如 "rm -f x && snapshot_display ..."），
        # 每一段都只读/幂等才允许重试
        segments = re.split(r"&&|\|\||;", tokens[1] if len(tokens) > 1 else "")
        for segment in segments:
            parts = segment.strip().split()
            if not parts:
                continue
            cmd0 = parts[0].lower()
            if cmd0 in _HDC_RETRYABLE_SHELL_TOKENS:
                continue
            pair = (cmd0, parts[1].lower() if len(parts) > 1 else "")
            if pair in _HDC_RETRYABLE_SHELL_PAIRS:
                continue
            if cmd0 == "rm" and len(parts) > 1 and parts[1].lower() == "-f":
                continue
            return False
        return True
    if first in _HDC_RETRYABLE_HDC_TOKENS:
        return True
    pair = (first, tokens[1].lower() if len(tokens) > 1 else "")
    return pair in _HDC_RETRYABLE_HDC_PAIRS


def _hdc_process_env() -> dict[str, str] | None:
    """构造 HDC 子进程环境，把 TMP/TEMP 指向 data/logs/hdc。

    hdc server 的日志（hdc.log）与互斥锁文件（.HDCServer.pid）固定写在
    进程的临时目录（GetTempPathW），不重定向就会散落到系统 TEMP，且
    普通权限与提权进程创建的锁文件互不可访问，导致 server 无法拉起。
    """
    try:
        from worker.constants import DEFAULT_HDC_LOG_DIR_REL

        target = os.path.join(get_base_dir(), *DEFAULT_HDC_LOG_DIR_REL.split("/"))
        os.makedirs(target, exist_ok=True)
        env = dict(os.environ)
        env["TMP"] = target
        env["TEMP"] = target
        return env
    except Exception as exc:
        logger.debug(f"构建 HDC 日志目录失败，使用默认环境: {exc}")
        return None


def _execute_hdc_command(
    hdc_path: str,
    args: list[str],
    timeout: int = 30,
    retries: int = 1,
) -> CommandResult:
    """
    执行 HDC 命令。

    Args:
        hdc_path: HDC 工具路径
        args: 命令参数列表
        timeout: 执行超时时间（秒）

    Returns:
        CommandResult: 命令执行结果
    """
    cmdline = [hdc_path] + args
    logger.debug(f"执行 HDC 命令: {' '.join(cmdline)}")

    last_result = CommandResult("", "命令未执行", -1)
    for attempt in range(max(1, retries + 1)):
        process = None
        baseline_pids = capture_hdc_processes_before_launch(hdc_path)
        launched_at = time.time()
        try:
            process = popen_cmd(
                cmdline,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                env=_hdc_process_env(),
            )
            try:
                register_process(process, hdc_path)
                # HDC 客户端可能在退出前拉起常驻服务，记录其 PID 以便 Worker 退出时回收。
                if getattr(process, "pid", None):
                    register_launched_processes(process.pid, hdc_path, baseline_pids, launched_at)
            except Exception as exc:
                logger.debug("登记 HDC 进程归属失败，不影响命令执行: %s", exc)
            output, error = process.communicate(timeout=timeout)
            try:
                if getattr(process, "pid", None):
                    register_launched_processes(process.pid, hdc_path, baseline_pids, launched_at)
                cleanup_stale_records()
            except Exception as exc:
                logger.debug("更新 HDC 进程归属失败，不影响命令执行: %s", exc)
            last_result = CommandResult(
                output.decode("utf-8", errors="ignore"),
                error.decode("utf-8", errors="ignore"),
                process.returncode,
            )
            combined = f"{last_result.output}\n{last_result.error}".lower()
            transient = any(
                marker in combined
                for marker in (
                    "timeout",
                    "temporarily",
                    "connection reset",
                    "service unavailable",
                )
            )
            # 仅只读/幂等命令允许瞬态失败重试；动作类命令可能已在设备侧
            # 实际生效，重试会把同一动作执行两次。
            if (
                last_result.exit_code == 0
                or not transient
                or not _is_readonly_hdc_command(args)
                or attempt >= retries
            ):
                return last_result
        except subprocess.TimeoutExpired:
            if process is not None:
                process.kill()
                try:
                    process.communicate()
                except Exception:
                    pass
                try:
                    if getattr(process, "pid", None):
                        register_launched_processes(process.pid, hdc_path, baseline_pids, launched_at)
                    cleanup_stale_records()
                except Exception as exc:
                    logger.debug("超时后更新 HDC 进程归属失败: %s", exc)
            last_result = CommandResult("", "命令执行超时", -1)
            # 同输出瞬态失败：动作类命令超时可能已实际生效，不自动重试
            if attempt >= retries or not _is_readonly_hdc_command(args):
                return last_result
        except Exception as exc:
            last_result = CommandResult("", str(exc), -1)
            if attempt >= retries:
                return last_result
        time.sleep(0.2 * (attempt + 1))
    return last_result


def _kill_foreign_hdc_server(hdc_path: str) -> bool:
    """结束占用 HDC 端口的外来 hdc server，返回是否有进程被结束。

    hdc 的 start -r / kill 依赖 pid 文件识别 server；server 由不同的
    TMP/TEMP 环境启动（如手工在系统 TEMP 下启动过）时 pid 文件对不上，
    hdc 会拒绝操作（E002101），新环境的 server 永远无法接管端口。
    只结束可执行路径与当前 hdc 一致的监听进程，避免误伤其它程序。
    """
    try:
        port = int(os.environ.get("OHOS_HDC_SERVER_PORT") or "8710")
    except ValueError:
        port = 8710
    expected_path = _normalise_path(hdc_path)

    try:
        connections = psutil.net_connections(kind="inet")
    except psutil.Error as exc:
        logger.warning("扫描 HDC server 端口失败: %s", exc)
        return False

    victims: list[int] = []
    for connection in connections:
        if connection.status != psutil.CONN_LISTEN or not connection.laddr:
            continue
        if int(connection.laddr.port) != port or not connection.pid:
            continue
        try:
            process = psutil.Process(int(connection.pid))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError) as exc:
            logger.warning("无法确认端口 %s 占用进程身份: pid=%s, %s", port, connection.pid, exc)
            continue
        if _normalise_path(process.exe()) != expected_path:
            logger.warning("端口 %s 被非本项目 HDC 进程占用，跳过: pid=%s", port, connection.pid)
            continue
        victims.append(int(connection.pid))

    killed = False
    for pid in victims:
        try:
            psutil.Process(pid).kill()
            killed = True
            logger.warning("已结束异环境 HDC server: pid=%s", pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError) as exc:
            logger.error("结束异环境 HDC server 失败（提权启动的需在任务管理器手工结束）: pid=%s, %s", pid, exc)
    return killed


def _has_unmanaged_server_marker(result: CommandResult) -> bool:
    """判断 HDC 输出是否为 pid 文件不匹配导致的 server 操作失败。"""
    combined = f"{result.output}\n{result.error}"
    return "E002101" in combined or "Read pid file failed" in combined


def restart_hdc_server(hdc_path: str) -> CommandResult:
    """重启 HDC server，并把命令输出写入 Worker 日志。"""
    with _HDC_RESTART_LOCK:
        logger.warning("执行 HDC server 重启: %s start -r", hdc_path)
        result = _execute_hdc_command(
            hdc_path,
            ["start", "-r"],
            timeout=30,
            retries=0,
        )
        if _has_unmanaged_server_marker(result):
            logger.warning("HDC start -r 遇到异环境残留 server，按端口回收后重启: %r", result.output)
            if _kill_foreign_hdc_server(hdc_path):
                result = _execute_hdc_command(
                    hdc_path,
                    ["start"],
                    timeout=30,
                    retries=0,
                )
        logger.info(
            "HDC start -r 结果: exit_code=%s, stdout=%r, stderr=%r",
            result.exit_code,
            result.output,
            result.error,
        )
        return result


def _find_hdc_path(configured_path: str | None = None) -> str | None:
    """
    查找 HDC 工具路径。

    查找顺序：
    1. tools/hdc/hdc.exe（优先）
    2. 系统 PATH 中的 hdc

    Returns:
        Optional[str]: HDC 工具路径，未找到则返回 None
    """
    def resolve_candidate(candidate: str) -> str | None:
        """解析 hdc.exe、SDK 根目录或 command-line-tools 根目录。"""
        if not os.path.isabs(candidate):
            candidate = os.path.join(get_base_dir(), candidate)
        if os.path.isfile(candidate):
            return candidate
        if not os.path.isdir(candidate):
            return None

        candidates = (
            os.path.join(candidate, "hdc.exe"),
            os.path.join(candidate, "toolchains", "hdc.exe"),
            os.path.join(candidate, "sdk", "default", "openharmony", "toolchains", "hdc.exe"),
        )
        return next((path for path in candidates if os.path.isfile(path)), None)

    if configured_path:
        resolved = resolve_candidate(configured_path)
        if resolved:
            logger.debug(f"使用配置中的 HDC: {resolved}")
            return resolved
        logger.warning(f"配置的 HDC 不存在或无法识别: {configured_path}")

    # 优先查找仓库内置 HDC。
    base_dir = get_base_dir()
    tools_hdc_path = os.path.join(base_dir, "tools", "hdc", "hdc.exe")

    if os.path.isfile(tools_hdc_path):
        logger.debug(f"使用 tools 目录中的 HDC: {tools_hdc_path}")
        return tools_hdc_path

    # 支持通过 SDK 根目录环境变量使用 DevEco/OpenHarmony SDK 自带 HDC。
    # 环境变量既可以直接指向 hdc.exe，也可以指向 SDK 根目录。
    sdk_env_names = ("HDC_PATH", "OHOS_SDK_HOME", "HARMONY_SDK_HOME", "DEVECO_SDK_HOME")
    sdk_suffix = os.path.join("sdk", "default", "openharmony", "toolchains", "hdc.exe")
    for env_name in sdk_env_names:
        env_value = os.environ.get(env_name)
        if not env_value:
            continue
        env_candidate = resolve_candidate(env_value)
        if env_candidate is None:
            env_candidate = env_value if env_value.lower().endswith("hdc.exe") else os.path.join(env_value, sdk_suffix)
        if os.path.isfile(env_candidate):
            logger.debug(f"使用 SDK 环境变量 {env_name} 中的 HDC: {env_candidate}")
            return env_candidate

    # 查找系统 PATH 中的 hdc
    # Windows 使用 where 命令，Linux/Mac 使用 which 命令
    try:
        if os.name == "nt":
            result = run_cmd(
                ["where", "hdc"], capture_output=True, text=True, timeout=5
            )
        else:
            result = run_cmd(
                ["which", "hdc"], capture_output=True, text=True, timeout=5
            )

        if result.returncode == 0 and result.stdout.strip():
            hdc_path = result.stdout.strip().splitlines()[0]
            logger.debug(f"使用系统 PATH 中的 HDC: {hdc_path}")
            return hdc_path

    except Exception as e:
        logger.warning(f"查找系统 HDC 失败: {e}")

    logger.warning("未找到 HDC 工具")
    return None


def _has_error_text(result: CommandResult, include_device_states: bool = True) -> bool:
    """识别退出码为 0 但实际失败的 HDC 输出。"""
    combined = f"{result.output}\n{result.error}".lower()
    markers = ["error:", "[fail]", "failed"]
    if include_device_states:
        markers.extend(("unauthorized", "offline"))
    return any(marker in combined for marker in markers)


def _has_connect_server_failure(result: CommandResult) -> bool:
    """识别 HDC list targets 的 server 连接失败。"""
    combined = f"{result.output}\n{result.error}".lower()
    return "connect server failed" in combined


def _quote_remote_shell_argument(value: str) -> str:
    """使用 POSIX shell 单引号安全引用远端参数。"""
    return "'" + value.replace("'", "'\"'\"'") + "'"


def parse_target_lines(output: str) -> list[HdcTarget]:
    """解析 hdc list targets -v 输出。"""
    targets: list[HdcTarget] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("[") or "empty" in line.lower():
            continue
        columns = re.split(r"\s+", line)
        if len(columns) < 2 or columns[0].lower() in {"serial", "target"}:
            continue
        targets.append(
            HdcTarget(
                udid=columns[0],
                connection_type=columns[1],
                status=columns[2] if len(columns) > 2 else "Ready",
                detail=line,
            )
        )
    return targets


def list_target_info(
    hdc_path: str | None = None,
    retries: int = 2,
    timeout: int = 30,
) -> list[HdcTarget]:
    """列出可用状态的 HDC target（排除 UART 串口，避免把 COM 口当设备）。"""
    hdc_path = _find_hdc_path(hdc_path)
    if hdc_path is None:
        raise HdcCommandError("未找到 HDC 工具")
    result = _execute_hdc_command(
        hdc_path,
        ["list", "targets", "-v"],
        timeout=timeout,
        retries=retries,
    )
    if _has_connect_server_failure(result):
        logger.warning(
            "HDC list targets 检测到 Connect server failed: stdout=%r, stderr=%r；"
            "尝试重启 HDC 后重试一次",
            result.output,
            result.error,
        )
        restart_hdc_server(hdc_path)
        result = _execute_hdc_command(
            hdc_path,
            ["list", "targets", "-v"],
            retries=0,
        )
        logger.info(
            "HDC list targets 重试结果: exit_code=%s, stdout=%r, stderr=%r",
            result.exit_code,
            result.output,
            result.error,
        )
    if result.exit_code != 0 or _has_error_text(result, include_device_states=False):
        raise HdcCommandError(f"HDC 列出设备失败: {result.error or result.output}")
    return [
        target
        for target in parse_target_lines(result.output)
        if target.is_ready and target.connection_type.upper() != "UART"
    ]


def list_devices(
    hdc_path: str | None = None,
    retries: int = 2,
    timeout: int = 30,
) -> list[str]:
    """
    列出所有在线的鸿蒙设备。

    Args:
        hdc_path: HDC 工具路径（可选，默认自动查找）
        retries: 瞬态失败重试次数（设备发现用默认值，在线探测传 0）
        timeout: 单次命令超时（秒）

    Returns:
        List[str]: 设备序列号列表

    Raises:
        HdcCommandError: HDC 命令执行失败
    """
    return [target.udid for target in list_target_info(hdc_path, retries=retries, timeout=timeout)]


# ============================================================================
# HarmonyHdcWrapper 类
# ============================================================================


class HarmonyHdcWrapper:
    """
    鸿蒙设备 HDC 命令封装类。

    提供鸿蒙设备的各种操作封装，包括：
    - 设备连接和状态检查
    - Shell 命令执行
    - 按键操作
    - 应用管理
    - 截图和布局获取
    - 性能监控
    """

    KEY_MAP = HARMONY_KEY_MAP

    # snapshot_display 截图/传输短超时（秒）：设备端卡死时快速失败，
    # 不吃满 shell 默认 30s
    SCREENSHOT_TIMEOUT_SECONDS = 10

    def __init__(self, serial: str, hdc_path: str | None = None):
        """
        初始化 HDC 包装器。

        Args:
            serial: 设备序列号
            hdc_path: HDC 工具路径（可选，默认自动查找）

        Raises:
            HdcCommandError: 未找到 HDC 工具
            DeviceNotFoundError: 设备未在线
        """
        self.serial = serial
        # 分辨率是设备不变量，display_size 首次成功查询后缓存
        self._display_size: tuple[int, int] | None = None
        # ScreenlockService dump 可用变体缓存（部分 OS 版本按数字服务 ID
        # dump 不出内容，需按服务名重试；命中后不再重演必败尝试）
        self._screenlock_dump_cmd: str | None = None

        # 查找 HDC 工具
        if hdc_path is None:
            self.hdc_path = _find_hdc_path()
        else:
            self.hdc_path = hdc_path

        if self.hdc_path is None:
            raise HdcCommandError("未找到 HDC 工具")

        # 检查设备在线状态
        if not self.is_online():
            raise DeviceNotFoundError(f"设备 [{self.serial}] 未在线")

        logger.info(f"已连接鸿蒙设备: {self.serial}")

    def _execute(self, args: list[str], timeout: int = 30) -> CommandResult:
        """
        执行带设备 ID 的 HDC 命令。

        Args:
            args: 命令参数列表
            timeout: 执行超时时间（秒）

        Returns:
            CommandResult: 命令执行结果
        """
        # 添加设备 ID 参数
        full_args = ["-t", self.serial] + args
        return _execute_hdc_command(self.hdc_path, full_args, timeout, retries=1)

    def _check_result(self, result: CommandResult, operation: str) -> bool:
        """
        统一检查命令执行结果。

        Args:
            result: 命令执行结果
            operation: 操作名称（用于日志）

        Returns:
            bool: True 表示成功，False 表示失败
        """
        if result.exit_code != 0 or _has_error_text(result):
            logger.error(f"{operation}失败: {result.output or result.error}")
            return False
        return True

    def is_online(self) -> bool:
        """
        检查设备是否在线。

        在线探测只做单次短超时尝试：失败由调用方走重建/标异常流程，
        不值得在探测上花多轮重试（设备异常时每轮最长 30s）。

        Returns:
            bool: True 表示设备在线，False 表示离线
        """
        try:
            devices = list_devices(self.hdc_path, retries=0, timeout=10)
            return self.serial in devices
        except Exception as e:
            logger.warning(f"检查设备在线状态失败: {e}")
            return False

    def shell(self, cmd: str, timeout: int = 30) -> CommandResult:
        """
        执行 Shell 命令。

        Args:
            cmd: Shell 命令字符串
            timeout: 执行超时时间（秒）

        Returns:
            CommandResult: 命令执行结果

        Note:
            命令作为单个 list 参数交给 subprocess，不能手工包裹双引号。
            Windows 下 list2cmdline 会自动加引号且被 hdc.exe 的 C runtime
            消费；若再手工包一层，literal 引号会透传到设备端，导致
            /bin/sh 把整段字符串当成单个命令名（inaccessible or not found）。
        """
        if not cmd:
            return CommandResult("", "Empty command", -1)
        # 兼容旧调用方：如果调用方已经把整条命令包了双引号，剥掉它。
        if len(cmd) >= 2 and cmd.startswith('"') and cmd.endswith('"'):
            cmd = cmd[1:-1].replace(chr(92) + chr(34), chr(34))

        result = self._execute(["shell", cmd], timeout)

        if result.exit_code != 0:
            logger.warning(f"Shell 命令执行失败: {cmd}\n{result.output}\n{result.error}")

        return result

    # ========================================================================
    # 截图和文件操作
    # ========================================================================

    def screenshot(self, local_path: str) -> bool:
        """
        截取屏幕并保存到本地（snapshot_display -f，JPEG 格式）。

        截图与传输各 10s 短超时：snapshot_display 在熄屏/显示服务异常的
        设备上可能长时间阻塞，快速失败避免吃满默认 30s。失败且设备熄屏
        时 wakeup 幂等唤醒后最多重试一次（熄屏是 snapshot_display 阻塞
        的常见诱因）；亮屏失败不重试，成功路径不改变设备状态。

        Args:
            local_path: 本地保存路径

        Returns:
            bool: True 表示成功，False 表示失败
        """
        try:
            if self._capture_screenshot(local_path):
                return True
            try:
                screen_on = self.is_screen_on()
            except Exception as e:
                logger.warning(f"检查屏幕状态失败，跳过唤醒重试: {e}")
                return False
            if screen_on:
                return False
            logger.warning("熄屏状态下截图失败，wakeup 后重试一次")
            self.wakeup()
            time.sleep(0.5)
            return self._capture_screenshot(local_path)

        except Exception as e:
            logger.error(f"截图失败: {e}")
            return False

    def _capture_screenshot(self, local_path: str) -> bool:
        """执行一次截图+拉取，仅尝试一次，不做内部重试。"""
        # 复用远端文件，并合并清理和截图命令；随后用 file recv 传输二进制，
        # 避免 Base64 放大图片体积，也不依赖设备端额外命令。
        remote_path = _get_screenshot_remote_path(self.serial)
        capture_command = f"rm -f {remote_path} && snapshot_display -f {remote_path}"
        timeout = self.SCREENSHOT_TIMEOUT_SECONDS
        with _get_screenshot_lock(self.serial):
            result = self.shell(capture_command, timeout=timeout)
            if not self._check_result(result, "snapshot_display 截图"):
                return False
            return self.pull_file(remote_path, local_path, timeout=timeout)

    def pull_file(self, remote_path: str, local_path: str, timeout: int = 30) -> bool:
        """
        从设备拉取文件到本地。

        Args:
            remote_path: 设备上的文件路径
            local_path: 本地保存路径
            timeout: 单次命令超时（秒）

        Returns:
            bool: True 表示成功，False 表示失败
        """
        try:
            # 确保本地目录存在
            local_dir = os.path.dirname(local_path)
            if local_dir and not os.path.exists(local_dir):
                os.makedirs(local_dir, exist_ok=True)

            result = self._execute(
                ["file", "recv", remote_path, local_path], timeout=timeout
            )

            if result.exit_code != 0:
                logger.error(f"拉取文件失败: {result.error}")
                return False

            if _has_error_text(result, include_device_states=False):
                logger.error(f"拉取文件失败: {result.error or result.output}")
                return False

            return os.path.isfile(local_path) and os.path.getsize(local_path) > 0

        except Exception as e:
            logger.error(f"拉取文件失败: {e}")
            return False

    def push_file(self, local_path: str, remote_path: str) -> bool:
        """
        推送本地文件到设备。

        Args:
            local_path: 本地文件路径
            remote_path: 设备上的目标路径

        Returns:
            bool: True 表示成功，False 表示失败
        """
        try:
            if not os.path.exists(local_path):
                logger.error(f"本地文件不存在: {local_path}")
                return False

            result = self._execute(["file", "send", local_path, remote_path])

            if result.exit_code != 0 or _has_error_text(result, include_device_states=False):
                logger.error(f"推送文件失败: {result.error}")
                return False

            return True

        except Exception as e:
            logger.error(f"推送文件失败: {e}")
            return False

    # ========================================================================
    # 端口转发
    # ========================================================================

    def fport(self, local_port: int, remote_port: int) -> bool:
        """
        建立本地 TCP 端口到设备 TCP 端口的转发。

        Args:
            local_port: 本地端口
            remote_port: 设备端口

        Returns:
            bool: True 表示成功，False 表示失败
        """
        result = self._execute(
            ["fport", f"tcp:{local_port}", f"tcp:{remote_port}"]
        )
        # 成功输出形如 "Forwardport result:OK"；用完整标记匹配，避免
        # 失败信息里碰巧包含 "ok" 被误判为成功。
        if (
            result.exit_code != 0
            or "forwardport result:ok" not in result.output.lower()
        ):
            logger.error(
                f"端口转发失败 tcp:{local_port} -> tcp:{remote_port}: "
                f"{result.output or result.error}"
            )
            return False
        return True

    def fport_rm(self, local_port: int, remote_port: int) -> bool:
        """
        移除端口转发规则。

        Args:
            local_port: 本地端口
            remote_port: 设备端口

        Returns:
            bool: True 表示成功，False 表示失败
        """
        result = self._execute(
            ["fport", "rm", f"tcp:{local_port}", f"tcp:{remote_port}"]
        )
        # 成功输出形如 "Remove forward ruler success, ruler:tcp:X tcp:Y"。
        if result.exit_code != 0 or "success" not in result.output.lower():
            logger.warning(
                f"移除端口转发失败 tcp:{local_port} -> tcp:{remote_port}: "
                f"{result.output or result.error}"
            )
            return False
        return True

    def fport_ls(self) -> list[str]:
        """
        列出当前设备的端口转发规则。

        Returns:
            List[str]: 转发规则行列表（已去掉空行和 [Empty] 提示）
        """
        result = self._execute(["fport", "ls"])
        if result.exit_code != 0:
            logger.warning(f"列出端口转发失败: {result.error or result.output}")
            return []
        rules = []
        for raw_line in result.output.splitlines():
            line = raw_line.strip()
            if not line or "empty" in line.lower():
                continue
            rules.append(line)
        return rules

    # ========================================================================
    # 点击和滑动
    # ========================================================================

    def tap(self, x: int, y: int) -> bool:
        """
        点击屏幕指定位置。

        Args:
            x: X 坐标
            y: Y 坐标

        Returns:
            bool: True 表示成功，False 表示失败
        """
        result = self.shell(f"uitest uiInput click {x} {y}")
        return self._check_result(result, "点击")

    def double_tap(self, x: int, y: int) -> bool:
        """
        双击屏幕指定位置。

        Args:
            x: X 坐标
            y: Y 坐标

        Returns:
            bool: True 表示成功，False 表示失败
        """
        # uitest 原生双击命令，比两次 tap 模拟更接近系统双击判定间隔
        result = self.shell(f"uitest uiInput doubleClick {x} {y}")
        return self._check_result(result, "双击")

    def long_tap(self, x: int, y: int, duration: int = 1000) -> bool:
        """
        长按屏幕指定位置。

        Args:
            x: X 坐标
            y: Y 坐标
            duration: 长按时长（毫秒），仅作语义保留；uitest longClick
                不支持自定义时长（固定约 1.5s），click 带第三参数不是官方签名

        Returns:
            bool: True 表示成功，False 表示失败
        """
        if duration <= 0:
            logger.error(f"长按时长必须大于 0: {duration}")
            return False
        if duration != 1000:
            logger.debug(f"uitest longClick 不支持自定义时长，忽略 duration={duration}")

        result = self.shell(f"uitest uiInput longClick {x} {y}")
        return self._check_result(result, "长按")

    def wheel(self, direction: str, x: int, y: int) -> bool:
        """
        在指定坐标注入滚轮（uinput 路径）。

        官方 SDK 的 onMouseWheelUp/Down 在部分鸿蒙 PC 设备上不生效（点击/拖拽
        正常），HOScrcpy 官方 demo 的兜底分支与 Python demo 的滚轮实现均使用
        `uinput -M -m {x} {y} -s ±500`。

        真机（MateBook Pro HAD-W32, uitest 5.x）实测约束：
        - `-m` 与 `-s` 必须在同一条 uinput 命令里；拆成两条命令（先 -m 再 -s）
          指针不移动、滚动不生效；
        - 数值固定 ±500；±5000 等大值会被设备静默忽略，不要按滚轮格数放大；
        - 正值向下（sliding backwards），负值向上（sliding forwards）。

        Args:
            direction: "up" / "down" / "stop"
            x: X 坐标（设备原生分辨率像素）
            y: Y 坐标（设备原生分辨率像素）

        Returns:
            bool: True 表示成功，False 表示失败
        """
        value = {"up": -500, "down": 500, "stop": 0}.get(direction.lower())
        if value is None:
            logger.error(f"不支持的滚轮方向: {direction}")
            return False
        result = self.shell(f"uinput -M -m {int(x)} {int(y)} -s {value}")
        return self._check_result(result, "滚轮")

    def swipe(
        self, x1: int, y1: int, x2: int, y2: int, speed: int = 1000
    ) -> bool:
        """
        滑动屏幕。

        Args:
            x1: 起点 X 坐标
            y1: 起点 Y 坐标
            x2: 终点 X 坐标
            y2: 终点 Y 坐标
            speed: 滑动速度（范围 200-40000），默认 1000

        Returns:
            bool: True 表示成功，False 表示失败
        """
        # 验证 speed 范围
        if speed < 200 or speed > 40000:
            logger.error(f"滑动速度超出范围 [200, 40000]: {speed}")
            return False

        result = self.shell(f"uitest uiInput swipe {x1} {y1} {x2} {y2} {speed}")
        return self._check_result(result, "滑动")

    def input_text_at(self, x: int, y: int, text: str) -> bool:
        """
        在指定坐标位置输入文本。

        Args:
            x: X 坐标
            y: Y 坐标
            text: 要输入的文本

        Returns:
            bool: True 表示成功，False 表示失败
        """
        quoted_text = _quote_remote_shell_argument(text)
        result = self.shell(f"uitest uiInput inputText {x} {y} {quoted_text}")
        return self._check_result(result, "输入文本")

    def input_text(self, text: str) -> bool:
        """
        向当前已聚焦的输入框输入文本。

        使用 uitest uiInput text（在已聚焦位置输入），不依赖坐标；
        区别于 inputText <x> <y>（往指定坐标点输入，会把焦点重定向）。
        调用前需确保目标输入框已获取焦点（远程/设备侧点击）。

        Args:
            text: 要输入的文本

        Returns:
            bool: True 表示成功，False 表示失败
        """
        try:
            quoted_text = _quote_remote_shell_argument(text)
            result = self.shell(f"uitest uiInput text {quoted_text}")
            return self._check_result(result, "输入文本")
        except Exception as e:
            logger.error(f"输入文本失败: {e}")
            return False

    def device_category(self) -> str:
        """根据系统属性判断设备形态，无法确认时返回 unknown。"""
        properties: dict[str, str] = {}
        for key in (
            "const.product.devicetype",
            "const.product.type",
            "const.product.device_type",
            "const.product.form",
            "const.product.family",
        ):
            result = self.shell(f"param get {key}")
            value = result.output.strip()
            # param get 对不存在的键返回 exit_code=0 + 失败文案（errNum 106），需要跳过
            if result.exit_code == 0 and value and "fail" not in value.lower():
                properties[key] = value
        return classify_harmony_device(properties)

    # ========================================================================
    # 按键操作
    # ========================================================================

    def send_key(self, key_code: int) -> bool:
        """
        发送按键事件。

        Args:
            key_code: 按键代码

        Returns:
            bool: True 表示成功，False 表示失败
        """
        result = self.shell(f"uitest uiInput keyEvent {key_code}")
        return self._check_result(result, "发送按键")

    def press_key(self, key_name: str) -> bool:
        """
        按键（使用按键名）。

        Args:
            key_name: 按键名称（如 HOME, BACK, POWER 等）

        Returns:
            bool: True 表示成功，False 表示失败

        Raises:
            ValueError: 按键名称不存在
        """
        key_name_upper = key_name.upper()

        if key_name_upper not in self.KEY_MAP:
            raise ValueError(
                f"未知按键名称: {key_name}. 可用按键: {list(self.KEY_MAP.keys())}"
            )

        key_code = self.KEY_MAP[key_name_upper]
        return self.send_key(key_code)

    # ---- uinput 键盘注入（对齐官方 HOScrcpy DEMO 通道）----
    #
    # uitest uiInput keyEvent 在鸿蒙 PC 上不支持修饰键组合，且部分键值
    # 行为不可靠；官方 DEMO 的键盘注入统一走 uinput -K 命令。

    def tap_key(self, key_code: int) -> bool:
        """
        按下并释放一个按键（uinput 通道，官方 DEMO 同款命令格式）。

        释放依赖单条命令内 -d/-u 原子完成；命令失败/超时（可能被截断在
        按下与释放之间）时立即补发 key_up 兜底，仍失败则升级为落盘登记，
        由启动 sweep 补发。

        Args:
            key_code: 按键代码（OpenHarmony KeyCode）

        Returns:
            bool: True 表示成功，False 表示失败
        """
        token = pressed_key_registry.record_inflight(self.serial, [key_code], hdc_path=self.hdc_path)
        result = self.shell(f"uinput -K -d {key_code} -u {key_code}")
        ok = self._check_result(result, "发送按键")
        if not ok:
            self._release_keys_after_failure([key_code])
        pressed_key_registry.clear(token)
        return ok

    def tap_key_combination(self, key_code: int, modifier_codes: list[int]) -> bool:
        """
        按下并释放带修饰键的组合键。

        与官方 DEMO 的 shift 组合格式一致：同一条 uinput 命令内先依次
        按下修饰键，再按下并释放功能键，最后按相反顺序释放修饰键。
        失败/超时兜底同 tap_key（含全部修饰键码）。

        Args:
            key_code: 功能键代码
            modifier_codes: 修饰键代码列表（按下顺序）

        Returns:
            bool: True 表示成功，False 表示失败
        """
        involved = [*modifier_codes, key_code]
        token = pressed_key_registry.record_inflight(self.serial, involved, hdc_path=self.hdc_path)
        downs = "".join(f" -d {code}" for code in modifier_codes)
        ups = "".join(f" -u {code}" for code in reversed(modifier_codes))
        result = self.shell(f"uinput -K{downs} -d {key_code} -u {key_code}{ups}")
        ok = self._check_result(result, "发送组合键")
        if not ok:
            self._release_keys_after_failure(involved)
        pressed_key_registry.clear(token)
        return ok

    def long_press_key(self, key_code: int, duration_ms: int) -> bool:
        """
        一次性长按一个按键（官方 uinput -K -r 命令）。

        命令在设备端一次完成"按下 -> 保持 -> 释放"整个闭环。保持期可达
        数秒以上，期间 hdc server 被杀/重启或命令超时 kill 会让键停留在
        按下状态——因此长按全程落盘登记（可保持按下操作按边界落盘），
        命令失败时先立即补发 key_up，仍失败保留登记由启动 sweep 补发。

        Args:
            key_code: 按键代码（OpenHarmony KeyCode）
            duration_ms: 长按时长（毫秒，必须大于 0）

        Returns:
            bool: True 表示成功，False 表示失败
        """
        if duration_ms <= 0:
            logger.error(f"长按时长必须大于 0: {duration_ms}")
            return False
        token = pressed_key_registry.record_hold(
            "hdc", self.serial, hdc_path=self.hdc_path, codes=[key_code]
        )
        # 设备端命令会阻塞 duration_ms，shell 超时按实际时长放大
        timeout = max(30, duration_ms / 1000 + 15)
        result = self.shell(f"uinput -K -r {key_code} {duration_ms}", timeout=timeout)
        ok = self._check_result(result, "长按按键")
        if ok:
            pressed_key_registry.clear(token)
            return True
        if not self._release_keys_after_failure([key_code]):
            logger.warning(
                "长按失败且兜底释放未送达，保留登记待启动 sweep 补发: serial=%s code=%s",
                self.serial,
                key_code,
            )
            return False
        pressed_key_registry.clear(token)
        return False

    def _release_keys_after_failure(self, codes: list[int]) -> bool:
        """命令失败/超时后立即补发 key_up（幂等）。

        Returns:
            bool: True 表示全部送达；False 表示存在未送达键码。
        """
        failed = pressed_key_registry.release_hdc_codes(self.hdc_path, self.serial, codes)
        if failed:
            # 释放也未送达（hdc server 死亡/设备离线）：升级为落盘登记，
            # 由启动 sweep 再次补发；同键码失败合并进现有登记防堆叠。
            pressed_key_registry.absorb_hold_codes(
                "hdc", self.serial, hdc_path=self.hdc_path, codes=failed
            )
            return False
        return True

    def tap_keys(self, key_codes: list[int], interval_ms: int = 100) -> bool:
        """
        一条 uinput 命令批量注入按键序列。

        格式：`uinput -K -d c1 -u c1 -i {interval} -d c2 -u c2 ...`，
        `-i` 为相邻两次按键之间的事件间隔（毫秒），首个按键前不加。
        单条命令替代逐键多条 shell 命令，键间节奏由设备端保证。
        失败/超时兜底同 tap_key（含全部键码）。

        Args:
            key_codes: 按键代码列表（OpenHarmony KeyCode，非空）
            interval_ms: 相邻按键间隔（毫秒）

        Returns:
            bool: True 表示成功，False 表示失败
        """
        if not key_codes:
            logger.error("按键序列为空")
            return False
        if interval_ms < 0:
            logger.error(f"按键间隔不能为负数: {interval_ms}")
            return False
        token = pressed_key_registry.record_inflight(self.serial, key_codes, hdc_path=self.hdc_path)
        parts: list[str] = []
        for index, code in enumerate(key_codes):
            if index:
                parts.append(f"-i {interval_ms}")
            parts.append(f"-d {code} -u {code}")
        result = self.shell(f"uinput -K {' '.join(parts)}")
        ok = self._check_result(result, "按键序列")
        if not ok:
            self._release_keys_after_failure(list(key_codes))
        pressed_key_registry.clear(token)
        return ok

    def key_down(self, key_code: int) -> bool:
        """
        按下按键（保持按住，供自定义按住时序使用）。

        键保持按下直到 key_up，全程落盘登记：命令失败时先立即补发
        key_up，仍失败保留登记由启动 sweep 补发。

        Args:
            key_code: 按键代码

        Returns:
            bool: True 表示成功，False 表示失败
        """
        token = pressed_key_registry.record_hold(
            "hdc", self.serial, hdc_path=self.hdc_path, codes=[key_code]
        )
        result = self.shell(f"uinput -K -d {key_code}")
        ok = self._check_result(result, "按下按键")
        if ok:
            return True  # 登记保留，等 key_up 清除
        if not self._release_keys_after_failure([key_code]):
            logger.warning(
                "key_down 失败且兜底释放未送达，保留登记待启动 sweep 补发: serial=%s code=%s",
                self.serial,
                key_code,
            )
            return False
        pressed_key_registry.clear(token)
        return False

    def key_up(self, key_code: int) -> bool:
        """
        释放按键。

        释放成功后清除该键码的 hold 登记；失败保留待 flush/sweep 重试。

        Args:
            key_code: 按键代码

        Returns:
            bool: True 表示成功，False 表示失败
        """
        result = self.shell(f"uinput -K -u {key_code}")
        ok = self._check_result(result, "释放按键")
        if ok:
            pressed_key_registry.clear_hdc_code(self.serial, key_code)
        return ok

    # ========================================================================
    # 屏幕控制
    # ========================================================================

    def wakeup(self) -> bool:
        """
        唤醒屏幕。

        Returns:
            bool: True 表示成功，False 表示失败
        """
        # power-shell wakeup 幂等亮屏（POWER 键在亮屏状态会反向熄屏），失败再回退 POWER 键
        result = self.shell("power-shell wakeup")
        if result.exit_code == 0 and "fail" not in (result.output or "").lower():
            return True
        logger.warning("power-shell wakeup 失败，回退 POWER 键唤醒")
        return self.press_key("POWER")

    def screen_state(self) -> str:
        """
        获取屏幕状态。

        同一份 RenderService dump 还含 render resolution，顺手喂给
        display_size 缓存；device_info 因此只需一次屏幕 dump。

        Returns:
            str: 屏幕状态
                - "AWAKE": 屏幕亮起
                - "INACTIVE": 屏幕变暗但未关闭
                - "SLEEP": 屏幕关闭
        """
        result = self.shell("hidumper -s 10 -a screen", timeout=10)

        if result.exit_code != 0:
            logger.warning(f"获取屏幕状态失败: {result.error}")
            return "UNKNOWN"

        state = parse_harmony_screen_state(result.output)
        if getattr(self, "_display_size", None) is None:
            size = parse_harmony_display_size(result.output)
            if size != (0, 0):
                self._display_size = size
        return state

    def is_screen_on(self) -> bool:
        """
        检查屏幕是否点亮。

        Returns:
            bool: True 表示屏幕点亮，False 表示屏幕关闭
        """
        state = self.screen_state()
        return state in ("AWAKE", "INACTIVE")

    def lock_state(self) -> bool | None:
        """
        查询锁屏状态。

        通过 hidumper dump ScreenlockService（服务 ID 3704）解析
        screenLocked 字段；服务不可 dump 或解析失败时返回 None。

        Returns:
            Optional[bool]: True 已锁屏，False 未锁屏，None 无法判断
        """
        for dump_cmd in self._screenlock_dump_variants():
            result = self.shell(dump_cmd, timeout=10)
            if result.exit_code != 0:
                continue
            state = parse_harmony_lock_state(result.output)
            if state is not None:
                self._screenlock_dump_cmd = dump_cmd
                return state
        logger.warning("未能从 ScreenlockService 解析锁屏状态")
        return None

    def _screenlock_dump_variants(self) -> list[str]:
        """ScreenlockService dump 命令候选，命中过的变体排最前。

        部分 OS 版本按数字服务 ID dump 不出内容，需按服务名重试；
        按设备缓存可用变体，避免每次查询都重演必败尝试。
        """
        variants = [
            "hidumper -s 3704 -a -all",
            "hidumper -s ScreenlockService -a -all",
        ]
        cached = getattr(self, "_screenlock_dump_cmd", None)
        if cached and cached in variants:
            variants.remove(cached)
            variants.insert(0, cached)
        return variants

    def screenlock_status(self) -> dict:
        """一次 hidumper ScreenlockService dump 同时解析 锁屏/可交互 两态。

        解锁链路原先对 ScreenlockService（服务 ID 3704）dump 两次（锁屏
        一次、交互状态一次），合并后每次检查只跑一条命令。注意不要用本
        dump 的 screenState 判断亮屏：真机实测熄屏后该字段仍为 true，
        亮屏判断须走 RenderService（hidumper -s 10）的 powerStatus。

        Returns:
            Dict: {"locked": bool | None, "interactive_state": int | None}
                  字段解析失败为 None，调用方按各自兜底语义处理
        """
        for dump_cmd in self._screenlock_dump_variants():
            result = self.shell(dump_cmd, timeout=10)
            if result.exit_code != 0:
                continue
            locked = parse_harmony_lock_state(result.output)
            interactive = parse_harmony_interactive_state(result.output)
            if locked is None and interactive is None:
                continue
            self._screenlock_dump_cmd = dump_cmd
            return {"locked": locked, "interactive_state": interactive}
        logger.warning("未能从 ScreenlockService 解析屏幕状态")
        return {"locked": None, "interactive_state": None}

    def is_locked(self) -> bool:
        """
        检查设备是否锁屏（锁屏服务查不到时退化为熄屏代理）。

        Returns:
            bool: True 表示锁屏，False 表示未锁屏
        """
        state = self.lock_state()
        if state is not None:
            return state
        return not self.is_screen_on()

    def interactive_state(self) -> int | None:
        """
        查询交互状态（ScreenlockService interactiveState 字段）。

        真机实测（Mate 60 Pro）：0 = 非交互（AOD 息屏时钟亮屏但合成
        触摸被忽略），2 = 可交互（锁屏界面，触摸有效）。

        Returns:
            Optional[int]: 状态值，服务不可 dump 或字段缺失返回 None
        """
        result = self.shell("hidumper -s 3704 -a -all", timeout=10)
        if result.exit_code != 0:
            logger.warning(f"获取交互状态失败: {result.error or result.output}")
            return None
        return parse_harmony_interactive_state(result.output)

    def is_interactive(self) -> bool:
        """
        设备是否处于可交互状态（合成触摸可生效）。

        AOD 息屏时钟亮屏但 interactiveState=0，触摸会被静默忽略；
        可交互状态实测为 2。状态未知时保守按可交互处理，避免误触发
        suspend 打断正常设备。

        Returns:
            bool: True 表示可交互（或无法判定），False 表示非交互
        """
        state = self.interactive_state()
        if state is None:
            return True
        if state == 2:
            return True
        if state != 0:
            logger.warning(f"未知的交互状态值: {state}，按非交互处理")
        return False

    def suspend(self) -> bool:
        """
        熄屏休眠设备（power-shell suspend）。

        Returns:
            bool: True 表示成功，False 表示失败
        """
        result = self.shell("power-shell suspend")
        if result.exit_code == 0 and "fail" not in (result.output or "").lower():
            return True
        logger.warning(f"power-shell suspend 失败: {result.output or result.error}")
        return False

    # ========================================================================
    # 设备信息
    # ========================================================================

    def display_size(self) -> tuple[int, int]:
        """
        获取屏幕分辨率。

        分辨率是设备不变量：成功查询一次后缓存在客户端实例上，
        device_info 入池、推流 meta、解锁坐标查表共用同一份结果；
        查询失败不缓存，下次调用重新查询。

        优先用 RenderService 数字服务 ID（PC 真机已验证），失败时兼容
        按服务名 dump 的版本（手机输出 activeMode: WxH）。

        Returns:
            Tuple[int, int]: (宽度, 高度)
        """
        cached = getattr(self, "_display_size", None)
        if cached is not None:
            return cached

        for dump_cmd in (
            "hidumper -s 10 -a screen",
            "hidumper -s RenderService -a screen",
        ):
            result = self.shell(dump_cmd, timeout=10)
            if result.exit_code != 0:
                logger.warning(f"获取屏幕分辨率失败({dump_cmd}): {result.error}")
                continue
            size = parse_harmony_display_size(result.output)
            if size != (0, 0):
                self._display_size = size
                return size

        logger.warning("未能解析屏幕分辨率，保留未知值但不影响设备入池")
        return (0, 0)

    def model(self) -> str:
        """
        获取设备型号。

        Returns:
            str: 设备型号
        """
        result = self.shell("param get const.product.model")

        if result.exit_code != 0:
            logger.warning(f"获取设备型号失败: {result.error}")
            return ""

        return result.output.strip()

    def product_name(self) -> str:
        """
        获取产品名称。

        Returns:
            str: 产品名称
        """
        result = self.shell("param get const.product.name")

        if result.exit_code != 0:
            logger.warning(f"获取产品名称失败: {result.error}")
            return ""

        return result.output.strip()

    def sdk_version(self) -> str:
        """
        获取 SDK 版本。

        Returns:
            str: SDK 版本
        """
        result = self.shell("param get const.ohos.apiversion")

        if result.exit_code != 0:
            logger.warning(f"获取 SDK 版本失败: {result.error}")
            return ""

        return result.output.strip()

    def sys_version(self) -> str:
        """
        获取系统版本。

        Returns:
            str: 系统版本
        """
        result = self.shell("param get const.product.software.version")

        if result.exit_code != 0:
            logger.warning(f"获取系统版本失败: {result.error}")
            return ""

        return result.output.strip()

    def _device_params(self) -> dict:
        """一条 shell 批量读取入池用的产品参数（原先 4 次 param get 分开跑）。

        param get 不支持多键，用带标签的 echo 包装在设备端串行执行，
        宿主只起一次 hdc 进程；每条命令仍各自解析，互不影响。

        Returns:
            Dict: {"model": str, "product_name": str, "sdk_version": str,
                   "sys_version": str}，缺失的键不出现在结果里
        """
        cmd = (
            "echo model=$(param get const.product.model);"
            "echo product=$(param get const.product.name);"
            "echo api=$(param get const.ohos.apiversion);"
            "echo sysver=$(param get const.product.software.version)"
        )
        result = self.shell(cmd, timeout=10)
        if result.exit_code != 0:
            logger.warning(f"批量读取设备参数失败: {result.error or result.output}")
            return {}
        matched: dict[str, str] = {}
        for key, label in (
            ("model", "model"),
            ("product_name", "product"),
            ("sdk_version", "api"),
            ("sys_version", "sysver"),
        ):
            m = re.search(rf"^{label}=(.*)$", result.output, re.MULTILINE | re.IGNORECASE)
            if m:
                matched[key] = m.group(1).strip()
        return matched

    def device_info(self) -> dict:
        """
        获取设备信息字典。

        产品参数合并为一条 shell 批量读取；亮屏状态与屏幕状态共用同一次
        RenderService dump（原先 is_screen_on/screen_state 各 dump 一次）。

        Returns:
            Dict: 设备信息字典，包含型号、产品名称、SDK版本、系统版本等
        """
        params = self._device_params()
        state = self.screen_state()
        info = {
            "serial": self.serial,
            "model": params.get("model", ""),
            "product_name": params.get("product_name", ""),
            "sdk_version": params.get("sdk_version", ""),
            "sys_version": params.get("sys_version", ""),
            "display_size": self.display_size(),
            "screen_on": state in ("AWAKE", "INACTIVE"),
            "screen_state": state,
        }
        # 批量读取缺失的项退回逐项查询（非标输出/老版本兜底）
        if len(params) < 4:
            if "model" not in params:
                info["model"] = self.model()
            if "product_name" not in params:
                info["product_name"] = self.product_name()
            if "sdk_version" not in params:
                info["sdk_version"] = self.sdk_version()
            if "sys_version" not in params:
                info["sys_version"] = self.sys_version()
        return info

    # ========================================================================
    # 应用管理
    # ========================================================================

    def install(self, hap_path: str) -> bool:
        """
        安装 HAP 应用。

        Args:
            hap_path: HAP 文件路径

        Returns:
            bool: True 表示成功，False 表示失败

        Raises:
            FileNotFoundError: HAP 文件不存在
        """
        if not os.path.exists(hap_path):
            raise FileNotFoundError(f"HAP 文件不存在: {hap_path}")

        logger.info(f"安装应用: {hap_path}")

        # 使用 hdc install 命令
        result = self._execute(["install", hap_path], timeout=120)

        # _check_result 已保证 exit_code==0 且无 error/[fail] 文案，无需再验 success 字样
        if not self._check_result(result, "安装应用"):
            return False

        logger.info(f"应用安装成功: {hap_path}")
        return True

    def uninstall(self, package: str) -> bool:
        """
        卸载应用。

        Args:
            package: 应用包名

        Returns:
            bool: True 表示成功，False 表示失败
        """
        logger.info(f"卸载应用: {package}")

        # 使用 hdc uninstall 命令
        result = self._execute(["uninstall", package], timeout=60)

        if not self._check_result(result, "卸载应用"):
            return False

        logger.info(f"应用卸载成功: {package}")
        return True

    def start_app(self, package: str, ability: str) -> bool:
        """
        启动应用。

        Args:
            package: 应用包名
            ability: Ability 名称

        Returns:
            bool: True 表示成功，False 表示失败
        """
        logger.info(f"启动应用: {package}/{ability}")

        # 使用 aa start -a ability -b package 命令
        result = self.shell(f"aa start -a {ability} -b {package}")

        if not self._check_result(result, "启动应用"):
            return False

        logger.info(f"应用启动成功: {package}/{ability}")
        return True

    def move_mouse(self, x: int, y: int) -> bool:
        """通过 HDC uinput 将鼠标移动到指定坐标。"""
        result = self.shell(f"uinput -M -m {int(x)} {int(y)}")
        return self._check_result(result, "鼠标移动")

    def activate_window(self, bundle_name: str, ability_name: str) -> bool:
        """通过 Ability Assistant 激活鸿蒙 PC 应用窗口。"""
        result = self.shell(
            f"aa start -b {_quote_remote_shell_argument(bundle_name)} "
            f"-a {_quote_remote_shell_argument(ability_name)}"
        )
        return self._check_result(result, "激活窗口")

    def stop_app(self, package: str) -> bool:
        """
        强制停止应用。

        Args:
            package: 应用包名

        Returns:
            bool: True 表示成功，False 表示失败
        """
        logger.info(f"强制停止应用: {package}")

        # 使用 aa force-stop 命令
        result = self.shell(f"aa force-stop {package}")

        if not self._check_result(result, "强制停止应用"):
            return False

        logger.info(f"应用已停止: {package}")
        return True

    def clear_app(self, package: str) -> bool:
        """
        清除应用数据。

        Args:
            package: 应用包名

        Returns:
            bool: True 表示成功，False 表示失败
        """
        logger.info(f"清除应用数据: {package}")

        # 使用 bm clean 命令
        result = self.shell(f"bm clean -n {package}")

        if not self._check_result(result, "清除应用数据"):
            return False

        logger.info(f"应用数据已清除: {package}")
        return True

    def list_apps(self, include_system: bool = False) -> list[str]:
        """
        获取已安装应用列表。

        Args:
            include_system: 是否包含系统应用，默认 False

        Returns:
            List[str]: 应用包名列表
        """
        logger.debug("获取已安装应用列表")

        # 使用 bm dump -a 列出所有应用
        result = self.shell("bm dump -a", timeout=30)

        if result.exit_code != 0:
            logger.error(f"获取应用列表失败: {result.error}")
            return []

        # 解析输出，提取包名
        packages = []
        output = result.output

        # 包名格式示例：
        # "com.example.app"
        # 或者更复杂的输出格式
        for line in output.split("\n"):
            line = line.strip()
            # 匹配包名格式（通常为 com.xxx.xxx 格式）
            if re.match(r"^[a-zA-Z][\w\.]*$", line):
                # 如果不包含系统应用，需要过滤
                # 系统应用通常在特定路径下，这里简化处理
                if include_system or not self._is_system_package(line, output):
                    packages.append(line)

        logger.info(f"找到 {len(packages)} 个应用")
        return packages

    def _is_system_package(self, package: str, dump_output: str) -> bool:
        """
        检查是否为系统应用（内部辅助方法）。

        Args:
            package: 包名
            dump_output: bm dump 命令的完整输出

        Returns:
            bool: True 表示系统应用，False 表示第三方应用
        """
        # 简化的系统应用判断逻辑
        # 通常系统应用的包名包含特定前缀
        system_prefixes = [
            "com.huawei.",
            "com.android.",
            "com.ohos.",
            "ohos.",
            "system_",
        ]

        for prefix in system_prefixes:
            if package.startswith(prefix):
                return True

        return False

    def has_app(self, package: str) -> bool:
        """
        检查应用是否安装。

        Args:
            package: 应用包名

        Returns:
            bool: True 表示已安装，False 表示未安装
        """
        logger.debug(f"检查应用是否安装: {package}")

        # 使用 bm dump -n 查询指定包名；未安装时 bm 仍会输出失败文案且 exit_code 可能为 0，
        # 因此要求输出包含包名本身且无 error/fail 标识
        result = self.shell(f"bm dump -n {package}")

        if result.exit_code != 0 or _has_error_text(result):
            return False
        return package in result.output

    def current_app(self) -> tuple[str | None, str | None]:
        """
        获取当前前台应用。

        通过解析 aa dump -l 输出，查找 FOREGROUND 状态的 mission。

        Returns:
            Tuple[Optional[str], Optional[str]]: (包名, Ability名称)
                如果未找到前台应用，返回 (None, None)
        """
        logger.debug("获取当前前台应用")

        # 使用 aa dump -l 查看任务列表
        result = self.shell("aa dump -l", timeout=10)

        if result.exit_code != 0:
            logger.warning(f"获取前台应用失败: {result.error}")
            return (None, None)

        # 解析输出，查找 FOREGROUND 状态的 mission
        # 输出格式示例：
        # Mission ID: #1
        #   BundleName: com.example.app
        #   AbilityName: MainAbility
        #   State: FOREGROUND
        output = result.output
        lines = output.split("\n")

        # 先收集所有 mission 块的信息，再查找 FOREGROUND 状态
        missions = []
        current_mission = {}

        for line in lines:
            line = line.strip()

            # 检测新的 mission 开始
            if "Mission ID" in line or "mission ID" in line:
                # 保存之前的 mission（如果有）
                if current_mission:
                    missions.append(current_mission)
                # 开始新的 mission 块
                current_mission = {}

            # 收集字段信息
            if "BundleName:" in line or "bundleName:" in line:
                current_mission["bundle"] = line.split(":")[-1].strip()
            elif "AbilityName:" in line or "abilityName:" in line:
                current_mission["ability"] = line.split(":")[-1].strip()
            elif "State:" in line or "state:" in line:
                current_mission["state"] = line.split(":")[-1].strip()

        # 保存最后一个 mission
        if current_mission:
            missions.append(current_mission)

        # 查找 FOREGROUND 状态的 mission
        for mission in missions:
            if mission.get("state") == "FOREGROUND":
                current_package = mission.get("bundle")
                current_ability = mission.get("ability")
                if current_package and current_ability:
                    logger.info(f"当前前台应用: {current_package}/{current_ability}")
                    return (current_package, current_ability)

        logger.warning("未找到前台应用")
        return (None, None)
