"""find 类动作失败文案的统一构造。

ocr_*/image_* 动作失败时的 error/error_type 全部经过这里，
保证 worker 日志、ActionResult、测试报告三处文案同源。
error_type 词汇表（8 词，报告端按词配色，勿新增）：
文件缺失 / OCR服务错误 / OCR请求失败 / 文本未找到 / 相似度不足 / 颜色校验未通过 / 距离超限 / 其他
"""

from __future__ import annotations


def _index_suffix(index: int) -> str:
    return f" at index {index}" if index > 0 else ""


def format_find_failure(
    failure: dict | None,
    target: str,
    threshold: float | None = None,
    index: int = 0,
    kind: str = "text",
) -> tuple[str, str]:
    """把一次 find 失败的诊断信息转成 (可读消息, 失败类型)。

    Args:
        failure: OCRClient.get_last_failure() 的返回；None 表示拿不到诊断（旧服务/本地失败）。
        target: 目标描述（文本内容或模板图片路径）。
        threshold: 动作传入的匹配阈值（文本类无阈值，传 None）。
        index: 目标序号（>0 时追加到消息末尾）。
        kind: "text" 文本查找 / "image" 图像匹配，决定兜底文案。

    Returns:
        (error_message, error_type)
    """
    suffix = _index_suffix(index)
    # worker 侧图像动作拿不到模板文件名（只有 base64），target 允许为空串
    img_name = f'"{target}"' if target else ""
    text_name = f' "{target}"' if target else ""

    # 拿不到诊断：按目标类型给兜底文案
    if not failure:
        if kind == "image":
            return (f"未找到目标图片{img_name}{suffix}", "其他")
        return (f"未找到文本{text_name}{suffix}", "文本未找到")

    # 传输层 / 服务层错误
    if failure.get("status") == "error":
        if failure.get("http_status") is not None:
            return (
                f"OCR 请求失败: HTTP {failure['http_status']} - {failure.get('error')}{suffix}",
                "OCR请求失败",
            )
        return (f"OCR 服务错误: {failure.get('error')}{suffix}", "OCR服务错误")

    reason = failure.get("not_found_reason")
    best = failure.get("best_confidence")
    best_color = failure.get("best_color_confidence")

    if reason == "index_out_of_range":
        # 目标能找到，但数量不够 index 指定的第几个
        matched = failure.get("matched_count")
        if kind == "image":
            name = f"目标图片{img_name}"
            error_type = "其他"
        else:
            name = f"文本{text_name}"
            error_type = "文本未找到"
        if name.endswith('"'):
            name += " "
        if matched is None:
            return (f"未找到{name}的第 {index + 1} 个匹配", error_type)
        return (f"未找到{name}的第 {index + 1} 个匹配（屏幕上实际匹配到 {matched} 个）", error_type)

    if reason == "color_check_failed":
        details = []
        if best is not None:
            gray_text = f"灰度相似度 {best:.2f} 达标"
            if threshold is not None:
                gray_text += f"（阈值 {threshold:.2f}）"
            details.append(gray_text)
        if best_color is not None:
            color_text = f"颜色相似度 {best_color:.2f} 未达标"
            if threshold is not None:
                color_text += f"（阈值 {threshold:.2f}）"
            details.append(color_text)
        elif best is not None:
            details.append("颜色校验未通过")
        else:
            details.append("颜色校验未通过")
        return (f"未找到目标图片{img_name}：" + "；".join(details) + suffix, "颜色校验未通过")

    if reason == "distance_exceeded":
        distance = failure.get("nearest_distance")
        if distance is None:
            return (f"未找到{img_name}附近的图片：最近候选超出距离上限{suffix}", "距离超限")
        return (
            f"未找到{img_name}附近的图片：最近候选距离 {distance:.0f}px，超过上限{suffix}",
            "距离超限",
        )

    if reason == "no_text_recognized":
        return (f"屏幕上未识别到任何文字，未找到{text_name}{suffix}", "文本未找到")

    if reason == "text_not_found":
        return (f"未找到文本{text_name}{suffix}", "文本未找到")

    if reason == "template_not_matched":
        # 模板比源图大 / 文本附近模板未命中
        if kind == "image":
            return (f"未找到目标图片{img_name}（模板与屏幕内容不匹配）{suffix}", "其他")
        return (f"未找到目标图片{text_name}{suffix}", "相似度不足")

    # 未命中但无细分原因（旧版服务）：有数值时同时展示相似度和阈值
    if kind == "image":
        if best is not None and threshold is not None:
            return (
                f"未找到目标图片{img_name}：最高相似度 {best:.2f}，低于阈值 {threshold:.2f}{suffix}",
                "相似度不足",
            )
        return (f"未找到目标图片{img_name}{suffix}", "相似度不足")

    return (f"未找到文本{text_name}{suffix}", "文本未找到")


def build_find_diagnostic(
    failure: dict | None,
    target: str,
    threshold: float | None = None,
    index: int = 0,
    kind: str = "text",
) -> dict:
    """构造报告使用的失败原因和匹配分数。"""
    message, error_type = format_find_failure(
        failure, target, threshold=threshold, index=index, kind=kind
    )
    diagnostic = {"message": message, "error_type": error_type}
    if threshold is not None:
        diagnostic["threshold"] = threshold
    if failure:
        for key in (
            "not_found_reason",
            "best_confidence",
            "best_color_confidence",
            "nearest_distance",
            "matched_count",
        ):
            value = failure.get(key)
            if value is not None:
                diagnostic[key] = value
    return diagnostic


def build_text_not_found_diagnostic(
    failure: dict | None,
    target: str,
    ocr_info: list | None,
    index: int = 0,
) -> dict:
    """区分 OCR 服务故障、空识别和识别到文字但目标未出现。"""
    # 服务故障、以及 worker 自己判定的 index 超出匹配数，原因已经明确，不再按 ocr_info 重新推断
    if failure and (
        failure.get("status") == "error" or failure.get("not_found_reason") == "index_out_of_range"
    ):
        selected = failure
    else:
        selected = {
            "status": "success",
            "not_found_reason": "no_text_recognized" if not ocr_info else "text_not_found",
        }
    return build_find_diagnostic(selected, target, index=index, kind="text")
