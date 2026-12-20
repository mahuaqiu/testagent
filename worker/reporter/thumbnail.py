"""设备画面缩略图上报。

执行机每次截图（截图动作、失败截图）后，把整图压成长边 480px 的 JPEG 上报给平台，
供设备列表「缩略图模式」展示。缩略图只是给人看个大概：原图尺寸的截图既超过平台的
200KB 上限，也没有必要原样上传。

上报是顺带的事，不能影响任务执行：
- 压缩和上传都在后台守护线程里做，任务线程只做一次节流判断
- 任何失败只记日志，不改任务结果
- 同一设备 2 小时内只上报一次（与平台侧的兜底节流一致）；锁屏、熄屏的黑屏帧不上报
"""

import io
import logging
import threading
import time
from collections.abc import Callable

from PIL import Image

logger = logging.getLogger(__name__)

# 缩略图长边像素。设备列表卡片里的图最长也就两三百像素，480 在高分屏上也够清楚
THUMBNAIL_MAX_EDGE = 480
THUMBNAIL_JPEG_QUALITY = 72
# 平台侧的接收上限，超过直接拒绝。480px 的 JPEG 正常一张 10~40KB，这里只作兜底
THUMBNAIL_MAX_BYTES = 200 * 1024
SKIP_LOG_INTERVAL = 5 * 60

# 同一设备两次上报的最小间隔（秒），与平台侧一致
MIN_REPORT_INTERVAL = 2 * 60 * 60
# 上传失败后的重试间隔：平台不可用时不要每张截图都去试
FAILURE_RETRY_INTERVAL = 5 * 60

# 像素亮度高于它才算"亮着"；亮着的像素占比低于它，整帧视为黑屏。
# 真正的黑屏几乎没有亮像素；留一点余量吸收压缩噪点，又低于一条任务栏、几个图标
# 这类"很暗但确实有内容"的画面。与平台远程页的判定保持一致。
BLANK_LUMA_THRESHOLD = 28
BLANK_MIN_LIT_RATIO = 0.002
# 判断黑屏前先缩到这个尺寸，开销与原图分辨率无关
BLANK_CHECK_SIZE = 160

_skip_log_lock = threading.Lock()
_last_skip_log: dict[tuple[str, str], float] = {}


def _log_skip_once(device: str, reason: str, message: str, level: int = logging.INFO) -> None:
    """同一设备、同一跳过原因五分钟只记一次，避免任务密集时刷屏。"""
    key = (device, reason)
    now = time.monotonic()
    with _skip_log_lock:
        last_logged = _last_skip_log.get(key)
        if last_logged is not None and now - last_logged < SKIP_LOG_INTERVAL:
            return
        _last_skip_log[key] = now
    logger.log(level, "%s device=%s", message, device)


def is_blank_image(image: Image.Image) -> bool:
    """整帧全黑（锁屏、熄屏）视为黑屏：没有信息量，不该盖掉之前有效的缩略图。"""
    small = image.convert("L")
    small.thumbnail((BLANK_CHECK_SIZE, BLANK_CHECK_SIZE))
    total = small.width * small.height
    if total == 0:
        return True
    histogram = small.histogram()
    lit = sum(histogram[BLANK_LUMA_THRESHOLD + 1:])
    return lit / total < BLANK_MIN_LIT_RATIO


def build_thumbnail(
    image_bytes: bytes, *, device: str = "unknown"
) -> tuple[bytes, int, int] | None:
    """
    整图 → (JPEG 缩略图, 宽, 高)。

    解不出图、黑屏帧返回 None；一路降质量仍超过平台上限的也返回 None
    （不传一张注定被拒的图）。
    """
    try:
        with Image.open(io.BytesIO(image_bytes)) as source:
            # JPEG 只支持 RGB/L/CMYK；截图可能是 PNG、调色板或带透明通道，统一转 RGB
            image = source.convert("RGB")
    except Exception as e:
        _log_skip_once(
            device,
            "decode",
            f"缩略图未上报：图片解码失败 error={e}",
            logging.WARNING,
        )
        return None

    if is_blank_image(image):
        _log_skip_once(device, "blank", "缩略图未上报：画面为黑屏（锁屏或熄屏）")
        return None

    image.thumbnail((THUMBNAIL_MAX_EDGE, THUMBNAIL_MAX_EDGE))
    for quality in (THUMBNAIL_JPEG_QUALITY, 60, 50, 40):
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality)
        data = buffer.getvalue()
        if len(data) <= THUMBNAIL_MAX_BYTES:
            return data, image.width, image.height

    _log_skip_once(
        device,
        "oversized",
        f"缩略图未上报：压缩后仍超过 {THUMBNAIL_MAX_BYTES} bytes",
        logging.WARNING,
    )
    return None


class ThumbnailReporter:
    """按设备节流，在后台线程里压缩并上报缩略图。"""

    def __init__(self, report: Callable[..., bool], ip_of: Callable[[], str]):
        """
        Args:
            report: 平台上报方法（Reporter.report_screenshot），返回平台是否收到
            ip_of: 取本机当前 IP。宿主机平台靠 IP 定位设备，每次上报时现取
        """
        self._report = report
        self._ip_of = ip_of
        self._lock = threading.Lock()
        # {(device_type, device_sn): 下次允许上报的 monotonic 时间}
        self._next_allowed: dict[tuple[str, str], float] = {}
        self._last_throttle_log: dict[tuple[str, str], float] = {}

    def report_async(
        self,
        device_type: str,
        device_sn: str | None,
        namespace: str,
        image_bytes: bytes,
    ) -> threading.Thread | None:
        """
        安排一次上报，立即返回后台线程；间隔内、或同设备的上一次还在上传，返回 None。

        本方法不抛异常：调用方在任务线程里，不能被上报影响。
        """
        try:
            key = (device_type, device_sn or "")
            with self._lock:
                now = time.monotonic()
                if now < self._next_allowed.get(key, 0.0):
                    last_logged = self._last_throttle_log.get(key)
                    if last_logged is None or now - last_logged >= MIN_REPORT_INTERVAL:
                        self._last_throttle_log[key] = now
                        logger.info(
                            "缩略图未上报：Worker 本地节流 "
                            f"device={device_type}/{device_sn or '-'} namespace={namespace}"
                        )
                    return None
                # 先占位：上传期间同一设备再来截图不重复排队，失败时再缩短
                self._next_allowed[key] = time.monotonic() + MIN_REPORT_INTERVAL
            thread = threading.Thread(
                target=self._upload,
                args=(key, device_type, device_sn, namespace, image_bytes),
                daemon=True,
                name=f"thumb-report-{device_type}",
            )
            thread.start()
            return thread
        except Exception as e:
            logger.warning(
                "缩略图上报线程启动失败："
                f"device={device_type}/{device_sn or '-'} namespace={namespace} error={e}"
            )
            return None

    def _upload(
        self,
        key: tuple[str, str],
        device_type: str,
        device_sn: str | None,
        namespace: str,
        image_bytes: bytes,
    ) -> None:
        """后台线程：压缩、上传。只记日志，不向上抛。"""
        device = f"{device_type}/{device_sn or '-'} namespace={namespace}"
        try:
            thumbnail = build_thumbnail(image_bytes, device=device)
            if thumbnail is None:
                # 黑屏或解不出图：不算上报过，下一次截图再试
                with self._lock:
                    self._next_allowed.pop(key, None)
                return
            data, width, height = thumbnail
            ip = self._ip_of()
            if self._report(
                ip=ip,
                device_type=device_type,
                device_sn=device_sn,
                namespace=namespace,
                thumbnail=data,
                width=width,
                height=height,
            ):
                return
        except Exception as e:
            logger.warning(f"缩略图上报准备失败 device={device} error={e}")
        with self._lock:
            self._next_allowed[key] = time.monotonic() + FAILURE_RETRY_INTERVAL
