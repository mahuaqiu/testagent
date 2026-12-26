# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概述

多端自动化测试执行基建，作为 Worker 提供 HTTP API 供外部平台调度执行自动化测试任务。

**核心设计原则**：所有平台统一使用 OCR 和图像识别定位元素，不依赖传统元素选择器（如 XPath、CSS Selector）。

## 常用命令

```bash
# 安装依赖
pip install -e "."
playwright install chromium

# 启动 Worker
python -m worker.main

# 代码检查
ruff check .
black .

# 运行测试
pytest

# 打包（Windows）
powershell scripts/build_windows.ps1

# 打包（Mac）
./scripts/build_mac.sh
```

## 核心架构

### 执行流程

1. **Worker** (`worker/worker.py`) - 主服务，管理设备发现、平台管理器初始化、任务调度
2. **Server** (`worker/server.py`) - FastAPI HTTP 服务，接收任务请求
3. **DeviceMonitor** (`worker/device_monitor.py`) - 独立设备监控模块，管理设备服务状态
4. **PlatformManager** (`worker/platforms/base.py`) - 平台抽象基类，定义统一接口
5. **OCRClient** (`common/ocr_client.py`) - OCR 服务客户端，被所有平台共享

### 平台管理器模式

每个平台（Web/Android/iOS/Windows/Mac）实现 `PlatformManager` 基类：

```
PlatformManager (抽象基类)
├── start() / stop() - 生命周期管理
├── create_context() / close_context() - 执行上下文管理
├── execute_action() - 执行动作（核心方法）
├── get_screenshot() - 获取截图
├── ensure_device_service() - 确保设备服务可用（移动端）
├── mark_device_faulty() - 标记设备异常（移动端）
├── get_online_devices() - 获取在线设备列表（移动端）
└── BASE_SUPPORTED_ACTIONS - 通用动作集（ocr_click, image_click 等）
```

**新增平台**：继承 `PlatformManager`，实现抽象方法，在 `worker.py` 的 `_init_platform_managers()` 中注册。

### 并发控制

- **Windows/Mac/Web**：全局单任务锁
- **Android/iOS 设备**：按设备 ID 独立锁，同设备排队

### 配置管理

可调整的 Worker 配置从 `config/worker.yaml` 加载，包括：
- OCR 服务地址和平台 API 地址
- 设备发现开关
- 平台特定参数（browser_type、wda_base_port 等）
- 解锁密码（`unlock.password`）
- 命名空间归属：`namespace` 是默认命名空间，`namespace_overrides` 可把某个平台（`android`）或单台设备（`android/序列号`）注册到其它命名空间，解析优先级为设备级 → 平台级 → 默认。可在托盘设置窗口的「命名空间归属」中配置，留空表示沿用上一级。平台下发配置时 `namespace` 随平台更新，`namespace_overrides` 只在平台也下发了该字段时才被替换。

文件管理、录屏、任务清理、升级超时以及日志文件和轮转参数由 `worker/constants.py` 统一维护，不再放入 YAML 或平台下发配置。日志级别由设置界面修改，单独保存在本机 `config/.log_level`；WebSocket 推流参数也由该代码文件维护。日志统一写入运行根目录 `logs/`（与 `data` 平级，不参与 data 的清理；`worker.log` 轮转、GUI 早期错误 `startup_error.log`），HDC server 日志与锁文件通过注入 TMP/TEMP 收拢到 `logs/hdc/`；托盘「日志」菜单直接打开该目录。

设备检测间隔、服务重试参数、动作间隔、iOS 工具路径和 Web 浏览器固定运行参数由代码默认值管理，不放入 YAML 或平台下发配置。

鸿蒙 HDC、HOScrcpy JAR 和 Bridge 类目录由程序从安装/项目根目录自动定位，不放在 YAML 中。`harmony_official.java_path` 仅供开发环境指定 Java；打包安装后固定使用 `tools/jre/bin/java.exe`，不会读取开发配置中的路径。设备上的鸿蒙投屏 agent（`/data/local/tmp/agent.so`）由 HOScrcpy SDK 在 Java 官方连接引导时自动安装/更新，JPEG 帧流（`harmony_capture.py`）不推送、直接使用设备上已有版本；仓库不再携带 agent SO 文件。

## 平台支持策略

| 宿主机 | 支持平台 | 移动设备 |
|--------|----------|----------|
| Windows | Web + Windows + Android + iOS | 连接在本机 |
| macOS | Mac | 不支持 |

## HTTP API 接口

| 接口 | 方法 | 说明 |
|------|------|------|
| `/worker_devices` | GET | Worker 状态和设备信息 |
| `/task/execute` | POST | 同步执行任务（不返回 task_id） |
| `/task/execute_async` | POST | 异步执行任务（返回 task_id） |
| `/task/{task_id}` | GET | 查询任务结果（一次性，查询后销毁） |
| `/task/{task_id}` | DELETE | 取消任务 |
| `/devices/refresh` | POST | 刷新设备列表 |

### 任务请求参数

| 参数 | 类型 | 说明 |
|------|------|------|
| `platform` | string | 目标平台：web/android/ios/windows/mac |
| `actions` | array | 动作列表 |
| `device_id` | string | 设备 ID（移动端必填） |
| `window` | object | 窗口定位参数（Windows 平台，可选） |

**window 参数**：`{"title": "窗口标题"}` 或 `{"class": "窗口类名"}`，用于窗口级截图，减少桌面干扰。

## 动作类型

所有动作基于 OCR/图像识别或坐标定位。核心动作：
- **OCR 动作**：`ocr_click`, `ocr_input`, `ocr_wait`, `ocr_assert`, `ocr_get_text`, `ocr_move`, `ocr_exist`
- **图像动作**：`image_click`, `image_wait`, `image_assert`, `image_click_near_text`, `image_move`, `image_exist`
- **坐标动作**：`click`, `right_click`, `move`, `swipe`, `drag`, `scroll`, `input`, `paste`, `press`
- **其他**：`screenshot`, `wait`, `start_app`, `stop_app`
- **Web 特有**：`navigate`, `new_page`, `switched_page`, `close_page`
- **命令执行**：`cmd_exec` - 执行宿主机命令，支持 `@tools/脚本名` 占位符
- **移动端特有**：`unlock_screen` - 解锁屏幕（iOS/Android 专用）
- **窗口激活**：`activate_window` - 激活窗口（Windows/Mac/Web 专用）
- **窗口关闭**：`close_window` - 关闭窗口/弹窗（Windows/Web 专用，WM_CLOSE）
- **Windows 系统控制**：`set_resolution`, `set_dpi`, `set_orientation`, `set_volume`, `audio_device` - 分辨率、缩放、显示方向、音量、音频设备控制（Windows 专用）；不设 restore 动作，恢复缩放/方向由上层用 `set_dpi` value=100、`set_orientation` value=0

**OCR 统一匹配策略**：精确匹配 → 模糊匹配，`reg_` 前缀使用正则匹配。

**region 操作区域**：所有 OCR/Image 动作支持 `region` 参数 `[x1, y1, x2, y2]`，限制操作在屏幕指定矩形区域内执行。适用于多画面会场场景，只关注屏幕某一部分的变化。

### 动作参数

| 参数 | 说明 | 适用动作 |
|------|------|----------|
| `value` | 文字/URL/按键值/页面索引，`reg_` 前缀表示正则匹配 | 所有 OCR 动作、press、navigate、switched_page、cmd_exec |
| `value` | 命令字符串，`@tools/脚本名` 自动替换为完整脚本路径 | cmd_exec |
| `proxy` | 代理配置字符串（Web 平台 start_app 专用），格式 `"http://user:pass@proxy.example.com:8080"`，默认禁用代理不走系统代理 | start_app |
| `x`, `y` | 目标坐标（或拖拽起点） | click, right_click, move, swipe, drag, scroll, input, paste |
| `image_base64` | 图像模板 base64 编码 | image_* 动作 |
| `index` | 选择第几个匹配结果（默认 0） | ocr_click, ocr_input, ocr_move, ocr_exist, image_click, image_wait, image_assert, image_move, image_exist |
| `offset` | 点击偏移 `{"x": 10, "y": 5}` | 所有点击类动作、move 类动作 |
| `threshold` | 图像匹配阈值（默认 0.9） | image_* 动作 |
| `check_color` | 图像匹配是否做颜色校验（默认 `true`）：`false` 时只用灰度相似度判定，灰度达到 `threshold` 即命中；用于形状固定但颜色随状态/主题变化的模板。灰度阈值 `threshold` 不受影响 | image_* 动作 |
| `timeout` | 超时时间（默认 30000ms） | wait 类动作 |
| `end_x`, `end_y` | 拖拽终点坐标 | swipe, drag |
| `value`（scroll） | 滚动齿格数（默认 3，最小 1）：正数向下滚、负数向上滚；Windows 1 齿=120 wheel delta，鸿蒙 PC 1 齿=一条 uinput 注入，Web browser 层 1 齿约 120px | scroll |
| `region` | 操作区域 `[x1, y1, x2, y2]`，限制 OCR/图像识别在指定矩形区域内执行 | 所有 ocr_* 和 image_* 动作 |
| `level` | 执行层级：`browser`（Playwright）或 `system`（pyautogui），仅 Web 平台支持 | 所有动作 |

### swipe / drag 动作说明

`swipe` 和 `drag` 功能相同，都是从起点拖拽到终点（按下 → 移动 → 松开）。`drag` 是更语义化的命名，适合桌面端拖拽元素场景。

```json
{
  "action_type": "drag",
  "x": 100,
  "y": 200,
  "end_x": 400,
  "end_y": 600
}
```

### paste 动作说明

`paste` 向当前聚焦的输入框输入文本，不点击坐标（需先通过点击让输入框获得焦点）。各平台实现方式不同：

- **Windows**：中英文统一走剪贴板粘贴（`pyperclip.copy` + Ctrl+V）。不要对字母数字改回 `pyautogui.write` 按键注入：中文输入法开启时按键会被当成拼音截获，英文内容输不进输入框
- **Android**：使用 `platform.input_text()` 直接输入文本
- **Web**：使用剪贴板粘贴（Ctrl+V），适合需要粘贴大量文本或特殊字符的场景

仅 Windows、Web、Android 支持 `paste`，其它平台请求在校验层被拒绝。

```json
{
  "action_type": "paste",
  "text": "这是粘贴的内容"
}
```

### level 执行层级（Web 平台专用）

用于处理浏览器原生对话框等场景，Playwright 无法截取/操作浏览器外部的原生 UI。

| 值 | 说明 | 适用场景 |
|----|------|----------|
| `browser` | 使用 Playwright 操作浏览器内部内容（默认） | 正常 Web 页面操作 |
| `system` | 使用系统级操作（Rust sidecar 截屏 + pyautogui 点击） | 原生对话框、文件选择器、权限弹窗 |

**使用示例**：
```json
// 点击原生共享对话框中的"屏幕 1"
{"action_type": "ocr_click", "value": "屏幕 1", "level": "system"}

// 系统级截图（截取第一个显示器）
{"action_type": "screenshot", "value": "native", "level": "system"}
```

### monitor 显示器选择（配合 level: system）

指定系统级截图截取哪个显示器：

| 值 | 说明 |
|----|------|
| `1` | 第一个显示器（默认） |
| `2` | 第二个显示器 |

**使用示例**：
```json
// 截取第二个显示器上的原生对话框
{"action_type": "ocr_click", "value": "确认", "level": "system", "monitor": 2}
```

**依赖**：`level: system` 需要 `pyautogui` 库和 Rust sidecar（`windows-screen-sidecar.exe`，整合了硬编录制功能）。

### image_click_near_text 说明

点击文本附近最近的图片。用于场景如：点击"密码"文字附近的输入框图标。

```json
{
  "action_type": "image_click_near_text",
  "image_base64": "<base64_encoded_image>",
  "value": "密码",
  "end_x": 500,
  "threshold": 0.9
}
```
}

### unlock_screen 解锁屏幕（iOS/Android 专用）

检测设备锁屏状态并自动解锁。支持两种场景：
- **无密码设备**：唤醒屏幕 + 滑动解锁（不传密码参数）
- **有密码设备**：唤醒屏幕 + 滑动 + 输入密码（传密码参数）

**使用示例**：
```json
// 无密码设备解锁
{
  "action_type": "unlock_screen"
}

// 有密码设备解锁
{
  "action_type": "unlock_screen",
  "value": "123456"
}
```

**执行流程**：
1. 检测锁屏状态（iOS: `/wda/locked`；Android: `dumpsys window policy` 的 KeyguardServiceDelegate `showing`，查询/解析失败回退 `device.info['screenOn']`。不能只看 `screenOn`：亮屏停在锁屏/密码界面时它也是 `True`）
2. 唤醒屏幕（如熄屏）
3. 触发解锁界面（根据机型配置选择方式）
4. 如果有密码：输入密码（固定坐标点击，带间隔）
5. 验证解锁成功

**iOS 解锁方式**（按固定分辨率映射）：
- `home_key`：唤醒后按 HOME 键出现密码界面（iPhone 8/SE 等 Touch ID 机型）
- `swipe_up`：向上滑动出现密码界面（iPhone X/11/14 等 Face ID 机型）

**配置项**（`config/worker.yaml`）：
- `unlock.password`: 解锁密码

点击间隔、解锁方式及各分辨率的键盘坐标统一维护在 `worker/constants.py`。

### activate_window 激活窗口（Windows/Mac/Web 专用）

将指定窗口带到前台并获取焦点。支持按标题或窗口类名定位。

**参数**：
| 参数 | 说明 |
|------|------|
| `value` | 窗口标题或窗口类名（支持包含匹配） |
| `match_by` | 定位方式，默认 "title"，可选 "class" |
| `name` | 进程 exe 名称过滤（可选），如 "chrome.exe"，用于区分同名窗口类但不同进程 |

**使用示例**：
```json
// 按标题激活窗口
{"action_type": "activate_window", "value": "计算器"}

// 按窗口类名激活 Chrome 浏览器
{"action_type": "activate_window", "value": "Chrome_WidgetWin_1", "match_by": "class"}

// 按窗口类名激活，限制只找 chrome.exe 进程的窗口（避免误激活 Edge）
{"action_type": "activate_window", "value": "Chrome_WidgetWin_1", "match_by": "class", "name": "chrome.exe"}
```

**平台支持**：
| 平台 | title 模式 | class 模式 |
|------|------------|------------|
| Windows | 支持（包含匹配） | 支持（窗口类名匹配） |
| Web | 支持（包含匹配） | 支持（窗口类名匹配） |
| Mac | 不支持 | 支持（应用名激活） |

**常见窗口类名**：
- Chrome: `Chrome_WidgetWin_1`
- Edge: `Chrome_WidgetWin_1`（Edge 也使用 Chromium）
- 记事本: `Notepad`
- 计算器: `Windows.UI.Core.CoreWindow`

### close_window 关闭窗口（Windows/Web 专用）

通过 `PostMessage(WM_CLOSE)` 一次关闭**所有**匹配的窗口/弹窗。适合关闭系统对话框（如 `#32770`「声音」设置窗）等场景。

**参数**：
| 参数 | 说明 |
|------|------|
| `value` | 窗口标题（`match_by=title`，包含匹配）或窗口类名（`match_by=class`） |
| `match_by` | 定位方式，默认 `"title"`，可选 `"class"` |
| `window_class` | 窗口类名精确匹配（可选）；可与 `value`（标题）组合实现双条件定位。短字段 `class` 等价 |
| `name` | 进程 exe 名称过滤（可选），如 `"rundll32.exe"` |

**使用示例**：
```json
// 按标题关闭
{"action_type": "close_window", "value": "声音"}

// 按类名关闭
{"action_type": "close_window", "value": "#32770", "match_by": "class"}

// class + title 双条件（推荐：#32770 很常见，需配合标题避免误关）
{"action_type": "close_window", "value": "声音", "window_class": "#32770"}

// 再加进程过滤
{"action_type": "close_window", "value": "声音", "window_class": "#32770", "name": "rundll32.exe"}
```

**行为说明**：
- 一次关闭所有匹配的可见窗口（不止 Z 序最前的第一个）
- 发送 `WM_CLOSE` 后每 0.3 秒重新枚举一次（最长 2 秒），期间新出现的匹配窗口（如连环弹窗）也会补发关闭请求
- 一个匹配窗口都没有（含已全部关闭后重复调用）→ `SUCCESS`（幂等，不报错）
- 所有匹配窗口销毁或隐藏 → `SUCCESS`
- 超时后仍有匹配窗口可见（如弹出「是否保存」）→ `FAILED`

### set_resolution 设置分辨率（Windows 专用）

设置显示器分辨率，用于测试不同分辨率下的 UI 表现。

**参数**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `width` | int | ✅ | 分辨率宽度（如 1920） |
| `height` | int | ✅ | 分辨率高度（如 1080） |
| `monitor_index` | int | ❌ | 显示器索引：0=主显示器（默认），1=第二个显示器 |

**使用示例**：
```json
{"action_type": "set_resolution", "width": 1920, "height": 1080}
{"action_type": "set_resolution", "width": 1920, "height": 1080, "monitor_index": 1}
```

**依赖**：需要安装 `win-control` 模块（打包时自动包含）。代码中必须 `import win_control` 后按属性访问（如 `win_control.display.set_resolution`，统一走 `WindowsPlatformManager._win_control_submodule`）；`display`/`audio` 是 `.pyd` 内的虚拟子模块，`from win_control.display import ...` 在 Nuitka 打包后会 `ModuleNotFoundError`，并被误报成 "win-control module not installed"。

### set_volume 设置音量（Windows 专用）

设置系统扬声器音量。

**参数**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `value` | int | ✅ | 音量值（0-100） |

**使用示例**：
```json
{"action_type": "set_volume", "value": 50}
```

**依赖**：需要安装 `win-control` 模块（打包时自动包含）。

### audio_device 音频设备控制（Windows 专用）

启用或停用音频设备。

**参数**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `device` | string | ✅ | 设备名称或 ID（支持包含匹配） |
| `state` | string | ✅ | 状态：`"enable"`（启用）或 `"disabled"`（停用） |

**使用示例**：
```json
{"action_type": "audio_device", "device": "扬声器", "state": "disabled"}
{"action_type": "audio_device", "device": "Realtek Audio", "state": "enable"}
```

**依赖**：需要安装 `win-control` 模块（打包时自动包含）。

### set_dpi 设置 DPI 缩放（Windows 专用）

设置显示器 DPI 缩放百分比，用于测试不同缩放比例下的 UI 适配。仅支持系统固定档位：100/125/150/175/200/225/250/300/350/400/450/500，非档位值或超出显示器支持范围会执行失败。设置即时生效并写入注册表，重启后保持；注册表同步失败时动作仍成功，输出追加 `(registry not synced)`。

**参数**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `value` | int | ✅ | 缩放百分比（如 125） |
| `monitor_index` | int | ❌ | 显示器索引：0=主显示器（默认），1=第二个显示器 |

**使用示例**：
```json
{"action_type": "set_dpi", "value": 125}
{"action_type": "set_dpi", "value": 150, "monitor_index": 1}
{"action_type": "set_dpi", "value": 100}
```

**依赖**：需要安装 `win-control` 模块（打包时自动包含）。

### set_orientation 设置显示方向（Windows 专用）

设置显示器方向，用于测试横竖屏 UI 适配。设置即时生效，并写入系统持久化配置，重启后保持。

**参数**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `value` | int | ✅ | 方向角度：0（横屏）/90/180/270 |
| `monitor_index` | int | ❌ | 显示器索引：0=主显示器（默认），1=第二个显示器 |

**使用示例**：
```json
{"action_type": "set_orientation", "value": 90}
{"action_type": "set_orientation", "value": 180, "monitor_index": 1}
{"action_type": "set_orientation", "value": 0}
```

**依赖**：需要安装 `win-control` 模块（打包时自动包含）。

## 任务执行流程

1. 前置验证：平台支持、device_id（移动端必填）、action_type
2. 状态检查：目标设备是否忙碌
3. 创建执行上下文并执行动作列表
4. 失败时自动获取设备截图
5. 清理资源（不关闭会话，保持资源复用）

### 任务超时与看门狗

- 任务总超时默认 125 秒（`worker/constants.py` 的 `TASK_HARD_TIMEOUT_MS`，比用例工程的 HTTP 读超时 130 秒少 5 秒：到点强制结束后的超时响应能先于客户端断连返回）
- **同步任务**（`/task/execute`、`/remote/execute`）：`config.timeout` 和单个动作的 `timeout` 都以 125 秒封顶，请求值更大时按 125 秒执行并打 warning（用例把秒当毫秒传成 3000 秒也不会把设备占满 3000 秒）；0/负数/非数字同样按 125 秒执行
- **异步任务**（`/task/execute_async`）：按请求的 `config.timeout` 执行，不受 125 秒约束（平台下发命令的 `command_timeout` 最大 3600 秒走这里）
- `TaskService` 给每个任务挂一个看门狗（`threading.Timer`）。执行线程到点没返回时，看门狗直接落 `timeout`、释放资源租约、唤醒同步等待方，**不等线程**：结果 `metadata.watchdog=true`，`metadata.stuck_at` 指出卡在哪个动作，日志关键字 `看门狗强制终止`。线程迟到的结果被丢弃，不会覆盖终态
- 任务线程是每个任务独立的守护线程（不再走线程池）：卡死的线程只占着它自己那个资源的这一轮，不消耗共享线程池、不阻塞进程退出，其它平台/设备照常并行
- `background=true` 的 `cmd_exec` 进程和已启动的录屏不随任务结束，继续运行
- 动作循环的协作式截止时间与看门狗共用同一个截止时间（`Task.deadline_monotonic`，提交时起算，前置校验、启动平台、创建上下文都算在总超时内）

## 重要说明

- **OCR 服务独立部署**：本工程通过 HTTP 调用外部 OCR 服务
- **测试用例分离**：本工程只作为执行基建，不包含测试用例
- **设备监控**：移动设备检测间隔 300 秒（5 分钟），支持设备服务自动启动和恢复
- **直连模式**：Android 使用 uiautomator2 直连，iOS 使用 tidevice3 + WDA 直连，无需 Appium Server
- **无状态设计**：Worker 不维护会话状态，每次任务独立执行

## 脚本执行机制

Worker 支持通过 `cmd_exec` action 执行外部脚本（PowerShell/Shell），用于复杂任务如播放媒体、软件安装等。

同步 `cmd_exec` 超时后结束进程树并返回 `Command timeout`。命令留下了继承 stdout/stderr 的孤儿进程（如 `start /b` 启动的后台进程）时管道没有 EOF，此时**不能 close 管道**：`communicate` 的读取线程还阻塞在 `read()` 里持有文件锁，`close()` 会一直等锁，任务线程永远不返回（见 `common/utils.py` 的 `run_cmd_with_process_tree_timeout`）。

### tools 目录

脚本存放在 `tools/` 目录，打包时带入 exe 目录：
- `play_ppt.ps1` - 播放 PowerPoint
- `download_install.ps1` - 下载解压安装

### 调用方式

使用 `@tools/` 占位符，自动替换为完整路径：

```json
{
  "action_type": "cmd_exec",
  "value": "powershell -ExecutionPolicy Bypass -File \"@tools/play_ppt.ps1\" -FilePath \"C:\\demo.pptx\" -Duration 60",
  "timeout": 120000
}
```

### 远程下发接口

POST `/worker/scripts` 可远程下发脚本，无需重启 Worker：

```json
{
  "name": "play_ppt.ps1",
  "content": "param([string]$FilePath)...",
  "version": "20260418-120000",
  "overwrite": true
}
```
