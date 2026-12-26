"""
OCR 类 Action 执行器。

包含所有基于 OCR 文字识别的动作：ocr_click, ocr_input, ocr_wait, ocr_assert, ocr_get_text, ocr_paste,
ocr_move, ocr_double_click, ocr_exist,
ocr_click_same_row_text, ocr_check_same_row_text。

统一匹配策略：精确匹配 → 模糊匹配，reg_ 开头使用正则匹配。
"""

import io
import json
import logging
import time
from typing import TYPE_CHECKING

from PIL import Image

from worker.actions.base import (
    BaseActionExecutor,
    _get_timestamp,
    _image_to_base64,
    _parse_row_tolerance,
    _region_b64,
    capture_screen,
)
from worker.actions.failure import (
    build_find_diagnostic,
    build_text_not_found_diagnostic,
)
from worker.actions.spec import ActionTimedOutError
from worker.task import Action, ActionResult, ActionStatus

if TYPE_CHECKING:
    from worker.platforms.base import PlatformManager

logger = logging.getLogger(__name__)


class OcrClickAction(BaseActionExecutor):
    """OCR 文字点击。"""

    name = "ocr_click"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        # 获取截图
        screenshot = capture_screen(platform, context)

        # 应用 region 裁剪
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 查找文字位置（使用统一匹配策略）
        index = action.index if action.index is not None else 0
        position = self._find_text_with_fallback(
            platform, screenshot, action.value, index, action.match_mode
        )

        if not position:
            ocr_info = self._get_last_ocr_info(platform)
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.value, ocr_info, index=index
            )
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=diagnostic["message"],
                error_type=diagnostic["error_type"],
                diagnostic=diagnostic,
                ocr_info=ocr_info,
                region_screenshot=_region_b64(screenshot, bool(action.region)),
            )

        # 将相对坐标转换为全局坐标
        if action.region:
            position = self._offset_position(position, action.region)

        # 应用偏移
        x, y = self._apply_offset(position[0], position[1], action.offset)

        # 记录 OCR 定位结果
        logger.debug(f"OCR located: text=\"{action.value}\", position=({x}, {y})")

        # 点击（支持长按）
        click_duration = action.click_duration or 0
        platform.click(x, y, duration=click_duration, context=context)

        if click_duration > 0:
            output = f"Long clicked at ({x}, {y}) for {click_duration}ms"
        else:
            output = f"Clicked at ({x}, {y})"

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=output,
            ocr_info=self._get_last_ocr_info(platform),
            timestamp=_get_timestamp(),
        )


class OcrInputAction(BaseActionExecutor):
    """OCR 文字附近输入。"""

    name = "ocr_input"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        # 获取截图
        screenshot = capture_screen(platform, context)

        # 应用 region 裁剪
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 查找文字位置（使用统一匹配策略）
        index = action.index if action.index is not None else 0
        position = self._find_text_with_fallback(
            platform, screenshot, action.value, index, action.match_mode
        )

        if not position:
            ocr_info = self._get_last_ocr_info(platform)
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.value, ocr_info, index=index
            )
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=diagnostic["message"],
                error_type=diagnostic["error_type"],
                diagnostic=diagnostic,
                ocr_info=ocr_info,
                region_screenshot=_region_b64(screenshot, bool(action.region)),
            )

        # 将相对坐标转换为全局坐标
        if action.region:
            position = self._offset_position(position, action.region)

        # 应用偏移
        x, y = self._apply_offset(position[0], position[1], action.offset)

        # 记录 OCR 定位结果
        logger.debug(f"OCR located: text=\"{action.value}\", position=({x}, {y})")

        if action.text:
            platform.input_text_at(x, y, action.text, context)
        else:
            click_duration = action.click_duration or 0
            platform.click(x, y, duration=click_duration, context=context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Input at ({x}, {y})",
            ocr_info=self._get_last_ocr_info(platform),
            timestamp=_get_timestamp(),
        )


class OcrWaitAction(BaseActionExecutor):
    """等待文字出现。"""

    name = "ocr_wait"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        timeout = action.timeout / 1000
        last_screenshot: bytes | None = None

        # 定义检查函数：截图 + OCR 查找文字
        def check_text_appeared():
            nonlocal last_screenshot
            screenshot = capture_screen(platform, context)
            last_screenshot = screenshot
            if action.region:
                screenshot = self._crop_region(screenshot, action.region)
            position = self._find_text_with_fallback(
                platform, screenshot, action.value, match_mode=action.match_mode
            )
            return position is not None

        # 轮询期间到达动作/任务截止时间，wait 会抛 ActionTimedOutError。这里按
        # "等待超时"的失败结果返回，带回最后一屏的识别信息和区域截图，而不是交给
        # 任务层拼一条没有截图和识别信息的裸超时；取消仍向上抛出。
        try:
            # 如果有 time 参数，先等待指定秒数
            if action.time:
                self._wait(action, action.time)

            # 智能等待（带中间检查）：固定等待超过6秒时每3秒检查一次
            found, elapsed = self._smart_wait_with_check(
                action.timeout, check_text_appeared, action=action
            )
            if found:
                return ActionResult(
                    number=0,
                    action_type=self.name,
                    status=ActionStatus.SUCCESS,
                    output=f"Text appeared: {action.value}",
                    ocr_info=self._get_last_ocr_info(platform),
                )

            # 继续剩余时间的循环检查
            # 如果剩余时间超过5秒，改为每2秒循环（减少识别调用）
            remaining_timeout = timeout - elapsed
            loop_interval = 2 if remaining_timeout > 5 else 1
            start_time = time.time()

            while time.time() - start_time < remaining_timeout:
                if check_text_appeared():
                    return ActionResult(
                        number=0,
                        action_type=self.name,
                        status=ActionStatus.SUCCESS,
                        output=f"Text appeared: {action.value}",
                        ocr_info=self._get_last_ocr_info(platform),
                    )

                self._wait(action, loop_interval)
        except ActionTimedOutError:
            pass

        # ocr_info 是最后一次 OCR 的结果：一屏都没识别过（前置等待就耗尽了窗口）
        # 时不带上一次动作留下的旧数据
        ocr_info = self._get_last_ocr_info(platform) if last_screenshot is not None else None
        if last_screenshot is None:
            diagnostic = {
                "message": f"未找到文本 \"{action.value}\"（等待超时，超时前未完成一次识别）",
                "error_type": "文本未找到",
            }
        else:
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.value, ocr_info
            )
            diagnostic["message"] = f"{diagnostic['message']}（等待超时）"
        # 区域截图取最后一屏（与 ocr_info 同一帧），超时后不再额外截图
        region_bytes = (
            self._crop_region(last_screenshot, action.region)
            if action.region and last_screenshot is not None
            else None
        )
        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.FAILED,
            error=diagnostic["message"],
            error_type=diagnostic["error_type"],
            diagnostic=diagnostic,
            ocr_info=ocr_info,
            region_screenshot=_region_b64(region_bytes, bool(action.region)),
        )


class OcrAssertAction(BaseActionExecutor):
    """OCR 文字断言。

    默认单次截图立即判定；显式传入 timeout 时以该值为轮询窗口（毫秒），
    每隔 ASSERT_POLL_INTERVAL 复查一次，窗口结束仍未通过则判定失败。
    """

    name = "ocr_assert"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        # 解析 texts 列表（支持单字符串和 list）
        texts = action.value if isinstance(action.value, list) else [action.value]
        if not texts or texts == [None]:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="value is required",
            )

        last_screenshot = None
        found: list[str] = []
        not_found: list[str] = []
        ocr_results = []
        try:
            while True:
                # 获取截图并 OCR 识别（每轮识别一次）
                screenshot = capture_screen(platform, context)
                if action.region:
                    screenshot = self._crop_region(screenshot, action.region)
                last_screenshot = screenshot

                # 调用一次 OCR，结果直接传递给批量检查（并发任务间不共享缓存）
                ocr_results = platform.ocr_client.recognize(screenshot)

                # 在识别结果中批量检查
                found, not_found = self._check_texts_in_ocr_result(
                    platform, texts, action.match_mode, ocr_results=ocr_results
                )

                if action.negate:
                    # negate=true: 要求所有文字都不存在，发现即失败
                    if found:
                        diagnostic = {
                            "message": f"发现了预期不存在的文字: {found}",
                            "error_type": "其他",
                            "recognized_texts": [t.text for t in ocr_results],
                        }
                        return ActionResult(
                            number=0,
                            action_type=self.name,
                            status=ActionStatus.FAILED,
                            error=diagnostic["message"],
                            error_type=diagnostic["error_type"],
                            diagnostic=diagnostic,
                            ocr_info=self._get_last_ocr_info(platform),
                            region_screenshot=_region_b64(screenshot, bool(action.region)),
                        )
                else:
                    # negate=false: 要求所有文字都存在，全部存在即成功
                    if not not_found:
                        return ActionResult(
                            number=0,
                            action_type=self.name,
                            status=ActionStatus.SUCCESS,
                            output=f"All texts found: {texts}",
                            ocr_info=self._get_last_ocr_info(platform),
                        )

                # 本轮未通过：显式传入 timeout 时按轮询窗口复查，否则结束轮询
                wait_seconds = self._next_assert_poll_wait(action)
                if wait_seconds is None:
                    break
                self._wait(action, wait_seconds)
        except ActionTimedOutError:
            # 轮询窗口耗尽（含最后一轮检查超时），按断言失败返回而不是任务级 TIMEOUT
            pass

        # 窗口结束仍未通过，根据 negate 参数返回最终结果
        if action.negate:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.SUCCESS,
                output=f"All texts not found as expected: {texts}",
                ocr_info=self._get_last_ocr_info(platform),
            )
        failure = self._get_last_failure(platform)
        if not failure or failure.get("status") != "error":
            failure = {
                "status": "success",
                "not_found_reason": "no_text_recognized" if not ocr_results else "text_not_found",
            }
        target = ", ".join(str(item) for item in not_found)
        diagnostic = build_find_diagnostic(failure, target, kind="text")
        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.FAILED,
            error=diagnostic["message"],
            error_type=diagnostic["error_type"],
            diagnostic=diagnostic,
            ocr_info=self._get_last_ocr_info(platform),
            region_screenshot=_region_b64(last_screenshot, bool(action.region)),
        )


class OcrGetTextAction(BaseActionExecutor):
    """获取 OCR 文字区域内容。"""

    name = "ocr_get_text"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        screenshot = capture_screen(platform, context)

        # 应用 region 裁剪
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        texts = platform.ocr_client.recognize(screenshot)

        all_text = " ".join([t.text for t in texts])
        diagnostic = None
        if not all_text:
            failure = self._get_last_failure(platform)
            if not failure or failure.get("status") != "error":
                failure = {"status": "success", "not_found_reason": "no_text_recognized"}
            diagnostic = build_find_diagnostic(failure, "", kind="text")

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=all_text,
            ocr_info=self._get_last_ocr_info(platform),
            diagnostic=diagnostic,
        )


class OcrMoveAction(BaseActionExecutor):
    """OCR 定位后移动鼠标。"""

    name = "ocr_move"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        # 获取截图
        screenshot = capture_screen(platform, context)

        # 应用 region 裁剪
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 查找文字位置（使用统一匹配策略）
        index = action.index if action.index is not None else 0
        position = self._find_text_with_fallback(
            platform, screenshot, action.value, index, action.match_mode
        )

        if not position:
            ocr_info = self._get_last_ocr_info(platform)
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.value, ocr_info, index=index
            )
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=diagnostic["message"],
                error_type=diagnostic["error_type"],
                diagnostic=diagnostic,
                ocr_info=ocr_info,
                region_screenshot=_region_b64(screenshot, bool(action.region)),
            )

        # 将相对坐标转换为全局坐标
        if action.region:
            position = self._offset_position(position, action.region)

        # 应用偏移
        x, y = self._apply_offset(position[0], position[1], action.offset)

        # 移动鼠标（捕获移动端不支持异常）
        try:
            platform.move(x, y, context)
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.SUCCESS,
                output=f"Moved to ({x}, {y})",
                ocr_info=self._get_last_ocr_info(platform),
            )
        except NotImplementedError as e:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=str(e),
                ocr_info=self._get_last_ocr_info(platform),
            )


class OcrDoubleClickAction(BaseActionExecutor):
    """OCR 文字双击。"""

    name = "ocr_double_click"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        # 获取截图
        screenshot = capture_screen(platform, context)

        # 应用 region 裁剪
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 查找文字位置（使用降级匹配策略）
        index = action.index if action.index is not None else 0
        position = self._find_text_with_fallback(platform, screenshot, action.value, index)

        if not position:
            ocr_info = self._get_last_ocr_info(platform)
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.value, ocr_info, index=index
            )
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=diagnostic["message"],
                error_type=diagnostic["error_type"],
                diagnostic=diagnostic,
                ocr_info=ocr_info,
                region_screenshot=_region_b64(screenshot, bool(action.region)),
            )

        # 将相对坐标转换为全局坐标
        if action.region:
            position = self._offset_position(position, action.region)

        # 应用偏移
        x, y = self._apply_offset(position[0], position[1], action.offset)

        # 记录 OCR 定位结果
        logger.debug(f"OCR located: text=\"{action.value}\", position=({x}, {y})")

        # 双击
        platform.double_click(x, y, context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Double clicked at ({x}, {y})",
            ocr_info=self._get_last_ocr_info(platform),
            timestamp=_get_timestamp(),
        )


class OcrClickSameRowTextAction(BaseActionExecutor):
    """点击同行文本。"""

    name = "ocr_click_same_row_text"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        if not action.anchor_text:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="anchor_text is required",
            )

        if not action.value:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="value (target_text) is required",
            )

        # 获取完整截图
        screenshot = capture_screen(platform, context)

        # 应用 region 裁剪
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 定位锚点文本（使用降级匹配策略）
        anchor_index = action.anchor_index if action.anchor_index is not None else 0
        anchor_position = self._find_text_with_fallback(platform, screenshot, action.anchor_text, anchor_index, action.match_mode)

        if not anchor_position:
            ocr_info = self._get_last_ocr_info(platform)
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.anchor_text, ocr_info,
                index=anchor_index,
            )
            diagnostic["message"] = f"同行锚点未找到：{diagnostic['message']}"
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=diagnostic["message"],
                error_type=diagnostic["error_type"],
                diagnostic=diagnostic,
                ocr_info=ocr_info,
            )

        anchor_x, anchor_y = anchor_position
        logger.debug(f"Anchor found: text=\"{action.anchor_text}\", position=({anchor_x}, {anchor_y})")

        # 获取截图尺寸
        img = Image.open(io.BytesIO(screenshot))
        img_width, img_height = img.size

        # 裁剪水平带状区域（支持上下分别控制）
        tol_top, tol_bottom = _parse_row_tolerance(action.row_tolerance)
        top = max(0, anchor_y - tol_top)
        bottom = min(img_height, anchor_y + tol_bottom + 1)

        cropped = img.crop((0, top, img_width, bottom))

        # 将裁剪后的图片转为bytes
        cropped_bytes_io = io.BytesIO()
        cropped.save(cropped_bytes_io, format="PNG")
        cropped_bytes = cropped_bytes_io.getvalue()

        # 在裁剪区域内查找目标文本（使用降级匹配策略）
        target_index = action.target_index if action.target_index is not None else 0
        target_position = self._find_text_with_fallback(platform, cropped_bytes, action.value, target_index, action.match_mode)

        if not target_position:
            ocr_info = self._get_last_ocr_info(platform)
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.value, ocr_info,
                index=target_index,
            )
            diagnostic["message"] = f"同行目标未找到：{diagnostic['message']}"
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=diagnostic["message"],
                error_type=diagnostic["error_type"],
                diagnostic=diagnostic,
                ocr_info=ocr_info,
                region_screenshot=_image_to_base64(cropped),
            )

        # 计算目标在 region 裁剪图中的坐标（加上 row 裁剪偏移）
        target_x = target_position[0]
        target_y = target_position[1] + top

        # 将相对坐标转换为全局坐标
        if action.region:
            target_x, target_y = self._offset_position((target_x, target_y), action.region)

        logger.debug(f"Target found: text=\"{action.value}\", position=({target_x}, {target_y}) in row")

        # 应用偏移
        x, y = self._apply_offset(target_x, target_y, action.offset)

        # 点击（支持长按）
        click_duration = action.click_duration or 0
        platform.click(x, y, duration=click_duration, context=context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Clicked at ({x}, {y}) in row of \"{action.anchor_text}\"",
            ocr_info=self._get_last_ocr_info(platform),
            timestamp=_get_timestamp(),
        )


class OcrCheckSameRowTextAction(BaseActionExecutor):
    """检查同行文本是否存在。"""

    name = "ocr_check_same_row_text"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        if not action.anchor_text:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="anchor_text is required",
            )

        if not action.value:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="value (target_text) is required",
            )

        # 获取完整截图
        screenshot = capture_screen(platform, context)

        # 应用 region 裁剪
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 定位锚点文本（使用降级匹配策略）
        anchor_index = action.anchor_index if action.anchor_index is not None else 0
        anchor_position = self._find_text_with_fallback(platform, screenshot, action.anchor_text, anchor_index, action.match_mode)

        if not anchor_position:
            ocr_info = self._get_last_ocr_info(platform)
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.anchor_text, ocr_info,
                index=anchor_index,
            )
            diagnostic["message"] = f"同行锚点未找到：{diagnostic['message']}"
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=diagnostic["message"],
                error_type=diagnostic["error_type"],
                diagnostic=diagnostic,
                ocr_info=ocr_info,
            )

        anchor_x, anchor_y = anchor_position

        # 获取截图尺寸并裁剪水平带状区域
        img = Image.open(io.BytesIO(screenshot))
        img_width, img_height = img.size

        tol_top, tol_bottom = _parse_row_tolerance(action.row_tolerance)
        top = max(0, anchor_y - tol_top)
        bottom = min(img_height, anchor_y + tol_bottom + 1)

        cropped = img.crop((0, top, img_width, bottom))
        cropped_bytes_io = io.BytesIO()
        cropped.save(cropped_bytes_io, format="PNG")
        cropped_bytes = cropped_bytes_io.getvalue()

        # 在裁剪区域内查找目标文本
        target_index = action.target_index if action.target_index is not None else 0
        target_position = self._find_text_with_fallback(platform, cropped_bytes, action.value, target_index, action.match_mode)

        # 返回结果（始终 SUCCESS，通过 output 返回存在性）
        exists = target_position is not None
        output_data = {"exists": exists}
        ocr_info = self._get_last_ocr_info(platform)
        diagnostic = None
        if not exists:
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.value,
                ocr_info or [], index=target_index,
            )

        # 如果找到目标，计算坐标并返回
        if exists:
            # 计算目标在 region 裁剪图中的坐标（加上 row 裁剪偏移）
            target_x = target_position[0]
            target_y = target_position[1] + top

            # 将相对坐标转换为全局坐标
            if action.region:
                target_x, target_y = self._offset_position((target_x, target_y), action.region)

            output_data["position"] = [target_x, target_y]

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=json.dumps(output_data),
            error_type=diagnostic.get("error_type") if diagnostic else None,
            diagnostic=diagnostic,
            ocr_info=ocr_info,
            # 找不到时附带区域截图，便于在报告中定位问题
            region_screenshot=_image_to_base64(cropped) if not exists else None,
        )


class OcrExistAction(BaseActionExecutor):
    """检查文字是否存在。"""

    name = "ocr_exist"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        # 检查必填参数
        texts = action.value if isinstance(action.value, list) else [action.value]
        if not texts or texts == [None]:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="value is required",
            )

        # 获取截图并 OCR 识别（只识别一次）
        screenshot = capture_screen(platform, context)
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 调用一次 OCR，结果直接传递给批量检查（并发任务间不共享缓存）
        ocr_results = platform.ocr_client.recognize(screenshot)

        # 在识别结果中批量检查
        found, not_found = self._check_texts_in_ocr_result(
            platform, texts, action.match_mode, ocr_results=ocr_results
        )

        # 根据 negate 参数返回结果（保持兼容格式）
        if action.negate:
            # negate=true: 要求所有文字都不存在
            exists = len(found) == 0
        else:
            # negate=false: 要求所有文字都存在
            exists = len(not_found) == 0

        ocr_info = self._get_last_ocr_info(platform)
        diagnostic = None
        if not exists:
            if action.negate:
                diagnostic = {
                    "message": f"发现了预期不存在的文字: {found}",
                    "error_type": "其他",
                    "recognized_texts": [item.text for item in ocr_results],
                }
            else:
                target = ", ".join(str(item) for item in (not_found or texts))
                diagnostic = build_text_not_found_diagnostic(
                    self._get_last_failure(platform), target, ocr_info or []
                )

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=json.dumps({"exists": exists}),
            error_type=diagnostic.get("error_type") if diagnostic else None,
            diagnostic=diagnostic,
            ocr_info=ocr_info,
        )
