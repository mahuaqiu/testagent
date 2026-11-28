"""按键按下状态登记与兜底释放。

背景：uinput 键盘注入的"释放"依赖单条命令内 ``-d/-u`` 原子完成。hdc
server 被杀/重启、命令超时 kill、worker 升级 taskkill 等打断会把命令截断
在按下与释放之间，设备端键保持按下（OS 持续 auto-repeat），而全链路原本
没有任何补发 key_up 的兜底。

登记边界（产品确认）：
1. 仅"可保持按下"的操作落盘：long_press（``uinput -K -r`` 保持期）、
   key_down；普通 tap（``-d/-u`` 同条原子命令）只在内存做在途追踪，
   不落盘（按下窗口微秒级，避免逐键盘写盘）。
2. 补发成功后，内存与落盘同时删除。
3. 重启后落盘残留（内存为空的崩溃遗留）由 :func:`sweep_pending` 逐台
   补发，补发成功后清理；设备离线时保留待下次 sweep 重试，超过保留期
   的记录直接清除，避免无限膨胀。

落盘模式与 ``harmony_hdc_process.py`` 一致：内存登记表为运行时唯一事实，
每次变更原子写 ``data/pressed_keys.json``；读失败按空表处理，写失败仅
告警不影响主流程。Windows/mac 的本机长按也走同一登记（kind=local-*），
释放用 pyautogui.keyUp 延迟导入，不依赖 hdc。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from typing import Any

from common.packaging import get_base_dir

logger = logging.getLogger(__name__)

_LOCK = threading.RLock()

# 本机（Windows/mac）登记使用的固定 serial 标识：不对应 hdc 设备。
LOCAL_SERIAL = "__local__"

# 落盘保留期：超过该时长的登记视为陈旧（设备长期离线等），sweep 直接清除。
_RECORD_RETENTION_SECONDS = 24 * 3600.0
# 兜底释放单条命令超时（秒）
_RELEASE_TIMEOUT_SECONDS = 5.0

# hold 登记表（内存事实 + 落盘镜像）：token -> record
_holds: dict[str, dict[str, Any]] = {}
# 在途 tap 登记（仅内存，不落盘）：token -> record
_inflight: dict[str, dict[str, Any]] = {}

_default_hdc_path_cache: str | None = None


def get_registry_path() -> str:
    """返回按键登记文件路径。"""
    return os.path.join(get_base_dir(), "data", "pressed_keys.json")


# ---------------------------------------------------------------------------
# 登记 / 清除
# ---------------------------------------------------------------------------


def record_hold(
    kind: str,
    serial: str,
    hdc_path: str = "",
    codes: list[int] | None = None,
    keys: list[str] | None = None,
) -> str:
    """登记一次"可保持按下"的操作（落盘），返回 token。

    Args:
        kind: "hdc"（uinput 键码）或 "local-windows"/"local-mac"（pyautogui 键名）
        serial: 设备序列号；本机登记传 :data:`LOCAL_SERIAL`
        hdc_path: kind=hdc 时的 hdc 工具路径（补发释放时使用）
        codes: uinput 键码列表（kind=hdc）
        keys: pyautogui 键名列表（kind=local-*）
    """
    token = uuid.uuid4().hex
    record = {
        "token": token,
        "kind": kind,
        "serial": serial or "",
        "hdc_path": hdc_path or "",
        "codes": sorted({int(code) for code in (codes or [])}),
        "keys": [str(key) for key in (keys or [])],
        "created_at": time.time(),
    }
    with _LOCK:
        _holds[token] = record
        _write_records_locked()
    return token


def record_inflight(serial: str, codes: list[int], hdc_path: str = "") -> str:
    """登记一次普通 tap 的在途键码（仅内存，不落盘），返回 token。

    用途：命令在途期间 worker 停止/会话释放时，flush 能对可能已按下未
    释放的键码补发 ``-u``；命令正常完成后由调用方 :func:`clear`。
    """
    token = uuid.uuid4().hex
    with _LOCK:
        _inflight[token] = {
            "token": token,
            "serial": serial or "",
            "hdc_path": hdc_path or "",
            "codes": sorted({int(code) for code in codes}),
        }
    return token


def absorb_hold_codes(kind: str, serial: str, hdc_path: str = "", codes: list[int] | None = None) -> bool:
    """把失败键码并入该设备现有 hold 登记（无则新建），返回是否有变更。

    用于"兜底释放也未送达"的升级路径：同一设备同一键码反复失败时合并
    进一条登记，避免设备离线期间的失败风暴堆叠重复记录。
    """
    normalized = sorted({int(code) for code in (codes or [])})
    if not normalized:
        return False
    with _LOCK:
        for record in _holds.values():
            if record["kind"] != kind or record["serial"] != serial:
                continue
            missing = [code for code in normalized if code not in record["codes"]]
            if not missing:
                return False
            record["codes"] = sorted(set(record["codes"]) | set(missing))
            _write_records_locked()
            return True
        record_hold(kind, serial, hdc_path=hdc_path, codes=normalized)
        return True


def clear(token: str) -> None:
    """按 token 清除登记（hold 同步删除落盘；幂等，token 不存在时无操作）。"""
    with _LOCK:
        removed_hold = _holds.pop(token, None) is not None
        _inflight.pop(token, None)
        if removed_hold:
            _write_records_locked()


def clear_hdc_code(serial: str, code: int) -> None:
    """key_up 成功后从该设备的 hold 登记中移除一个键码。"""
    with _LOCK:
        changed = False
        for token, record in list(_holds.items()):
            if record["kind"] != "hdc" or record["serial"] != serial:
                continue
            if int(code) in record["codes"]:
                record["codes"].remove(int(code))
                changed = True
                if not record["codes"] and not record["keys"]:
                    _holds.pop(token, None)
        if changed:
            _write_records_locked()


# ---------------------------------------------------------------------------
# 释放
# ---------------------------------------------------------------------------


def release_hdc_codes(
    hdc_path: str,
    serial: str,
    codes: list[int],
    timeout: float = _RELEASE_TIMEOUT_SECONDS,
) -> list[int]:
    """逐键补发 ``uinput -K -u``（对已释放的键重复发送幂等无害）。

    Returns:
        未能送达的键码列表（空列表表示全部送达）。
    """
    # 延迟导入避免模块循环：本模块被 harmony_hdc 顶层导入。
    from worker.platforms.harmony_hdc import _execute_hdc_command

    failed: list[int] = []
    for code in codes:
        try:
            result = _execute_hdc_command(
                hdc_path,
                ["-t", serial, "shell", f"uinput -K -u {int(code)}"],
                int(timeout),
                retries=0,
            )
        except Exception as exc:
            logger.warning("兜底释放命令执行异常: serial=%s code=%s, %s", serial, code, exc)
            failed.append(int(code))
            continue
        if result.exit_code != 0:
            logger.warning(
                "兜底释放命令未送达: serial=%s code=%s output=%r error=%r",
                serial,
                code,
                result.output,
                result.error,
            )
            failed.append(int(code))
        else:
            logger.info("兜底释放按键: serial=%s code=%s", serial, code)
    return failed


def _release_local_keys(keys: list[str]) -> list[str]:
    """本机按键兜底释放（pyautogui.keyUp 延迟导入）。返回未释放的键名。"""
    try:
        import pyautogui
    except Exception as exc:
        logger.warning("本机按键兜底释放不可用（pyautogui 导入失败）: %s", exc)
        return list(keys)
    failed: list[str] = []
    for key in keys:
        try:
            pyautogui.keyUp(key)
            logger.info("本机兜底释放按键: %s", key)
        except Exception as exc:
            logger.warning("本机兜底释放按键失败: %s, %s", key, exc)
            failed.append(key)
    return failed


def _default_hdc_path() -> str:
    """sweep 兜底用的 hdc 路径（登记内缺省时按平台默认查找）。"""
    global _default_hdc_path_cache
    if _default_hdc_path_cache is not None:
        return _default_hdc_path_cache
    try:
        from worker.platforms.harmony_hdc import _find_hdc_path

        _default_hdc_path_cache = _find_hdc_path(None) or ""
    except Exception as exc:
        logger.warning("查找默认 hdc 路径失败: %s", exc)
        _default_hdc_path_cache = ""
    return _default_hdc_path_cache


def _release_record(record: dict[str, Any]) -> int:
    """尽力释放一条 hold 登记；返回成功释放的键数。

    全部释放成功 → 移除登记（内存+落盘）；部分失败 → 保留失败键码待
    下次 flush/sweep 重试。
    """
    if record["kind"] == "hdc":
        targets: list[Any] = list(record.get("codes") or [])
        hdc_path = record.get("hdc_path") or _default_hdc_path()
        failed: list[Any] = (
            release_hdc_codes(hdc_path, record["serial"], targets)
            if hdc_path and targets
            else list(targets)
        )
    else:
        targets = list(record.get("keys") or [])
        failed = _release_local_keys(targets)

    released = len(targets) - len(failed)
    with _LOCK:
        current = _holds.get(record["token"])
        if current is None:
            return released
        if failed:
            if current["kind"] == "hdc":
                current["codes"] = sorted(set(current["codes"]) & {int(code) for code in failed})
            else:
                current["keys"] = [key for key in current["keys"] if key in set(failed)]
            if not current["codes"] and not current["keys"]:
                _holds.pop(current["token"], None)
        else:
            _holds.pop(current["token"], None)
        _write_records_locked()
    return released


def flush_serial(serial: str) -> int:
    """尽力释放该设备登记的全部按下键，返回成功释放的键数。

    释放成功 → 登记删除；hold 释放失败 → 保留待下次 flush/sweep；
    inflight（普通 tap 在途）释放失败直接丢弃——tap 无长期保持语义且
    按边界不落盘。
    """
    with _LOCK:
        hold_tokens = [token for token, rec in _holds.items() if rec.get("serial") == serial]
        inflight_tokens = [token for token, rec in _inflight.items() if rec.get("serial") == serial]
        holds = [_holds[token] for token in hold_tokens]
        inflights = [_inflight[token] for token in inflight_tokens]

    released = 0
    for record in holds:
        try:
            released += _release_record(record)
        except Exception as exc:
            logger.warning("兜底释放按键登记失败: serial=%s token=%s, %s", serial, record.get("token"), exc)

    if inflights:
        hdc_codes: list[int] = []
        hdc_path = ""
        for record in inflights:
            hdc_codes.extend(record.get("codes") or [])
            hdc_path = hdc_path or record.get("hdc_path") or ""
        if hdc_codes:
            failed = release_hdc_codes(hdc_path or _default_hdc_path(), serial, hdc_codes)
            released += len(hdc_codes) - len(failed)
            if failed:
                logger.warning(
                    "在途按键兜底释放未全部送达（tap 不落盘，不再重试）: serial=%s codes=%s",
                    serial,
                    failed,
                )
        with _LOCK:
            for token in inflight_tokens:
                _inflight.pop(token, None)
    return released


def flush_all() -> int:
    """释放所有设备登记的按下键（worker/平台停止前调用），返回释放键数。"""
    with _LOCK:
        serials = sorted(
            {rec.get("serial", "") for rec in _holds.values()}
            | {rec.get("serial", "") for rec in _inflight.values()}
        )
    released = 0
    for serial in serials:
        try:
            released += flush_serial(serial)
        except Exception as exc:
            logger.warning("停止前兜底释放按键失败: serial=%s, %s", serial, exc)
    return released


# ---------------------------------------------------------------------------
# 启动 sweep（跨重启兜底）
# ---------------------------------------------------------------------------


def sweep_pending() -> dict[str, int]:
    """处理落盘登记中内存没有的残留（上次进程强杀/崩溃遗留）。

    收养进内存后按统一逻辑处理：设备在线 → 逐键补发 key_up，补发完清理；
    设备离线 → 保留待下次 sweep；超过保留期 → 直接清除（用户边界 3）。
    返回 {"released", "kept", "purged"} 摘要。
    """
    now = time.time()
    summary = {"released": 0, "kept": 0, "purged": 0}
    with _LOCK:
        disk_records = _read_records()
        adopted_tokens: list[str] = []
        for record in disk_records:
            if record.get("token") in _holds:
                continue  # 本进程活跃登记，由生命周期钩子负责
            _holds[record["token"]] = record
            adopted_tokens.append(record["token"])
        if adopted_tokens:
            _write_records_locked()

    expired_tokens: list[str] = []
    for token in adopted_tokens:
        with _LOCK:
            record = _holds.get(token)
            if record is None:
                continue
            expired = now - float(record.get("created_at") or 0) > _RECORD_RETENTION_SECONDS
        if expired:
            expired_tokens.append(token)
            continue
        try:
            summary["released"] += _release_record(record)
        except Exception as exc:
            logger.warning("sweep 兜底释放失败: serial=%s token=%s, %s", record.get("serial"), token, exc)

    with _LOCK:
        for token in expired_tokens:
            _holds.pop(token, None)
        kept = len([token for token in adopted_tokens if token in _holds])
        if expired_tokens:
            _write_records_locked()
    summary["purged"] = len(expired_tokens)
    summary["kept"] = kept
    if adopted_tokens:
        logger.info(
            "启动 sweep 处理按键登记残留: 收养=%d 释放=%d 保留=%d 清除=%d",
            len(adopted_tokens),
            summary["released"],
            summary["kept"],
            summary["purged"],
        )
    return summary


# ---------------------------------------------------------------------------
# 落盘（模式与 harmony_hdc_process.py 一致）
# ---------------------------------------------------------------------------


def _read_records() -> list[dict[str, Any]]:
    """读取登记；文件损坏/缺失时返回空列表并保持运行能力。"""
    try:
        with open(get_registry_path(), encoding="utf-8") as file:
            payload = json.load(file)
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return []

    records: list[dict[str, Any]] = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("token"), str):
            logger.warning("忽略无效的按键登记记录: %r", item)
            continue
        records.append(
            {
                "token": item["token"],
                "kind": str(item.get("kind") or "hdc"),
                "serial": str(item.get("serial") or ""),
                "hdc_path": str(item.get("hdc_path") or ""),
                "codes": [int(code) for code in item.get("codes") or [] if str(code).lstrip("-").isdigit()],
                "keys": [str(key) for key in item.get("keys") or []],
                "created_at": float(item.get("created_at") or 0.0),
            }
        )
    return records


def _write_records_locked() -> None:
    """原子写入当前内存登记（调用方必须已持有 _LOCK）。"""
    path = get_registry_path()
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix="pressed_keys.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(
                    sorted(_holds.values(), key=lambda rec: rec.get("created_at") or 0.0),
                    file,
                    ensure_ascii=False,
                    indent=2,
                )
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
    except OSError as exc:
        logger.warning("保存按键登记失败: %s", exc)
