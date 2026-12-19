"""图像匹配 check_color 开关透传测试：Action → 平台查找 → OCRClient 请求体。"""

import base64
import io
import json
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from common.ocr_client import MatchResult, OCRClient, TextBlock
from worker.actions.image import (
    ImageClickAction,
    ImageClickNearTextAction,
    ImageExistAction,
    OcrCheckSameRowImageAction,
)
from worker.actions.position import ImageGetPositionExecutor
from worker.config import PlatformConfig
from worker.platforms.base import PlatformManager
from worker.task import Action, ActionStatus

_TPL_B64 = base64.b64encode(b"template").decode("ascii")


def _jpeg_bytes() -> bytes:
    """真实 JPEG 字节，避免 _prepare_ocr_source 对非法图像重编码分支出错。"""
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 255, 255)).save(buf, format="JPEG")
    return buf.getvalue()


def _png_bytes() -> bytes:
    """真实 PNG 截图：same_row 类动作会用 PIL 打开截图并裁剪水平带。"""
    buf = io.BytesIO()
    Image.new("RGB", (400, 200), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


# ── Action 模型 ─────────────────────────────────────────


def test_action_check_color_defaults_to_on():
    assert Action.from_dict({"action_type": "image_exist"}).check_color is True


def test_action_check_color_can_be_turned_off():
    assert Action.from_dict({"action_type": "image_exist", "check_color": False}).check_color is False


def test_action_only_serializes_check_color_when_off():
    """默认 True 不进请求体，保持老 worker / 老服务兼容；关闭时才输出。"""
    assert "check_color" not in Action.from_dict({"action_type": "image_exist"}).to_dict()
    off = Action.from_dict({"action_type": "image_exist", "check_color": False}).to_dict()
    assert off["check_color"] is False


# ── OCRClient 请求体 ─────────────────────────────────────


def _capturing_client(bodies: list) -> OCRClient:
    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append((request.url.path, json.loads(request.content)))
        if request.url.path == "/image/match":
            return httpx.Response(200, json={"status": "success", "matches": []})
        return httpx.Response(200, json={"status": "success", "match": None})

    client = OCRClient(base_url="http://test", timeout=5000, retry=0)
    client._client = httpx.Client(transport=httpx.MockTransport(handler), timeout=5, trust_env=False)
    return client


@pytest.mark.parametrize("check_color", [True, False])
def test_match_image_sends_check_color(check_color):
    bodies = []
    client = _capturing_client(bodies)

    client.match_image(_jpeg_bytes(), b"tpl", threshold=0.9, check_color=check_color)

    path, payload = bodies[-1]
    assert path == "/image/match"
    assert payload["check_color"] is check_color


def test_match_image_check_color_defaults_to_true():
    bodies = []
    _capturing_client(bodies).match_image(_jpeg_bytes(), b"tpl")
    assert bodies[-1][1]["check_color"] is True


def test_find_image_forwards_check_color():
    bodies = []
    _capturing_client(bodies).find_image(_jpeg_bytes(), b"tpl", check_color=False)
    assert bodies[-1][1]["check_color"] is False


@pytest.mark.parametrize("check_color", [True, False])
def test_match_near_text_sends_check_color(check_color):
    bodies = []
    client = _capturing_client(bodies)

    client.match_near_text(_jpeg_bytes(), b"tpl", "密码", check_color=check_color)

    path, payload = bodies[-1]
    assert path == "/image/match_near_text"
    assert payload["check_color"] is check_color


# ── 平台查找层 ───────────────────────────────────────────


class _RecordingClient:
    """记录图像匹配调用参数并返回固定命中的假 OCR 客户端。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    @staticmethod
    def _hit(x: int) -> MatchResult:
        return MatchResult(confidence=0.95, x=x, y=20, width=30, height=40, center_x=x + 15, center_y=40)

    def find_image(self, *args, **kwargs):
        self.calls.append(("find_image", kwargs))
        return self._hit(10)

    def match_image(self, *args, **kwargs):
        self.calls.append(("match_image", kwargs))
        return [self._hit(10), self._hit(60)]

    def match_near_text(self, *args, **kwargs):
        self.calls.append(("match_near_text", kwargs))
        return self._hit(10)

    def get_last_ocr_info(self):
        return []

    def get_last_failure(self):
        return None

    def find_text(self, *args, **kwargs):
        return TextBlock(text="名称", confidence=0.99, bbox=[[0, 0], [40, 0], [40, 20], [0, 20]], center_x=20, center_y=100)


class _FakePlatform(PlatformManager):
    """只实现图像类 Action 测试需要的最小平台能力（图像查找走 PlatformManager 基类实现）。"""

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
        return _png_bytes()

    def take_screenshot(self, context=None) -> bytes:
        return _png_bytes()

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


class _RecordingPlatform(_FakePlatform):
    """覆载图像查找并记录参数，用于验证 Action 执行器是否透传开关。"""

    def __init__(self, ocr_client=None) -> None:
        super().__init__(ocr_client)
        self.find_calls: list[dict] = []
        self.find_all_calls: list[dict] = []
        self.clicks: list[tuple[int, int]] = []

    def click(self, x, y, duration=0, context=None) -> None:
        self.clicks.append((x, y))

    def _find_image_position(self, source_bytes, template_base64, threshold=0.9, index=0, check_color=True):
        self.find_calls.append({"threshold": threshold, "index": index, "check_color": check_color})
        return None

    def _find_all_image_positions(self, source_bytes, template_base64, threshold=0.9, check_color=True):
        self.find_all_calls.append({"threshold": threshold, "check_color": check_color})
        return []


def test_platform_find_image_position_forwards_check_color():
    client = _RecordingClient()
    platform = _FakePlatform(client)

    platform._find_image_position(b"src", _TPL_B64, 0.9, 0, check_color=False)
    assert client.calls[-1] == ("find_image", {"threshold": 0.9, "check_color": False})

    # index > 0 走多目标分支，开关同样要透传
    platform._find_image_position(b"src", _TPL_B64, 0.9, 1, check_color=False)
    assert client.calls[-1] == ("match_image", {"threshold": 0.9, "multi_target": True, "check_color": False})


def test_platform_find_helpers_default_to_color_check_on():
    client = _RecordingClient()
    platform = _FakePlatform(client)

    platform._find_image_position(b"src", _TPL_B64)
    platform._find_all_image_positions(b"src", _TPL_B64)

    assert [kwargs["check_color"] for _, kwargs in client.calls] == [True, True]


def test_platform_find_all_image_positions_forwards_check_color():
    client = _RecordingClient()
    _FakePlatform(client)._find_all_image_positions(b"src", _TPL_B64, 0.9, check_color=False)
    assert client.calls[-1] == ("match_image", {"threshold": 0.9, "multi_target": True, "check_color": False})


# ── Action 执行器 ─────────────────────────────────────────


@pytest.mark.parametrize("check_color", [True, False])
@pytest.mark.parametrize("executor, action_type, extra", [
    (ImageExistAction(), "image_exist", {}),
    # index=1 覆盖「取第 N 个匹配」分支
    (ImageExistAction(), "image_exist", {"index": 1}),
    (ImageClickAction(), "image_click", {}),
    (OcrCheckSameRowImageAction(), "ocr_check_same_row_image", {"anchor_text": "名称"}),
])
def test_image_actions_pass_check_color_to_platform(executor, action_type, extra, check_color):
    platform = _RecordingPlatform(_RecordingClient())
    data = {"action_type": action_type, "image_base64": _TPL_B64, **extra}
    if not check_color:
        data["check_color"] = False

    executor.execute(platform, Action.from_dict(data))

    assert platform.find_calls, "未触达平台图像查找"
    assert all(call["check_color"] is check_color for call in platform.find_calls)


def test_image_get_position_passes_check_color():
    platform = _RecordingPlatform(_RecordingClient())
    action = Action.from_dict({
        "action_type": "image_get_position", "image_base64": _TPL_B64, "check_color": False,
    })

    ImageGetPositionExecutor().execute(platform, action)

    assert platform.find_all_calls == [{"threshold": 0.9, "check_color": False}]


def test_image_get_position_without_ocr_client_fails():
    """图像匹配经由 OCR 服务：客户端缺失时按失败返回，不返回空列表被误报成"未找到目标图片"。"""
    platform = _RecordingPlatform()
    action = Action.from_dict({"action_type": "image_get_position", "image_base64": _TPL_B64})

    result = ImageGetPositionExecutor().execute(platform, action)

    assert result.status == ActionStatus.FAILED
    assert result.error == "OCR client not available"
    assert platform.find_all_calls == []


def test_image_click_near_text_passes_check_color():
    client = _RecordingClient()
    platform = _RecordingPlatform(client)
    action = Action.from_dict({
        "action_type": "image_click_near_text", "image_base64": _TPL_B64, "value": "密码",
        "check_color": False,
    })

    result = ImageClickNearTextAction().execute(platform, action)

    assert result.status.value == "success"
    assert client.calls[-1] == (
        "match_near_text",
        {"max_distance": 500, "threshold": 0.9, "check_color": False},
    )
    assert platform.clicks == [(25, 40)]
