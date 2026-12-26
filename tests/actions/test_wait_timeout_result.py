"""ocr_wait / image_wait 轮询到截止时间：按失败结果返回并带回诊断信息。

轮询里的 wait 到达动作/任务截止时间会抛 ActionTimedOutError。以前它一路抛到任务层，
被拼成一条只有 "Action timeout after Xms" 的裸结果：没有截图、没有 OCR 识别信息。
"""

import base64
import io
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from worker.actions.image import ImageWaitAction
from worker.actions.ocr import OcrWaitAction
from worker.actions.spec import ActionCancelledError, ExecutionControl
from worker.task import Action, ActionStatus


def _png(width=8, height=8) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _decoded_size(image_base64: str) -> tuple[int, int]:
    return Image.open(io.BytesIO(base64.b64decode(image_base64))).size


class _WaitPlatform:
    """截图永远成功、目标永远找不到的最小平台桩。"""

    def __init__(self, failure_reason: str = "text_not_found") -> None:
        self.ocr_info = [{"text": "设置", "confidence": 0.99}]
        self.ocr_client = SimpleNamespace(
            get_last_ocr_info=lambda: self.ocr_info,
            get_last_failure=lambda: {"status": "success", "not_found_reason": failure_reason},
        )
        self.screenshots_taken = 0

    def take_screenshot(self, context=None) -> bytes:
        self.screenshots_taken += 1
        return _png()

    def _find_text_position(self, image_bytes, text, match_mode="exact", index=0):
        return None

    def _find_image_position(self, source_bytes, template_base64, threshold=0.9, index=0, check_color=True):
        return None


def _ocr_wait(payload, *, deadline_in=None, cancel_event=None):
    action = Action.from_dict({"action_type": "ocr_wait", "value": "我的会议", **payload})
    if deadline_in is not None:
        action.execution_control = ExecutionControl(
            deadline_monotonic=time.monotonic() + deadline_in,
            cancel_event=cancel_event or threading.Event(),
        )
    return action


def test_ocr_wait_deadline_returns_failure_with_diagnostics():
    """轮询中到达截止时间：返回带识别信息和区域截图的失败结果，而不是抛裸超时。"""
    platform = _WaitPlatform()
    action = _ocr_wait({"timeout": 2000, "region": [0, 0, 8, 8]}, deadline_in=0.3)

    started = time.monotonic()
    result = OcrWaitAction().execute(platform, action)

    assert time.monotonic() - started < 1.5
    assert result.status == ActionStatus.FAILED
    assert result.error.endswith("（等待超时）") and "我的会议" in result.error
    assert result.error_type == "文本未找到"
    assert result.diagnostic["message"] == result.error
    assert result.diagnostic["not_found_reason"] == "text_not_found"
    assert result.ocr_info == platform.ocr_info
    assert _decoded_size(result.region_screenshot) == (8, 8)


def test_ocr_wait_deadline_before_first_check_has_no_stale_ocr_info():
    """前置等待就耗尽了窗口、一屏都没识别：不能带上一次动作留下的旧识别结果。"""
    platform = _WaitPlatform()
    action = _ocr_wait({"timeout": 12000}, deadline_in=0.2)  # 固定等待 6s，先于首轮检查到点

    result = OcrWaitAction().execute(platform, action)

    assert result.status == ActionStatus.FAILED
    assert "超时前未完成一次识别" in result.error
    assert result.ocr_info is None
    assert result.region_screenshot is None


def test_ocr_wait_cancel_still_propagates():
    """用户取消不是超时：仍向上抛出，由任务层落 cancelled。"""
    platform = _WaitPlatform()
    cancel_event = threading.Event()
    action = _ocr_wait({"timeout": 2000}, deadline_in=5, cancel_event=cancel_event)
    threading.Timer(0.1, cancel_event.set).start()

    with pytest.raises(ActionCancelledError):
        OcrWaitAction().execute(platform, action)


def test_ocr_wait_natural_timeout_keeps_result_and_skips_extra_screenshot():
    """窗口自然耗尽的既有路径不变：返回"等待超时"，区域截图取最后一屏，不再多截一张。"""
    platform = _WaitPlatform()
    action = _ocr_wait({"timeout": 1000, "region": [0, 0, 4, 4]})

    result = OcrWaitAction().execute(platform, action)

    assert result.status == ActionStatus.FAILED
    assert result.error.endswith("（等待超时）")
    assert result.ocr_info == platform.ocr_info
    assert _decoded_size(result.region_screenshot) == (4, 4)
    assert platform.screenshots_taken == 1


def test_image_wait_deadline_returns_failure_with_diagnostics():
    platform = _WaitPlatform(failure_reason="template_not_matched")
    action = Action.from_dict(
        {"action_type": "image_wait", "image_base64": "AAAA", "timeout": 2000}
    )
    action.execution_control = ExecutionControl(deadline_monotonic=time.monotonic() + 0.3)

    result = ImageWaitAction().execute(platform, action)

    assert result.status == ActionStatus.FAILED
    assert result.error.endswith("（等待超时）")
    assert "未找到目标图片" in result.error
    assert result.error_type == "其他"
    assert result.diagnostic["message"] == result.error
    assert result.ocr_info == platform.ocr_info
