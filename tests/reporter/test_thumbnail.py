"""设备画面缩略图上报测试。

截图后先把整图压成长边 480px 的小图再上报；压缩和上传在后台线程，
任务线程只做一次节流判断，上报出任何问题都不影响任务。
"""

import base64
import io
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import httpx
import pytest
from PIL import Image

from worker.actions.base import capture_screen, take_last_screen
from worker.actions.image import ImageClickAction
from worker.config import WorkerConfig
from worker.discovery.host import HostDiscoverer
from worker.reporter import thumbnail as thumbnail_module
from worker.reporter.client import Reporter
from worker.reporter.thumbnail import (
    THUMBNAIL_MAX_BYTES,
    THUMBNAIL_MAX_EDGE,
    ThumbnailReporter,
    build_thumbnail,
    is_blank_image,
)
from worker.task import Action, ActionResult, ActionStatus, Task, TaskResult, TaskStatus
from worker.worker import Worker


def _image(width: int, height: int, fill: tuple[int, int, int] = (30, 120, 200)) -> Image.Image:
    return Image.new("RGB", (width, height), fill)


def _encode(image: Image.Image, fmt: str = "PNG") -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _jpeg_size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        return image.size


# ---------- build_thumbnail ----------


def test_build_thumbnail_downscales_to_max_edge() -> None:
    """横屏整图缩到长边 480，返回 JPEG 与缩略图尺寸。"""
    result = build_thumbnail(_encode(_image(1920, 1080)))

    assert result is not None
    data, width, height = result
    assert data.startswith(b"\xff\xd8\xff")
    assert (width, height) == (480, 270)
    assert _jpeg_size(data) == (480, 270)


def test_build_thumbnail_portrait_uses_long_edge() -> None:
    result = build_thumbnail(_encode(_image(1080, 2400)))

    assert result is not None
    assert result[1:] == (216, 480)
    assert _jpeg_size(result[0]) == (216, 480)


def test_build_thumbnail_does_not_upscale_small_image() -> None:
    result = build_thumbnail(_encode(_image(320, 180)))

    assert result is not None
    assert result[1:] == (320, 180)


def test_build_thumbnail_accepts_jpeg_palette_and_alpha() -> None:
    """各平台截图格式不一（PNG/JPEG/调色板/带透明通道），都能压成 JPEG。"""
    sources = (
        _encode(_image(640, 360).convert("RGBA")),
        _encode(_image(640, 360).convert("P")),
        _encode(_image(640, 360), fmt="JPEG"),
    )
    for data in sources:
        result = build_thumbnail(data)

        assert result is not None
        assert result[1:] == (480, 270)
        assert _jpeg_size(result[0]) == (480, 270)


def test_build_thumbnail_is_a_small_fraction_of_the_original() -> None:
    """缩略图只需要看清内容：噪点画面（最难压）也从 MB 级压到几十 KB。"""
    noise = Image.effect_noise((1280, 720), 60).convert("RGB")
    raw = _encode(noise)

    result = build_thumbnail(raw)

    assert result is not None
    assert len(result[0]) <= THUMBNAIL_MAX_BYTES
    assert len(result[0]) < len(raw) // 10


def test_build_thumbnail_skips_blank_frame() -> None:
    """锁屏、熄屏截到整帧全黑：不上报，免得盖掉之前有效的缩略图。"""
    assert build_thumbnail(_encode(_image(1920, 1080, (0, 0, 0)))) is None
    # 视频有限范围的黑是 16，压缩噪点也在这附近
    assert build_thumbnail(_encode(_image(1920, 1080, (16, 16, 16)))) is None


def test_build_thumbnail_keeps_dark_frame_with_content() -> None:
    """很暗但确实有内容的画面（底部一条任务栏）不算黑屏。"""
    image = _image(1920, 1080, (0, 0, 0))
    image.paste((32, 32, 32), (0, 1032, 1920, 1080))

    assert build_thumbnail(_encode(image)) is not None


def test_build_thumbnail_invalid_image_returns_none() -> None:
    assert build_thumbnail(b"not an image") is None
    assert build_thumbnail(b"") is None


def test_is_blank_image_requires_enough_lit_pixels() -> None:
    black = _image(1920, 1080, (0, 0, 0))
    assert is_blank_image(black)

    # 一条任务栏（约 4%）不算黑屏
    with_taskbar = black.copy()
    with_taskbar.paste((32, 32, 32), (0, 1032, 1920, 1080))
    assert not is_blank_image(with_taskbar)

    # 几个图标（约 0.56%）也不算
    with_icons = black.copy()
    for n in range(5):
        with_icons.paste((200, 200, 200), (600 + n * 80, 500, 648 + n * 80, 548))
    assert not is_blank_image(with_icons)

    # 孤零零一个亮点不算内容
    with_dot = black.copy()
    with_dot.putpixel((960, 540), (255, 255, 255))
    assert is_blank_image(with_dot)


def test_build_thumbnail_lowers_quality_to_fit_platform_limit(monkeypatch) -> None:
    noise = Image.effect_noise((960, 540), 60).convert("RGB")
    thumb = noise.copy()
    thumb.thumbnail((THUMBNAIL_MAX_EDGE, THUMBNAIL_MAX_EDGE))
    sizes = {}
    for quality in (72, 60):
        buffer = io.BytesIO()
        thumb.save(buffer, format="JPEG", quality=quality)
        sizes[quality] = buffer.getvalue()
    assert len(sizes[72]) > len(sizes[60])

    # 上限卡在 q=60 的大小：q=72 超限，降到 q=60 刚好压进去
    monkeypatch.setattr(thumbnail_module, "THUMBNAIL_MAX_BYTES", len(sizes[60]))
    result = build_thumbnail(_encode(noise))

    assert result is not None
    assert result[0] == sizes[60]

    # 怎么降都超限：宁可不传，也不传一张注定被平台拒绝的图
    monkeypatch.setattr(thumbnail_module, "THUMBNAIL_MAX_BYTES", 100)
    assert build_thumbnail(_encode(noise)) is None


# ---------- ThumbnailReporter ----------


class _Clock:
    """可拨动的 monotonic 时钟。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(thumbnail_module, "time", SimpleNamespace(monotonic=clock))
    return clock


def _run(reporter: ThumbnailReporter, device_type: str, device_sn: str | None, image_bytes: bytes) -> None:
    """安排一次上报并等后台线程结束；被节流直接判失败。"""
    thread = reporter.report_async(device_type, device_sn, "meeting_public", image_bytes)
    assert thread is not None
    thread.join(timeout=10)
    assert not thread.is_alive()


def test_report_async_compresses_and_uploads_in_background(clock) -> None:
    """传出去的是压缩后的小图而不是原图；上传在后台线程，调用立即返回。"""
    uploaded: dict = {}
    started = threading.Event()
    release = threading.Event()

    def report(**kwargs) -> bool:
        started.set()
        release.wait(timeout=10)  # 模拟慢请求
        uploaded.update(kwargs)
        return True

    reporter = ThumbnailReporter(report=report, ip_of=lambda: "10.0.0.8")
    raw = _encode(Image.effect_noise((1280, 720), 60).convert("RGB"))

    thread = reporter.report_async("android", "SN-1", "meeting_public", raw)

    assert thread is not None
    # 请求还卡着，调用方早就返回了：任务线程没有被上传阻塞
    assert started.wait(timeout=10)
    assert thread.is_alive()
    release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()

    assert uploaded["ip"] == "10.0.0.8"
    assert uploaded["device_type"] == "android"
    assert uploaded["device_sn"] == "SN-1"
    assert uploaded["namespace"] == "meeting_public"
    assert (uploaded["width"], uploaded["height"]) == (480, 270)
    assert _jpeg_size(uploaded["thumbnail"]) == (480, 270)
    assert len(uploaded["thumbnail"]) < len(raw) // 10


def test_report_async_throttles_same_device_for_two_hours(clock, monkeypatch) -> None:
    attempts: list[dict] = []
    reporter = ThumbnailReporter(
        report=lambda **kwargs: attempts.append(kwargs) or True, ip_of=lambda: "10.0.0.8"
    )
    raw = _encode(_image(640, 360))
    # 节流必须在 Worker 侧、压缩之前生效：被节流的截图连解码都不该发生
    decoded: list[bytes] = []
    real_build_thumbnail = thumbnail_module.build_thumbnail
    monkeypatch.setattr(
        thumbnail_module,
        "build_thumbnail",
        lambda data, **kwargs: decoded.append(data) or real_build_thumbnail(data, **kwargs),
    )

    _run(reporter, "android", "SN-1", raw)
    # 2 小时内同一设备再来截图：不压缩、不建线程、不上传
    for _ in range(3):
        assert reporter.report_async("android", "SN-1", "meeting_public", raw) is None
    clock.advance(7200 - 1)
    assert reporter.report_async("android", "SN-1", "meeting_public", raw) is None
    assert decoded == [raw]

    # 别的设备各算各的
    _run(reporter, "android", "SN-2", raw)

    clock.advance(1)
    _run(reporter, "android", "SN-1", raw)
    assert [item["device_sn"] for item in attempts] == ["SN-1", "SN-2", "SN-1"]
    assert len(decoded) == 3


def test_report_async_does_not_queue_same_device_while_uploading(clock) -> None:
    """上一张还在传，同一设备的下一张截图不重复排队。"""
    release = threading.Event()
    attempts: list[dict] = []

    def report(**kwargs) -> bool:
        attempts.append(kwargs)
        release.wait(timeout=10)
        return True

    reporter = ThumbnailReporter(report=report, ip_of=lambda: "10.0.0.8")
    raw = _encode(_image(640, 360))

    first = reporter.report_async("android", "SN-1", "meeting_public", raw)
    assert first is not None
    assert reporter.report_async("android", "SN-1", "meeting_public", raw) is None
    release.set()
    first.join(timeout=10)

    assert len(attempts) == 1


def test_report_async_retries_after_backoff_when_upload_fails(clock) -> None:
    attempts: list[dict] = []

    def report(**kwargs) -> bool:
        attempts.append(kwargs)
        return len(attempts) >= 2  # 第一次平台不可用，第二次恢复

    reporter = ThumbnailReporter(report=report, ip_of=lambda: "10.0.0.8")
    raw = _encode(_image(640, 360))

    _run(reporter, "windows", None, raw)
    # 失败不算「2 小时内报过」：短暂退避后，下一次截图会再试
    clock.advance(300 - 1)
    assert reporter.report_async("windows", None, "meeting_public", raw) is None
    clock.advance(1)
    _run(reporter, "windows", None, raw)
    assert len(attempts) == 2

    # 成功之后才进入 2 小时间隔
    clock.advance(7200 - 1)
    assert reporter.report_async("windows", None, "meeting_public", raw) is None


def test_report_async_blank_frame_does_not_count_as_reported(clock) -> None:
    attempts: list[dict] = []
    reporter = ThumbnailReporter(
        report=lambda **kwargs: attempts.append(kwargs) or True, ip_of=lambda: "10.0.0.8"
    )

    _run(reporter, "windows", None, _encode(_image(1920, 1080, (0, 0, 0))))
    assert attempts == []  # 锁屏黑屏：没上传

    # 也没被当成「报过了」：下一次有内容的截图照常上报
    _run(reporter, "windows", None, _encode(_image(1920, 1080)))
    assert len(attempts) == 1


def test_report_async_never_leaks_errors_to_task_thread(clock, monkeypatch) -> None:
    """上报器内部出任何问题都不能冒到任务线程、不能在线程里抛未处理异常。"""
    unhandled: list[BaseException] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: unhandled.append(args.exc_value))

    def report(**kwargs) -> bool:
        raise RuntimeError("platform down")

    def ip_of() -> str:
        raise RuntimeError("no network")

    reporter = ThumbnailReporter(report=report, ip_of=ip_of)
    thread = reporter.report_async("windows", None, "meeting_public", _encode(_image(640, 360)))

    assert thread is not None
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert unhandled == []


# ---------- Worker 挂点 ----------


def _make_worker(reporter: MagicMock | None, **config) -> Worker:
    """绕过 __init__ 构造最小 Worker，只注入缩略图上报相关依赖。"""
    worker = Worker.__new__(Worker)
    worker.config = WorkerConfig(**config)
    worker.thumbnail_reporter = reporter
    return worker


def _task(platform: str, device_id: str | None = None) -> Task:
    return Task(task_id="task-1", platform=platform, device_id=device_id, actions=[])


def test_worker_report_thumbnail_is_noop_without_reporter() -> None:
    """未配置平台地址（以及测试里 __new__ 直建的实例）：不上报、不报错。"""
    worker = Worker.__new__(Worker)

    worker._report_thumbnail(_task("windows"), b"png")

    assert worker.thumbnail_reporter is None


def test_worker_report_thumbnail_uses_registration_identity() -> None:
    """设备身份与注册接口一致：移动端 device_id 当 SN，宿主机平台没有 SN。"""
    reporter = MagicMock()
    reporter.report_async.return_value = None
    worker = _make_worker(
        reporter,
        namespace="meeting_public",
        namespace_overrides={"android": "meeting_app", "windows": "meeting_win"},
    )

    worker._report_thumbnail(_task("android", "SN-1"), b"shot")
    worker._report_thumbnail(_task("windows"), b"shot")
    worker._report_thumbnail(_task("harmony_pc", "PC-1"), b"shot")

    assert reporter.report_async.call_args_list == [
        call(device_type="android", device_sn="SN-1", namespace="meeting_app", image_bytes=b"shot"),
        call(device_type="windows", device_sn=None, namespace="meeting_win", image_bytes=b"shot"),
        call(device_type="harmony_pc", device_sn="PC-1", namespace="meeting_public", image_bytes=b"shot"),
    ]


def test_worker_report_thumbnail_skips_web_platform() -> None:
    """Web 截图不上报：桌面画面由 windows 平台报就够了，同一台宿主机不重复上传。"""
    reporter = MagicMock()
    worker = _make_worker(reporter, namespace="ns")

    worker._report_thumbnail(_task("web"), b"shot")

    reporter.report_async.assert_not_called()


def test_action_and_failure_screenshots_share_the_two_hour_throttle() -> None:
    """截图动作和失败截图共用同一个按设备的节流：2 小时内谁先到谁报，另一个丢弃。"""
    artifact_service = MagicMock()
    artifact_service.save_bytes.return_value.to_dict.return_value = {"id": "art-1"}
    reporter = ThumbnailReporter(report=lambda **kwargs: True, ip_of=lambda: "10.0.0.8")
    dispatched: list = []
    original_report_async = reporter.report_async

    def spy(**kwargs):
        thread = original_report_async(**kwargs)
        dispatched.append(thread)
        return thread

    reporter.report_async = spy
    worker = _make_worker(reporter, namespace="ns")
    worker.artifact_service = artifact_service
    manager = MagicMock()
    raw = _encode(_image(640, 360))
    manager.get_screenshot.return_value = raw
    task = _task("windows")

    worker._attach_action_artifacts(task, _screenshot_result(raw))
    error_screenshot, artifacts = worker._capture_error_screenshot(manager, task)

    # 原有行为不变：失败截图照常返回、照常落盘
    assert error_screenshot is not None
    assert artifacts == [{"id": "art-1"}]
    # 两个来源都触发了，但同一设备只安排了一次上传
    assert len(dispatched) == 2
    assert dispatched[0] is not None
    dispatched[0].join(timeout=10)
    assert dispatched[1] is None


def test_worker_report_thumbnail_skips_empty_and_swallows_errors() -> None:
    reporter = MagicMock()
    reporter.report_async.side_effect = RuntimeError("boom")
    worker = _make_worker(reporter, namespace="ns")

    worker._report_thumbnail(_task("windows"), b"shot")  # 上报器炸了也不能影响任务
    worker._report_thumbnail(_task("windows"), b"")

    assert reporter.report_async.call_count == 1


def _screenshot_result(raw: bytes) -> ActionResult:
    return ActionResult(
        number=0,
        action_type="screenshot",
        status=ActionStatus.SUCCESS,
        screenshot=base64.b64encode(raw).decode("ascii"),
    )


def test_action_screenshot_is_saved_and_reports_thumbnail() -> None:
    """截图动作：原有 artifact 落盘不变，另外安排一次缩略图上报。"""
    artifact_service = MagicMock()
    artifact_service.save_bytes.return_value.to_dict.return_value = {"id": "art-1"}
    reporter = MagicMock()
    reporter.report_async.return_value = None
    worker = _make_worker(reporter, namespace="ns")
    worker.artifact_service = artifact_service
    raw = _encode(_image(640, 360))
    result = _screenshot_result(raw)

    references = worker._attach_action_artifacts(_task("windows"), result)

    assert references == [{"id": "art-1"}]
    assert result.artifacts == [{"id": "art-1"}]
    artifact_service.save_bytes.assert_called_once()
    reporter.report_async.assert_called_once_with(
        device_type="windows", device_sn=None, namespace="ns", image_bytes=raw
    )


def test_action_screenshot_without_reporter_keeps_original_behavior() -> None:
    """未接入平台：截图动作的行为与以前完全一样。"""
    artifact_service = MagicMock()
    artifact_service.save_bytes.return_value.to_dict.return_value = {"id": "art-1"}
    worker = Worker.__new__(Worker)
    worker.artifact_service = artifact_service
    result = _screenshot_result(_encode(_image(640, 360)))

    references = worker._attach_action_artifacts(_task("windows"), result)

    assert references == [{"id": "art-1"}]
    assert result.artifacts == [{"id": "art-1"}]
    artifact_service.save_bytes.assert_called_once()


def test_action_screenshot_with_bad_base64_still_swallowed() -> None:
    """截图数据坏了：照旧只记日志，不上报。"""
    artifact_service = MagicMock()
    reporter = MagicMock()
    worker = _make_worker(reporter, namespace="ns")
    worker.artifact_service = artifact_service
    result = ActionResult(
        number=0, action_type="screenshot", status=ActionStatus.SUCCESS, screenshot="%%not-base64%%"
    )

    assert worker._attach_action_artifacts(_task("windows"), result) == []
    reporter.report_async.assert_not_called()


def test_error_screenshot_is_saved_and_reports_thumbnail() -> None:
    """失败截图同样给设备列表留一张画面；原有返回值不变。"""
    artifact_service = MagicMock()
    artifact_service.save_bytes.return_value.to_dict.return_value = {"id": "art-1"}
    reporter = MagicMock()
    reporter.report_async.return_value = None
    worker = _make_worker(reporter, namespace="ns")
    worker.artifact_service = artifact_service
    manager = MagicMock()
    raw = _encode(_image(640, 360))
    manager.get_screenshot.return_value = raw

    error_screenshot, artifacts = worker._capture_error_screenshot(manager, _task("android", "SN-1"))

    assert error_screenshot is not None
    assert artifacts == [{"id": "art-1"}]
    reporter.report_async.assert_called_once_with(
        device_type="android", device_sn="SN-1", namespace="ns", image_bytes=raw
    )


def test_error_screenshot_without_reporter_keeps_original_behavior() -> None:
    artifact_service = MagicMock()
    artifact_service.save_bytes.return_value.to_dict.return_value = {"id": "art-1"}
    worker = Worker.__new__(Worker)
    worker.artifact_service = artifact_service
    manager = MagicMock()
    manager.get_screenshot.return_value = _encode(_image(640, 360))

    error_screenshot, artifacts = worker._capture_error_screenshot(manager, _task("windows"))

    assert error_screenshot is not None
    assert artifacts == [{"id": "art-1"}]


# ---------- 识别类动作的内部截图 ----------


@pytest.fixture(autouse=True)
def _clear_last_screen():
    """每个用例前后都清掉「最近一屏」，不让上一个用例截的图漏到下一个。"""
    take_last_screen()
    yield
    take_last_screen()


class _RecognitionManager:
    """模拟识别类动作（OCR、图像匹配）：为找目标截一张整屏，动作结果里不带截图。"""

    def __init__(self, *frames: bytes, status: ActionStatus = ActionStatus.SUCCESS) -> None:
        self.context = SimpleNamespace()
        self.frames = iter(frames)
        self.status = status
        self.error_frame = b""

    def take_screenshot(self, context=None) -> bytes:
        return next(self.frames, b"")

    def get_screenshot(self, context) -> bytes:
        return self.error_frame

    def execute_action(self, context, action):
        capture_screen(self, context)
        return ActionResult(number=0, action_type=action.action_type, status=self.status, output="done")


class _PlainManager:
    """模拟纯坐标动作（点击、输入、等待）：不截图。"""

    def __init__(self) -> None:
        self.context = SimpleNamespace()

    def get_screenshot(self, context) -> bytes:
        return b""

    def execute_action(self, context, action):
        return ActionResult(number=0, action_type="click", status=ActionStatus.SUCCESS)


def _run_task(worker: Worker, manager, platform: str, device_id: str | None = None) -> TaskResult:
    task = Task.create(
        platform=platform,
        device_id=device_id,
        actions=[{"action_type": "ocr_click", "value": "设置"}],
    )
    return worker._execute_actions(manager, manager.context, task)


def test_recognition_action_reports_the_screen_it_took() -> None:
    """OCR、图像识别类动作为找目标截的整屏图也算操作截图：动作结果不带截图也照样上报。"""
    reporter = MagicMock()
    reporter.report_async.return_value = None
    worker = _make_worker(reporter, namespace="ns")
    raw = _encode(_image(1280, 800))

    result = _run_task(worker, _RecognitionManager(raw), platform="harmony_pc", device_id="PC-2")

    assert result.status == TaskStatus.SUCCESS
    reporter.report_async.assert_called_once_with(
        device_type="harmony_pc", device_sn="PC-2", namespace="ns", image_bytes=raw
    )


def test_task_without_any_screenshot_does_not_report() -> None:
    """纯坐标点击、输入、等待这类步骤不截图，也就不上报：没有新画面不值得传。"""
    reporter = MagicMock()
    worker = _make_worker(reporter, namespace="ns")

    result = _run_task(worker, _PlainManager(), platform="android", device_id="SN-1")

    assert result.status == TaskStatus.SUCCESS
    reporter.report_async.assert_not_called()


def test_last_screen_does_not_leak_into_the_next_task() -> None:
    reporter = MagicMock()
    worker = _make_worker(reporter, namespace="ns")

    _run_task(worker, _RecognitionManager(b"frame"), platform="android", device_id="SN-1")
    _run_task(worker, _PlainManager(), platform="android", device_id="SN-1")

    assert reporter.report_async.call_count == 1


def test_failed_task_reports_internal_screen_without_error_screenshot() -> None:
    """失败截图拿不到（平台返回空图）时，识别动作截的那张顶上，设备列表不至于没有画面。"""
    reporter = MagicMock()
    worker = _make_worker(reporter, namespace="ns")
    worker.artifact_service = MagicMock()
    raw = _encode(_image(1280, 800))

    result = _run_task(
        worker,
        _RecognitionManager(raw, status=ActionStatus.FAILED),
        platform="harmony_pc",
        device_id="PC-2",
    )

    assert result.status == TaskStatus.FAILED
    reporter.report_async.assert_called_once_with(
        device_type="harmony_pc", device_sn="PC-2", namespace="ns", image_bytes=raw
    )


def test_failure_screenshot_wins_over_internal_screen() -> None:
    """失败瞬间那张更接近问题现场：同一设备 2 小时内只报一次，先到的失败截图优先。"""
    uploaded: list = []
    reporter = ThumbnailReporter(report=lambda **kwargs: uploaded.append(kwargs) or True, ip_of=lambda: "10.0.0.8")
    dispatched: list = []
    original_report_async = reporter.report_async

    def spy(**kwargs):
        thread = original_report_async(**kwargs)
        dispatched.append(thread)
        return thread

    reporter.report_async = spy
    worker = _make_worker(reporter, namespace="ns")
    worker.artifact_service = MagicMock()
    manager = _RecognitionManager(b"internal", status=ActionStatus.FAILED)
    manager.error_frame = _encode(_image(1280, 800))

    result = _run_task(worker, manager, platform="harmony_pc", device_id="PC-2")

    assert result.status == TaskStatus.FAILED
    assert len(dispatched) == 2
    assert dispatched[1] is None
    dispatched[0].join(timeout=10)
    # 内部那张（b"internal"）根本解不出图：能传上去的只可能是失败截图
    assert [(item["device_sn"], item["width"], item["height"]) for item in uploaded] == [("PC-2", 480, 300)]


def test_image_click_records_the_screen_it_captured(monkeypatch) -> None:
    """真实执行器：图像匹配点击截的整屏图被记为最近一屏，动作结果与以前一样不带截图。"""
    raw = _encode(_image(640, 360))

    class _Platform:
        ocr_client = object()  # 只为通过「OCR 客户端可用」检查

        def take_screenshot(self, context=None) -> bytes:
            return raw

        def click(self, *args, **kwargs) -> None:
            pass

    monkeypatch.setattr(ImageClickAction, "_find_image_position", lambda *args, **kwargs: (10, 20))
    action = Action.from_dict({"action_type": "image_click", "image_base64": "x"})

    result = ImageClickAction().execute(_Platform(), action)

    assert result.status == ActionStatus.SUCCESS
    assert result.screenshot is None
    assert take_last_screen() == raw


def test_capture_and_take_last_screen() -> None:
    platform = SimpleNamespace(take_screenshot=MagicMock(return_value=b"frame"))

    assert take_last_screen() is None  # 没截过图
    assert capture_screen(platform) == b"frame"
    platform.take_screenshot.assert_called_once_with(None)
    assert take_last_screen() == b"frame"
    assert take_last_screen() is None  # 取走即清空


# ---------- Reporter.report_screenshot ----------


def _reporter_with_transport(handler) -> Reporter:
    reporter = Reporter(WorkerConfig(platform_api="http://platform:8000"))
    reporter._client.close()
    reporter._client = httpx.Client(transport=httpx.MockTransport(handler))
    return reporter


def test_reporter_report_screenshot_sends_compressed_data_url() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "success", "updated_at": "2026-12-20T11:02:33"})

    reporter = _reporter_with_transport(handler)
    thumbnail = b"\xff\xd8\xfffake-jpeg"

    ok = reporter.report_screenshot(
        ip="10.0.0.8",
        device_type="android",
        device_sn="SN-1",
        namespace="meeting_public",
        thumbnail=thumbnail,
        width=480,
        height=270,
    )
    reporter.close()

    assert ok is True
    [request] = requests
    assert str(request.url) == "http://platform:8000/api/core/env/screenshot/worker"
    assert json.loads(request.content) == {
        "ip": "10.0.0.8",
        "device_type": "android",
        "device_sn": "SN-1",
        "namespace": "meeting_public",
        "image": "data:image/jpeg;base64," + base64.b64encode(thumbnail).decode("ascii"),
        "width": 480,
        "height": 270,
    }


@pytest.mark.parametrize("status_code", [404, 413, 500])
def test_reporter_report_screenshot_http_error_returns_false(status_code: int) -> None:
    """设备未注册（404）、图超限（413）、平台异常：只返回 False，不抛。"""
    reporter = _reporter_with_transport(lambda request: httpx.Response(status_code, json={"detail": "x"}))

    ok = reporter.report_screenshot(
        ip="10.0.0.8", device_type="windows", device_sn=None, namespace="ns",
        thumbnail=b"\xff\xd8\xff", width=480, height=270,
    )
    reporter.close()

    assert ok is False


def test_reporter_report_screenshot_transport_error_returns_false() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    reporter = _reporter_with_transport(handler)

    ok = reporter.report_screenshot(
        ip="10.0.0.8", device_type="windows", device_sn=None, namespace="ns",
        thumbnail=b"\xff\xd8\xff", width=480, height=270,
    )
    reporter.close()

    assert ok is False


def test_init_reporter_wires_thumbnail_reporter(monkeypatch) -> None:
    """配置了平台地址才会创建缩略图上报器，IP 每次上报时按配置现取。"""
    get_preferred_ip = MagicMock(return_value="10.0.0.8")
    monkeypatch.setattr(HostDiscoverer, "get_preferred_ip", get_preferred_ip)
    worker = Worker.__new__(Worker)
    worker.config = WorkerConfig(platform_api="http://platform:8000", ip="10.0.0.8")

    worker._init_reporter()

    assert worker.thumbnail_reporter is not None
    assert worker.thumbnail_reporter._ip_of() == "10.0.0.8"
    get_preferred_ip.assert_called_once_with("10.0.0.8")

    worker_without_platform = Worker.__new__(Worker)
    worker_without_platform.config = WorkerConfig(platform_api="")
    worker_without_platform._init_reporter()

    assert worker_without_platform.thumbnail_reporter is None
