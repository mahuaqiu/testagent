"""鸿蒙 HDC 和平台管理器的单元测试。"""

import os
import time
from types import SimpleNamespace

import pytest

from worker.actions.spec import ActionTimedOutError, ExecutionControl
from worker.actions.unlock import UnlockScreenAction
from worker.config import PlatformConfig, WorkerConfig
from worker.constants import HARMONY_KEYPAD_COORDINATES, HARMONY_MOBILE_UNLOCK_SWIPE, HARMONY_PC_PASSWORD_BOX
from worker.discovery.harmony import HarmonyDeviceInfo
from worker.platforms import harmony_capture, harmony_hdc, pressed_key_registry
from worker.platforms.harmony import HarmonyPlatformManager
from worker.platforms.harmony_capture import (
    HarmonyCaptureError,
    HarmonyScreenCapture,
    split_jpeg_frames,
)
from worker.platforms.harmony_hdc import (
    CommandResult,
    HarmonyHdcWrapper,
    HdcCommandError,
    classify_harmony_device,
    parse_harmony_display_size,
    parse_harmony_screen_state,
)
from worker.platforms.harmony_keycodes import HARMONY_KEY_MAP
from worker.scheduling.scheduler import ResourceScheduler
from worker.task import Action, ActionStatus, Task
from worker.worker import Worker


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


def test_parse_target_lines_keeps_connection_metadata() -> None:
    output = """
[Empty]
Serial Type Status
mobile-001 USB Ready hdc
pc-001 TCP Ready hdc
offline-001 USB Offline hdc
unauthorized-001 USB Unauthorized hdc
3QC0124A10000066\t\tUSB\tConnected\tlocalhost\thdc
"""

    targets = harmony_hdc.parse_target_lines(output)

    assert [(target.udid, target.connection_type, target.status) for target in targets] == [
        ("mobile-001", "USB", "Ready"),
        ("pc-001", "TCP", "Ready"),
        ("offline-001", "USB", "Offline"),
        ("unauthorized-001", "USB", "Unauthorized"),
        ("3QC0124A10000066", "USB", "Connected"),
    ]


def test_hdc_target_treats_connected_as_ready() -> None:
    # 真机（华为 MateBook 2in1）状态列为 Connected，必须视为可用
    assert harmony_hdc.HdcTarget(udid="a", status="Connected").is_ready
    assert harmony_hdc.HdcTarget(udid="a", status="Ready").is_ready
    assert not harmony_hdc.HdcTarget(udid="a", status="Offline").is_ready


def test_list_target_info_filters_non_ready_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harmony_hdc, "_find_hdc_path", lambda _: "hdc.exe")
    monkeypatch.setattr(
        harmony_hdc,
        "_execute_hdc_command",
        lambda *args, **kwargs: CommandResult(
            "ready-001 USB Ready\n"
            "offline-001 USB Offline\n"
            "connected-001 USB Connected\n"
            "COM1 UART Ready\n",
            "",
            0,
        ),
    )

    assert [target.udid for target in harmony_hdc.list_target_info("configured-hdc.exe")] == [
        "ready-001",
        "connected-001",
    ]


def test_list_target_info_rejects_error_text_even_when_exit_code_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harmony_hdc, "_find_hdc_path", lambda _: "hdc.exe")
    monkeypatch.setattr(
        harmony_hdc,
        "_execute_hdc_command",
        lambda *args, **kwargs: CommandResult("error: service unavailable", "", 0),
    )

    with pytest.raises(HdcCommandError):
        harmony_hdc.list_target_info("configured-hdc.exe")


def test_list_target_info_restarts_hdc_once_after_connect_server_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harmony_hdc, "_find_hdc_path", lambda _: "hdc.exe")
    command_calls: list[tuple[list[str], dict]] = []
    results = iter([
        CommandResult("Connect server failed", "", 1),
        CommandResult("device-001 USB Ready", "", 0),
    ])

    def execute(*args, **kwargs):
        command_calls.append((args[1], kwargs))
        return next(results)

    restart_paths: list[str] = []
    monkeypatch.setattr(harmony_hdc, "_execute_hdc_command", execute)
    monkeypatch.setattr(
        harmony_hdc,
        "restart_hdc_server",
        lambda path: restart_paths.append(path) or CommandResult("", "", 0),
    )

    targets = harmony_hdc.list_target_info("configured-hdc.exe")

    assert [target.udid for target in targets] == ["device-001"]
    assert restart_paths == ["hdc.exe"]
    assert command_calls == [
        (["list", "targets", "-v"], {"retries": 2, "timeout": 30}),
        (["list", "targets", "-v"], {"retries": 0}),
    ]


def test_list_target_info_does_not_restart_for_empty_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harmony_hdc, "_find_hdc_path", lambda _: "hdc.exe")
    monkeypatch.setattr(
        harmony_hdc,
        "_execute_hdc_command",
        lambda *args, **kwargs: CommandResult("[Empty]", "", 0),
    )
    monkeypatch.setattr(
        harmony_hdc,
        "restart_hdc_server",
        lambda path: (_ for _ in ()).throw(AssertionError("空设备列表不应重启 HDC")),
    )

    assert harmony_hdc.list_target_info("configured-hdc.exe") == []


def test_hdc_restart_uses_start_replace_command(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(
        harmony_hdc,
        "_execute_hdc_command",
        lambda *args, **kwargs: calls.append((args[1], kwargs))
        or CommandResult("server restarted", "", 0),
    )

    result = harmony_hdc.restart_hdc_server("hdc.exe")

    assert result.output == "server restarted"
    assert calls == [(["start", "-r"], {"timeout": 30, "retries": 0})]


def test_worker_start_restarts_hdc_once_for_both_harmony_platforms(monkeypatch) -> None:
    worker = Worker.__new__(Worker)
    worker.harmony_mobile_manager = SimpleNamespace(hdc_path="mobile-hdc.exe")
    worker.harmony_pc_manager = SimpleNamespace(hdc_path="pc-hdc.exe")
    calls: list[str] = []

    monkeypatch.setattr(
        "worker.platforms.harmony_hdc.restart_hdc_server",
        lambda path: calls.append(path) or CommandResult("", "", 0),
    )

    worker._restart_harmony_hdc_server()

    assert calls == ["mobile-hdc.exe"]


def test_find_hdc_path_accepts_command_line_tools_directory(tmp_path) -> None:
    hdc_path = tmp_path / "sdk" / "default" / "openharmony" / "toolchains" / "hdc.exe"
    hdc_path.parent.mkdir(parents=True)
    hdc_path.write_bytes(b"hdc")

    assert harmony_hdc._find_hdc_path(str(tmp_path)) == str(hdc_path)


def test_execute_hdc_command_retries_transient_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeProcess:
        def __init__(self, result: CommandResult):
            self.result = result
            self.returncode = result.exit_code

        def communicate(self, timeout=None):
            return self.result.output.encode(), self.result.error.encode()

        def kill(self):
            pass

    results = iter(
        [
            CommandResult("", "service unavailable", 1),
            CommandResult("ok", "", 0),
        ]
    )
    monkeypatch.setattr(harmony_hdc, "popen_cmd", lambda *args, **kwargs: FakeProcess(next(results)))
    monkeypatch.setattr(harmony_hdc.time, "sleep", lambda _: None)

    result = harmony_hdc._execute_hdc_command("hdc.exe", ["list"], retries=1)

    assert result == CommandResult("ok", "", 0)


def test_execute_hdc_command_no_retry_for_action_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """动作类命令（如 uiInput）瞬态失败不得自动重试，避免动作重复执行。"""
    calls: list[list[str]] = []

    class FakeProcess:
        returncode = 1

        def communicate(self, timeout=None):
            return b"", b"service unavailable"

        def kill(self):
            pass

    def fake_popen(cmdline, *args, **kwargs):
        calls.append(list(cmdline))
        return FakeProcess()

    monkeypatch.setattr(harmony_hdc, "popen_cmd", fake_popen)
    monkeypatch.setattr(harmony_hdc.time, "sleep", lambda _: None)

    result = harmony_hdc._execute_hdc_command(
        "hdc.exe",
        ["-t", "serial-1", "shell", "uitest uiInput click 100 200"],
        retries=1,
    )

    assert result == CommandResult("", "service unavailable", 1)
    assert len(calls) == 1


def test_is_readonly_hdc_command_classification() -> None:
    """只读命令可重试，动作类命令不可重试。"""
    readonly = [
        ["-t", "s1", "shell", "hidumper -s 3704 -a -all"],
        ["-t", "s1", "shell", "rm -f /a && snapshot_display -f /a"],
        ["-t", "s1", "shell", "settings get secure x"],
        ["-t", "s1", "shell", "uitest dumpLayout /tmp/d.json"],
        ["list", "targets", "-v"],
        ["-t", "s1", "fport", "ls"],
        ["-t", "s1", "file", "recv", "/a", "/b"],
    ]
    for args in readonly:
        assert harmony_hdc._is_readonly_hdc_command(args), f"应视为只读: {args}"

    actions = [
        ["-t", "s1", "shell", "uitest uiInput click 100 200"],
        ["-t", "s1", "shell", "uitest uiInput swipe 1 2 3 4 100"],
        ["-t", "s1", "shell", "power-shell suspend"],
        ["-t", "s1", "shell", "settings put secure x 1"],
        ["-t", "s1", "shell", "uitest start-daemon singleness"],
        ["-t", "s1", "file", "send", "/a", "/b"],
        ["-t", "s1", "fport", "tcp:9000", "tcp:8012"],
    ]
    for args in actions:
        assert not harmony_hdc._is_readonly_hdc_command(args), f"不应视为只读: {args}"


def test_input_text_escapes_single_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    commands: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command: commands.append(command) or CommandResult("", "", 0),
    )

    assert wrapper.input_text_at(10, 20, "a'b") is True
    assert commands == ["uitest uiInput inputText 10 20 'a'\"'\"'b'"]


@pytest.mark.parametrize("text", ["中文 空格", 'a"b\\c', "line1\nline2", "$HOME; echo x"])
def test_input_text_quotes_special_characters(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    commands: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command: commands.append(command) or CommandResult("", "", 0),
    )

    assert wrapper.input_text_at(12, 34, text)
    assert commands == [
        f"uitest uiInput inputText 12 34 {harmony_hdc._quote_remote_shell_argument(text)}"
    ]


def test_harmony_keycodes_have_single_correct_direction_mapping() -> None:
    assert HarmonyHdcWrapper.KEY_MAP is HARMONY_KEY_MAP
    assert HarmonyPlatformManager.KEY_MAP is HARMONY_KEY_MAP
    assert [HARMONY_KEY_MAP[key] for key in ("DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT", "DPAD_CENTER")] == [2012, 2013, 2014, 2015, 2016]


def _make_command_capture_wrapper(
    monkeypatch: pytest.MonkeyPatch, output: str = "", exit_code: int = 0
) -> tuple[HarmonyHdcWrapper, list[str]]:
    """构造只记录 shell 命令的 wrapper，用于断言 uiInput 命令模板。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    commands: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: commands.append(command)
        or CommandResult(output, "", exit_code),
    )
    return wrapper, commands


def test_double_tap_uses_native_double_click_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 真机风险预防：两次 tap 模拟的间隔不受控，可能超出系统双击判定窗口，
    # 必须用 uitest 原生 doubleClick（awesome-hdc uiInput 官方命令表）
    wrapper, commands = _make_command_capture_wrapper(monkeypatch)

    assert wrapper.double_tap(100, 200) is True
    assert commands == ["uitest uiInput doubleClick 100 200"]


def test_long_tap_uses_native_long_click_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # uitest uiInput 官方签名是 longClick x y（无时长参数）；
    # 旧实现的 click x y duration 不在官方命令表内，真机可能被当普通点击
    wrapper, commands = _make_command_capture_wrapper(monkeypatch)

    assert wrapper.long_tap(30, 40) is True
    assert wrapper.long_tap(30, 40, duration=2500) is True
    assert commands == [
        "uitest uiInput longClick 30 40",
        "uitest uiInput longClick 30 40",
    ]
    assert wrapper.long_tap(30, 40, duration=0) is False


def test_has_app_rejects_error_output_even_when_exit_code_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # bm dump -n 对未安装包仍会输出失败文案且 exit_code 可能为 0，
    # 不能只用“输出非空”判定已安装
    wrapper, _ = _make_command_capture_wrapper(
        monkeypatch, output="error: failed to get information"
    )
    assert wrapper.has_app("com.example.app") is False

    wrapper, _ = _make_command_capture_wrapper(
        monkeypatch, output='{"name": "com.example.app", "versionName": "1.0"}'
    )
    assert wrapper.has_app("com.example.app") is True

    # 输出非空但不含包名（异常回显）同样判未安装
    wrapper, _ = _make_command_capture_wrapper(monkeypatch, output="OK")
    assert wrapper.has_app("com.example.app") is False


def test_shell_passes_bare_command_without_wrapping_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 真机回归：shell() 手工包裹的双引号会透传到设备端，
    # /bin/sh 把整段字符串当单个命令名报 inaccessible or not found，
    # 导致 device_category/display_size 全部失败、设备不入池。
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    executed: list[list[str]] = []
    monkeypatch.setattr(
        wrapper,
        "_execute",
        lambda args, timeout=30: executed.append(args) or CommandResult("ok", "", 0),
    )

    wrapper.shell("param get const.product.devicetype")
    wrapper.shell("hidumper -s 10 -a screen")
    # 旧调用方若自带包裹引号，剥掉后再传递
    wrapper.shell('"param get const.product.model"')

    assert executed == [
        ["shell", "param get const.product.devicetype"],
        ["shell", "hidumper -s 10 -a screen"],
        ["shell", "param get const.product.model"],
    ]


def test_harmony_device_classification_uses_exact_property_values() -> None:
    assert classify_harmony_device({"const.product.type": "tablet"}) == "mobile"
    assert classify_harmony_device({"const.product.device_type": "desktop"}) == "pc"
    assert classify_harmony_device({"const.product.name": "my-pc-phone-shell"}) == "unknown"
    assert classify_harmony_device({"const.product.type": "smartphone-pro"}) == "unknown"
    # 真机（华为 MateBook Pro）只有 const.product.devicetype=2in1
    assert classify_harmony_device({"const.product.devicetype": "2in1"}) == "pc"
    assert classify_harmony_device({"const.product.devicetype": "phone"}) == "mobile"


def test_harmony_device_category_reads_real_pc_property_and_skips_missing_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    outputs = {
        "param get const.product.devicetype": "2in1\n",
        "param get const.product.type": "[Fail]Get parameter fail! errNum is:106\n",
        "param get const.product.device_type": "[Fail]Get parameter fail! errNum is:106\n",
        "param get const.product.form": "[Fail]Get parameter fail! errNum is:106\n",
        "param get const.product.family": "[Fail]Get parameter fail! errNum is:106\n",
    }
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command: CommandResult(outputs[command], "", 0),
    )

    assert wrapper.device_category() == "pc"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("width: 3120, height: 2080", (3120, 2080)),
        ("screenWidth=3120\nscreenHeight=2080", (3120, 2080)),
        ("Display 0: 3120x2080", (3120, 2080)),
        ("resolution: 3120 * 2080", (3120, 2080)),
        ("bounds: [0, 0, 3120, 2080]", (3120, 2080)),
        ("no display metrics", (0, 0)),
    ],
)
def test_harmony_display_size_accepts_realistic_hidumper_formats(
    output: str, expected: tuple[int, int]
) -> None:
    assert parse_harmony_display_size(output) == expected


def test_harmony_display_and_state_parse_real_had_w32_output() -> None:
    output = (
        "screen[0]: id=0, powerStatus=POWER_STATUS_ON, "
        "screenType=EXTERNAL_TYPE, render resolution=3120x2080, "
        "physical resolution=3120x2080, isVirtual=false"
    )

    assert parse_harmony_display_size(output) == (3120, 2080)
    assert parse_harmony_screen_state(output) == "AWAKE"
    assert parse_harmony_screen_state("powerStatus=POWER_STATUS_OFF") == "SLEEP"


def test_harmony_input_action_clicks_focuses_then_types(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_mobile")
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))
    calls: list[tuple[str, object]] = []
    client = SimpleNamespace(
        tap=lambda x, y: calls.append(("tap", (x, y))) or True,
        input_text=lambda text: calls.append(("input_text", text)) or True,
    )

    manager.input_text_at(23, 45, "中文 input", context=client)

    assert calls == [("tap", (23, 45)), ("input_text", "中文 input")]
    assert sleeps == [0.3]


def test_harmony_device_info_uses_public_platform_type() -> None:
    mobile = HarmonyDeviceInfo("m", "", "", "", "", (0, 0), "online", "mobile")
    pc = HarmonyDeviceInfo("p", "", "", "", "", (0, 0), "online", "pc")
    unknown = HarmonyDeviceInfo("u", "", "", "", "", (0, 0), "online")

    assert mobile.to_dict()["platform"] == "harmony_mobile"
    assert pc.to_dict()["platform"] == "harmony_pc"
    assert unknown.to_dict()["platform"] == "unknown"


def test_harmony_action_whitelists_match_device_shapes() -> None:
    mobile = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_mobile")
    pc = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")

    assert mobile.is_action_supported("unlock_screen")
    assert pc.is_action_supported("unlock_screen")
    assert pc.is_action_supported("double_click")
    assert pc.is_action_supported("right_click")
    assert not mobile.is_action_supported("right_click")
    assert not pc.is_action_supported("start_recording")
    assert not pc.is_action_supported("cmd_exec")


def test_harmony_pc_right_click_uses_long_tap() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    calls: list[tuple[int, int]] = []
    client = SimpleNamespace(
        long_tap=lambda x, y: calls.append((x, y)) or True,
    )

    manager.right_click(123, 456, context=client)

    assert calls == [(123, 456)]


def test_harmony_pc_move_uses_hdc_uinput() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    calls: list[tuple[int, int]] = []
    client = SimpleNamespace(
        move_mouse=lambda x, y: calls.append((x, y)) or True,
    )

    manager.move(123, 456, context=client)

    assert calls == [(123, 456)]


def test_harmony_mobile_move_uses_hdc_uinput() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_mobile")
    calls: list[tuple[int, int]] = []
    client = SimpleNamespace(
        move_mouse=lambda x, y: calls.append((x, y)) or True,
    )

    manager.move(1, 2, context=client)

    assert calls == [(1, 2)]


def test_harmony_move_actions_are_supported_on_both_device_shapes() -> None:
    mobile = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_mobile")
    pc = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")

    for manager in (mobile, pc):
        assert manager.is_action_supported("ocr_move")
        assert manager.is_action_supported("image_move")


def test_harmony_ocr_move_returns_ocr_info() -> None:
    ocr_info = [{"text": "设置", "confidence": 0.99}]
    manager = HarmonyPlatformManager(
        PlatformConfig(),
        ocr_client=SimpleNamespace(get_last_ocr_info=lambda: ocr_info),
        device_type="harmony_mobile",
    )
    calls: list[tuple[int, int]] = []
    client = SimpleNamespace(
        move_mouse=lambda x, y: calls.append((x, y)) or True,
    )
    manager.take_screenshot = lambda context=None: b"screenshot"
    manager._find_text_position = lambda *args, **kwargs: (10, 20)

    result = manager.execute_action(
        client,
        Action.from_dict({"action_type": "ocr_move", "value": "设置"}),
    )

    assert result.status == ActionStatus.SUCCESS
    assert result.ocr_info == ocr_info
    assert calls == [(10, 20)]


def test_harmony_ocr_move_failure_still_returns_ocr_info() -> None:
    ocr_info = [{"text": "设置", "confidence": 0.99}]
    manager = HarmonyPlatformManager(
        PlatformConfig(),
        ocr_client=SimpleNamespace(get_last_ocr_info=lambda: ocr_info),
        device_type="harmony_mobile",
    )
    client = SimpleNamespace(
        move_mouse=lambda *_: (_ for _ in ()).throw(NotImplementedError("移动失败")),
    )
    manager.take_screenshot = lambda context=None: b"screenshot"
    manager._find_text_position = lambda *args, **kwargs: (10, 20)

    result = manager.execute_action(
        client,
        Action.from_dict({"action_type": "ocr_move", "value": "设置"}),
    )

    assert result.status == ActionStatus.FAILED
    assert result.error == "移动失败"
    assert result.ocr_info == ocr_info


def test_harmony_mobile_image_move_uses_hdc_uinput() -> None:
    manager = HarmonyPlatformManager(
        PlatformConfig(),
        ocr_client=SimpleNamespace(get_last_ocr_info=lambda: []),
        device_type="harmony_mobile",
    )
    calls: list[tuple[int, int]] = []
    client = SimpleNamespace(
        move_mouse=lambda x, y: calls.append((x, y)) or True,
    )
    manager.take_screenshot = lambda context=None: b"screenshot"
    manager._find_image_position = lambda *args, **kwargs: (30, 40)

    result = manager.execute_action(
        client,
        Action.from_dict({
            "action_type": "image_move",
            "image_base64": "dGVzdA==",
        }),
    )

    assert result.status == ActionStatus.SUCCESS
    assert calls == [(30, 40)]


def test_harmony_hdc_move_mouse_uses_uinput_command(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper, commands = _make_command_capture_wrapper(monkeypatch)

    assert wrapper.move_mouse(123, 456) is True
    assert commands == ["uinput -M -m 123 456"]


def test_harmony_hdc_activate_window_uses_aa_start_command(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper, commands = _make_command_capture_wrapper(monkeypatch)

    assert wrapper.activate_window("com.example.app", "MainAbility") is True
    assert commands == ["aa start -b 'com.example.app' -a 'MainAbility'"]


def test_harmony_pc_activate_window_accepts_bundle_and_ability_fields() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    calls: list[tuple[str, str]] = []
    client = SimpleNamespace(
        activate_window=lambda bundle, ability: calls.append((bundle, ability)) or True,
    )
    action = Action.from_dict({
        "action_type": "activate_window",
        "value": "com.example.app",
        "name": "MainAbility",
    })

    result = manager.execute_action(client, action)

    assert result.status == ActionStatus.SUCCESS
    assert calls == [("com.example.app", "MainAbility")]


def test_harmony_pc_activate_window_requires_both_fields() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    action = Action.from_dict({
        "action_type": "activate_window",
        "value": "com.example.app",
    })

    result = manager.execute_action(SimpleNamespace(), action)

    assert result.status == ActionStatus.FAILED
    assert result.error == "value（bundle 名称）和 name（ability 名称）均为必填"


def test_harmony_activate_window_fields_round_trip_from_camel_case() -> None:
    action = Action.from_dict({
        "action_type": "activate_window",
        "value": "com.example.app",
        "name": "MainAbility",
    })

    assert action.value == "com.example.app"
    assert action.name == "MainAbility"
    assert action.to_dict() == {
        "action_type": "activate_window",
        "value": "com.example.app",
        "name": "MainAbility",
    }


def test_harmony_hdc_window_commands_report_remote_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper, _ = _make_command_capture_wrapper(
        monkeypatch,
        output="[Fail] command failed",
    )

    assert wrapper.move_mouse(1, 2) is False
    assert wrapper.activate_window("com.example.app", "MainAbility") is False


def test_harmony_click_turns_false_hdc_result_into_error() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    client = SimpleNamespace(tap=lambda x, y: False)

    with pytest.raises(harmony_hdc.HarmonyError):
        manager.click(1, 2, context=client)


def test_harmony_screenshot_rejects_empty_file(tmp_path) -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_mobile")

    def screenshot(path: str) -> bool:
        open(path, "wb").close()
        return True

    client = SimpleNamespace(screenshot=screenshot)

    with pytest.raises(harmony_hdc.HarmonyError, match="截图为空"):
        manager.get_screenshot(client)


def test_harmony_screenshot_rejects_invalid_image(tmp_path) -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_mobile")

    def screenshot(path: str) -> bool:
        with open(path, "wb") as file:
            file.write(b"not-an-image")
        return True

    client = SimpleNamespace(screenshot=screenshot)

    with pytest.raises(harmony_hdc.HarmonyError, match="截图格式无效"):
        manager.get_screenshot(client)


def test_hdc_screenshot_merges_capture_cleanup_and_uses_binary_pull(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    shell_calls: list[str] = []
    pull_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: shell_calls.append(command) or CommandResult("", "", 0),
    )
    monkeypatch.setattr(
        wrapper,
        "pull_file",
        lambda remote_path, local_path, timeout=30: pull_calls.append(
            (remote_path, local_path)
        )
        or True,
    )

    local_path = str(tmp_path / "screenshot.jpeg")
    assert wrapper.screenshot(local_path) is True
    assert len(shell_calls) == 1
    assert shell_calls[0].startswith("rm -f /data/local/tmp/zq_worker_screenshot_")
    assert " && snapshot_display -f " in shell_calls[0]
    assert "base64" not in shell_calls[0]
    assert len(pull_calls) == 1
    assert pull_calls[0][1] == local_path


def test_hdc_screenshot_uses_short_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """截图与传输各 10s 短超时：snapshot_display 卡死时快速失败。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    captured: list[dict] = []

    def shell(command, timeout=30):
        captured.append({"op": "shell", "timeout": timeout})
        return CommandResult("", "", 0)

    def pull_file(remote_path, local_path, timeout=30):
        captured.append({"op": "pull", "timeout": timeout})
        return True

    monkeypatch.setattr(wrapper, "shell", shell)
    monkeypatch.setattr(wrapper, "pull_file", pull_file)

    assert wrapper.screenshot("out.jpeg") is True
    assert captured == [
        {"op": "shell", "timeout": wrapper.SCREENSHOT_TIMEOUT_SECONDS},
        {"op": "pull", "timeout": wrapper.SCREENSHOT_TIMEOUT_SECONDS},
    ]


def test_hdc_screenshot_wakes_and_retries_once_when_screen_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """熄屏截图失败：wakeup 幂等唤醒后重试一次，成功即返回。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    shell_results = iter([
        CommandResult("Fail to snapshot display", "", 1),
        CommandResult("", "", 0),
    ])
    shell_calls: list[str] = []
    wakeups: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: shell_calls.append(command) or next(shell_results),
    )
    monkeypatch.setattr(
        wrapper, "pull_file", lambda remote_path, local_path, timeout=30: True
    )
    monkeypatch.setattr(wrapper, "is_screen_on", lambda: False)
    monkeypatch.setattr(
        wrapper, "wakeup", lambda: wakeups.append("wakeup") or True
    )
    monkeypatch.setattr(
        harmony_hdc.time, "sleep", lambda _s: None
    )

    assert wrapper.screenshot("out.jpeg") is True
    assert len(shell_calls) == 2
    assert wakeups == ["wakeup"]


def test_hdc_screenshot_no_retry_when_screen_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """亮屏截图失败不重试：单次尝试后返回失败，不改变设备状态。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    shell_calls: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: shell_calls.append(command)
        or CommandResult("Fail to snapshot display", "", 1),
    )
    monkeypatch.setattr(wrapper, "is_screen_on", lambda: True)

    def _forbidden_wakeup():
        raise AssertionError("亮屏失败不应唤醒设备")

    monkeypatch.setattr(wrapper, "wakeup", _forbidden_wakeup)

    assert wrapper.screenshot("out.jpeg") is False
    assert len(shell_calls) == 1


@pytest.mark.parametrize("platform", ["harmony_mobile", "harmony_pc"])
def test_harmony_task_requires_device_id(platform: str) -> None:
    worker = Worker.__new__(Worker)
    worker.supported_platforms = [platform]
    worker.device_monitor = SimpleNamespace(get_online_devices=lambda _: ["udid-1"])

    manager = HarmonyPlatformManager(PlatformConfig(), device_type=platform)
    task = Task.create(
        platform=platform,
        actions=[{"action_type": "wait", "value": 1}],
        device_id=None,
        generate_id=False,
    )

    result = worker._validate_task(task, manager)

    assert result is not None
    assert result.status == ActionStatus.FAILED
    assert "device_id is required" in result.error


def test_harmony_task_rejects_unknown_device_id() -> None:
    worker = Worker.__new__(Worker)
    worker.supported_platforms = ["harmony_pc"]
    worker.device_monitor = SimpleNamespace(get_online_devices=lambda _: ["udid-1"])
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    task = Task.create(
        platform="harmony_pc",
        actions=[{"action_type": "wait", "value": 1}],
        device_id="missing",
        generate_id=False,
    )

    result = worker._validate_task(task, manager)

    assert result is not None
    assert result.status == ActionStatus.FAILED
    assert result.error == "Device not found: missing"


def test_harmony_scheduler_isolates_platform_and_device() -> None:
    scheduler = ResourceScheduler()

    mobile = scheduler.try_acquire("harmony_mobile", "same-udid", "mobile-task")
    assert mobile is not None
    assert scheduler.is_busy("harmony_mobile", "same-udid")
    assert scheduler.try_acquire("harmony_mobile", "same-udid", "other-task") is None
    pc = scheduler.try_acquire("harmony_pc", "same-udid", "pc-task")
    assert pc is not None

    scheduler.release_lease(mobile)
    scheduler.release_lease(pc)

def test_harmony_unlock_uses_mobile_branch() -> None:
    action = UnlockScreenAction()
    platform = SimpleNamespace(platform="harmony_mobile")
    calls: list[tuple[int, int, int, int]] = []
    client = SimpleNamespace(swipe=lambda x1, y1, x2, y2: calls.append((x1, y1, x2, y2)))

    action._trigger_password_screen(platform, client, "swipe_up")

    assert calls == [(540, 2000, 540, 500)]
    assert action._get_keypad_coords(platform, client)


def test_harmony_unlock_uses_1260x2720_keypad_coordinates() -> None:
    action = UnlockScreenAction()
    platform = SimpleNamespace(
        platform="harmony_mobile",
        _unlock_config={
            "harmony_keypad": {
                "1260x2720": {
                    "1": {"x": 340, "y": 1475},
                    "4": {"x": 340, "y": 1785},
                },
            },
        },
    )

    action._get_device_resolution = lambda _platform, _context: (1260, 2720)  # type: ignore[method-assign]

    coords = action._get_keypad_coords(platform, object())

    assert coords["1"] == {"x": 340, "y": 1475}
    assert coords["4"] == {"x": 340, "y": 1785}


def _forbidden_screenshot(*_args, **_kwargs):
    raise AssertionError("鸿蒙解锁链路不允许截图（snapshot_display 可能长时间阻塞）")


def test_harmony_unlock_mobile_password_flow_has_no_screenshots(monkeypatch) -> None:
    """鸿蒙手机带密码解锁：全流程零截图，分辨率走 hidumper display_size。"""
    monkeypatch.setattr("worker.actions.unlock.time.sleep", lambda _s: None)
    screenshots: list[object] = []
    display_queries: list[object] = []
    swipes: list[tuple[int, int, int, int]] = []
    taps: list[tuple[int, int]] = []
    lock_states = iter([True, False])

    client = SimpleNamespace(
        display_size=lambda: display_queries.append(1) or (1260, 2720),
        is_locked=lambda: next(lock_states),
        is_screen_on=lambda: True,
        is_interactive=lambda: True,
        swipe=lambda x1, y1, x2, y2: swipes.append((x1, y1, x2, y2)),
        tap=lambda x, y: taps.append((x, y)),
    )
    platform = SimpleNamespace(
        platform="harmony_mobile",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        take_screenshot=lambda *args, **kwargs: screenshots.append(1)
        or _forbidden_screenshot(),
    )

    result = UnlockScreenAction().execute(
        platform, Action(action_type="unlock_screen", value="123456"), context=client
    )

    assert result.status == ActionStatus.SUCCESS
    assert screenshots == []
    assert display_queries == [1]
    assert swipes == [HARMONY_MOBILE_UNLOCK_SWIPE]
    keypad = HARMONY_KEYPAD_COORDINATES["1260x2720"]
    assert taps == [(keypad[d]["x"], keypad[d]["y"]) for d in "123456"]


def test_harmony_unlock_pc_flow_has_no_screenshots_and_no_resolution_query(monkeypatch) -> None:
    """鸿蒙 PC 解锁：文本框输入密码，全程零截图、零分辨率查询。"""
    monkeypatch.setattr("worker.actions.unlock.time.sleep", lambda _s: None)
    screenshots: list[object] = []
    pressed_keys: list[str] = []
    texts: list[str] = []
    lock_states = iter([True, False])

    def _forbidden_display_size():
        raise AssertionError("鸿蒙 PC 解锁不需要查询分辨率")

    def _forbidden_press_key(_key):
        raise AssertionError("鸿蒙 PC 解锁按键必须走 uinput -K 通道，不允许 hdc.press_key")

    client = SimpleNamespace(
        display_size=_forbidden_display_size,
        is_locked=lambda: next(lock_states),
        is_screen_on=lambda: True,
        swipe=lambda *args: None,
        tap=lambda x, y: True,
        input_text=lambda text: texts.append(text) or True,
        press_key=_forbidden_press_key,
    )
    platform = SimpleNamespace(
        platform="harmony_pc",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        press=lambda key, context=None: pressed_keys.append(key),
        take_screenshot=lambda *args, **kwargs: screenshots.append(1)
        or _forbidden_screenshot(),
    )

    result = UnlockScreenAction().execute(
        platform, Action(action_type="unlock_screen", value="123456"), context=client
    )

    assert result.status == ActionStatus.SUCCESS
    assert screenshots == []
    assert texts == ["123456"]
    # Ctrl+A / BackSpace / ENTER 统一走 platform.press（uinput -K 通道），
    # 不再调用 hdc.press_key（uitest uiInput keyEvent 在鸿蒙 PC 上不可靠）
    assert pressed_keys == ["ctrl+a", "BACKSPACE", "ENTER"]


def test_harmony_unlock_no_password_skips_resolution_query(monkeypatch) -> None:
    """鸿蒙手机无密码解锁：仅滑动，不查询分辨率、零截图。"""
    monkeypatch.setattr("worker.actions.unlock.time.sleep", lambda _s: None)
    swipes: list[tuple[int, int, int, int]] = []
    lock_states = iter([True, False])

    client = SimpleNamespace(
        display_size=lambda: (_ for _ in ()).throw(
            AssertionError("无密码解锁不需要分辨率")
        ),
        is_locked=lambda: next(lock_states),
        is_screen_on=lambda: True,
        is_interactive=lambda: True,
        swipe=lambda x1, y1, x2, y2: swipes.append((x1, y1, x2, y2)),
    )
    platform = SimpleNamespace(
        platform="harmony_mobile",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        take_screenshot=_forbidden_screenshot,
    )

    result = UnlockScreenAction().execute(
        platform, Action(action_type="unlock_screen"), context=client
    )

    assert result.status == ActionStatus.SUCCESS
    assert swipes == [HARMONY_MOBILE_UNLOCK_SWIPE]


def test_harmony_brightness_check_failure_assumes_screen_on_without_screenshot() -> None:
    """hidumper 熄屏检测异常时按亮屏处理继续解锁，不回退截图。"""
    def _broken_is_screen_on():
        raise RuntimeError("hidumper down")

    client = SimpleNamespace(is_screen_on=_broken_is_screen_on)
    platform = SimpleNamespace(
        platform="harmony_mobile",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        take_screenshot=_forbidden_screenshot,
    )

    assert UnlockScreenAction()._check_screen_brightness(platform, client) is True


def test_unlock_deadline_expiry_terminates_before_device_interaction() -> None:
    """截止时间已过：解锁在首个检查点立即终止，不触碰设备。"""
    action = Action(action_type="unlock_screen", value="123456")
    action.execution_control = ExecutionControl(deadline_monotonic=time.monotonic() - 1)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("超时后不应有任何设备交互")

    client = SimpleNamespace(
        display_size=_forbidden,
        is_locked=_forbidden,
        is_screen_on=_forbidden,
        is_interactive=_forbidden,
        swipe=_forbidden,
        tap=_forbidden,
    )
    platform = SimpleNamespace(
        platform="harmony_mobile",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        take_screenshot=_forbidden_screenshot,
    )

    with pytest.raises(ActionTimedOutError):
        UnlockScreenAction().execute(platform, action, context=client)


class _ExpiringControl:
    """第 N 个检查点抛 ActionTimedOutError 的假执行控制（等待也计检查点）。"""

    def __init__(self, checkpoints_left: int) -> None:
        self.checkpoints_left = checkpoints_left

    def checkpoint(self) -> None:
        self.checkpoints_left -= 1
        if self.checkpoints_left <= 0:
            raise ActionTimedOutError("Task timeout")

    def wait(self, seconds: float) -> None:
        self.checkpoint()


def test_unlock_deadline_expiry_interrupts_password_digits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """输密码中途截止时间耗尽：立即抛超时，不点余下按键。"""
    monkeypatch.setattr("worker.actions.unlock.time.sleep", lambda _s: None)
    taps: list[tuple[int, int]] = []
    client = SimpleNamespace(
        display_size=lambda: (1260, 2720),
        is_locked=lambda: True,
        is_screen_on=lambda: True,
        is_interactive=lambda: True,
        swipe=lambda *args: None,
        tap=lambda x, y: taps.append((x, y)),
    )
    platform = SimpleNamespace(
        platform="harmony_mobile",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        take_screenshot=_forbidden_screenshot,
    )
    action = Action(action_type="unlock_screen", value="1234567890")
    # 检查点序列：起始、检测后、滑动前、滑动后等待、输密码前、
    # 数字1前、数字1后间隔 → 第 7 个在首个数字的间隔等待触发
    action.execution_control = _ExpiringControl(checkpoints_left=7)

    with pytest.raises(ActionTimedOutError):
        UnlockScreenAction().execute(platform, action, context=client)

    assert len(taps) == 1


def test_harmony_lock_state_parsing_tolerates_dump_variants() -> None:
    assert harmony_hdc.parse_harmony_lock_state("screenLocked: true") is True
    assert harmony_hdc.parse_harmony_lock_state(" screenLocked          False") is False
    assert harmony_hdc.parse_harmony_lock_state("isScreenLocked = 1") is True
    assert harmony_hdc.parse_harmony_lock_state("screen_locked no") is False
    assert harmony_hdc.parse_harmony_lock_state("screenLockStatus: LOCKED") is True
    assert harmony_hdc.parse_harmony_lock_state("lockState = unlocked") is False
    assert harmony_hdc.parse_harmony_lock_state("no lock info here") is None


SCREENLOCK_MULTIUSER_DUMP = (
    "----------------------------------ScreenlockService-----------------------"
    "-----------\n"
    " Screenlock system state\tValue\t\tDescription\n"
    " * screenState  \ttrue\t\tscreen on / off status\n"
    " * interactiveState  \t0\t\t100\n"
    " * deviceLocked  \ttrue\t\t100\n"
    " * screenLocked  \ttrue\t\t100\n"
    " * interactiveState  \t2\t\t101\n"
    " * deviceLocked  \tfalse\t\t101\n"
    " * screenLocked  \tfalse\t\t101\n"
)


def test_harmony_lock_state_multiuser_picks_max_user_id() -> None:
    """多用户 dump 同一字段多行：取 userId 最大（活跃用户）的锁屏状态。"""
    assert harmony_hdc.parse_harmony_lock_state(SCREENLOCK_MULTIUSER_DUMP) is False
    assert harmony_hdc.parse_harmony_interactive_state(SCREENLOCK_MULTIUSER_DUMP) == 2


def test_harmony_lock_state_multiuser_dump_via_screenlock_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合并查询在多用户 dump 下返回活跃用户（userId 最大）的两态。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: CommandResult(SCREENLOCK_MULTIUSER_DUMP, "", 0),
    )

    assert wrapper.screenlock_status() == {"locked": False, "interactive_state": 2}


def test_harmony_lock_state_multirow_without_user_id_keeps_first_row() -> None:
    """多行但行尾没有 userId（旧版本格式）：保持第一行，与历史行为一致。"""
    dump = "screenLocked: true\nscreenLocked: false\n"
    assert harmony_hdc.parse_harmony_lock_state(dump) is True


def test_harmony_is_locked_prefers_screenlock_service_then_screen_state() -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.shell = lambda cmd, timeout=30: harmony_hdc.CommandResult(  # type: ignore[method-assign]
        "screenLocked: false" if "3704" in cmd else "", "", 0
    )
    assert wrapper.is_locked() is False

    # 锁屏服务 dump 不可用时退化为熄屏代理
    wrapper.shell = lambda cmd, timeout=30: harmony_hdc.CommandResult("", "", 1)  # type: ignore[method-assign]
    wrapper.is_screen_on = lambda: False  # type: ignore[method-assign]
    assert wrapper.is_locked() is True


def test_harmony_wakeup_uses_power_shell_and_falls_back_to_power_key() -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    commands: list[str] = []

    wrapper.shell = lambda cmd, timeout=30: (  # type: ignore[method-assign]
        commands.append(cmd) or harmony_hdc.CommandResult("", "", 0)
    )
    assert wrapper.wakeup() is True
    assert commands == ["power-shell wakeup"]

    # power-shell 失败时回退 POWER 键
    wrapper.shell = lambda cmd, timeout=30: harmony_hdc.CommandResult("fail", "", 0)  # type: ignore[method-assign]
    pressed: list[str] = []
    wrapper.press_key = lambda key: pressed.append(key) or True  # type: ignore[method-assign]
    assert wrapper.wakeup() is True
    assert pressed == ["POWER"]


def test_harmony_unlock_pc_branch_swipes_and_inputs_password() -> None:
    action = UnlockScreenAction()
    pressed_keys: list[str] = []
    platform = SimpleNamespace(
        platform="harmony_pc",
        _unlock_config={},
        press=lambda key, context=None: pressed_keys.append(key),
    )
    swipes: list[tuple[int, int, int, int]] = []
    taps: list[tuple[int, int]] = []
    texts: list[str] = []
    client = SimpleNamespace(
        swipe=lambda x1, y1, x2, y2: swipes.append((x1, y1, x2, y2)),
        tap=lambda x, y: taps.append((x, y)) or True,
        input_text=lambda text: texts.append(text) or True,
        press_key=lambda key: (_ for _ in ()).throw(
            AssertionError("ENTER 必须走 platform.press (uinput -K)，不允许 hdc.press_key")
        ),
    )

    action._trigger_password_screen(platform, client, "swipe_up")
    action._input_password_pc(platform, client, "123456")

    assert swipes == [(1560, 1600, 1560, 600)]
    box = UnlockScreenAction.DEFAULT_HARMONY_PC_PASSWORD_BOX
    assert taps == [(box["x"], box["y"])]
    assert pressed_keys == ["ctrl+a", "BACKSPACE", "ENTER"]
    assert texts == ["123456"]


def test_harmony_unlock_check_locked_uses_hdc_is_locked() -> None:
    action = UnlockScreenAction()
    for device_type in ("harmony_mobile", "harmony_pc"):
        platform = SimpleNamespace(platform=device_type)
        client = SimpleNamespace(is_locked=lambda: False)
        assert action._check_locked(platform, client) is False

        # 查询异常时保守地视为锁屏
        def raise_error() -> bool:
            raise RuntimeError("dump failed")

        client = SimpleNamespace(is_locked=raise_error)
        assert action._check_locked(platform, client) is True


def test_harmony_device_monitor_preserves_metadata_when_marked_online() -> None:
    from worker.config import WorkerConfig
    from worker.device_monitor import DeviceMonitor

    monitor = DeviceMonitor(WorkerConfig(discover_harmony_pc_devices=True))
    monitor._faulty_harmony_pc_devices.append(
        {
            "udid": "pc-001",
            "device_category": "pc",
            "connection_type": "TCP",
            "capabilities": ["mouse", "keyboard", "screenshot"],
        }
    )

    monitor.mark_device_online("harmony_pc", "pc-001")

    assert monitor._harmony_pc_devices == [
        {
            "udid": "pc-001",
            "device_category": "pc",
            "connection_type": "TCP",
            "capabilities": ["mouse", "keyboard", "screenshot"],
        }
    ]


def test_harmony_device_monitor_refreshes_metadata_and_moves_category() -> None:
    from worker.config import WorkerConfig
    from worker.device_monitor import DeviceMonitor

    monitor = DeviceMonitor(WorkerConfig(discover_harmony_mobile_devices=True, discover_harmony_pc_devices=True))
    monitor._harmony_mobile_devices.append({
        "udid": "target-001",
        "device_category": "mobile",
        "connection_type": "USB",
        "capabilities": ["touch"],
    })

    monitor._upsert_harmony_device("harmony_pc", {
        "udid": "target-001",
        "device_category": "pc",
        "connection_type": "TCP",
        "capabilities": ["mouse", "keyboard", "screenshot"],
    })

    assert monitor._harmony_mobile_devices == []
    assert monitor._harmony_pc_devices == [{
        "udid": "target-001",
        "device_category": "pc",
        "connection_type": "TCP",
        "capabilities": ["mouse", "keyboard", "screenshot"],
    }]


def test_harmony_discovery_defaults_are_disabled() -> None:
    config = WorkerConfig()

    assert config.discover_harmony_mobile_devices is False
    assert config.discover_harmony_pc_devices is False


def test_harmony_monitor_keeps_mobile_and_pc_switches_independent() -> None:
    pass


# ============================================================================
# 投屏帧流：JPEG 魔数切帧
# ============================================================================


def test_split_jpeg_frames_extracts_frames_and_keeps_partial_tail() -> None:
    frame1 = b"\xff\xd8" + b"a" * 10 + b"\xff\xd9"
    frame2 = b"\xff\xd8" + b"b" * 5 + b"\xff\xd9"
    partial = b"\xff\xd8" + b"c" * 3

    # 粘包：两帧完整 + 尾部半包
    frames, rest = split_jpeg_frames(bytearray(frame1 + frame2 + partial))

    assert frames == [frame1, frame2]
    assert bytes(rest) == partial

    # 半包补齐后能切出完整帧
    frames, rest = split_jpeg_frames(rest + b"cc\xff\xd9")
    assert frames == [b"\xff\xd8" + b"c" * 5 + b"\xff\xd9"]
    assert bytes(rest) == b""


def test_split_jpeg_frames_discards_dirty_data_before_frame_start() -> None:
    frame = b"\xff\xd8data\xff\xd9"

    # 帧头前的脏数据不进入帧内容
    frames, rest = split_jpeg_frames(bytearray(b"noise" + frame))
    assert frames == [frame]
    assert bytes(rest) == b""

    # 只有帧头没有帧尾时，丢弃帧头前的脏数据避免缓冲膨胀
    frames, rest = split_jpeg_frames(bytearray(b"junk\xff\xd8xy"))
    assert frames == []
    assert bytes(rest) == b"\xff\xd8xy"


# ============================================================================
# 投屏帧流：握手失败重试（agent.so 由官方 SDK 安装，本模块不再推送）
# ============================================================================


def _make_stub_capture(monkeypatch: pytest.MonkeyPatch, failing_attempts: int):
    """构造内部步骤全部打桩的 HarmonyScreenCapture，前 N 次握手失败。"""
    capture = HarmonyScreenCapture(SimpleNamespace(serial="dev-001"))
    attempts: list[int] = []
    state = {"count": 0}

    def failing_start_capture_screen() -> None:
        state["count"] += 1
        attempts.append(state["count"])
        if state["count"] <= failing_attempts:
            raise HarmonyCaptureError("daemon not ready")

    monkeypatch.setattr(capture, "_warn_if_agent_missing", lambda: None)
    for step in ("_restart_uitest_daemon", "_setup_fport", "_connect_sock",
                 "_cleanup", "_recv_worker"):
        monkeypatch.setattr(capture, step, lambda: None)
    monkeypatch.setattr(
        capture, "_start_capture_screen", failing_start_capture_screen
    )
    return capture, attempts


def test_harmony_capture_start_retries_after_forced_daemon_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture, attempts = _make_stub_capture(monkeypatch, failing_attempts=1)

    capture.start()

    # 首次握手失败 → 强制重启 daemon → 重试成功
    assert attempts == [1, 2]
    assert capture._force_daemon_restart is False


def test_harmony_capture_start_raises_when_both_attempts_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture, attempts = _make_stub_capture(monkeypatch, failing_attempts=2)

    with pytest.raises(HarmonyCaptureError):
        capture.start()

    assert attempts == [1, 2]
    # 全部失败保留强制重启标记，下一次 start 先清理僵死 daemon
    assert capture._force_daemon_restart is True


# ============================================================================
# HarmonyFrameSource：帧流降级轮询
# ============================================================================


def test_harmony_frame_source_degrades_to_polling_when_stream_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worker.screen.frame_source import HarmonyFrameSource

    class FailingCapture:
        def __init__(self, hdc):
            pass

        def start(self):
            raise HarmonyCaptureError("daemon not available")

    monkeypatch.setattr(harmony_capture, "HarmonyScreenCapture", FailingCapture)

    source = HarmonyFrameSource("dev-001", SimpleNamespace())
    source.start()

    assert source._capture is None
    assert source._polling is True


def test_harmony_frame_source_poll_reuses_frame_within_min_interval() -> None:
    from worker.screen.frame_source import HarmonyFrameSource

    screenshot_calls: list[str] = []

    def fake_screenshot(local_path: str) -> bool:
        screenshot_calls.append(local_path)
        with open(local_path, "wb") as f:
            f.write(b"\xff\xd8frame\xff\xd9")
        return True

    source = HarmonyFrameSource("dev-001", SimpleNamespace(screenshot=fake_screenshot))
    source._polling = True

    first = source._poll_frame()
    second = source._poll_frame()

    # 间隔小于 POLL_MIN_INTERVAL 时命中缓存，只截图一次
    assert first == second == b"\xff\xd8frame\xff\xd9"
    assert len(screenshot_calls) == 1
    # 临时文件用完即删
    assert not os.path.isfile(screenshot_calls[0])


def test_harmony_frame_source_raises_when_stream_stops() -> None:
    from worker.screen.frame_source import HarmonyFrameSource

    source = HarmonyFrameSource("dev-001", SimpleNamespace())
    source._capture = SimpleNamespace(is_running=False)

    # 帧流中途断开抛 ConnectionError，由 ScreenManager 捕获循环按错误计数处理
    with pytest.raises(ConnectionError):
        source.get_frame()


# ============================================================================
# HDC 端口转发（fport）
# ============================================================================


def test_fport_requires_ok_in_output(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    executed: list[list[str]] = []
    result_holder = [CommandResult("Forwardport result:OK", "", 0)]
    monkeypatch.setattr(
        wrapper,
        "_execute",
        lambda args, timeout=30: executed.append(args) or result_holder[0],
    )

    assert wrapper.fport(50000, 8012) is True
    assert executed == [["fport", "tcp:50000", "tcp:8012"]]

    # 真机失败输出不含 OK，必须判失败
    result_holder[0] = CommandResult("[Fail]TCP Port listen failed at 50000", "", 0)
    assert wrapper.fport(50000, 8012) is False


def test_fport_rm_requires_success_in_output(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    executed: list[list[str]] = []
    result_holder = [
        CommandResult("Remove forward ruler success, ruler:tcp:50000 tcp:8012", "", 0)
    ]
    monkeypatch.setattr(
        wrapper,
        "_execute",
        lambda args, timeout=30: executed.append(args) or result_holder[0],
    )

    assert wrapper.fport_rm(50000, 8012) is True
    assert executed == [["fport", "rm", "tcp:50000", "tcp:8012"]]

    result_holder[0] = CommandResult(
        "[Fail]Remove forward ruler failed, ruler is not exist", "", 0
    )
    assert wrapper.fport_rm(50000, 8012) is False


def test_fport_ls_filters_blank_and_empty_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    result_holder = [CommandResult("[Empty]\n", "", 0)]
    monkeypatch.setattr(
        wrapper, "_execute", lambda args, timeout=30: result_holder[0]
    )

    assert wrapper.fport_ls() == []

    result_holder[0] = CommandResult(
        "tcp:50000 tcp:8012    [Forward]\n\n", "", 0
    )
    assert wrapper.fport_ls() == ["tcp:50000 tcp:8012    [Forward]"]


# ============================================================================
# 分辨率解析：新增格式
# ============================================================================


def test_harmony_display_size_parses_phone_render_service_active_mode() -> None:
    # 手机 hidumper -s RenderService 输出
    output = "supportedMode: 0, activeMode: 1260x2720, refreshrate=120"

    assert parse_harmony_display_size(output) == (1260, 2720)


def test_display_size_falls_back_to_render_service_dump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    outputs = {
        "hidumper -s 10 -a screen": "no display metrics",
        "hidumper -s RenderService -a screen": (
            "activeMode: 1260x2720, refreshrate=120"
        ),
    }
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: CommandResult(outputs[command], "", 0),
    )

    # 数字服务 ID dump 无法解析时，回退按服务名 dump
    assert wrapper.display_size() == (1260, 2720)


def test_display_size_result_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """分辨率是设备不变量：成功查询一次后缓存，重复调用不再执行 HDC 命令。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    calls: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: calls.append(command)
        or CommandResult("activeMode: 1260x2720, refreshrate=120", "", 0),
    )

    assert wrapper.display_size() == (1260, 2720)
    assert wrapper.display_size() == (1260, 2720)
    assert calls == ["hidumper -s 10 -a screen"]


def test_display_size_failure_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """查询失败不缓存：下次调用重新查询，成功后才开始缓存。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    calls: list[str] = []
    results = iter([
        CommandResult("no display metrics", "", 0),
        CommandResult("no display metrics", "", 0),
        CommandResult("activeMode: 1260x2720, refreshrate=120", "", 0),
    ])
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: calls.append(command) or next(results),
    )

    assert wrapper.display_size() == (0, 0)
    assert wrapper.display_size() == (1260, 2720)
    assert wrapper.display_size() == (1260, 2720)
    # 第一次两条命令都失败，第二次首条命令成功后走缓存
    assert len(calls) == 3


def test_is_online_probe_uses_single_bounded_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在线探测只做一次 10s 短超时尝试，不做多轮重试。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    wrapper.hdc_path = "hdc.exe"
    captured: dict = {}

    def execute(*args, **kwargs):
        captured.update(kwargs)
        return CommandResult("device-001 USB Ready", "", 0)

    monkeypatch.setattr(harmony_hdc, "_find_hdc_path", lambda _: "hdc.exe")
    monkeypatch.setattr(harmony_hdc, "_execute_hdc_command", execute)

    assert wrapper.is_online() is True
    assert captured == {"timeout": 10, "retries": 0}


def test_harmony_create_context_reuses_client_without_online_probe() -> None:
    """create_context 直接复用已有客户端：在线性由 ensure_device_service 保证。"""
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_mobile")
    client = SimpleNamespace(
        serial="device-001",
        is_online=lambda: (_ for _ in ()).throw(
            AssertionError("create_context 不应重复执行在线探测")
        ),
    )
    manager._device_clients["device-001"] = client

    context = manager.create_context(device_id="device-001")

    assert context is client
    assert manager._current_device == "device-001"


SCREENLOCK_DUMP = (
    "----------------------------------ScreenlockService-----------------------"
    "-----------\n"
    " Screenlock system state\tValue\t\tDescription\n"
    " * screenState  \ttrue\t\tscreen on / off status\n"
    " * interactiveState  \t2\t\tscreen interaction status\n"
    " * deviceLocked  \ttrue\t\t100\n"
    " * screenLocked  \tfalse\t\t100\n"
)


def test_screenlock_status_single_dump_parses_locked_and_interactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合并 dump：一次 ScreenlockService 查询同时解析锁屏+交互状态。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    shell_calls: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: shell_calls.append(command)
        or CommandResult(SCREENLOCK_DUMP, "", 0),
    )

    status = wrapper.screenlock_status()

    assert status == {"locked": False, "interactive_state": 2}
    assert shell_calls == ["hidumper -s 3704 -a -all"]


def test_screenlock_status_falls_back_to_service_name_and_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数字服务 ID dump 不出内容时按服务名回退，并缓存可用变体。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    shell_calls: list[str] = []

    def shell(command, timeout=30):
        shell_calls.append(command)
        if "3704" in command:
            return CommandResult("", "[fail] dump failed", 1)
        return CommandResult(SCREENLOCK_DUMP, "", 0)

    monkeypatch.setattr(wrapper, "shell", shell)

    assert wrapper.screenlock_status() == {"locked": False, "interactive_state": 2}
    assert shell_calls == [
        "hidumper -s 3704 -a -all",
        "hidumper -s ScreenlockService -a -all",
    ]

    # 命中缓存后不再重演必败的数字 ID 尝试
    shell_calls.clear()
    assert wrapper.screenlock_status() == {"locked": False, "interactive_state": 2}
    assert shell_calls == ["hidumper -s ScreenlockService -a -all"]


def test_screenlock_status_all_variants_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """两个 dump 变体都失败：字段全部返回 None，由调用方按兜底语义处理。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: CommandResult("", "dump failed", 1),
    )

    assert wrapper.screenlock_status() == {"locked": None, "interactive_state": None}


def test_device_info_merges_param_and_screen_dumps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """device_info：产品参数一条 shell 批量读，屏幕状态+分辨率共用一次 dump。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "device-001"
    shell_calls: list[str] = []

    def shell(command, timeout=30):
        shell_calls.append(command)
        if command.startswith("echo "):
            return CommandResult(
                "model=ALN-AL00\nproduct=HUAWEI Mate 60 Pro\napi=24\n"
                "sysver=ALN-AL00 6.1.0.146\n",
                "",
                0,
            )
        if "-s 10" in command:
            return CommandResult(
                "screen[0]: id=0, powerStatus=POWER_STATUS_ON, "
                "render resolution=1260x2720",
                "",
                0,
            )
        return CommandResult("", "unexpected", 1)

    monkeypatch.setattr(wrapper, "shell", shell)

    info = wrapper.device_info()

    assert info["model"] == "ALN-AL00"
    assert info["product_name"] == "HUAWEI Mate 60 Pro"
    assert info["sdk_version"] == "24"
    assert info["sys_version"] == "ALN-AL00 6.1.0.146"
    assert info["display_size"] == (1260, 2720)
    assert info["screen_on"] is True
    assert info["screen_state"] == "AWAKE"
    # 参数批量 1 次 + 屏幕 dump 1 次（原先 param ×4 + 屏幕 dump ×2）
    assert sum(1 for c in shell_calls if c.startswith("echo ")) == 1
    assert sum(1 for c in shell_calls if "-s 10" in c) == 1


def test_harmony_unlock_merged_screenlock_dump(monkeypatch: pytest.MonkeyPatch) -> None:
    """解锁初始检测走合并 dump：ScreenlockService 一次，交互态不再单独查。"""
    monkeypatch.setattr("worker.actions.unlock.time.sleep", lambda _s: None)
    screenlock_calls: list[int] = []
    lock_verifies: list[int] = []
    taps: list[tuple[int, int]] = []
    swipes: list[tuple[int, int, int, int]] = []

    client = SimpleNamespace(
        screenlock_status=lambda: screenlock_calls.append(1)
        or {"locked": True, "interactive_state": 2},
        is_locked=lambda: lock_verifies.append(1) or False,
        display_size=lambda: (1260, 2720),
        swipe=lambda x1, y1, x2, y2: swipes.append((x1, y1, x2, y2)),
        tap=lambda x, y: taps.append((x, y)),
    )
    platform = SimpleNamespace(
        platform="harmony_mobile",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        take_screenshot=_forbidden_screenshot,
    )

    result = UnlockScreenAction().execute(
        platform, Action(action_type="unlock_screen", value="123456"), context=client
    )

    assert result.status == ActionStatus.SUCCESS
    assert screenlock_calls == [1]
    assert lock_verifies == [1]  # 只有最终验证单独查锁屏
    assert swipes == [HARMONY_MOBILE_UNLOCK_SWIPE]
    keypad = HARMONY_KEYPAD_COORDINATES["1260x2720"]
    assert taps == [(keypad[d]["x"], keypad[d]["y"]) for d in "123456"]


def test_harmony_unlock_refreshes_screenlock_after_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """熄屏唤醒后刷新合并 dump：唤醒后仍是 AOD 则执行 suspend+wakeup 一轮。"""
    monkeypatch.setattr("worker.actions.unlock.time.sleep", lambda _s: None)
    screenlock_results = iter([
        {"locked": True, "interactive_state": 0},  # 初始：AOD 非交互
        {"locked": True, "interactive_state": 0},  # 唤醒后：仍是 AOD
    ])
    screenlock_calls: list[int] = []
    screen_on_states = iter([False, True])
    wakeups: list[int] = []
    suspends: list[int] = []
    taps: list[tuple[int, int]] = []

    client = SimpleNamespace(
        screenlock_status=lambda: screenlock_calls.append(1)
        or next(screenlock_results),
        is_screen_on=lambda: next(screen_on_states),
        is_locked=lambda: False,
        is_interactive=lambda: (_ for _ in ()).throw(
            AssertionError("应使用合并 dump 的交互态")
        ),
        wakeup=lambda: wakeups.append(1) or True,
        suspend=lambda: suspends.append(1) or True,
        display_size=lambda: (1260, 2720),
        swipe=lambda *args: None,
        tap=lambda x, y: taps.append((x, y)),
    )
    platform = SimpleNamespace(
        platform="harmony_mobile",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        take_screenshot=_forbidden_screenshot,
    )

    result = UnlockScreenAction().execute(
        platform, Action(action_type="unlock_screen", value="123456"), context=client
    )

    assert result.status == ActionStatus.SUCCESS
    assert screenlock_calls == [1, 1]
    assert wakeups == [1, 1]  # 唤醒屏幕 1 次 + AOD 循环 wakeup 1 次
    assert suspends == [1]
    assert len(taps) == 6


# ============================================================================
# press 按键/组合键（对齐官方 HOScrcpy DEMO 的 uinput -K 注入通道）
# ============================================================================


def test_harmony_press_single_key_uses_uinput_demo_format() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    keys: list[int] = []
    client = SimpleNamespace(
        tap_key=lambda key_code: keys.append(key_code) or True,
        tap_key_combination=lambda key_code, modifiers: (_ for _ in ()).throw(
            AssertionError("单键不应走组合键通道")
        ),
    )

    manager.press("Backspace", context=client)

    assert keys == [2055]


def test_harmony_press_combination_uses_modifier_sequence() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    combos: list[tuple[int, list[int]]] = []
    client = SimpleNamespace(
        tap_key=lambda key_code: (_ for _ in ()).throw(
            AssertionError("组合键不应走单键通道")
        ),
        tap_key_combination=lambda key_code, modifiers: combos.append(
            (key_code, list(modifiers))
        ) or True,
    )

    manager.press("ctrl+c", context=client)

    assert combos == [(2019, [2072])]


def test_harmony_press_multi_modifier_keeps_press_order() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    combos: list[tuple[int, list[int]]] = []
    client = SimpleNamespace(
        tap_key_combination=lambda key_code, modifiers: combos.append(
            (key_code, list(modifiers))
        ) or True,
    )

    manager.press("Ctrl+Alt+F4", context=client)

    assert combos == [(2093, [2072, 2045])]


def test_harmony_press_supports_playwright_style_names() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    pressed: list[str] = []
    combos: list[tuple[int, list[int]]] = []
    client = SimpleNamespace(
        tap_key=lambda key_code: pressed.append(str(key_code)) or True,
        tap_key_combination=lambda key_code, modifiers: combos.append(
            (key_code, list(modifiers))
        ) or True,
    )

    for key, expected in (
        ("Enter", "2054"),
        ("Escape", "2070"),
        ("Tab", "2049"),
        ("ArrowDown", "2013"),
        ("Home", "1"),
        ("End", "2082"),
        ("PageUp", "2068"),
        ("Digit5", "2005"),
        ("a", "2017"),
        ("F4", "2093"),
    ):
        manager.press(key, context=client)
    manager.press("Control+A", context=client)
    manager.press("shift+tab", context=client)

    assert pressed == ["2054", "2070", "2049", "2013", "1", "2082", "2068", "2005", "2017", "2093"]
    assert combos == [(2017, [2072]), (2049, [2047])]


def test_harmony_press_raw_digit_keycode_passthrough() -> None:
    # 兼容既有行为：纯数字按原始键码直传
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_mobile")
    keys: list[int] = []
    client = SimpleNamespace(tap_key=lambda key_code: keys.append(key_code) or True)

    manager.press("26", context=client)

    assert keys == [26]


def test_harmony_press_rejects_non_modifier_combo_part() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")

    with pytest.raises(ValueError, match="修饰键"):
        manager.press("a+b", context=SimpleNamespace())

    with pytest.raises(ValueError, match="Unsupported key"):
        manager.press("ctrl+unknown_key", context=SimpleNamespace())


def test_harmony_press_error_lists_supported_keys() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")

    with pytest.raises(ValueError, match="BACKSPACE"):
        manager.press("NotAKey", context=SimpleNamespace())


def test_hdc_tap_key_builds_uinput_command(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    commands: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: commands.append(command)
        or CommandResult("", "", 0),
    )

    assert wrapper.tap_key(2055) is True
    assert wrapper.tap_key_combination(2019, [2072]) is True
    assert wrapper.tap_key_combination(2036, [2072, 2047]) is True

    assert commands == [
        "uinput -K -d 2055 -u 2055",
        "uinput -K -d 2072 -d 2019 -u 2019 -u 2072",
        # 官方 DEMO 格式：修饰键按下顺序保持，释放顺序相反
        "uinput -K -d 2072 -d 2047 -d 2036 -u 2036 -u 2047 -u 2072",
    ]


def test_hdc_key_down_up_primitives(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    commands: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: commands.append(command)
        or CommandResult("", "", 0),
    )

    assert wrapper.key_down(2047) is True
    assert wrapper.key_up(2047) is True

    assert commands == ["uinput -K -d 2047", "uinput -K -u 2047"]


def test_hdc_long_press_key_builds_one_shot_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """长按走官方 uinput -K -r 一次性命令，shell 超时按时长放大。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    commands: list[str] = []
    timeouts: list[int] = []

    def _record_shell(command: str, timeout: int = 30) -> CommandResult:
        commands.append(command)
        timeouts.append(timeout)
        return CommandResult("", "", 0)

    monkeypatch.setattr(wrapper, "shell", _record_shell)

    assert wrapper.long_press_key(2050, 2000) is True

    assert commands == ["uinput -K -r 2050 2000"]
    # 2s 长按未超默认 30s 窗口
    assert timeouts == [30]


def test_hdc_long_press_key_scales_timeout_for_long_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    timeouts: list[int] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: timeouts.append(timeout)
        or CommandResult("", "", 0),
    )

    assert wrapper.long_press_key(2050, 60000) is True

    # 60s 长按超过默认 30s 窗口，必须放大否则命令被误杀
    assert timeouts == [75]


def test_hdc_long_press_key_rejects_non_positive_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    commands: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: commands.append(command)
        or CommandResult("", "", 0),
    )

    assert wrapper.long_press_key(2050, 0) is False
    assert wrapper.long_press_key(2050, -100) is False
    assert commands == []


def test_hdc_tap_keys_builds_batch_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """按键序列合并为一条 uinput 批量命令：-i 只出现在相邻按键之间。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    commands: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: commands.append(command)
        or CommandResult("", "", 0),
    )

    assert wrapper.tap_keys([2050, 2050]) is True
    assert wrapper.tap_keys([2017, 2049, 2054], interval_ms=50) is True
    assert wrapper.tap_keys([2054]) is True

    assert commands == [
        "uinput -K -d 2050 -u 2050 -i 100 -d 2050 -u 2050",
        "uinput -K -d 2017 -u 2017 -i 50 -d 2049 -u 2049 -i 50 -d 2054 -u 2054",
        "uinput -K -d 2054 -u 2054",
    ]


def test_hdc_tap_keys_rejects_empty_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    commands: list[str] = []
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: commands.append(command)
        or CommandResult("", "", 0),
    )

    assert wrapper.tap_keys([]) is False
    assert commands == []


def test_hdc_tap_key_failure_releases_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tap 命令失败（可能被截断在按下与释放之间）：立即补发 key_up。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: CommandResult("", "error", 1),
    )
    released: list[list[int]] = []
    monkeypatch.setattr(
        pressed_key_registry,
        "release_hdc_codes",
        lambda hdc_path, serial, codes, timeout=5.0: released.append(list(codes)) or [],
    )

    assert wrapper.tap_key(2015) is False

    assert released == [[2015]]
    # 释放送达：无 hold 残留、无 inflight 残留
    assert not pressed_key_registry._holds
    assert not pressed_key_registry._inflight


def test_hdc_tap_key_failure_without_delivery_escalates_to_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """兜底释放也未送达（hdc server 死亡）：升级为落盘登记待 sweep。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: CommandResult("", "命令执行超时", -1),
    )
    monkeypatch.setattr(
        pressed_key_registry,
        "release_hdc_codes",
        lambda hdc_path, serial, codes, timeout=5.0: [2015],
    )

    assert wrapper.tap_key(2015) is False

    holds = list(pressed_key_registry._holds.values())
    assert len(holds) == 1
    assert holds[0]["kind"] == "hdc"
    assert holds[0]["serial"] == "serial-under-test"
    assert holds[0]["codes"] == [2015]
    # inflight 已清除，残留由 hold 登记（落盘）承接
    assert not pressed_key_registry._inflight


def test_hdc_combination_failure_releases_all_involved_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """组合键失败：修饰键与功能键全部纳入兜底释放。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: CommandResult("", "error", 1),
    )
    released: list[list[int]] = []
    monkeypatch.setattr(
        pressed_key_registry,
        "release_hdc_codes",
        lambda hdc_path, serial, codes, timeout=5.0: released.append(list(codes)) or [],
    )

    assert wrapper.tap_key_combination(2019, [2072, 2047]) is False

    assert released == [[2072, 2047, 2019]]
    assert not pressed_key_registry._holds


def test_hdc_long_press_success_clears_hold_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """长按成功（设备端完成按下-保持-释放）：登记清除。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: CommandResult("", "", 0),
    )

    assert wrapper.long_press_key(2050, 2000) is True
    assert not pressed_key_registry._holds


def test_hdc_long_press_failure_keeps_hold_when_release_undelivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """长按失败且补发未送达：hold 登记保留（含落盘），由 sweep 补发。"""
    wrapper = HarmonyHdcWrapper.__new__(HarmonyHdcWrapper)
    wrapper.serial = "serial-under-test"
    wrapper.hdc_path = "hdc.exe"
    monkeypatch.setattr(
        wrapper,
        "shell",
        lambda command, timeout=30: CommandResult("", "命令执行超时", -1),
    )
    monkeypatch.setattr(
        pressed_key_registry,
        "release_hdc_codes",
        lambda hdc_path, serial, codes, timeout=5.0: [2050],
    )

    assert wrapper.long_press_key(2050, 2000) is False

    holds = list(pressed_key_registry._holds.values())
    assert len(holds) == 1
    assert holds[0]["codes"] == [2050]
    assert any(rec["codes"] == [2050] for rec in _read_pressed_keys_disk())


def _read_pressed_keys_disk() -> list[dict]:
    with open(pressed_key_registry.get_registry_path(), encoding="utf-8") as file:
        import json

        return json.load(file)


def test_harmony_press_for_duration_uses_one_shot_command() -> None:
    """长按按键改走单条官方命令，不再 key_down + sleep + key_up。"""
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    calls: list[tuple[int, int]] = []
    client = SimpleNamespace(
        long_press_key=lambda key_code, duration_ms: calls.append((key_code, duration_ms)) or True,
    )

    manager.press_for_duration("space", 2000, context=client)

    assert calls == [(2050, 2000)]


def test_harmony_press_for_duration_rejects_combo_and_bad_duration() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")

    with pytest.raises(ValueError, match="长按只支持单个按键"):
        manager.press_for_duration("ctrl+v", 1000, context=SimpleNamespace())

    with pytest.raises(ValueError, match="长按时长必须大于 0"):
        manager.press_for_duration("space", 0, context=SimpleNamespace())


def test_harmony_press_sequence_batches_single_keys() -> None:
    """纯单键列表合并为一条批量命令（["space","space"] 场景）。"""
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    batches: list[tuple[list[int], int]] = []
    client = SimpleNamespace(
        tap_keys=lambda codes, interval_ms=100: batches.append((list(codes), interval_ms)) or True,
    )

    manager.press_sequence(["space", "space"], context=client)

    assert batches == [([2050, 2050], 100)]


def test_harmony_press_sequence_falls_back_to_per_key_for_combo() -> None:
    """列表含组合键时回退逐键 press，保持既有组合键语义。"""
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")
    pressed: list[int] = []
    combos: list[tuple[int, list[int]]] = []
    batches: list[list[int]] = []
    client = SimpleNamespace(
        tap_key=lambda key_code: pressed.append(key_code) or True,
        tap_key_combination=lambda key_code, modifiers: combos.append((key_code, list(modifiers))) or True,
        tap_keys=lambda codes, interval_ms=100: batches.append(list(codes)) or True,
    )

    manager.press_sequence(["a", "ctrl+s"], context=client)

    assert batches == []  # 不应尝试批量
    assert pressed == [2017]
    assert combos == [(2035, [2072])]


def test_harmony_press_sequence_rejects_unknown_key() -> None:
    manager = HarmonyPlatformManager(PlatformConfig(), device_type="harmony_pc")

    with pytest.raises(ValueError, match="Unsupported key"):
        manager.press_sequence(["space", "NotAKey"], context=SimpleNamespace())


def test_harmony_keycode_map_covers_official_codes() -> None:
    from worker.platforms.harmony_keycodes import (
        HARMONY_MODIFIER_KEY_MAP,
        resolve_harmony_key,
    )

    # 既有移动端按键保持不变
    assert HARMONY_KEY_MAP["HOME"] == 1
    assert HARMONY_KEY_MAP["BACK"] == 2
    assert HARMONY_KEY_MAP["POWER"] == 18
    assert HARMONY_KEY_MAP["ENTER"] == 2054
    # 官方 OpenHarmony KeyCode 表关键值
    assert HARMONY_KEY_MAP["BACKSPACE"] == 2055
    assert HARMONY_KEY_MAP["DELETE"] == 2071
    assert HARMONY_KEY_MAP["SPACE"] == 2050
    assert HARMONY_KEY_MAP["TAB"] == 2049
    assert HARMONY_KEY_MAP["ESCAPE"] == 2070
    assert HARMONY_KEY_MAP["A"] == 2017
    assert HARMONY_KEY_MAP["Z"] == 2042
    assert HARMONY_KEY_MAP["F4"] == 2093
    assert HARMONY_MODIFIER_KEY_MAP["SHIFT"] == 2047
    assert HARMONY_MODIFIER_KEY_MAP["CTRL"] == 2072
    assert HARMONY_MODIFIER_KEY_MAP["ALT"] == 2045
    assert HARMONY_MODIFIER_KEY_MAP["META"] == 2076

    # 别名解析：修饰键与普通键统一入口
    assert resolve_harmony_key("control") == ("CTRL", 2072)
    assert resolve_harmony_key("Meta") == ("META", 2076)
    assert resolve_harmony_key("back_space") == ("BACKSPACE", 2055)
    assert resolve_harmony_key("ArrowUp") == ("DPAD_UP", 2012)
    assert resolve_harmony_key("Del") == ("DELETE", 2071)
    assert resolve_harmony_key("unknown") is None



def test_harmony_unlock_pc_password_flow_skips_swipe(monkeypatch) -> None:
    """鸿蒙 PC 带密码解锁：锁屏的文本密码框直接可见，不再执行多余的上滑步骤。

    上滑是手机式锁屏的遗留假设（占位坐标从未校准）；PC 密码解锁应直接
    点击密码框 → 清空 → 输入 → 回车，全程零滑动。无密码 PC 仍保留上滑。
    """
    monkeypatch.setattr("worker.actions.unlock.time.sleep", lambda _s: None)
    swipes: list[object] = []
    taps: list[tuple[int, int]] = []
    texts: list[str] = []
    presses: list[str] = []
    lock_states = iter([True, False])

    client = SimpleNamespace(
        display_size=lambda: (3120, 2080),
        is_locked=lambda: next(lock_states),
        is_screen_on=lambda: True,
        is_interactive=lambda: True,
        swipe=lambda x1, y1, x2, y2: swipes.append((x1, y1, x2, y2)),
        tap=lambda x, y: taps.append((x, y)) or True,
        input_text=lambda text: texts.append(text) or True,
    )
    platform = SimpleNamespace(
        platform="harmony_pc",
        _device_clients={"udid-1": client},
        _current_device="udid-1",
        press=lambda key, hdc: presses.append(key),
    )

    result = UnlockScreenAction().execute(
        platform, Action(action_type="unlock_screen", value="P@ssw0rd"), context=client
    )

    assert result.status == ActionStatus.SUCCESS
    assert swipes == []
    box = HARMONY_PC_PASSWORD_BOX
    assert taps == [(box["x"], box["y"])]
    assert texts == ["P@ssw0rd"]
    assert presses == ["ctrl+a", "BACKSPACE", "ENTER"]
