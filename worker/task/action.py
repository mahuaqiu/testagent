"""
动作类型定义。

所有平台统一使用 OCR/图像识别定位，不依赖传统元素选择器。
"""

from dataclasses import dataclass
from enum import Enum
from typing import Any


class ActionType(Enum):
    """动作类型枚举。"""

    # OCR 文字操作
    OCR_CLICK = "ocr_click"           # 点击识别到的文字
    OCR_ASSERT = "ocr_assert"         # 断言文字存在
    OCR_WAIT = "ocr_wait"             # 等待文字出现
    OCR_INPUT = "ocr_input"           # 在文字附近输入
    OCR_GET_TEXT = "ocr_get_text"     # 获取文字区域内容
    OCR_MOVE = "ocr_move"             # 移动到识别到的文字位置
    OCR_EXIST = "ocr_exist"           # 检查文字是否存在

    # 图像匹配操作
    IMAGE_CLICK = "image_click"       # 点击匹配的图像
    IMAGE_ASSERT = "image_assert"     # 断言图像存在
    IMAGE_WAIT = "image_wait"         # 等待图像出现
    IMAGE_CLICK_NEAR_TEXT = "image_click_near_text"  # 点击文本附近最近的图像
    IMAGE_MOVE = "image_move"         # 移动到匹配的图像位置
    IMAGE_EXIST = "image_exist"       # 检查图像是否存在

    # 基础操作（坐标/按键）
    CLICK = "click"                   # 坐标点击 (x, y)
    RIGHT_CLICK = "right_click"       # 右键点击 (x, y)
    DOUBLE_CLICK = "double_click"     # 双击 (x, y)
    MOVE = "move"                     # 移动鼠标 (x, y)
    SWIPE = "swipe"                   # 滑动 (方向/坐标)
    INPUT = "input"                   # 输入文本
    PASTE = "paste"                   # 粘贴文本，坐标定位
    PRESS = "press"                   # 按键
    SCREENSHOT = "screenshot"         # 截图
    WAIT = "wait"                     # 固定等待

    # Web 专用
    NAVIGATE = "navigate"             # 跳转 URL

    # 应用操作
    START_APP = "start_app"          # 启动应用
    STOP_APP = "stop_app"            # 关闭应用
    ACTIVATE_WINDOW = "activate_window"  # 激活窗口


class MatchMode(Enum):
    """OCR 匹配模式。"""
    EXACT = "exact"           # 精确匹配
    FUZZY = "fuzzy"           # 模糊匹配
    CONTAINS = "contains"     # 包含匹配
    REGEX = "regex"           # 正则匹配


class SwipeDirection(Enum):
    """滑动方向。"""
    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"


@dataclass
class Action:
    """
    动作数据结构。

    所有操作基于 OCR/图像识别或坐标定位。
    """

    action_type: str                         # 动作类型
    value: str | list[str] | None = None    # 文字/URL/按键值（支持 OCR 批量校验和 press 按序执行）
    image_base64: str | None = None       # 图像模板 base64 编码
    offset: dict[str, int] | None = None  # 点击偏移 {"x": 10, "y": 5}
    threshold: float = 0.9                   # 图像匹配阈值
    timeout: int = 30000                     # 超时时间(ms)
    timeout_explicit: bool = False            # 请求是否显式传入 timeout
    match_mode: str = "exact"                # OCR 匹配模式
    screenshot: bool = False                 # 是否截图
    wait: int | None = None               # 等待时间(ms)

    # 执行层级（Web 平台专用）
    level: str = "browser"                   # "browser" 使用 Playwright，"system" 使用系统级操作（pyautogui）

    # 系统级截图参数（Web 平台专用，配合 level: system 使用）
    monitor: int = 1                         # 截取哪个显示器：1=第一个显示器，2=第二个显示器，默认 1

    # 扩展参数
    index: int | None = None              # 选择第几个匹配结果（默认0）
    time: int | None = None               # 等待时间（秒），用于 ocr_wait/wait
    text: str | None = None               # 粘贴内容，用于 ocr_paste

    # 坐标操作
    x: int | None = None                  # X 坐标
    y: int | None = None                  # Y 坐标
    end_x: int | None = None              # 终点 X 坐标（滑动）
    end_y: int | None = None              # 终点 Y 坐标（滑动）
    direction: str | None = None          # 滑动方向
    duration: int | None = None           # 滑动持续时间（毫秒）
    click_duration: int | None = None     # 点击持续时间（毫秒），用于长按
    steps: int | None = None              # 滑动步数，控制轨迹平滑度

    # 应用操作
    app_path: str | None = None           # 应用路径
    restart: bool = False                 # 是否强制重启（Windows 平台专用）
    bundle_id: str | None = None          # iOS Bundle ID
    package_name: str | None = None       # Android 包名
    permissions: Any | None = None         # Web 权限配置（如 ["camera","microphone"] 或 "false"）

    # 同行定位参数
    anchor_text: str | None = None        # 锚点文本（用于同行定位）
    anchor_index: int | None = None       # 锚点索引（第几个匹配）
    row_tolerance: int | list[int] | None = None  # 水平带范围：整数（上下对称）或 [top, bottom] 数组，默认25
    target_index: int | None = None       # 目标索引（同行第几个匹配）
    region: list[int] | None = None       # 操作区域 [x1, y1, x2, y2]
    match_by: str | None = None           # 定位方式："title" 或 "process"

    # 系统控制参数（分辨率/缩放/方向/音量/设备）
    width: int | None = None              # 分辨率宽度
    height: int | None = None             # 分辨率高度
    monitor_index: int | None = None      # 显示器索引（0=主显示器）
    device: str | None = None             # 设备名称/ID（音频设备）
    state: str | None = None              # 设备状态："enable" 或 "disabled"
    scale: int | None = None              # DPI 缩放百分比（set_dpi，如 100/125/150）
    degrees: int | None = None            # 显示方向角度（set_orientation：0/90/180/270）

    # 窗口激活/关闭参数
    name: str | None = None               # 进程 exe 名称（如 "chrome.exe"），用于 activate_window/close_window
    window_class: str | None = None       # 窗口类名（精确匹配），用于 close_window 与 title 组合定位

    # 断言参数
    negate: bool = False                  # 断言不存在（ocr_assert/image_assert 专用）

    # Web 代理参数（start_app 专用）
    # 格式："http://user:pass@proxy.example.com:8080" 或 "http://proxy.example.com:8080"
    # 默认 None 表示显式禁用代理（不走系统代理）
    proxy: str | None = None

    # Web Token 捕获参数（start_app 专用）：本次启动要监听的请求头名称列表，
    # 追加到 worker.yaml platforms.web.token_headers 配置之后（自动去重）
    token_headers: list[str] | None = None

    # 录屏参数（start_recording 专用）
    fps: int | None = None                    # 帧率（默认 10）
    audio: bool = False                       # 是否录制音频
    watermark: bool = True                    # 是否开启时间水印
    recording_timeout: int | None = None      # 录屏超时时间（毫秒，默认使用代码固定值）

    # 后台异步参数（cmd_exec 与长按动作）
    background: bool = False                  # 是否后台异步执行：cmd_exec 后台执行命令；
                                              # 长按动作（click_duration>0，press 须为单个非组合键）
                                              # 后台注入长按立即返回；其它动作传 true 校验失败

    # 运行时注入，不参与请求序列化；由 Worker 为当前动作设置截止时间。
    execution_control: Any = None

    # 扩展参数（用于自定义动作，如 pinch）
    params: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Action":
        """从字典创建动作。"""
        # 兼容处理：key 字段映射到 value（用于 press 动作）
        value = data.get("value")
        if value is None and data.get("key"):
            value = data.get("key")

        # 处理 swipe/drag 的 from/to 格式
        x = data.get("x")
        y = data.get("y")
        end_x = data.get("end_x")
        end_y = data.get("end_y")

        # 兼容 from: {x, y} / to: {x, y} 格式
        from_coord = data.get("from")
        to_coord = data.get("to")
        if from_coord:
            x = from_coord.get("x", x)
            y = from_coord.get("y", y)
        if to_coord:
            end_x = to_coord.get("x", end_x)
            end_y = to_coord.get("y", end_y)

        return cls(
            action_type=data.get("action_type", ""),
            value=value,
            image_base64=data.get("image_base64"),
            offset=data.get("offset"),
            threshold=data.get("threshold", 0.9),
            timeout=data.get("timeout", 30000),
            timeout_explicit="timeout" in data,
            match_mode=data.get("match_mode", "exact"),
            screenshot=data.get("screenshot", False),
            wait=data.get("wait"),
            level=data.get("level", "browser"),
            monitor=data.get("monitor", 1),
            x=x,
            y=y,
            end_x=end_x,
            end_y=end_y,
            direction=data.get("direction"),
            duration=data.get("duration"),
            click_duration=data.get("click_duration"),
            steps=data.get("steps"),
            app_path=data.get("app_path"),
            restart=data.get("restart", False),
            bundle_id=data.get("bundle_id"),
            package_name=data.get("package_name"),
            permissions=data.get("permissions"),
            index=data.get("index"),
            time=data.get("time"),
            text=data.get("text"),
            anchor_text=data.get("anchor_text"),
            anchor_index=data.get("anchor_index"),
            row_tolerance=data.get("row_tolerance"),
            target_index=data.get("target_index"),
            region=data.get("region"),
            match_by=data.get("match_by"),
            width=data.get("width"),
            height=data.get("height"),
            monitor_index=data.get("monitor_index"),
            device=data.get("device"),
            state=data.get("state"),
            scale=data.get("scale"),
            degrees=data.get("degrees"),
            name=data.get("name"),
            window_class=data.get("window_class") or data.get("class"),
            negate=data.get("negate", False),
            proxy=data.get("proxy"),
            token_headers=data.get("token_headers"),
            fps=data.get("fps"),
            audio=data.get("audio", False),
            watermark=data.get("watermark", True),
            recording_timeout=data.get("recording_timeout"),
            background=data.get("background", False),
            params=data.get("params"),
        )

    def to_dict(self) -> dict[str, Any]:
        """转换为字典。"""
        result = {"action_type": self.action_type}

        if self.value is not None:
            result["value"] = self.value
        if self.image_base64 is not None:
            result["image_base64"] = self.image_base64
        if self.offset is not None:
            result["offset"] = self.offset
        if self.threshold != 0.9:
            result["threshold"] = self.threshold
        if self.timeout != 30000:
            result["timeout"] = self.timeout
        if self.match_mode != "exact":
            result["match_mode"] = self.match_mode
        if self.screenshot:
            result["screenshot"] = self.screenshot
        if self.wait is not None:
            result["wait"] = self.wait
        if self.level != "browser":
            result["level"] = self.level
        if self.monitor != 1:
            result["monitor"] = self.monitor
        if self.x is not None:
            result["x"] = self.x
        if self.y is not None:
            result["y"] = self.y
        if self.end_x is not None:
            result["end_x"] = self.end_x
        if self.end_y is not None:
            result["end_y"] = self.end_y
        if self.direction is not None:
            result["direction"] = self.direction
        if self.duration is not None:
            result["duration"] = self.duration
        if self.click_duration is not None:
            result["click_duration"] = self.click_duration
        if self.steps is not None:
            result["steps"] = self.steps
        if self.app_path is not None:
            result["app_path"] = self.app_path
        if self.restart:
            result["restart"] = self.restart
        if self.bundle_id is not None:
            result["bundle_id"] = self.bundle_id
        if self.package_name is not None:
            result["package_name"] = self.package_name
        if self.index is not None:
            result["index"] = self.index
        if self.time is not None:
            result["time"] = self.time
        if self.text is not None:
            result["text"] = self.text
        if self.anchor_text is not None:
            result["anchor_text"] = self.anchor_text
        if self.anchor_index is not None:
            result["anchor_index"] = self.anchor_index
        if self.row_tolerance is not None:
            result["row_tolerance"] = self.row_tolerance
        if self.target_index is not None:
            result["target_index"] = self.target_index
        if self.region is not None:
            result["region"] = self.region
        if self.match_by is not None:
            result["match_by"] = self.match_by
        if self.width is not None:
            result["width"] = self.width
        if self.height is not None:
            result["height"] = self.height
        if self.monitor_index is not None:
            result["monitor_index"] = self.monitor_index
        if self.device is not None:
            result["device"] = self.device
        if self.state is not None:
            result["state"] = self.state
        if self.scale is not None:
            result["scale"] = self.scale
        if self.degrees is not None:
            result["degrees"] = self.degrees
        if self.name is not None:
            result["name"] = self.name
        if self.window_class is not None:
            result["window_class"] = self.window_class
        if self.negate:
            result["negate"] = self.negate
        if self.proxy is not None:
            result["proxy"] = self.proxy
        if self.token_headers is not None:
            result["token_headers"] = self.token_headers
        if self.fps is not None:
            result["fps"] = self.fps
        if self.audio:
            result["audio"] = self.audio
        if not self.watermark:  # 默认 True，只有 False 时才输出
            result["watermark"] = self.watermark
        if self.recording_timeout is not None:
            result["recording_timeout"] = self.recording_timeout
        if self.background:
            result["background"] = self.background
        if self.params is not None:
            result["params"] = self.params

        return result
