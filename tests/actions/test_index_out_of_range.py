"""index 超出实际匹配数时的失败原因诊断测试。

`ocr_click(index=2)` 而屏幕上只匹配到 1 个时，OCR 服务返回成功，失败原因在 worker 侧判定；
报告里要说明"第 3 个匹配不存在，实际匹配到 1 个"，而不是笼统的"未找到文本"。
"""

import base64
import io
from types import SimpleNamespace

from PIL import Image

from common.ocr_client import MatchResult, OCRClient, TextBlock
from worker.actions.failure import build_find_diagnostic, format_find_failure
from worker.actions.ocr import OcrClickAction
from worker.config import PlatformConfig
from worker.platforms.base import PlatformManager
from worker.task import Action, ActionStatus

_TPL_B64 = base64.b64encode(b"template").decode("ascii")


def _hit(x: int) -> MatchResult:
    return MatchResult(confidence=0.95, x=x, y=20, width=30, height=40, center_x=x + 15, center_y=40)


def _block(text: str, x: int = 20) -> TextBlock:
    return TextBlock(text=text, confidence=0.99, bbox=[[0, 0], [40, 0], [40, 20], [0, 20]], center_x=x, center_y=100)


class _Platform(PlatformManager):
    """图像 / 文字查找走 PlatformManager 基类实现的最小平台。"""

    def __init__(self, ocr_client=None) -> None:
        super().__init__(PlatformConfig(), ocr_client=ocr_client)

    @property
    def platform(self) -> str:
        return "test"

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def is_available(self) -> bool:
        return True

    def create_context(self, device_id=None, options=None):
        return SimpleNamespace()

    def close_context(self, context, close_session=False) -> None:
        pass

    def execute_action(self, context, action):
        raise NotImplementedError

    def get_screenshot(self, context) -> bytes:
        return self.take_screenshot()

    def take_screenshot(self, context=None) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (400, 200), (255, 255, 255)).save(buf, format="PNG")
        return buf.getvalue()

    def click(self, x, y, duration=0, context=None) -> None:
        pass

    def double_click(self, x, y, context=None) -> None:
        pass

    def move(self, x, y, context=None) -> None:
        pass

    def input_text(self, text, context=None) -> None:
        pass

    def swipe(self, start_x, start_y, end_x, end_y, duration=500, steps=None, context=None) -> None:
        pass

    def press(self, key, context=None) -> None:
        pass


def _client(monkeypatch, text_hits: list, image_hits: list) -> OCRClient:
    """真实 OCRClient（note_failure 为被测逻辑），只替换发起 HTTP 请求的查找方法。"""
    client = OCRClient("http://127.0.0.1:9")
    client._last_failure = None

    def _find(result):
        # 与真实实现一致：每次调用先清空上一次的诊断
        client._last_failure = None
        return result

    monkeypatch.setattr(client, "find_text", lambda image, text, **kwargs: _find(text_hits[0] if text_hits else None))
    monkeypatch.setattr(client, "find_all_texts", lambda image, text, **kwargs: _find(list(text_hits)))
    monkeypatch.setattr(client, "find_image", lambda *args, **kwargs: _find(image_hits[0] if image_hits else None))
    monkeypatch.setattr(client, "match_image", lambda *args, **kwargs: _find(list(image_hits)))
    monkeypatch.setattr(client, "get_last_ocr_info", lambda: [{"text": b.text, "center": {"x": b.center_x, "y": b.center_y}} for b in text_hits])
    return client


# ── 文案 ─────────────────────────────────────────────────


def test_text_index_out_of_range_message():
    msg, err_type = format_find_failure(
        {"status": "success", "not_found_reason": "index_out_of_range", "matched_count": 1},
        target="静音", index=2, kind="text",
    )
    assert msg == '未找到文本 "静音" 的第 3 个匹配（屏幕上实际匹配到 1 个）'
    assert err_type == "文本未找到"


def test_image_index_out_of_range_message():
    msg, err_type = format_find_failure(
        {"status": "success", "not_found_reason": "index_out_of_range", "matched_count": 2},
        target="", index=2, kind="image",
    )
    assert msg == "未找到目标图片的第 3 个匹配（屏幕上实际匹配到 2 个）"
    assert err_type == "其他"


def test_index_out_of_range_without_count():
    msg, err_type = format_find_failure(
        {"status": "success", "not_found_reason": "index_out_of_range"},
        target="静音", index=1, kind="text",
    )
    assert msg == '未找到文本 "静音" 的第 2 个匹配'
    assert err_type == "文本未找到"


def test_diagnostic_carries_matched_count():
    diagnostic = build_find_diagnostic(
        {"status": "success", "not_found_reason": "index_out_of_range", "matched_count": 1},
        "静音", index=2, kind="text",
    )
    assert diagnostic["not_found_reason"] == "index_out_of_range"
    assert diagnostic["matched_count"] == 1


# ── 平台查找层 ───────────────────────────────────────────


def test_text_index_beyond_matches_records_reason(monkeypatch):
    platform = _Platform(_client(monkeypatch, text_hits=[_block("静音")], image_hits=[]))

    assert platform._find_text_position(b"src", "静音", index=1) is None
    assert platform.ocr_client.get_last_failure() == {
        "status": "success", "not_found_reason": "index_out_of_range", "matched_count": 1,
    }
    # 数量够时正常命中，不留诊断
    assert platform._find_text_position(b"src", "静音", index=0) == (20, 100)
    assert platform.ocr_client.get_last_failure() is None


def test_text_index_beyond_matches_without_any_hit_keeps_plain_not_found(monkeypatch):
    """文字本身就没匹配到时，仍是普通的"文本未找到"，不报成 index 超范围。"""
    platform = _Platform(_client(monkeypatch, text_hits=[], image_hits=[]))

    assert platform._find_text_position(b"src", "静音", index=2) is None
    assert platform.ocr_client.get_last_failure() is None


def test_image_index_beyond_matches_records_reason(monkeypatch):
    platform = _Platform(_client(monkeypatch, text_hits=[], image_hits=[_hit(10)]))

    assert platform._find_image_position(b"src", _TPL_B64, 0.9, index=1) is None
    assert platform.ocr_client.get_last_failure() == {
        "status": "success", "not_found_reason": "index_out_of_range", "matched_count": 1,
    }
    assert platform._find_image_position(b"src", _TPL_B64, 0.9, index=0) == (25, 40)


# ── Action 执行器 ─────────────────────────────────────────


def test_ocr_click_index_out_of_range_reports_actual_match_count(monkeypatch):
    platform = _Platform(_client(monkeypatch, text_hits=[_block("静音")], image_hits=[]))
    action = Action.from_dict({"action_type": "ocr_click", "value": "静音", "index": 2})

    result = OcrClickAction().execute(platform, action)

    assert result.status == ActionStatus.FAILED
    assert result.error == '未找到文本 "静音" 的第 3 个匹配（屏幕上实际匹配到 1 个）'
    assert result.error_type == "文本未找到"
    assert result.diagnostic["not_found_reason"] == "index_out_of_range"
    assert result.diagnostic["matched_count"] == 1
