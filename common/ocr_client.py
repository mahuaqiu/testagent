"""
OCR 服务 HTTP 客户端。

供各端测试框架调用，实现基于视觉感知的元素定位。

Usage:
    from common.ocr_client import OCRClient

    client = OCRClient(base_url="http://127.0.0.1:8081")

    # 文字识别
    texts = client.recognize(screenshot_bytes)
    for t in texts:
        print(f"{t.text} at ({t.center.x}, {t.center.y})")

    # 文字查找
    text_block = client.find_text(screenshot_bytes, "登录")
    if text_block:
        print(f"Found at ({text_block.center.x}, {text_block.center.y})")

    # 图像匹配
    matches = client.match_image(screenshot_bytes, template_bytes)
    for m in matches:
        print(f"Match at ({m.center.x}, {m.center.y})")
"""

import base64
import logging
import threading
import time
from dataclasses import dataclass

import httpx

from common.request_context import get_request_id
from common.utils import compress_image_to_jpeg

logger = logging.getLogger(__name__)


def _prepare_ocr_source(
    image_bytes: bytes,
    quality: int = 80,
    preserve_jpeg: bool = True,
) -> bytes:
    """准备 OCR 截图源，并按调用方指定策略处理已有 JPEG。"""
    # Windows sidecar 和鸿蒙 PC 截图均为质量 80 的 JPEG，直接透传可避免重复转码。
    # PNG、调色板 PNG 和带透明通道的截图仍交给统一转换函数处理。
    if preserve_jpeg and image_bytes.startswith(b"\xff\xd8\xff"):
        return image_bytes
    return compress_image_to_jpeg(image_bytes, quality=quality)


def _prepare_ocr_reference(image_bytes: bytes, quality: int = 80) -> bytes:
    """准备 OCR/图像匹配参考图。

    外部传入的模板图直接透传，不做 JPEG 质量压缩，避免重编码损失
    模板细节影响匹配精度；PNG/JPEG 等格式原样交给 OCR 服务解码。
    quality 参数仅为兼容旧签名保留，不再使用。
    """
    return image_bytes


@dataclass
class TextBlock:
    """识别到的文字块。"""

    text: str
    confidence: float
    bbox: list[list[int]]  # 四角坐标
    center_x: int
    center_y: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.center_x, self.center_y)


@dataclass
class MatchResult:
    """图像匹配结果。"""

    confidence: float
    x: int
    y: int
    width: int
    height: int
    center_x: int
    center_y: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.center_x, self.center_y)


class OCRClient:
    """
    OCR 服务 HTTP 客户端。

    封装 OCR 服务的 HTTP 调用，提供文字识别和图像匹配能力。

    Attributes:
        base_url: OCR 服务地址。
        timeout: 请求超时时间（毫秒）。
        retry: 重试次数。
    """

    def __init__(
        self,
        base_url: str,
        timeout: int = 30000,
        retry: int = 1,
        lang: str = "ch",
    ):
        """
        初始化 OCR 客户端。

        Args:
            base_url: OCR 服务地址。
            timeout: 请求超时时间（毫秒）。
            retry: 重试次数。
            lang: 默认语言。
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout / 1000  # 转换为秒
        self.retry = retry
        self.lang = lang
        self._client = httpx.Client(timeout=self.timeout, trust_env=False)
        # "最后一次调用结果"缓存按线程隔离：全局单例客户端被多个并发任务
        # 线程共享时，共享缓存会让 A 任务读到 B 任务的识别结果，导致
        # ocr_assert/ocr_exist 基于另一块屏幕做判定。
        self._tls = threading.local()

    @property
    def _last_response(self) -> dict:
        """最后一次调用响应（线程隔离）。"""
        return getattr(self._tls, "last_response", {})

    @_last_response.setter
    def _last_response(self, value: dict) -> None:
        self._tls.last_response = value

    @property
    def _last_ocr_results(self) -> list["TextBlock"]:
        """最后一次 OCR 识别结果（线程隔离）。"""
        return getattr(self._tls, "last_ocr_results", [])

    @_last_ocr_results.setter
    def _last_ocr_results(self, value: list["TextBlock"]) -> None:
        self._tls.last_ocr_results = value

    @property
    def _last_failure(self) -> dict | None:
        """最后一次调用失败/未命中的诊断（线程隔离）。"""
        return getattr(self._tls, "last_failure", None)

    @_last_failure.setter
    def _last_failure(self, value: dict | None) -> None:
        self._tls.last_failure = value

    def _record_failure(self, response: dict) -> dict:
        """记录一次失败/未命中的诊断信息，供动作层在返回值之外读取原因。"""
        self._last_failure = {
            "status": response.get("status"),
            "error": response.get("error"),
            "http_status": response.get("http_status"),
            "not_found_reason": response.get("not_found_reason"),
            "best_confidence": response.get("best_confidence"),
            "best_color_confidence": response.get("best_color_confidence"),
            "nearest_distance": response.get("nearest_distance"),
        }
        return self._last_failure

    def note_failure(self, reason: str, **extra) -> dict:
        """记录客户端内部判定出的未命中原因（如 index 超出实际匹配数）。

        这类情况 OCR 服务返回的是成功，_record_failure 不会被触发；
        写成同样的诊断结构，动作层照常经 get_last_failure 读取并生成报告文案。
        """
        self._last_failure = {"status": "success", "not_found_reason": reason, **extra}
        return self._last_failure

    def recognize(
        self,
        image_bytes: bytes,
        lang: str | None = None,
        filter_text: str | None = None,
        confidence_threshold: float = 0.0,
        image_quality: int = 80,
        preserve_jpeg: bool = True,
    ) -> list[TextBlock]:
        """
        识别图片中的所有文字。

        Args:
            image_bytes: 图像字节数据。
            lang: 语言代码，默认使用客户端配置。
            filter_text: 过滤关键词，只返回包含此文字的结果。
            confidence_threshold: 置信度阈值。

        Returns:
            list[TextBlock]: 识别到的文字块列表。
        """
        self._last_failure = None  # 每次调用重置，失败原因始终对应最近一次请求
        compressed = _prepare_ocr_source(image_bytes, image_quality, preserve_jpeg)
        image_base64 = base64.b64encode(compressed).decode("utf-8")

        response = self._post("/ocr/get_ocr_infos", {
            "image": image_base64,
            "lang": lang or self.lang,
            "filter_text": filter_text,
            "confidence_threshold": confidence_threshold,
        })

        if response.get("status") != "success":
            self._record_failure(response)
            logger.warning(f"OCR识别失败: status={response.get('status')}, error={response.get('error')}")
            return []

        texts = response.get("texts", [])
        results = [
            TextBlock(
                text=t["text"],
                confidence=t["confidence"],
                bbox=t["bbox"],
                center_x=t["center"]["x"],
                center_y=t["center"]["y"],
            )
            for t in texts
        ]

        # 打印识别结果
        if texts:
            logger.info(f"OCR识别结果: {texts}")
        else:
            logger.info("OCR识别完成，未识别到文字")

        # 缓存识别结果（新增）
        self._last_ocr_results = results

        return results

    def find_text(
        self,
        image_bytes: bytes,
        target_text: str,
        confidence_threshold: float = 0.0,
        image_quality: int = 80,
        preserve_jpeg: bool = True,
    ) -> TextBlock | None:
        """
        在图片中查找指定文字。

        OCR 服务端自动处理匹配策略：精确匹配 → 模糊匹配。
        正则匹配通过 "reg_" 前缀标识，如 "reg_雨[大中小]"。

        Args:
            image_bytes: 图像字节数据。
            target_text: 目标文字（以 reg_ 开头表示正则表达式）。
            confidence_threshold: 置信度阈值。

        Returns:
            TextBlock | None: 找到的文字块，未找到返回 None。
        """
        self._last_failure = None  # 每次调用重置，失败原因始终对应最近一次请求
        compressed = _prepare_ocr_source(image_bytes, image_quality, preserve_jpeg)
        image_base64 = base64.b64encode(compressed).decode("utf-8")

        response = self._post("/ocr/get_coord_by_text", {
            "image": image_base64,
            "filter_text": target_text,
            "confidence_threshold": confidence_threshold,
        })

        if response.get("status") != "success":
            self._record_failure(response)
            logger.warning(f"OCR查找文字失败: status={response.get('status')}, error={response.get('error')}")
            return None

        texts = response.get("texts", [])
        if not texts:
            self._record_failure(response)
            logger.info(f"OCR查找文字未找到: target=\"{target_text}\"")
            return None

        logger.info(f"OCR查找文字结果: {texts}")
        t = texts[0]
        return TextBlock(
            text=t["text"],
            confidence=t["confidence"],
            bbox=t["bbox"],
            center_x=t["center"]["x"],
            center_y=t["center"]["y"],
        )

    def find_all_texts(
        self,
        image_bytes: bytes,
        target_text: str,
        confidence_threshold: float = 0.0,
        image_quality: int = 80,
        preserve_jpeg: bool = True,
    ) -> list[TextBlock]:
        """
        在图片中查找所有匹配的文字。

        Args:
            image_bytes: 图像字节数据。
            target_text: 目标文字。
            confidence_threshold: 置信度阈值。

        Returns:
            list[TextBlock]: 匹配的文字块列表。
        """
        return self.recognize(
            image_bytes,
            filter_text=target_text,
            confidence_threshold=confidence_threshold,
            image_quality=image_quality,
            preserve_jpeg=preserve_jpeg,
        )

    def match_image(
        self,
        source_bytes: bytes,
        template_bytes: bytes,
        threshold: float = 0.9,
        method: str = "template",
        multi_target: bool = False,
        check_color: bool = True,
        source_image_quality: int = 80,
        preserve_source_jpeg: bool = True,
        reference_image_quality: int = 80,
    ) -> list[MatchResult]:
        """
        图像匹配。

        在源图像中查找模板图像的位置。

        Args:
            source_bytes: 源图像字节数据。
            template_bytes: 模板图像字节数据。
            threshold: 匹配阈值（0-1）。
            method: 匹配方法（template/feature）。
            multi_target: 是否多目标匹配。
            check_color: 是否执行颜色校验，False 时只用灰度相似度判定。

        Returns:
            list[MatchResult]: 匹配结果列表。
        """
        self._last_failure = None  # 每次调用重置，失败原因始终对应最近一次请求
        source_compressed = _prepare_ocr_source(
            source_bytes,
            source_image_quality,
            preserve_source_jpeg,
        )
        template_prepared = _prepare_ocr_reference(template_bytes, reference_image_quality)
        source_base64 = base64.b64encode(source_compressed).decode("utf-8")
        template_base64 = base64.b64encode(template_prepared).decode("utf-8")

        response = self._post("/image/match", {
            "source_image": source_base64,
            "template_image": template_base64,
            "confidence_threshold": threshold,
            "method": method,
            "multi_target": multi_target,
            "check_color": check_color,
        })

        if response.get("status") != "success":
            self._record_failure(response)
            logger.warning(f"图像匹配失败: status={response.get('status')}, error={response.get('error')}")
            return []

        matches = response.get("matches", [])
        results = [
            MatchResult(
                confidence=m["confidence"],
                x=m["bbox"]["x"],
                y=m["bbox"]["y"],
                width=m["bbox"]["width"],
                height=m["bbox"]["height"],
                center_x=m["center"]["x"],
                center_y=m["center"]["y"],
            )
            for m in matches
        ]

        # 打印匹配结果
        if matches:
            logger.info(f"图像匹配结果: {matches}")
        else:
            self._record_failure(response)
            logger.info(f"图像匹配未找到（阈值={threshold}）")

        return results

    def find_image(
        self,
        source_bytes: bytes,
        template_bytes: bytes,
        threshold: float = 0.9,
        method: str = "template",
        check_color: bool = True,
        source_image_quality: int = 80,
        preserve_source_jpeg: bool = True,
        reference_image_quality: int = 80,
    ) -> MatchResult | None:
        """
        在源图像中查找模板图像（返回第一个匹配）。

        Args:
            source_bytes: 源图像字节数据。
            template_bytes: 模板图像字节数据。
            threshold: 匹配阈值。
            method: 匹配方法。
            check_color: 是否执行颜色校验，False 时只用灰度相似度判定。

        Returns:
            MatchResult | None: 匹配结果，未找到返回 None。
        """
        matches = self.match_image(
            source_bytes,
            template_bytes,
            threshold,
            method,
            check_color=check_color,
            source_image_quality=source_image_quality,
            preserve_source_jpeg=preserve_source_jpeg,
            reference_image_quality=reference_image_quality,
        )
        return matches[0] if matches else None

    def match_near_text(
        self,
        image_bytes: bytes,
        target_image_bytes: bytes,
        filter_text: str,
        max_distance: int = 500,
        threshold: float = 0.9,
        method: str = "template",
        check_color: bool = True,
        source_image_quality: int = 80,
        preserve_source_jpeg: bool = True,
        reference_image_quality: int = 80,
    ) -> MatchResult | None:
        """
        查找文本附近最近的图片。

        在源图像中查找目标文字位置，然后查找距离文字最近的模板图像位置。

        Args:
            image_bytes: 源图像字节数据。
            target_image_bytes: 模板图像字节数据。
            filter_text: 目标文字（以 reg_ 开头表示正则表达式）。
            max_distance: 最大搜索距离（像素）。
            threshold: 匹配阈值。
            method: 匹配方法（template/feature）。
            check_color: 是否执行颜色校验，False 时只用灰度相似度判定。

        Returns:
            MatchResult | None: 匹配结果，未找到返回 None。
        """
        self._last_failure = None  # 每次调用重置，失败原因始终对应最近一次请求
        image_compressed = _prepare_ocr_source(
            image_bytes,
            source_image_quality,
            preserve_source_jpeg,
        )
        target_prepared = _prepare_ocr_reference(
            target_image_bytes,
            reference_image_quality,
        )
        image_base64 = base64.b64encode(image_compressed).decode("utf-8")
        target_image_base64 = base64.b64encode(target_prepared).decode("utf-8")

        response = self._post("/image/match_near_text", {
            "image": image_base64,
            "target_image": target_image_base64,
            "filter_text": filter_text,
            "max_distance": max_distance,
            "confidence_threshold": threshold,
            "method": method,
            "check_color": check_color,
        })

        if response.get("status") != "success":
            self._record_failure(response)
            logger.warning(f"文本附近图像匹配失败: status={response.get('status')}, error={response.get('error')}")
            return None

        match = response.get("match")
        if not match:
            self._record_failure(response)
            logger.info(f"文本附近图像匹配未找到: filter_text=\"{filter_text}\"")
            return None

        logger.info(f"文本附近图像匹配结果: {match}")
        return MatchResult(
            confidence=match["confidence"],
            x=match["bbox"]["x"],
            y=match["bbox"]["y"],
            width=match["bbox"]["width"],
            height=match["bbox"]["height"],
            center_x=match["center"]["x"],
            center_y=match["center"]["y"],
        )

    def health_check(self) -> bool:
        """
        检查服务健康状态。

        Returns:
            bool: 服务是否健康。
        """
        try:
            response = self._client.get(f"{self.base_url}/health")
            return response.status_code == 200
        except Exception:
            return False

    def _post(self, path: str, data: dict) -> dict:
        """
        发送 POST 请求（带重试）。

        Args:
            path: API 路径。
            data: 请求数据。

        Returns:
            dict: 响应数据。
        """
        last_error = None
        url = f"{self.base_url}{path}"

        # 添加 request-id header
        request_id = get_request_id()
        headers = {"X-Request-Id": request_id or ""}

        for attempt in range(self.retry + 1):
            try:
                logger.debug(f"OCR请求: {url}")
                response = self._client.post(url, json=data, headers=headers)
                response.raise_for_status()
                result = response.json()
                self._last_response = result  # 缓存响应
                logger.debug(f"OCR响应: status={result.get('status')}")
                return result
            except Exception as e:
                last_error = e
                logger.warning(f"OCR请求失败(尝试 {attempt + 1}/{self.retry + 1}): {url}, 错误: {e}")
                if attempt < self.retry:
                    time.sleep(0.5 * (attempt + 1))

        http_status = None
        response = getattr(last_error, "response", None)
        if response is not None:
            http_status = response.status_code
        logger.error(f"OCR请求最终失败: {url}, http_status={http_status}, 错误: {last_error}")
        error_result = {"status": "error", "error": str(last_error)}
        if http_status is not None:
            error_result["http_status"] = http_status
        self._last_response = error_result  # 缓存错误结果
        self._record_failure(error_result)
        return error_result

    def close(self):
        """关闭客户端连接。"""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def get_last_response(self) -> dict:
        """获取最后一次 OCR/Image 调用的原始响应。"""
        return self._last_response

    def get_last_failure(self) -> dict | None:
        """
        获取最后一次调用失败/未命中的诊断。

        Returns:
            dict | None: 失败/未命中时为 {"status", "error", "http_status",
            "not_found_reason", "best_confidence", "nearest_distance"}；成功为 None。
        """
        return self._last_failure

    def get_last_ocr_info(self) -> list:
        """
        获取最后一次 OCR/Image 调用的 ocr_info 字段。

        Returns:
            list: ocr_info 列表，失败或无数据时返回空列表
        """
        return self._last_response.get("ocr_info", [])

    def get_last_ocr_results(self) -> list[TextBlock]:
        """
        获取最后一次 OCR 识别的结果列表（recognize 方法的返回值）。

        Returns:
            list[TextBlock]: OCR 识别结果列表
        """
        return self._last_ocr_results

    def find_text_in_results(
        self,
        ocr_results: list[TextBlock],
        target_text: str,
        match_mode: str = "exact",
        index: int = 0
    ) -> tuple[int, int] | None:
        """
        在 OCR 结果列表中查找指定文字的位置（本地查找，不调用 OCR 服务）。

        匹配策略（与 OCR 服务端一致）：
        - 正则匹配：reg_ 前缀使用正则表达式
        - 精确匹配优先：target_text == text
        - 包含匹配降级：target_text in text

        Args:
            ocr_results: OCR 识别结果列表（TextBlock）
            target_text: 目标文字（以 reg_ 开头表示正则表达式）
            match_mode: 匹配模式
            index: 选择第几个匹配结果

        Returns:
            tuple[int, int] | None: 文字中心坐标
        """
        import re

        matches = []

        # 正则匹配（reg_ 前缀）
        if target_text.startswith("reg_"):
            pattern = target_text[4:]  # 去掉 reg_ 前缀
            for block in ocr_results:
                if re.search(pattern, block.text):
                    matches.append(block)
        else:
            # 精确匹配优先，然后降级为包含匹配
            # 分两轮匹配：先收集精确匹配，再收集包含匹配
            exact_matches = []
            fuzzy_matches = []

            for block in ocr_results:
                if block.text == target_text:
                    exact_matches.append(block)
                elif target_text in block.text:
                    fuzzy_matches.append(block)

            # 精确匹配有结果时使用精确匹配，否则降级为包含匹配
            matches = exact_matches if exact_matches else fuzzy_matches

        if index < len(matches):
            return matches[index].center
        return None
