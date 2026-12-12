"""Android 锁屏检测与解锁链路测试。

uiautomator2 的 device.info 只有 screenOn、没有锁屏状态，锁屏以
`dumpsys window policy` 的 KeyguardServiceDelegate showing 为准。
"""

from types import SimpleNamespace

import pytest

from worker.config import PlatformConfig
from worker.constants import ANDROID_KEYPAD_COORDINATES, ANDROID_UNLOCK_SWIPE
from worker.platforms.android import AndroidPlatformManager, parse_android_keyguard_showing
from worker.task import Action, ActionResult, ActionStatus

UDID = "emulator-5554"
PIN = "123456"

# 真机 `dumpsys window policy` 的缩略结构：showing 行紧跟 KeyguardServiceDelegate
# 头行，更下方的 keyguardStateMonitor 子块还有一组同名字段。
POLICY_DUMP_TEMPLATE = """WINDOW MANAGER POLICY STATE (dumpsys window policy)
    mSafeMode=false mSystemReady=true mSystemBooted=true
    mAwake={screen_on}
    mScreenOnEarly={screen_on} mScreenOnFully={screen_on}
    KeyguardServiceDelegate
    showing={showing}
    showingAndNotOccluded={showing}
    inputRestricted={showing}
    occluded=false
    secure=true
    systemIsReady=true
    deviceHasKeyguard=true
    keyguardStateMonitor
    showing={showing}
    inputRestricted={showing}
    occluded=false
    secure=true
    currentlyOccluded=false
    bouncerShowing=false
"""


def policy_dump(*, showing: bool, screen_on: bool = True) -> str:
    flag = lambda value: "true" if value else "false"  # noqa: E731
    return POLICY_DUMP_TEMPLATE.format(showing=flag(showing), screen_on=flag(screen_on))


class FakeAndroidDevice:
    """uiautomator2 Device 替身：锁屏状态由 keyguard_showing 驱动，滑动/点击可以改变它。"""

    def __init__(self, *, screen_on=True, keyguard_showing=True):
        self.is_screen_on = screen_on
        self.keyguard_showing = keyguard_showing
        self.swipe_unlocks = False  # 无密码设备：上滑即滑开锁屏
        self.pin = None  # 设置后输对密码 keyguard 才收起
        self.entered = ""
        self.shell_commands: list[str] = []
        self.swipes: list[tuple] = []
        self.clicks: list[tuple[int, int]] = []
        self.started_apps: list[str] = []
        self.shell_error: Exception | None = None
        self.dump_override: str | None = None

    @property
    def info(self) -> dict:
        return {"screenOn": self.is_screen_on, "displayWidth": 1080, "displayHeight": 2400}

    def shell(self, cmdargs, timeout=60):
        self.shell_commands.append(cmdargs)
        if self.shell_error is not None:
            raise self.shell_error
        dump = self.dump_override or policy_dump(showing=self.keyguard_showing, screen_on=self.is_screen_on)
        return SimpleNamespace(output=dump, returncode=0)

    def screen_on(self) -> None:
        self.is_screen_on = True

    def screenshot(self):
        raise RuntimeError("fake device has no screenshot; resolution falls back to device.info")

    def swipe(self, *args) -> None:
        self.swipes.append(args)
        if self.swipe_unlocks:
            self.keyguard_showing = False

    def click(self, x, y) -> None:
        self.clicks.append((x, y))
        keypad = ANDROID_KEYPAD_COORDINATES["1080x2400"]
        self.entered += next(d for d, coord in keypad.items() if (coord["x"], coord["y"]) == (x, y))
        if self.pin is not None and self.entered == self.pin:
            self.keyguard_showing = False

    def unlock(self):
        raise AssertionError("u2 Device.unlock() 在亮屏时是空操作，解锁链路不得依赖它")

    def app_start(self, package) -> None:
        self.started_apps.append(package)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("worker.actions.unlock.time.sleep", lambda _s: None)


@pytest.fixture
def device() -> FakeAndroidDevice:
    return FakeAndroidDevice()


@pytest.fixture
def platform(device) -> AndroidPlatformManager:
    manager = AndroidPlatformManager(PlatformConfig())
    manager._device_clients[UDID] = device
    manager._current_device = UDID
    return manager


def unlock(platform, device, value=None) -> ActionResult:
    return platform.execute_action(device, Action(action_type="unlock_screen", value=value))


def start_app(platform, device) -> ActionResult:
    return platform.execute_action(device, Action(action_type="start_app", value="com.example.app"))


# ---------- 解锁链路 ----------


def test_screen_on_but_locked_is_not_reported_as_unlocked(platform, device) -> None:
    """回归：亮屏停在锁屏/密码界面时 screenOn 也是 True，不能据此判成已解锁。"""
    device.is_screen_on = True
    device.keyguard_showing = True

    result = unlock(platform, device)

    assert result.status == ActionStatus.FAILED
    assert result.error == "Screen still locked after swipe - device may require password"
    assert device.swipes == [ANDROID_UNLOCK_SWIPE]


def test_screen_on_locked_without_password_swipes_to_unlock(platform, device) -> None:
    device.swipe_unlocks = True

    result = unlock(platform, device)

    assert result.status == ActionStatus.SUCCESS
    assert result.output == "Unlocked without password (swipe only)"
    assert device.swipes == [ANDROID_UNLOCK_SWIPE]
    assert device.clicks == []


def test_screen_on_locked_with_password_swipes_then_taps_pin(platform, device) -> None:
    """亮屏停在锁屏页：先上滑唤出密码键盘，再按内置坐标点密码。"""
    device.pin = PIN

    result = unlock(platform, device, PIN)

    assert result.status == ActionStatus.SUCCESS
    assert device.swipes == [ANDROID_UNLOCK_SWIPE]
    keypad = ANDROID_KEYPAD_COORDINATES["1080x2400"]
    assert device.clicks == [(keypad[digit]["x"], keypad[digit]["y"]) for digit in PIN]


def test_wrong_password_is_detected_by_keyguard_state(platform, device) -> None:
    """解锁结果按 keyguard 状态验证，而不是看屏幕是否亮着。"""
    device.pin = "654321"

    result = unlock(platform, device, PIN)

    assert result.status == ActionStatus.FAILED
    assert result.error == "Screen still locked after password input"


def test_already_unlocked_and_screen_on_skips_without_touching_device(platform, device) -> None:
    device.keyguard_showing = False

    result = unlock(platform, device, PIN)

    assert result.status == ActionStatus.SUCCESS
    assert result.output == "Screen already unlocked and on"
    assert device.swipes == []
    assert device.clicks == []


def test_screen_off_wakes_then_swipes_and_taps_pin(platform, device) -> None:
    """熄屏：唤醒后屏幕已亮，u2 unlock() 不再滑动，链路必须自己上滑。"""
    device.is_screen_on = False
    device.keyguard_showing = True
    device.pin = PIN

    result = unlock(platform, device, PIN)

    assert result.status == ActionStatus.SUCCESS
    assert device.is_screen_on is True
    assert device.swipes == [ANDROID_UNLOCK_SWIPE]
    assert len(device.clicks) == len(PIN)


def test_screen_off_but_no_keyguard_only_wakes_without_gestures(platform, device) -> None:
    """设备没设锁屏、只是熄屏：唤醒即达成目标，不滑动也不输密码。"""
    device.is_screen_on = False
    device.keyguard_showing = False

    result = unlock(platform, device, PIN)

    assert result.status == ActionStatus.SUCCESS
    assert device.is_screen_on is True
    assert device.swipes == []
    assert device.clicks == []


# ---------- 锁屏检测 ----------


@pytest.mark.parametrize(
    "dump, expected",
    [
        (policy_dump(showing=True), True),
        (policy_dump(showing=False), False),
        # 熄屏时 keyguard 仍在，showing 同样为 true
        (policy_dump(showing=True, screen_on=False), True),
        # 旧版本的缩进与头行写法
        ("    mKeyguardDelegate (KeyguardServiceDelegate)\n    showing=true\n", True),
        ("KeyguardServiceDelegate\n      isShowing=false\n", False),
        # 没有 KeyguardServiceDelegate：命令被拒或设备无锁屏能力
        ("WINDOW MANAGER POLICY STATE (dumpsys window policy)\n    mAwake=true\n", None),
        ("", None),
        # 只有子块、没有头行时不猜
        ("    keyguardStateMonitor\n    showing=true\n", None),
        # showing 不在头行后紧邻的几行里时不猜
        ("KeyguardServiceDelegate\n" + "".join(f"    field{i}={i}\n" for i in range(6)) + "    showing=true\n", None),
    ],
)
def test_parse_android_keyguard_showing(dump, expected) -> None:
    assert parse_android_keyguard_showing(dump) is expected


def test_is_locked_reads_keyguard_state_not_screen_on(platform, device) -> None:
    device.is_screen_on = True
    device.keyguard_showing = True
    assert platform.is_locked(device) is True

    device.keyguard_showing = False
    assert platform.is_locked(device) is False

    assert device.shell_commands == ["dumpsys window policy"] * 2


@pytest.mark.parametrize("failure", ["raises", "unparseable"])
def test_is_locked_falls_back_to_screen_on_when_keyguard_unknown(platform, device, failure) -> None:
    """dumpsys 查询/解析失败时沿用旧的熄屏代理，原有设备的行为不变。"""
    device.is_screen_on = True
    if failure == "raises":
        device.shell_error = RuntimeError("adb disconnected")
    else:
        device.dump_override = "not a window policy dump"

    assert platform.is_locked(device) is False

    device.is_screen_on = False
    assert platform.is_locked(device) is True


def test_is_locked_without_device_treats_as_locked() -> None:
    assert AndroidPlatformManager(PlatformConfig()).is_locked(None) is True


# ---------- start_app 自动解锁 ----------


def test_start_app_auto_unlocks_when_screen_on_but_locked(platform, device) -> None:
    """回归：亮屏停在锁屏时 start_app 也要先解锁，否则 app 被拉起到锁屏底下。"""
    device.keyguard_showing = True
    device.pin = PIN

    result = start_app(platform, device)

    assert result.status == ActionStatus.SUCCESS
    assert device.keyguard_showing is False
    assert device.started_apps == ["com.example.app"]


def test_start_app_skips_unlock_when_screen_on_and_unlocked(platform, device) -> None:
    device.keyguard_showing = False

    result = start_app(platform, device)

    assert result.status == ActionStatus.SUCCESS
    assert device.swipes == []
    assert device.clicks == []


def test_start_app_fails_when_auto_unlock_fails(platform, device) -> None:
    device.keyguard_showing = True
    device.pin = "654321"

    result = start_app(platform, device)

    assert result.status == ActionStatus.FAILED
    assert "Auto unlock failed" in result.error
    assert device.started_apps == []
