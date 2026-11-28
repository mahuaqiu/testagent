"""按键按下登记表（兜底释放）单元测试。"""

import json
import time

import pytest

from worker.platforms import pressed_key_registry


@pytest.fixture(autouse=True)
def _isolate_registry(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """登记文件重定向到临时目录并清空内存态，保证用例互不污染。"""
    monkeypatch.setattr(
        pressed_key_registry,
        "get_registry_path",
        lambda: str(tmp_path / "pressed_keys.json"),
    )
    yield
    pressed_key_registry._holds.clear()
    pressed_key_registry._inflight.clear()


def _read_disk() -> list[dict]:
    try:
        with open(pressed_key_registry.get_registry_path(), encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return []


def _write_disk(records: list[dict]) -> None:
    with open(pressed_key_registry.get_registry_path(), "w", encoding="utf-8") as file:
        json.dump(records, file)


def test_record_hold_persists_and_clear_removes_both() -> None:
    token = pressed_key_registry.record_hold(
        "hdc", "serial-1", hdc_path="hdc.exe", codes=[2015]
    )

    assert [rec["codes"] for rec in _read_disk()] == [[2015]]

    pressed_key_registry.clear(token)

    assert not pressed_key_registry._holds
    assert _read_disk() == []


def test_record_inflight_stays_memory_only() -> None:
    token = pressed_key_registry.record_inflight("serial-1", [2015], hdc_path="hdc.exe")

    assert pressed_key_registry._inflight[token]["codes"] == [2015]
    # 普通按键（tap 在途）不落盘
    assert _read_disk() == []

    pressed_key_registry.clear(token)
    assert not pressed_key_registry._inflight


def test_absorb_hold_codes_merges_duplicates() -> None:
    assert pressed_key_registry.absorb_hold_codes(
        "hdc", "serial-1", hdc_path="hdc.exe", codes=[2015]
    )
    # 同设备同键码再次失败：合并进现有登记，不新增
    assert pressed_key_registry.absorb_hold_codes(
        "hdc", "serial-1", hdc_path="hdc.exe", codes=[2015, 2054]
    )

    holds = list(pressed_key_registry._holds.values())
    assert len(holds) == 1
    assert holds[0]["codes"] == [2015, 2054]


def test_flush_serial_releases_hold_and_inflight(monkeypatch: pytest.MonkeyPatch) -> None:
    hold_token = pressed_key_registry.record_hold(
        "hdc", "serial-1", hdc_path="hdc.exe", codes=[2015]
    )
    inflight_token = pressed_key_registry.record_inflight(
        "serial-1", [2054], hdc_path="hdc.exe"
    )
    released: list[tuple[str, list[int]]] = []

    def _fake_release(hdc_path, serial, codes, timeout=5.0):
        released.append((serial, list(codes)))
        return []

    monkeypatch.setattr(pressed_key_registry, "release_hdc_codes", _fake_release)

    count = pressed_key_registry.flush_serial("serial-1")

    assert count == 2
    assert ("serial-1", [2015]) in released
    assert ("serial-1", [2054]) in released
    assert hold_token not in pressed_key_registry._holds
    assert inflight_token not in pressed_key_registry._inflight


def test_flush_serial_keeps_hold_when_release_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    pressed_key_registry.record_hold("hdc", "serial-1", hdc_path="hdc.exe", codes=[2015])
    monkeypatch.setattr(
        pressed_key_registry,
        "release_hdc_codes",
        lambda hdc_path, serial, codes, timeout=5.0: [2015],  # 送达失败
    )

    count = pressed_key_registry.flush_serial("serial-1")

    assert count == 0
    holds = list(pressed_key_registry._holds.values())
    assert len(holds) == 1 and holds[0]["codes"] == [2015]


def test_flush_all_covers_multiple_serials(monkeypatch: pytest.MonkeyPatch) -> None:
    pressed_key_registry.record_hold("hdc", "serial-1", hdc_path="hdc.exe", codes=[2015])
    pressed_key_registry.record_hold("hdc", "serial-2", hdc_path="hdc.exe", codes=[2054])
    monkeypatch.setattr(
        pressed_key_registry, "release_hdc_codes", lambda hdc_path, serial, codes, timeout=5.0: []
    )

    assert pressed_key_registry.flush_all() == 2
    assert not pressed_key_registry._holds


def test_sweep_pending_adopts_disk_leftover_and_cleans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟崩溃：登记只在落盘存在、内存为空 → sweep 补发后清理。"""
    token = pressed_key_registry.record_hold(
        "hdc", "serial-1", hdc_path="hdc.exe", codes=[2015]
    )
    pressed_key_registry._holds.clear()  # 崩溃：内存丢失

    monkeypatch.setattr(
        pressed_key_registry, "release_hdc_codes", lambda hdc_path, serial, codes, timeout=5.0: []
    )

    summary = pressed_key_registry.sweep_pending()

    assert summary["released"] == 1
    assert summary["kept"] == 0
    assert token not in pressed_key_registry._holds
    assert _read_disk() == []


def test_sweep_pending_keeps_offline_leftover(monkeypatch: pytest.MonkeyPatch) -> None:
    """设备离线（释放未送达）：登记保留待下次 sweep 重试。"""
    pressed_key_registry.record_hold("hdc", "serial-1", hdc_path="hdc.exe", codes=[2015])
    pressed_key_registry._holds.clear()  # 崩溃：内存丢失

    monkeypatch.setattr(
        pressed_key_registry,
        "release_hdc_codes",
        lambda hdc_path, serial, codes, timeout=5.0: [2015],
    )

    summary = pressed_key_registry.sweep_pending()

    assert summary["released"] == 0
    assert summary["kept"] == 1
    # 收养进内存并写回落盘，等待下次重试
    assert [rec["codes"] for rec in _read_disk()] == [[2015]]


def test_sweep_pending_purges_expired_leftover(monkeypatch: pytest.MonkeyPatch) -> None:
    """超过保留期的残留直接清除，不补发。"""
    stale = {
        "token": "stale-token",
        "kind": "hdc",
        "serial": "serial-1",
        "hdc_path": "hdc.exe",
        "codes": [2015],
        "keys": [],
        "created_at": time.time() - 25 * 3600,
    }
    _write_disk([stale])

    release_calls: list[list[int]] = []

    def _fake_release(hdc_path, serial, codes, timeout=5.0):
        release_calls.append(list(codes))
        return []

    monkeypatch.setattr(pressed_key_registry, "release_hdc_codes", _fake_release)

    summary = pressed_key_registry.sweep_pending()

    assert summary["purged"] == 1
    assert release_calls == []  # 过期记录不补发
    assert _read_disk() == []


def test_sweep_pending_releases_local_records(monkeypatch: pytest.MonkeyPatch) -> None:
    """本机登记（Windows/mac）走 pyautogui.keyUp 兜底。"""
    ups: list[str] = []

    fake_pyautogui = type("FakePyautogui", (), {"keyUp": staticmethod(lambda key: ups.append(key))})
    monkeypatch.setitem(__import__("sys").modules, "pyautogui", fake_pyautogui)

    pressed_key_registry.record_hold("local-windows", pressed_key_registry.LOCAL_SERIAL, keys=["shift"])
    pressed_key_registry._holds.clear()  # 崩溃：内存丢失

    summary = pressed_key_registry.sweep_pending()

    assert summary["released"] == 1
    assert ups == ["shift"]


def test_release_hdc_codes_sends_idempotent_key_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """补发命令为逐键 `uinput -K -u`，送达失败返回键码。"""
    commands: list[list[str]] = []

    def _fake_execute(hdc_path, args, timeout=30, retries=1):
        commands.append(args)
        from worker.platforms.harmony_hdc import CommandResult

        return CommandResult("", "", 0)

    monkeypatch.setattr(
        "worker.platforms.harmony_hdc._execute_hdc_command", _fake_execute
    )

    failed = pressed_key_registry.release_hdc_codes("hdc.exe", "serial-1", [2015, 2054])

    assert failed == []
    assert commands == [
        ["-t", "serial-1", "shell", "uinput -K -u 2015"],
        ["-t", "serial-1", "shell", "uinput -K -u 2054"],
    ]
