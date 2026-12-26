"""
图像类 Action 执行器。

包含所有基于图像匹配的动作：image_click, image_wait, image_assert, image_click_near_text,
image_move, image_double_click, image_exist,
ocr_click_same_row_image, ocr_check_same_row_image。
"""

import io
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


class ImageClickAction(BaseActionExecutor):
    """图像匹配点击。"""

    name = "image_click"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        # 获取截图
        screenshot = capture_screen(platform, context)
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 查找图像位置
        threshold = action.threshold if action.threshold is not None else 0.9
        index = action.index if action.index is not None else 0
        position = self._find_image_position(
            platform, screenshot, action.image_base64, threshold, index, check_color=action.check_color
        )

        if not position:
            diagnostic = build_find_diagnostic(
                self._get_last_failure(platform), "",
                threshold=threshold, index=index, kind="image",
            )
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

        # 将相对坐标转换为全局坐标
        if action.region:
            position = self._offset_position(position, action.region)

        # 应用偏移
        x, y = self._apply_offset(position[0], position[1], action.offset)

        # 记录图像匹配结果
        logger.debug(f"Image matched: position=({x}, {y}), threshold={threshold}, index={index}")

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
            timestamp=_get_timestamp(),
        )


class ImageWaitAction(BaseActionExecutor):
    """等待图像出现。"""

    name = "image_wait"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        timeout = action.timeout / 1000
        threshold = action.threshold if action.threshold is not None else 0.9
        index = action.index if action.index is not None else 0
        last_screenshot: bytes | None = None

        # 定义检查函数：截图 + 图像匹配
        def check_image_appeared():
            nonlocal last_screenshot
            screenshot = capture_screen(platform, context)
            last_screenshot = screenshot
            if action.region:
                screenshot = self._crop_region(screenshot, action.region)
            position = self._find_image_position(
                platform, screenshot, action.image_base64, threshold, index, check_color=action.check_color
            )
            return position is not None

        # 轮询期间到达动作/任务截止时间，wait 会抛 ActionTimedOutError。这里按
        # "等待超时"的失败结果返回，带回最后一屏的识别信息和区域截图，而不是交给
        # 任务层拼一条没有截图和识别信息的裸超时；取消仍向上抛出。
        try:
            # 智能等待（带中间检查）：固定等待超过6秒时每3秒检查一次
            found, elapsed = self._smart_wait_with_check(
                action.timeout, check_image_appeared, action=action
            )
            if found:
                return ActionResult(
                    number=0,
                    action_type=self.name,
                    status=ActionStatus.SUCCESS,
                    output="Image appeared",
                )

            # 继续剩余时间的循环检查
            # 如果剩余时间超过5秒，改为每2秒循环（减少识别调用）
            remaining_timeout = timeout - elapsed
            loop_interval = 2 if remaining_timeout > 5 else 1
            start_time = time.time()

            while time.time() - start_time < remaining_timeout:
                if check_image_appeared():
                    return ActionResult(
                        number=0,
                        action_type=self.name,
                        status=ActionStatus.SUCCESS,
                        output="Image appeared",
                    )

                self._wait(action, loop_interval)
        except ActionTimedOutError:
            pass

        # ocr_info 是最后一次识别的结果：一屏都没识别过（前置等待就耗尽了窗口）
        # 时不带上一次动作留下的旧数据
        ocr_info = self._get_last_ocr_info(platform) if last_screenshot is not None else None
        if last_screenshot is None:
            diagnostic = {
                "message": "未找到目标图片（等待超时，超时前未完成一次识别）",
                "error_type": "其他",
            }
        else:
            diagnostic = build_find_diagnostic(
                self._get_last_failure(platform), "", threshold=threshold,
                index=index, kind="image",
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


class ImageAssertAction(BaseActionExecutor):
    """图像断言。

    默认单次截图立即判定；显式传入 timeout 时以该值为轮询窗口（毫秒），
    每隔 ASSERT_POLL_INTERVAL 复查一次，窗口结束仍未通过则判定失败。
    """

    name = "image_assert"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        threshold = action.threshold if action.threshold is not None else 0.9
        index = action.index if action.index is not None else 0

        last_screenshot = None
        try:
            while True:
                screenshot = capture_screen(platform, context)
                if action.region:
                    screenshot = self._crop_region(screenshot, action.region)
                last_screenshot = screenshot
                position = self._find_image_position(
                    platform, screenshot, action.image_base64, threshold, index, check_color=action.check_color
                )

                if action.negate:
                    # negate=true: 要求图像不存在，发现即失败
                    if position:
                        diagnostic = {
                            "message": "发现了预期不存在的图片",
                            "error_type": "其他",
                            "threshold": threshold,
                        }
                        return ActionResult(
                            number=0,
                            action_type=self.name,
                            status=ActionStatus.FAILED,
                            error=diagnostic["message"],
                            error_type=diagnostic["error_type"],
                            diagnostic=diagnostic,
                            region_screenshot=_region_b64(screenshot, bool(action.region)),
                        )
                else:
                    # negate=false: 要求图像存在
                    if position:
                        return ActionResult(
                            number=0,
                            action_type=self.name,
                            status=ActionStatus.SUCCESS,
                            output="Image found",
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
                output="Image not found as expected",
            )
        diagnostic = build_find_diagnostic(
            self._get_last_failure(platform), "",
            threshold=threshold, index=index, kind="image",
        )
        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.FAILED,
            error=diagnostic["message"],
            error_type=diagnostic["error_type"],
            diagnostic=diagnostic,
            region_screenshot=_region_b64(last_screenshot, bool(action.region)),
        )


class ImageClickNearTextAction(BaseActionExecutor):
    """点击文本附近最近的图片。"""

    name = "image_click_near_text"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        if not action.value:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="value (filter_text) is required",
            )

        # 获取截图
        screenshot = capture_screen(platform, context)
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 解码 base64 模板图片
        template_bytes = platform._base64_to_bytes(action.image_base64)

        # 调用 match_near_text
        threshold = action.threshold if action.threshold is not None else 0.9
        max_distance = action.end_x if action.end_x is not None else 500  # 复用 end_x 作为 max_distance

        match = platform.ocr_client.match_near_text(
            screenshot,
            template_bytes,
            action.value,  # filter_text
            max_distance=max_distance,
            threshold=threshold,
            check_color=action.check_color,
        )

        if not match:
            diagnostic = build_find_diagnostic(
                self._get_last_failure(platform), action.value,
                threshold=threshold, kind="image",
            )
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

        # 将相对坐标转换为全局坐标
        gx, gy = match.center_x, match.center_y
        if action.region:
            gx, gy = self._offset_position((gx, gy), action.region)

        # 应用偏移
        x, y = self._apply_offset(gx, gy, action.offset)

        # 记录匹配结果
        logger.debug(f"Image near text matched: text=\"{action.value}\", position=({x}, {y}), distance<={max_distance}")

        # 点击（支持长按）
        click_duration = action.click_duration or 0
        platform.click(x, y, duration=click_duration, context=context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Clicked at ({x}, {y}) near text \"{action.value}\"",
            ocr_info=self._get_last_ocr_info(platform),
            timestamp=_get_timestamp(),
        )


class ImageMoveAction(BaseActionExecutor):
    """图像匹配后移动鼠标。"""

    name = "image_move"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        # 获取截图
        screenshot = capture_screen(platform, context)
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 查找图像位置
        threshold = action.threshold if action.threshold is not None else 0.9
        index = action.index if action.index is not None else 0
        position = self._find_image_position(
            platform, screenshot, action.image_base64, threshold, index, check_color=action.check_color
        )

        if not position:
            diagnostic = build_find_diagnostic(
                self._get_last_failure(platform), "",
                threshold=threshold, index=index, kind="image",
            )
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
            )
        except NotImplementedError as e:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=str(e),
            )


class ImageDoubleClickAction(BaseActionExecutor):
    """图像匹配双击。"""

    name = "image_double_click"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        # 获取截图
        screenshot = capture_screen(platform, context)
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 查找图像位置
        threshold = action.threshold if action.threshold is not None else 0.9
        index = action.index if action.index is not None else 0
        position = self._find_image_position(
            platform, screenshot, action.image_base64, threshold, index, check_color=action.check_color
        )

        if not position:
            diagnostic = build_find_diagnostic(
                self._get_last_failure(platform), "",
                threshold=threshold, index=index, kind="image",
            )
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

        # 将相对坐标转换为全局坐标
        if action.region:
            position = self._offset_position(position, action.region)

        # 应用偏移
        x, y = self._apply_offset(position[0], position[1], action.offset)

        # 记录图像匹配结果
        logger.debug(f"Image matched: position=({x}, {y}), threshold={threshold}, index={index}")

        # 双击
        platform.double_click(x, y, context)

        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=f"Double clicked at ({x}, {y})",
            timestamp=_get_timestamp(),
        )


class OcrClickSameRowImageAction(BaseActionExecutor):
    """点击同行图片。"""

    name = "ocr_click_same_row_image"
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

        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        # 获取完整截图
        screenshot = capture_screen(platform, context)
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 定位锚点文本（使用降级匹配策略）
        anchor_index = action.anchor_index if action.anchor_index is not None else 0
        anchor_position = self._find_text_with_fallback(platform, screenshot, action.anchor_text, anchor_index, action.match_mode)
        anchor_ocr_info = self._get_last_ocr_info(platform)

        if not anchor_position:
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.anchor_text, anchor_ocr_info,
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
                ocr_info=anchor_ocr_info,
            )

        anchor_x, anchor_y = anchor_position
        logger.debug(f"Anchor found: text=\"{action.anchor_text}\", position=({anchor_x}, {anchor_y})")

        # 获取截图尺寸（region 裁剪后的尺寸）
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

        # 在裁剪区域内查找目标图片
        threshold = action.threshold if action.threshold is not None else 0.9
        target_index = action.target_index if action.target_index is not None else 0
        target_position = self._find_image_position(
            platform, cropped_bytes, action.image_base64, threshold, target_index, check_color=action.check_color
        )

        if not target_position:
            diagnostic = build_find_diagnostic(
                self._get_last_failure(platform), "", threshold=threshold,
                index=target_index, kind="image",
            )
            diagnostic["message"] = f"同行图片未找到：{diagnostic['message']}"
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error=diagnostic["message"],
                error_type=diagnostic["error_type"],
                diagnostic=diagnostic,
                ocr_info=anchor_ocr_info,
                region_screenshot=_image_to_base64(cropped),
            )

        # 计算目标在原图中的坐标（加上裁剪偏移）
        target_x = target_position[0]
        target_y = target_position[1] + top

        # 将相对坐标转换为全局坐标
        if action.region:
            target_x, target_y = self._offset_position((target_x, target_y), action.region)

        logger.debug(f"Target image found: position=({target_x}, {target_y}) in row")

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
            ocr_info=anchor_ocr_info,
            timestamp=_get_timestamp(),
        )

    def _find_text_with_fallback(self, platform: "PlatformManager", image_bytes: bytes, text: str, index: int = 0, match_mode: str = "exact") -> tuple[int, int] | None:
        """使用统一匹配策略查找文字位置。OCR 服务端自动处理精确→模糊降级匹配。"""
        # 处理正则模式：添加 reg_ 前缀
        actual_text = text
        if match_mode == "regex" and not text.startswith("reg_"):
            actual_text = f"reg_{text}"
        return platform._find_text_position(image_bytes, actual_text, "exact", index)


class OcrCheckSameRowImageAction(BaseActionExecutor):
    """检查同行图片是否存在。"""

    name = "ocr_check_same_row_image"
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

        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        # 获取完整截图
        screenshot = capture_screen(platform, context)
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 定位锚点文本（使用降级匹配策略）
        anchor_index = action.anchor_index if action.anchor_index is not None else 0
        anchor_position = self._find_text_with_fallback(platform, screenshot, action.anchor_text, anchor_index, action.match_mode)
        anchor_ocr_info = self._get_last_ocr_info(platform)

        if not anchor_position:
            diagnostic = build_text_not_found_diagnostic(
                self._get_last_failure(platform), action.anchor_text, anchor_ocr_info,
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
                ocr_info=anchor_ocr_info,
            )

        anchor_x, anchor_y = anchor_position

        # 获取截图尺寸并裁剪水平带状区域（支持上下分别控制）
        img = Image.open(io.BytesIO(screenshot))
        img_width, img_height = img.size

        tol_top, tol_bottom = _parse_row_tolerance(action.row_tolerance)
        top = max(0, anchor_y - tol_top)
        bottom = min(img_height, anchor_y + tol_bottom + 1)

        cropped = img.crop((0, top, img_width, bottom))
        cropped_bytes_io = io.BytesIO()
        cropped.save(cropped_bytes_io, format="PNG")
        cropped_bytes = cropped_bytes_io.getvalue()

        # 在裁剪区域内查找目标图片
        threshold = action.threshold if action.threshold is not None else 0.9
        target_index = action.target_index if action.target_index is not None else 0
        target_position = self._find_image_position(
            platform, cropped_bytes, action.image_base64, threshold, target_index, check_color=action.check_color
        )

        # 返回结果（始终 SUCCESS，通过 output 返回存在性）
        import json
        exists = target_position is not None
        output_data = {"exists": exists}
        diagnostic = None
        if not exists:
            diagnostic = build_find_diagnostic(
                self._get_last_failure(platform), "", threshold=threshold,
                index=target_index, kind="image",
            )
            diagnostic["message"] = f"同行图片未找到：{diagnostic['message']}"

        # 如果找到目标，计算坐标并返回
        if exists:
            # 计算目标在原图中的坐标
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
            ocr_info=anchor_ocr_info,
            # 找不到时附带区域截图，便于在报告中定位问题
            region_screenshot=_image_to_base64(cropped) if not exists else None,
        )

    def _find_text_with_fallback(self, platform: "PlatformManager", image_bytes: bytes, text: str, index: int = 0, match_mode: str = "exact") -> tuple[int, int] | None:
        """使用统一匹配策略查找文字位置。OCR 服务端自动处理精确→模糊降级匹配。"""
        # 处理正则模式：添加 reg_ 前缀
        actual_text = text
        if match_mode == "regex" and not text.startswith("reg_"):
            actual_text = f"reg_{text}"
        return platform._find_text_position(image_bytes, actual_text, "exact", index)


class ImageExistAction(BaseActionExecutor):
    """检查图像是否存在。"""

    name = "image_exist"
    requires_ocr = True

    def execute(self, platform: "PlatformManager", action: Action, context: object | None = None) -> ActionResult:
        # 设置执行层级（Web 平台专用）
        self._set_level(platform, action)

        # 检查 OCR 客户端
        error = self._check_ocr_client(platform)
        if error:
            return error

        # 检查必填参数
        if not action.image_base64:
            return ActionResult(
                number=0,
                action_type=self.name,
                status=ActionStatus.FAILED,
                error="image_base64 is required",
                error_type="其他",
            )

        # 获取截图
        screenshot = capture_screen(platform, context)
        if action.region:
            screenshot = self._crop_region(screenshot, action.region)

        # 查找图像位置
        threshold = action.threshold if action.threshold is not None else 0.9
        index = action.index if action.index is not None else 0
        position = self._find_image_position(
            platform, screenshot, action.image_base64, threshold, index, check_color=action.check_color
        )

        # 返回结果（始终 SUCCESS，通过 output 返回存在性）
        import json
        exists = position is not None
        diagnostic = None
        if not exists:
            diagnostic = build_find_diagnostic(
                self._get_last_failure(platform), "", threshold=threshold,
                index=index, kind="image",
            )
        return ActionResult(
            number=0,
            action_type=self.name,
            status=ActionStatus.SUCCESS,
            output=json.dumps({"exists": exists}),
            error_type=diagnostic.get("error_type") if diagnostic else None,
            diagnostic=diagnostic,
        )
