"""
解锁屏幕 Action 执行器。

用于 iOS/Android/鸿蒙（移动与 PC）设备解锁屏幕。
"""

import logging
import time
from typing import TYPE_CHECKING

from worker.actions.base import ActionExecutor
from worker.actions.spec import ActionCancelledError, ActionTimedOutError
from worker.constants import (
    ANDROID_KEYPAD_COORDINATES,
    ANDROID_UNLOCK_SWIPE,
    HARMONY_KEYPAD_COORDINATES,
    HARMONY_MOBILE_UNLOCK_SWIPE,
    HARMONY_PC_PASSWORD_BOX,
    HARMONY_PC_UNLOCK_SWIPE,
    IOS_KEYPAD_COORDINATES,
    IOS_UNLOCK_METHODS,
    UNLOCK_CLICK_INTERVAL_MS,
)
from worker.task import Action, ActionResult, ActionStatus

if TYPE_CHECKING:
    from worker.platforms.base import PlatformManager

logger = logging.getLogger(__name__)


class UnlockScreenAction(ActionExecutor):
    """
    解锁屏幕 Action。

    执行流程：
    1. 检测锁屏状态
    2. 唤醒屏幕（如熄屏）
    3. 滑动解锁界面
    4. 输入密码（固定坐标点击）
    5. 验证解锁成功
    """

    name = "unlock_screen"
    requires_context = True  # 需要 context（WDA client / u2 device）来执行操作

    # 保留默认坐标别名，兼容旧调用方。
    DEFAULT_IOS_KEYPAD = IOS_KEYPAD_COORDINATES["default"]
    DEFAULT_ANDROID_KEYPAD = ANDROID_KEYPAD_COORDINATES["default"]
    DEFAULT_HARMONY_KEYPAD = HARMONY_KEYPAD_COORDINATES["default"]

    # 鸿蒙平台双形态（手机九宫格点坐标，PC 文本框输入）
    HARMONY_PLATFORMS = ("harmony_mobile", "harmony_pc")

    DEFAULT_HARMONY_PC_PASSWORD_BOX = HARMONY_PC_PASSWORD_BOX

    def execute(
        self,
        platform: "PlatformManager",
        action: Action,
        context: object | None = None
    ) -> ActionResult:
        """执行解锁屏幕动作。

        支持两种场景：
        - 无密码设备：唤醒屏幕 + 滑动解锁
        - 有密码设备：唤醒屏幕 + 输入密码（鸿蒙手机先上滑唤出九宫格；
          鸿蒙 PC 锁屏的文本密码框直接可见，跳过滑动直接点击输入）
        """
        start_time = time.time()

        # 获取密码（可选，无密码设备不需要）
        password = action.value or getattr(action, "password", None)

        # 获取点击间隔（毫秒）
        click_interval = self._get_click_interval()

        # 截止时间检查点：超时/取消在触碰任何设备命令之前立即终止
        self._checkpoint(action)

        # 获取设备分辨率和缩放因子（用于坐标转换）。
        # 鸿蒙解锁全程不走截图：分辨率仅在手机带密码查九宫格坐标表时
        # 需要，用 hidumper display_size 查询（snapshot_display 在熄屏/
        # 异常设备上可能长时间阻塞）；PC 与无密码场景完全不需要分辨率。
        if platform.platform in self.HARMONY_PLATFORMS:
            resolution = (
                self._get_harmony_resolution(platform, context)
                if platform.platform == "harmony_mobile" and password
                else None
            )
            scale_factor = 1
        else:
            resolution = self._get_device_resolution(platform, context)
            scale_factor = self._get_scale_factor(platform, context, resolution or (750, 1334))
            logger.info(f"Scale factor for coordinate conversion: {scale_factor}")

        try:
            # 1. 检测锁屏状态（鸿蒙用合并 dump：锁屏+可交互一次拿齐，
            #    亮屏判断因 ScreenlockService 的 screenState 不可靠仍走
            #    RenderService，见 HarmonyHdcWrapper.screenlock_status）
            harmony_status = None
            if platform.platform in self.HARMONY_PLATFORMS:
                harmony_status = self._harmony_screenlock_status(platform, context)
                if harmony_status is not None:
                    logger.info(f"Harmony merged screenlock status: {harmony_status}")
            if harmony_status is not None and harmony_status.get("locked") is not None:
                is_locked = harmony_status["locked"]
            else:
                is_locked = self._check_locked(platform, context)
            logger.info(f"Screen locked status: {is_locked}")

            # 2. 检测屏幕亮度（判断是否熄屏）
            is_screen_on = self._check_screen_brightness(platform, context)
            logger.info(f"Screen brightness status: {'on' if is_screen_on else 'off'}")

            if not is_locked and is_screen_on:
                logger.info("Screen already unlocked and on, skipping")
                return ActionResult(
                    number=0,
                    action_type=self.name,
                    status=ActionStatus.SUCCESS,
                    output="Screen already unlocked and on",
                )

            # 截止时间检查点：进入唤醒/解锁流程前
            self._checkpoint(action)

            # 3. 唤醒屏幕（如熄屏）
            if not is_screen_on:
                logger.info("Screen is off, waking up...")
                self._wake_screen(platform, context)
                self._sleep(action, 1.0)  # 等待屏幕亮起

                # 3.1 再次检测亮度，验证唤醒成功
                is_screen_on_after = self._check_screen_brightness(platform, context)
                logger.info(f"Screen brightness after wake: {'on' if is_screen_on_after else 'off'}")

                if not is_screen_on_after:
                    logger.warning("Screen still off after wake attempt")
                    return ActionResult(
                        number=0,
                        action_type=self.name,
                        status=ActionStatus.FAILED,
                        duration_ms=int((time.time() - start_time) * 1000),
                        error="Screen still off after wake attempt",
                    )

                # 3.2 Android：熄屏时就未锁屏（设备没有锁屏），唤醒即达成目标，不再做
                #     滑动/密码输入，避免在桌面或应用里产生多余手势。
                if platform.platform == "android" and not is_locked:
                    logger.info("Android screen woken up and device was not locked, skipping unlock gestures")
                    return ActionResult(
                        number=0,
                        action_type=self.name,
                        status=ActionStatus.SUCCESS,
                        duration_ms=int((time.time() - start_time) * 1000),
                        output="Screen woken up; device was not locked",
                    )

                # 唤醒改变了屏幕状态，刷新合并 dump 供 AOD 交互判断
                if platform.platform in self.HARMONY_PLATFORMS:
                    harmony_status = self._harmony_screenlock_status(platform, context)

            # 3.5 鸿蒙手机 AOD（熄屏时钟）：亮屏但合成触摸被静默忽略，
            # 需 suspend+wakeup 一轮才能到达可交互的锁屏界面（真机验证）
            if platform.platform == "harmony_mobile":
                self._ensure_interactive(
                    platform,
                    context,
                    interactive_state=harmony_status.get("interactive_state")
                    if harmony_status is not None
                    else None,
                )

            # 截止时间检查点：进入滑动/解锁方式触发前
            self._checkpoint(action)

            # 4. 触发解锁界面（根据机型配置选择方式）
            unlock_method = self._get_unlock_method(platform, resolution)
            logger.info(f"Using unlock method: {unlock_method}")
            self._trigger_password_screen(
                platform, context, unlock_method, has_password=bool(password)
            )
            self._sleep(action, 1.0)  # 等待解锁界面出现

            # 截止时间检查点：进入密码输入前
            self._checkpoint(action)

            # 5. 根据是否有密码，执行不同的解锁流程
            if not password:
                # 无密码场景：只需唤醒 + 滑动，等待解锁完成
                logger.info("No password provided, performing swipe unlock only")
                duration_ms = int((time.time() - start_time) * 1000)

                # 等待解锁完成
                self._sleep(action, 1.5)

                # 截止时间检查点：验证前
                self._checkpoint(action)

                # 验证解锁成功
                is_locked_after = self._check_locked(platform, context)
                if not is_locked_after:
                    logger.info("Screen unlocked successfully (no password needed)")
                    return ActionResult(
                        number=0,
                        action_type=self.name,
                        status=ActionStatus.SUCCESS,
                        duration_ms=duration_ms,
                        output="Unlocked without password (swipe only)",
                    )
                else:
                    logger.warning("Screen still locked after swipe - device may require password")
                    return ActionResult(
                        number=0,
                        action_type=self.name,
                        status=ActionStatus.FAILED,
                        duration_ms=duration_ms,
                        error="Screen still locked after swipe - device may require password",
                    )

            # 有密码场景：输入密码
            if platform.platform == "harmony_pc":
                # 鸿蒙 PC 锁屏是文本密码框：点击聚焦 → 清空残留 → 整串输入 → 回车
                self._input_password_pc(platform, context, password)
            else:
                # 获取密码键盘坐标配置（根据设备分辨率自动匹配）
                keypad_coords = self._get_keypad_coords(platform, context, resolution)

                for digit in password:
                    # 截止时间检查点：超时立即中断，不点余下按键
                    self._checkpoint(action)

                    if digit not in keypad_coords:
                        logger.warning(f"Invalid password digit: {digit}, skipping")
                        continue

                    coord = keypad_coords[digit]
                    x, y = coord["x"], coord["y"]

                    # 点击数字（使用缩放因子转换坐标）
                    self._tap_digit(platform, context, x, y, scale_factor)
                    logger.info(f"Tapped password digit '{digit}' at physical ({x}, {y}), logical ({x//scale_factor}, {y//scale_factor})")

                    # 点击间隔
                    self._sleep(action, click_interval / 1000.0)

            # 6. 等待解锁完成
            self._sleep(action, 1.0)

            # 截止时间检查点：验证前
            self._checkpoint(action)

            # 7. 验证解锁成功
            is_locked_after = self._check_locked(platform, context)
            duration_ms = int((time.time() - start_time) * 1000)

            if not is_locked_after:
                logger.info("Screen unlocked successfully")
                return ActionResult(
                    number=0,
                    action_type=self.name,
                    status=ActionStatus.SUCCESS,
                    duration_ms=duration_ms,
                    output=f"Unlocked with password: {password}",
                )
            else:
                logger.warning("Screen still locked after unlock attempt")
                return ActionResult(
                    number=0,
                    action_type=self.name,
                    status=ActionStatus.FAILED,
                    duration_ms=duration_ms,
                    error="Screen still locked after password input",
                )

        except (ActionCancelledError, ActionTimedOutError):
            # 截止/取消信号必须透传：worker 靠它们把任务收尾为
            # TIMEOUT/CANCELLED；吞掉会退化成普通 FAILED
            raise

        except Exception as e:
            duration_ms = int((time.time() - start_time) * 1000)
            logger.error(f"Unlock screen failed: {e}")
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                duration_ms=duration_ms,
                error=str(e),
            )

    def _get_click_interval(self) -> int:
        """获取固定的密码键盘点击间隔（毫秒）。"""
        return UNLOCK_CLICK_INTERVAL_MS

    def _checkpoint(self, action: Action) -> None:
        """动作截止/取消检查点：到达 deadline 立即抛 ActionTimedOutError 终止解锁。"""
        if action.execution_control is not None:
            action.execution_control.checkpoint()

    def _sleep(self, action: Action, seconds: float) -> None:
        """可被截止时间/取消打断的等待；无控制对象（直连调用/测试）时退回普通休眠。"""
        if action.execution_control is not None:
            action.execution_control.wait(seconds)
        else:
            time.sleep(seconds)

    def _get_keypad_coords(
        self,
        platform: "PlatformManager",
        context: object,
        resolution: tuple[int, int] | None = None,
    ) -> dict:
        """根据设备分辨率获取代码内置的密码键盘坐标。"""
        platform_type = platform.platform

        # 获取设备分辨率（execute 已查询过时直接复用，不重复探测）
        if resolution is None:
            resolution = self._get_device_resolution(platform, context)
        resolution_key = f"{resolution[0]}x{resolution[1]}" if resolution else "default"

        logger.info(f"Device resolution: {resolution_key}")

        keypad_by_platform = {
            "ios": IOS_KEYPAD_COORDINATES,
            "android": ANDROID_KEYPAD_COORDINATES,
            "harmony_mobile": HARMONY_KEYPAD_COORDINATES,
        }
        keypad = keypad_by_platform.get(platform_type)
        if not keypad:
            logger.warning(f"Unsupported platform for unlock keypad: {platform_type}")
            return {}

        coords = keypad.get(resolution_key, keypad["default"])
        selected_resolution = resolution_key if resolution_key in keypad else "default"
        logger.info(f"Using built-in keypad coordinates for: {selected_resolution}")
        return coords

    def _get_device_resolution(self, platform: "PlatformManager", context: object) -> tuple[int, int] | None:
        """获取设备屏幕物理分辨率（通过截图尺寸获取）。"""
        try:
            # 通过截图获取物理分辨率（真实像素尺寸）
            screenshot_bytes = platform.take_screenshot(context)
            if screenshot_bytes:
                import io

                from PIL import Image
                img = Image.open(io.BytesIO(screenshot_bytes))
                width, height = img.size
                logger.info(f"Got physical resolution from screenshot: {width}x{height}")
                return (width, height)
        except Exception as e:
            logger.warning(f"Failed to get physical resolution from screenshot: {e}")

        # 后备方案：尝试通过 API 获取
        platform_type = platform.platform

        if platform_type == "android":
            device = context or platform._device_clients.get(platform._current_device)
            if device:
                try:
                    info = device.info
                    # Android displayWidth/displayHeight 是物理分辨率
                    return (info.get("displayWidth", 1080), info.get("displayHeight", 2400))
                except Exception as e:
                    logger.warning(f"Failed to get Android screen size: {e}")

        return None

    def _get_harmony_resolution(
        self, platform: "PlatformManager", context: object
    ) -> tuple[int, int] | None:
        """鸿蒙设备分辨率：hidumper display_size 查询，不走截图。

        分辨率仅用于九宫格坐标表匹配；查询失败或解析不到时返回 None，
        坐标表自动落到 default 一套。snapshot_display 在熄屏/异常设备上
        可能长时间阻塞，解锁链路一律避开。
        """
        hdc = context or platform._device_clients.get(platform._current_device)
        if not hdc or not hasattr(hdc, "display_size"):
            return None
        try:
            size = hdc.display_size()
        except Exception as e:
            logger.warning(f"Failed to get Harmony display size: {e}")
            return None
        if not size or size == (0, 0):
            return None
        return (int(size[0]), int(size[1]))

    def _get_scale_factor(self, platform: "PlatformManager", context: object, physical_size: tuple[int, int]) -> int:
        """获取 iOS 设备的缩放因子（物理分辨率 / 逻辑分辨率）。"""
        platform_type = platform.platform

        if platform_type == "ios":
            device_id = (
                platform._device_id_for_context(context)
                if hasattr(platform, "_device_id_for_context")
                else getattr(platform, "_current_device", None)
            )
            client = context or platform._device_clients.get(device_id)
            if client:
                try:
                    session_id = client._get_session()
                    response = client.session.get(
                        f"{client.base_url}/session/{session_id}/window/size"
                    )
                    if response.status_code == 200:
                        data = response.json()
                        size = data.get("value", {})
                        logical_width = size.get("width", 375)
                        logical_height = size.get("height", 667)

                        physical_width, physical_height = physical_size
                        # 计算缩放因子
                        scale_x = physical_width // logical_width
                        scale_y = physical_height // logical_height
                        scale = max(scale_x, scale_y, 1)

                        logger.info(f"iOS scale factor: {scale} (physical={physical_size}, logical=({logical_width}, {logical_height}))")
                        return scale
                except Exception as e:
                    logger.warning(f"Failed to get iOS logical size: {e}")

            # 默认 2x 缩放（大多数 iPhone）
            return 2

        elif platform_type == "android":
            # Android 不需要缩放
            return 1

        elif platform_type in self.HARMONY_PLATFORMS:
            # Harmony 不需要缩放
            return 1

        return 1

    def _check_locked(self, platform: "PlatformManager", context: object) -> bool:
        """检测锁屏状态。"""
        platform_type = platform.platform

        if platform_type == "ios":
            # iOS: 通过 WDA /wda/locked 检测
            client = context or platform._device_clients.get(platform._current_device)
            if client and hasattr(client, "is_locked"):
                return client.is_locked()
            return True

        elif platform_type == "android":
            # Android: keyguard 状态。不能只看 device.info['screenOn']：亮屏停在
            # 锁屏/密码界面时它也是 True，会被判成已解锁。
            device = context or platform._device_clients.get(platform._current_device)
            if device:
                return platform.is_locked(device)
            return True

        elif platform_type in self.HARMONY_PLATFORMS:
            # Harmony: 通过 ScreenlockService dump 查询锁屏状态（查不到时退化为熄屏代理）
            hdc = context or platform._device_clients.get(platform._current_device)
            if hdc and hasattr(hdc, "is_locked"):
                try:
                    return hdc.is_locked()
                except Exception as e:
                    logger.warning(f"Failed to check Harmony lock status: {e}")
            return True

        return True

    def _check_screen_brightness(self, platform: "PlatformManager", context: object) -> bool:
        """检测屏幕是否亮着（通过截图亮度判断）。"""
        platform_type = platform.platform

        if platform_type == "android":
            # Android: 直接通过 uiautomator2 检测
            device = context or platform._device_clients.get(platform._current_device)
            if device:
                info = device.info
                return info.get("screenOn", True)
            return True

        if platform_type in self.HARMONY_PLATFORMS:
            # Harmony: 通过 hidumper powerStatus 判断。查询失败时按亮屏
            # 处理继续解锁流程（wakeup 幂等，误判代价低），不回退截图
            # 亮度——snapshot_display 在熄屏/异常设备上可能长时间阻塞。
            hdc = context or platform._device_clients.get(platform._current_device)
            if hdc and hasattr(hdc, "is_screen_on"):
                try:
                    return hdc.is_screen_on()
                except Exception as e:
                    logger.warning(
                        f"Failed to check Harmony screen state via hidumper: {e}, assuming screen on"
                    )
            return True

        # iOS: 通过截图亮度判断（WDA 没有 screenOn API）
        try:
            screenshot_bytes = platform.take_screenshot(context)
            if not screenshot_bytes:
                logger.warning("Failed to take screenshot, assuming screen is off")
                return False

            import io

            from PIL import Image

            img = Image.open(io.BytesIO(screenshot_bytes))
            # 转换为灰度图
            gray_img = img.convert("L")
            # 计算平均亮度
            pixels = list(gray_img.getdata())
            avg_brightness = sum(pixels) / len(pixels)
            logger.info(f"Screenshot average brightness: {avg_brightness}")

            # 亮度阈值：低于 10 认为屏幕熄灭（全黑）
            # 熄屏时截图通常是纯黑（亮度接近 0）
            is_screen_on = avg_brightness > 10
            logger.info(f"Screen on detected via brightness: {is_screen_on}")
            return is_screen_on

        except Exception as e:
            logger.warning(f"Failed to check screen brightness: {e}")
            # 检测失败时假设屏幕亮着（安全起见）
            return True

    def _wake_screen(self, platform: "PlatformManager", context: object) -> None:
        """唤醒屏幕。"""
        platform_type = platform.platform

        if platform_type == "ios":
            client = context or platform._device_clients.get(platform._current_device)
            if client and hasattr(client, "wake_screen"):
                client.wake_screen()
                logger.info("iOS screen awakened via HOME key")

        elif platform_type == "android":
            device = context or platform._device_clients.get(platform._current_device)
            if device:
                device.screen_on()
                logger.info("Android screen awakened")

        elif platform_type in self.HARMONY_PLATFORMS:
            hdc = context or platform._device_clients.get(platform._current_device)
            if hdc:
                # power-shell wakeup 幂等亮屏（失败时封装内部回退 POWER 键）
                hdc.wakeup()
                logger.info("Harmony screen awakened via power-shell wakeup")
                time.sleep(0.5)  # 等待屏幕点亮

    def _harmony_screenlock_status(self, platform: "PlatformManager", context: object) -> dict | None:
        """鸿蒙合并屏幕状态：一次 ScreenlockService dump 拿 锁屏/可交互。"""
        hdc = context or platform._device_clients.get(platform._current_device)
        if not hdc or not hasattr(hdc, "screenlock_status"):
            return None
        try:
            return hdc.screenlock_status()
        except Exception as e:
            logger.warning(f"Failed to dump Harmony screen status: {e}")
            return None

    def _ensure_interactive(
        self,
        platform: "PlatformManager",
        context: object,
        interactive_state: int | None = None,
    ) -> None:
        """确认鸿蒙设备处于可交互状态，AOD 息屏时钟则 suspend+wakeup 一轮。

        interactive_state 由调用方从合并 dump 传入，未传时退回单独查询。
        AOD 亮屏（is_screen_on 为 True）但不接受合成触摸，且 wakeup 对已
        处于 AOD 的设备是空操作；suspend → wakeup 才能到达可交互的锁屏
        界面（真机实测 interactiveState 0=非交互，2=可交互）。执行到此处
        时设备已确认锁屏或熄屏，suspend 不会打断正在进行的操作。
        """
        hdc = context or platform._device_clients.get(platform._current_device)
        if not hdc:
            return
        if interactive_state is None:
            if not hasattr(hdc, "is_interactive"):
                return
            try:
                if hdc.is_interactive():
                    return
            except Exception as e:
                logger.warning(f"Failed to check Harmony interactive state: {e}")
                return
        elif interactive_state == 2:
            return
        elif interactive_state != 0:
            logger.warning(f"未知的交互状态值: {interactive_state}，按非交互处理")

        logger.warning(
            "Harmony device in AOD (non-interactive) state, "
            "suspend+wakeup to reach interactive lock screen"
        )
        try:
            hdc.suspend()
            time.sleep(1.0)
            hdc.wakeup()
            time.sleep(1.0)
        except Exception as e:
            logger.warning(f"Harmony AOD suspend+wakeup cycle failed: {e}")

    def _get_unlock_method(self, platform: "PlatformManager", resolution: tuple[int, int] | None) -> str:
        """获取解锁方式（home_key 或 swipe_up）。"""
        resolution_key = f"{resolution[0]}x{resolution[1]}" if resolution else "default"

        # iOS 根据分辨率选择 HOME 键或上滑。
        if platform.platform == "ios":
            method = IOS_UNLOCK_METHODS.get(resolution_key, IOS_UNLOCK_METHODS["default"])
            logger.info(f"iOS unlock method for {resolution_key}: {method}")
            return method

        # Harmony 默认使用 swipe（手机与 PC 均由上滑唤出密码输入界面）
        if platform.platform in self.HARMONY_PLATFORMS:
            return "swipe_up"

        # Android 默认使用 swipe
        return "swipe_up"

    def _trigger_password_screen(
        self,
        platform: "PlatformManager",
        context: object,
        method: str,
        has_password: bool = False,
    ) -> None:
        """触发密码输入界面（``has_password`` 区分纯滑动解锁与密码输入前置）。"""
        platform_type = platform.platform

        if platform_type == "ios":
            client = context or platform._device_clients.get(platform._current_device)
            if client:
                if method == "home_key":
                    # iPhone 8/SE 等机型：唤醒后再按 HOME 键出现密码界面
                    client.press_button("home")
                    logger.info("iOS pressed HOME key to show password screen")
                elif method == "swipe_up":
                    # iPhone X/11/14 等机型：向上滑动出现密码界面
                    client.swipe_up_for_unlock()
                    logger.info("iOS swipe up for unlock")

        elif platform_type == "android":
            device = context or platform._device_clients.get(platform._current_device)
            if device:
                # 上滑滑开无密码锁屏/唤出密码键盘。不能用 u2 的 device.unlock()：
                # 它只在熄屏时才按键并滑动，而走到这里屏幕必然已亮，是空操作。
                device.swipe(*ANDROID_UNLOCK_SWIPE)
                logger.info("Android unlock via swipe up")

        elif platform_type == "harmony_mobile":
            hdc = context or platform._device_clients.get(platform._current_device)
            if hdc:
                # Harmony 手机: 向上滑动解锁
                hdc.swipe(*HARMONY_MOBILE_UNLOCK_SWIPE)
                logger.info("Harmony unlock via swipe up")

        elif platform_type == "harmony_pc":
            hdc = context or platform._device_clients.get(platform._current_device)
            if not hdc:
                return
            if has_password:
                # 鸿蒙 PC 锁屏的文本密码框直接可见可点（坐标已按真机校准），
                # 无需手机式上滑唤出——上滑是遗留的多余步骤，直接进入密码输入。
                logger.info("Harmony PC password box directly visible, skip swipe up")
                return
            # 无密码 PC：上滑仍是唯一解锁手势，保留。
            hdc.swipe(*HARMONY_PC_UNLOCK_SWIPE)
            logger.info("Harmony PC unlock via swipe up")

    def _input_password_pc(self, platform: "PlatformManager", context: object, password: str) -> None:
        """鸿蒙 PC 锁屏密码输入：点击密码框聚焦 → Ctrl+A 全选 → BackSpace 清空 → 整串输入 → 回车确认。

        密码框可能有上次输入残留，输入前先全选清空。回车、Ctrl+A 组合键
        与 BackSpace 统一走 platform.press（uinput -K 通道，与 task 按键
        动作一致；uitest uiInput keyEvent 在鸿蒙 PC 上不支持修饰键组合，
        且部分键值行为不可靠）。
        """
        hdc = context or platform._device_clients.get(platform._current_device)
        if not hdc:
            raise RuntimeError("No Harmony PC device context for password input")

        box = HARMONY_PC_PASSWORD_BOX
        x, y = box["x"], box["y"]

        # 步骤 1/5：点击密码框获取焦点（失败立即报错，避免后续步骤打到错误位置）
        logger.info(f"Harmony PC unlock step 1/5: tap password box at ({x}, {y})")
        if not hdc.tap(x, y):
            raise RuntimeError(f"Harmony PC tap password box failed at ({x}, {y})")
        time.sleep(0.5)

        # 步骤 2/5：Ctrl+A 全选残留内容（uinput -K 组合键）
        logger.info("Harmony PC unlock step 2/5: Ctrl+A select all")
        platform.press("ctrl+a", hdc)
        time.sleep(0.3)

        # 步骤 3/5：BackSpace 清空残留内容
        logger.info("Harmony PC unlock step 3/5: BackSpace clear residual text")
        platform.press("BACKSPACE", hdc)
        time.sleep(0.3)

        # 步骤 4/5：向聚焦的密码框整串输入密码
        logger.info(f"Harmony PC unlock step 4/5: input password (length={len(password)})")
        if not hdc.input_text(password):
            logger.error("Harmony PC unlock step 4/5 failed: uitest uiInput text returned failure")
            raise RuntimeError(f"Harmony PC password input failed at ({x}, {y})")
        time.sleep(0.5)

        # 步骤 5/5：回车确认（uinput -K 通道，与 task 按键一致）
        logger.info("Harmony PC unlock step 5/5: press ENTER via uinput -K")
        platform.press("ENTER", hdc)
        logger.info(f"Harmony PC password cleared, entered at ({x}, {y}) and confirmed with ENTER")

    def _tap_digit(self, platform: "PlatformManager", context: object, x: int, y: int, scale_factor: int = 1) -> None:
        """点击密码数字（配置使用物理坐标，点击时转换）。"""
        platform_type = platform.platform

        if platform_type == "ios":
            client = context or platform._device_clients.get(platform._current_device)
            if client:
                # iOS: 物理坐标转换为 WDA 逻辑坐标
                wx = x // scale_factor
                wy = y // scale_factor
                client.tap(wx, wy)

        elif platform_type == "android":
            device = context or platform._device_clients.get(platform._current_device)
            if device:
                # Android: 直接使用物理坐标
                device.click(x, y)

        elif platform_type in self.HARMONY_PLATFORMS:
            hdc = context or platform._device_clients.get(platform._current_device)
            if hdc:
                # Harmony: 直接使用物理坐标
                hdc.tap(x, y)
