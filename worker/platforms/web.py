"""
Web 平台执行引擎。

基于 Playwright 实现，支持 OCR/图像识别定位。
使用 async_api 以支持在 asyncio 环境中正确运行。
支持系统级操作（pyautogui）处理原生对话框等场景。
"""

import asyncio
import concurrent.futures
import io
import logging
import os
import shutil
import sys
import threading
import time
import traceback
from typing import Any

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from common.packaging import get_base_dir
from worker.actions import ActionRegistry
from worker.config import PlatformConfig
from worker.platforms.base import PlatformManager
from worker.platforms.keymap import (
    parse_key_combo,
    to_playwright_combo,
    to_pyautogui_mac,
    to_pyautogui_win,
    validate_combo,
)
from worker.task import Action, ActionResult, ActionStatus

logger = logging.getLogger(__name__)

try:
    import pyautogui
    import pyperclip
    SYSTEM_LEVEL_AVAILABLE = True
except ImportError:
    SYSTEM_LEVEL_AVAILABLE = False

try:
    import mss  # type: ignore[import-not-found]  # noqa: F401 -- 可用性探测
except ImportError:
    pass


logger = logging.getLogger(__name__)

# create_context 失败重试参数：登录跳转等场景下页面/上下文可能短暂不可用，
# 最多重试 2 次，每次间隔 3 秒（第 3 秒、第 6 秒各一次），允许等待。
CREATE_CONTEXT_MAX_RETRIES = 2
CREATE_CONTEXT_RETRY_INTERVAL = 3.0
BROWSER_START_TIMEOUT_MS = 10_000
BROWSER_START_MAX_ATTEMPTS = 2
BROWSER_START_CLEANUP_TIMEOUT_SECONDS = 5
_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
_event_loop: asyncio.AbstractEventLoop | None = None
_event_loop_lock = threading.Lock()
_event_loop_started = threading.Event()


def _run_async_worker():
    """工作线程函数，运行持久的事件循环。"""
    global _event_loop
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _event_loop = loop
    _event_loop_started.set()
    loop.run_forever()


# 启动工作线程
_worker_thread = threading.Thread(target=_run_async_worker, daemon=True)
_worker_thread.start()
_event_loop_started.wait()


def _run_async(coro):
    """在工作线程的事件循环中运行协程。"""
    global _event_loop
    if _event_loop is None or _event_loop.is_closed():
        raise RuntimeError("Event loop is not available")

    future = asyncio.run_coroutine_threadsafe(coro, _event_loop)
    return future.result()


class WebPlatformManager(PlatformManager):
    """
    Web 平台管理器。

    使用 Playwright 控制 Web 浏览器，支持 OCR/图像识别定位。
    """

    # Web 平台特有动作
    SUPPORTED_ACTIONS: set[str] = {
        "navigate", "start_app", "stop_app", "get_token", "new_page", "switched_page", "close_page",
        "right_click", "move", "paste", "scroll", "close_window", "activate_window",
    }

    def __init__(self, config: PlatformConfig, ocr_client=None):
        super().__init__(config, ocr_client)

        self._playwright: Playwright | None = None
        self._browser_context: BrowserContext | None = None  # 持久化浏览器上下文
        self._current_page: Page | None = None  # 当前页面，用于基础能力操作
        self._current_level: str = "browser"  # 当前执行层级："browser" 或 "system"
        self._current_monitor: int = 1  # 当前截取的显示器：1 或 2
        # 会话管理：key="default", value={"context", "page"}
        self._sessions: dict[str, dict[str, Any]] = {}
        self.headless = config.headless
        self.browser_type = config.browser_type
        self.timeout = config.timeout
        self.ignore_https_errors = config.ignore_https_errors
        self.permissions = config.permissions
        self.user_data_dir = config.user_data_dir
        self.clear_profile_on_start = config.clear_profile_on_start  # 启动前清理 Default 目录
        self.request_blacklist = config.request_blacklist  # 请求黑名单
        self.browser_args = config.browser_args  # 用户配置的启动参数

        # 代理配置（由 start_app 动作参数传入）
        self._proxy_config: dict[str, str] | None = None  # Playwright proxy 格式

        # 窗口尺寸/全屏（由 start_app 动作参数传入，见 _apply_window_size）
        self._viewport: dict[str, int] | None = None  # 页面视口；None 表示默认 1280x720
        self._fullscreen: bool = False  # width/height 同时为 -1 时的全屏启动

        # Token 捕获
        self._token_headers: list[str] = config.token_headers or []
        self._captured_tokens: dict[str, str] = {}  # 存储捕获的 token

    def _get_app_dir(self) -> str:
        """获取应用目录（打包后使用 EXE 目录）。"""
        return get_base_dir()

    def _get_user_data_dir(self) -> str:
        """获取用户数据目录的绝对路径。"""
        app_dir = self._get_app_dir()
        return os.path.join(app_dir, self.user_data_dir)

    def _parse_proxy_string(self, proxy_str: str | None) -> dict[str, str] | None:
        """解析代理字符串为 Playwright proxy 格式。

        Args:
            proxy_str: 代理字符串，格式：
                - "http://user:pass@proxy.example.com:8080" (带认证)
                - "http://proxy.example.com:8080" (无认证)
                - None (禁用代理，返回 None，由 _async_start 设置 direct://)

        Returns:
            Playwright proxy dict: {"server": "...", "username": "...", "password": "..."}
            或 None（由调用方处理禁用代理）
        """
        if not proxy_str:
            return None

        try:
            # 使用 urllib 解析代理 URL
            from urllib.parse import urlparse

            parsed = urlparse(proxy_str)

            # 构建 server 地址（不含用户名密码）
            scheme = parsed.scheme or "http"
            host = parsed.hostname
            port = parsed.port

            if not host:
                logger.warning(f"Invalid proxy string: {proxy_str}, missing host")
                return None

            # 构建 server URL
            if port:
                server = f"{scheme}://{host}:{port}"
            else:
                server = f"{scheme}://{host}"

            proxy_config = {"server": server}

            # 提取用户名密码（如果有）
            if parsed.username:
                proxy_config["username"] = parsed.username
            if parsed.password:
                proxy_config["password"] = parsed.password

            logger.debug(f"Parsed proxy: server={server}, username={parsed.username or 'none'}")
            return proxy_config

        except Exception as e:
            logger.warning(f"Failed to parse proxy string: {proxy_str}, error: {e}")
            return None

    def _apply_window_size(self, action: Action) -> None:
        """解析 start_app 的窗口尺寸参数，写入 _viewport/_fullscreen。

        约定：width/height 同时为 -1 表示全屏；同时为正值表示自定义页面视口大小；
        不传或非法组合使用默认 1280x720。每次浏览器启动前重新解析，天然覆盖重置状态。
        """
        self._viewport = None
        self._fullscreen = False

        if action.width is None or action.height is None:
            return

        if action.width == -1 and action.height == -1:
            self._fullscreen = True
        elif action.width > 0 and action.height > 0:
            self._viewport = {"width": action.width, "height": action.height}
        else:
            logger.warning(
                f"Invalid start_app size: width={action.width}, height={action.height}, "
                "using default viewport (1280x720)"
            )

    def _apply_window_launch_options(self, context_options: dict, chromium_args: list[str]) -> None:
        """把 _viewport/_fullscreen 写入浏览器启动选项。

        - 全屏：--start-fullscreen + no_viewport，视口跟随真实屏幕（仅 headful 的 Chromium 系有效）
        - 自定义尺寸：viewport 选项精确控制页面视口（headless/headful 均适用，截图尺寸与之一致）
        - 均未设置：保持 Playwright 默认 1280x720
        """
        if self._fullscreen:
            if self.headless:
                logger.warning("start_app fullscreen requested in headless mode has no window, using default viewport")
            elif self.browser_type in ("chromium", "chrome", "msedge", "edge"):
                chromium_args.append("--start-fullscreen")
                context_options["no_viewport"] = True
                logger.info("Browser will start fullscreen (--start-fullscreen), viewport follows screen")
            else:
                logger.warning(f"Fullscreen not supported for browser type {self.browser_type}, using default viewport")
        elif self._viewport:
            context_options["viewport"] = dict(self._viewport)
            logger.info(f"Custom viewport: {self._viewport['width']}x{self._viewport['height']}")

    def _clear_profile_data(self, user_data_dir: str) -> None:
        """清理表单相关数据（保留 HTTP 缓存和其他非敏感数据）。

        Raises:
            RuntimeError: 当清理失败且可能导致启动问题时抛出
        """
        default_dir = os.path.join(user_data_dir, "Default")
        if not os.path.exists(default_dir):
            return

        # 需要删除相关文件和目录
        form_items = [
            "Local Storage"
        ]

        failed_items = []
        for item in form_items:
            item_path = os.path.join(default_dir, item)
            if os.path.exists(item_path):
                try:
                    if os.path.isdir(item_path):
                        shutil.rmtree(item_path, ignore_errors=False)
                    else:
                        os.remove(item_path)
                    logger.debug(f"Removed form data: {item}")
                except Exception as e:
                    logger.error(f"Failed to remove {item}: {e}")
                    failed_items.append(item)

        if failed_items:
            # 清理失败可能导致浏览器启动冲突，需要警告用户
            logger.error(f"Profile data cleanup failed for: {failed_items}, browser may use stale data")
            # 不抛出异常，因为清理失败不一定导致启动失败，但记录错误日志

        logger.info(f"Cleared form/profile data in {default_dir}, kept cache dirs")

    def _disable_restore_bubble(self, user_data_dir: str) -> None:
        """禁用浏览器"恢复页面"弹窗，清除 crash 状态标记让浏览器认为上次正常关闭。

        无论 Preferences 文件是否存在，都确保写入正确的 crash 状态标记。
        """
        default_dir = os.path.join(user_data_dir, "Default")
        preferences_file = os.path.join(default_dir, "Preferences")

        # 确保 Default 目录存在
        if not os.path.exists(default_dir):
            os.makedirs(default_dir, exist_ok=True)

        # 读取或创建 Preferences
        import json
        preferences = {}
        if os.path.exists(preferences_file):
            try:
                with open(preferences_file, encoding="utf-8") as f:
                    preferences = json.load(f)
            except Exception as e:
                logger.warning(f"Failed to read Preferences file, will create new one: {e}")
                preferences = {}

        # 清除 crash 相关标记，让浏览器认为上次正常关闭
        # exit_type = "Normal" 表示正常退出，不会显示恢复弹窗
        if "profile" not in preferences:
            preferences["profile"] = {}
        preferences["profile"]["exit_type"] = "Normal"

        # 清除 session crashed 状态
        if "session" not in preferences:
            preferences["session"] = {}
        preferences["session"]["exited_cleanly"] = True

        # 写入 Preferences 文件
        try:
            with open(preferences_file, "w", encoding="utf-8") as f:
                json.dump(preferences, f, ensure_ascii=False, indent=2)
            logger.info("Updated Preferences to clear crash state (no restore bubble)")
        except Exception as e:
            logger.warning(f"Failed to update Preferences file: {e}")

    def _cleanup_browser_processes(self) -> None:
        """清理残留的浏览器进程，避免启动冲突导致网络服务崩溃。

        当之前的浏览器会话异常结束时（崩溃、手动关闭、超时），Chromium 进程可能
        没有完全退出，导致用户数据目录被锁定或端口被占用。这会导致新启动的浏览器
        网络服务崩溃。

        此方法通过查找并杀掉残留的 Chromium/Chrome/Edge 进程来避免冲突。
        """
        from common.utils import run_cmd

        # 根据浏览器类型选择要清理的进程名
        # Playwright 内置 Chromium 的进程名是 chrome.exe（基于 Chromium 编译）
        # 系统 Chrome 的进程名也是 chrome.exe
        process_names = []
        if self.browser_type in ("chromium", "chrome"):
            process_names = ["chrome.exe"]
        elif self.browser_type in ("msedge", "edge"):
            process_names = ["msedge.exe"]
        else:
            # 其他浏览器类型（如 firefox/webkit）跳过清理
            logger.debug(f"Browser type {self.browser_type} doesn't need process cleanup on Windows")
            return

        try:
            # 使用 tasklist 查找进程
            result = run_cmd(["tasklist", "/FO", "CSV"], check=True, timeout=10)
            killed_count = 0

            for line in result.stdout.splitlines():
                # tasklist CSV 格式: "Image Name","PID","Session Name","Session#","Mem Usage"
                if not line.startswith('"'):
                    continue

                # 解析 CSV 行
                parts = line.split(',')
                if len(parts) < 2:
                    continue

                process_name = parts[0].strip('"')
                pid_str = parts[1].strip('"')

                # 检查是否是目标进程
                if process_name.lower() in [p.lower() for p in process_names]:
                    try:
                        pid = int(pid_str)
                        logger.info(f"Killing residual browser process: {process_name} (PID: {pid})")
                        run_cmd(["taskkill", "/F", "/PID", str(pid)], check=True, timeout=10)
                        killed_count += 1
                    except ValueError:
                        continue
                    except Exception as e:
                        logger.warning(f"Failed to kill process {pid}: {e}")

            if killed_count > 0:
                logger.info(f"Cleaned up {killed_count} residual browser processes")
                # 等待进程完全退出（给操作系统时间释放文件锁）
                time.sleep(1)
            else:
                logger.debug("No residual browser processes found")

        except Exception as e:
            logger.warning(f"Failed to cleanup browser processes: {e}")

    @property
    def platform(self) -> str:
        return "web"

    # ========== 生命周期管理 ==========

    def start(self) -> None:
        """启动 Playwright 和浏览器。"""
        if self._started:
            return

        for attempt in range(BROWSER_START_MAX_ATTEMPTS):
            try:
                _run_async(
                    self._async_start(cleanup_residual_processes=attempt == 0)
                )
                self._started = True
                logger.info(
                    f"Web platform started (browser={self.browser_type}, headless={self.headless})"
                )
                return
            except Exception as e:
                self._cleanup_failed_browser_start()
                if attempt + 1 >= BROWSER_START_MAX_ATTEMPTS:
                    logger.error(f"Failed to start Web platform after {attempt + 1} attempts: {e}")
                    raise
                logger.warning(
                    f"Web platform start failed, retrying once "
                    f"(attempt {attempt + 1}/{BROWSER_START_MAX_ATTEMPTS}): {e}"
                )

    async def _async_start(self, *, cleanup_residual_processes: bool = True) -> None:
        """异步启动 Playwright 和浏览器（使用持久化用户数据目录）。"""
        # 首先清理残留的浏览器进程，避免启动冲突导致网络服务崩溃
        # 这是偶现问题的根本原因：之前会话异常结束后进程未完全退出
        if cleanup_residual_processes:
            self._cleanup_browser_processes()

        self._playwright = await async_playwright().start()

        # 获取用户数据目录
        user_data_dir = self._get_user_data_dir()

        # 确保用户数据目录存在
        if not os.path.exists(user_data_dir):
            os.makedirs(user_data_dir, exist_ok=True)

        # 如果配置了启动前清理，删除 Default 目录数据（保留 Cache）
        if self.clear_profile_on_start:
            self._clear_profile_data(user_data_dir)

        # 禁用浏览器"恢复页面"弹窗（Chromium 系浏览器）
        if self.browser_type in ("chromium", "chrome", "msedge", "edge"):
            self._disable_restore_bubble(user_data_dir)

        # 选择浏览器类型和启动器
        # Playwright 的 browser_type 只有 chromium/firefox/webkit 三种
        # 要使用系统 Chrome/Edge，需要用 chromium 启动器 + channel 参数
        if self.browser_type == "firefox":
            browser_launcher = self._playwright.firefox
        elif self.browser_type == "webkit":
            browser_launcher = self._playwright.webkit
        else:
            # chromium 类型（包括 chrome、msedge、chromium）
            browser_launcher = self._playwright.chromium

        # 使用持久化上下文启动浏览器（保留缓存、Cookie等）
        context_options = {
            "headless": self.headless,
        }

        # 系统浏览器支持：使用 channel 参数指定系统安装的 Chrome/Edge
        # browser_type='chrome' -> channel='chrome' (使用系统 Chrome)
        # browser_type='msedge' -> channel='msedge' (使用系统 Edge)
        # browser_type='chromium' -> 无 channel (使用 Playwright 内置 Chromium)
        if self.browser_type == "chrome":
            context_options["channel"] = "chrome"
            logger.info("Using system Chrome browser")
        elif self.browser_type == "msedge" or self.browser_type == "edge":
            context_options["channel"] = "msedge"
            logger.info("Using system Edge browser")

        # Chromium 系浏览器添加启动参数，禁用恢复提示弹窗
        # 注意：旧参数 --disable-session-crashed-bubble 和 --disable-infobars 已失效
        chromium_args = [
            "--hide-crash-restore-bubble",  # 禁用"恢复页面"弹窗（替代失效的 --disable-session-crashed-bubble）
        ]

        # 窗口尺寸/全屏（由 start_app 动作参数传入）
        self._apply_window_launch_options(context_options, chromium_args)

        # 合并用户配置的启动参数
        if self.browser_args:
            chromium_args.extend(self.browser_args)
            logger.info(f"Added browser args from config: {self.browser_args}")

        # 代理配置：显式设置代理，禁用系统代理
        # 如果传入代理参数，使用配置的代理；否则显式禁用代理
        if self._proxy_config:
            context_options["proxy"] = self._proxy_config
            # 同时添加 Chromium 启动参数确保代理生效
            chromium_args.append(f"--proxy-server={self._proxy_config.get('server')}")
            logger.info(f"Using proxy: {self._proxy_config.get('server')}")
        else:
            # 显式禁用代理，不走系统代理
            # 使用 Chromium 启动参数强制禁用（比 Playwright proxy 选项更可靠）
            chromium_args.append("--proxy-server=direct://")
            logger.info("Proxy disabled (direct://), bypassing system proxy")

        if self.browser_type in ("chromium", "chrome", "msedge", "edge"):
            context_options["args"] = chromium_args

        if self.ignore_https_errors:
            context_options["ignore_https_errors"] = True
        if self.permissions:
            context_options["permissions"] = self.permissions

        self._browser_context = await browser_launcher.launch_persistent_context(
            user_data_dir=user_data_dir,
            timeout=BROWSER_START_TIMEOUT_MS,
            **context_options
        )

        # 设置 Token 捕获监听（必须最早设置，否则可能错过响应）
        if self._token_headers:
            self._setup_token_capture()

        # 在 context 级别设置请求黑名单拦截（对所有页面生效）
        if self.request_blacklist:
            await self._setup_context_blacklist()

        # 关闭可能已存在的空白页面，避免它们加载任何内容
        for page in self._browser_context.pages:
            try:
                # 如果页面是空白页（about:blank），可以保留
                if page.url == "about:blank":
                    continue
                await page.close()
                logger.info("Closed existing page before route setup")
            except Exception as e:
                logger.warning(f"Failed to close existing page: {e}")

        logger.info(f"Browser started, user_data_dir={user_data_dir}, clear_profile={self.clear_profile_on_start}")

    def _cleanup_failed_browser_start(self) -> None:
        """清理启动失败时已创建的 Playwright/context，避免重试遗留进程和状态。"""
        try:
            _run_async(self._async_cleanup_failed_browser_start())
        except Exception as e:
            logger.warning(f"Failed to clean up partial browser startup: {e}")
        finally:
            self._reset_browser_state()

    async def _async_cleanup_failed_browser_start(self) -> None:
        """有界地关闭启动失败时创建的浏览器上下文和 Playwright。"""
        browser_context = self._browser_context
        playwright = self._playwright
        self._browser_context = None
        self._playwright = None

        if browser_context:
            try:
                await asyncio.wait_for(
                    browser_context.close(),
                    timeout=BROWSER_START_CLEANUP_TIMEOUT_SECONDS,
                )
            except Exception as e:
                logger.warning(f"Failed to close partial browser context: {e}")

        if playwright:
            try:
                await asyncio.wait_for(
                    playwright.stop(),
                    timeout=BROWSER_START_CLEANUP_TIMEOUT_SECONDS,
                )
            except Exception as e:
                logger.warning(f"Failed to stop Playwright after browser startup failure: {e}")

        self._sessions.clear()
        self._current_page = None
        self._started = False

    def _setup_token_capture(self, headers: list[str] | None = None) -> None:
        """设置请求头 Token 捕获监听。

        Args:
            headers: 要监听的 header 列表；None 表示监听 self._token_headers 全量列表
                （浏览器启动时的默认行为）。传入子列表用于浏览器运行中追加新 header，
                避免对已监听的 header 重复挂监听。
        """
        target_headers = headers if headers is not None else self._token_headers

        async def on_request(request):
            request_headers = request.headers
            for header_name in target_headers:
                # HTTP headers 在 Playwright 中是小写的
                value = request_headers.get(header_name.lower())
                if value:
                    self._captured_tokens[header_name] = value
                    logger.debug(f"Captured token: {header_name}={value}")

        self._browser_context.on("request", on_request)
        logger.info(f"Token capture enabled for headers: {target_headers}")

    def _merge_action_token_headers(self, action: Action) -> None:
        """合并 start_app 动作传入的 token_headers（追加去重）。

        浏览器已启动时为新增 header 补挂监听；未启动时由 _async_start 统一设置。
        """
        if not action.token_headers:
            return
        new_headers = [h for h in action.token_headers if h and h not in self._token_headers]
        if not new_headers:
            return
        self._token_headers.extend(new_headers)
        if self._browser_context is not None:
            self._setup_token_capture(new_headers)

    def get_captured_tokens(self) -> dict[str, str]:
        """返回捕获的 tokens dict 副本。"""
        return dict(self._captured_tokens)

    async def _setup_context_blacklist(self) -> None:
        """在 context 级别设置请求黑名单拦截。"""
        # 拦截所有请求，然后在 handler 中判断
        async def handler(route):
            try:
                url = route.request.url

                # 只处理 http/https 请求，跳过特殊 URL（data:, about:, blob: 等）
                if not url.startswith(("http://", "https://")):
                    await route.continue_()
                    return

                # 检查是否匹配黑名单
                for item in self.request_blacklist:
                    pattern = item.get("pattern", "")
                    action = item.get("action", "abort")
                    if pattern in url:
                        if action == "abort":
                            logger.info(f"[Blacklist] Aborted: {url}")
                            await route.abort()
                            return
                        elif action == "404":
                            logger.info(f"[Blacklist] 404: {url}")
                            await route.fulfill(status=404, body="Not Found")
                            return
                        elif action == "empty":
                            logger.info(f"[Blacklist] Empty: {url}")
                            await route.fulfill(status=200, body="", content_type="application/javascript")
                            return

                # 不在黑名单中，继续请求
                await route.continue_()
            except Exception as e:
                # 异常时必须继续请求，否则请求会永远 pending
                logger.warning(f"[Blacklist] Handler error: {e}, forcing continue")
                try:
                    await route.continue_()
                except Exception:
                    # 如果 continue 也失败，尝试 abort
                    try:
                        await route.abort()
                    except Exception:
                        pass  # 无法处理，忽略

        await self._browser_context.route("**", handler)
        patterns = [item.get("pattern", "") for item in self.request_blacklist]
        logger.info(f"Set up context blacklist，黑名单: {patterns}")

    def stop(self) -> None:
        """停止浏览器和 Playwright。"""
        for context_id in list(self._contexts.keys()):
            try:
                self.close_context(self._contexts[context_id])
            except Exception as e:
                logger.warning(f"Failed to close context: {e}")
        self._contexts.clear()

        if self._browser_context or self._playwright:
            try:
                # 关闭前写入 Preferences 文件，确保 Chromium 记录"正常退出"状态
                user_data_dir = self._get_user_data_dir()
                self._disable_restore_bubble(user_data_dir)
                logger.info("Updated Preferences before stopping browser")

                _run_async(self._async_stop())
            except Exception as e:
                logger.warning(f"Failed to stop Web platform: {e}")

        self._started = False
        logger.info("Web platform stopped")

    async def _async_stop(self) -> None:
        """异步停止浏览器和 Playwright。"""
        if self._browser_context:
            await self._browser_context.close()
            self._browser_context = None

        if self._playwright:
            await self._playwright.stop()
            self._playwright = None

    def is_available(self) -> bool:
        """检查平台是否可用。"""
        return self._started and self._browser_context is not None

    # ========== 会话管理方法 ==========

    def has_active_session(self, device_id: str | None = None) -> bool:
        """检查是否有活跃的会话（page 存在且未关闭）。"""
        if "default" not in self._sessions:
            return False
        page = self._sessions["default"].get("page")
        if page is None:
            return False
        try:
            return not page.is_closed()
        except Exception:
            return False

    def get_session_context(self, device_id: str | None = None) -> Any:
        """获取当前会话的上下文。"""
        session = self._sessions.get("default")
        if not session:
            return None
        page = session.get("page")
        if page is None:
            return None
        try:
            if page.is_closed():
                return None
        except Exception:
            return None
        return page

    def close_session(self, device_id: str | None = None) -> None:
        """关闭会话（由 stop_app 调用）。"""
        session = self._sessions.get("default")
        if session:
            try:
                # 关闭前写入 Preferences 文件，确保 Chromium 记录"正常退出"状态
                # 这样下次启动时不会显示"恢复页面"弹窗
                user_data_dir = self._get_user_data_dir()
                self._disable_restore_bubble(user_data_dir)
                logger.info("Updated Preferences before closing browser")

                page = session.get("page")
                if page:
                    _run_async(self._async_close_page(page))

                if self._browser_context:
                    _run_async(self._browser_context.close())
                    self._browser_context = None

                if self._playwright:
                    _run_async(self._playwright.stop())
                    self._playwright = None

                self._sessions.clear()
                self._started = False
                logger.info("Web session closed")
            except Exception as e:
                logger.warning(f"Failed to close session: {e}")

    async def _async_close_page(self, page: Page) -> None:
        """异步关闭页面。"""
        try:
            browser_context = page.context
            await page.close()
            if browser_context:
                await browser_context.close()
        except Exception as e:
            logger.warning(f"Failed to close page: {e}")

    # ========== 上下文管理 ==========

    def create_context(self, device_id: str | None = None, options: dict | None = None) -> Any:
        """创建浏览器页面（基于持久化上下文）。

        登录跳转等场景下页面/上下文可能短暂不可用（如目标页在跳转中被关闭、
        连接抖动导致 Playwright 报 "Target page, context or browser has been closed"），
        失败时按固定间隔重试：第 3 秒、第 6 秒各一次，最多重试 2 次。

        最终失败时输出逐步诊断日志（is_available / 会话 / pages 状态），
        并在上下文确实失效时重置状态，让下次任务可以正常重启浏览器。
        """
        if not self.is_available():
            self._log_context_diagnostics(RuntimeError("Web platform not started"))
            raise RuntimeError("Web platform not started")

        if self.has_active_session():
            existing_page = self.get_session_context()
            if existing_page:
                logger.info("Reusing existing Web context")
                self._current_page = existing_page
                return existing_page

        last_error: Exception | None = None
        for attempt in range(CREATE_CONTEXT_MAX_RETRIES + 1):
            if attempt > 0:
                logger.warning(
                    f"create_context attempt {attempt}/{CREATE_CONTEXT_MAX_RETRIES} failed, "
                    f"retrying in {CREATE_CONTEXT_RETRY_INTERVAL}s: {last_error}"
                )
                time.sleep(CREATE_CONTEXT_RETRY_INTERVAL)
                # 等待期间平台可能被停止，重试前重新检查
                if not self.is_available():
                    self._log_context_diagnostics(
                        RuntimeError("Web platform stopped during create_context retry")
                    )
                    raise RuntimeError("Web platform not started")

            try:
                page = _run_async(self._async_create_page())
            except Exception as e:
                last_error = e
                continue

            self._sessions["default"] = {
                "context": self._browser_context,
                "page": page,
            }
            self._current_page = page

            logger.info(
                f"Web context created (attempt {attempt + 1}/{CREATE_CONTEXT_MAX_RETRIES + 1})"
            )
            return page

        # 最终失败：输出详细诊断日志，便于定位问题
        self._log_context_diagnostics(last_error)
        # 上下文可能已失效（浏览器被关闭/连接断开）：重置状态，
        # 让下次任务通过 start_app / auto_start 正常重启浏览器，避免一直报 "Target closed"
        if not self._browser_context_is_valid():
            logger.warning(
                "Browser context invalid after create_context retries, "
                "resetting browser state for next start"
            )
            self._reset_browser_state()
        raise RuntimeError(
            f"Failed to create Web context after "
            f"{CREATE_CONTEXT_MAX_RETRIES + 1} attempts: {last_error}"
        ) from last_error

    async def _async_create_page(self) -> Page:
        """异步获取或创建页面（跳过已关闭的页面，与 start_app 逻辑一致）。"""
        pages = self._browser_context.pages
        page: Page | None = None
        for candidate in pages:
            try:
                if not candidate.is_closed():
                    page = candidate
                    break
            except Exception:
                continue
        if page is None:
            page = await self._browser_context.new_page()
        page.set_default_timeout(self.timeout)
        return page

    def _log_context_diagnostics(self, error: Exception | None) -> None:
        """create_context 失败时输出逐步诊断信息，便于定位问题。

        每一步探测都独立 try/except，避免诊断本身被异常打断。
        """
        logger.error(
            "Web create_context failed: %s\n%s",
            error,
            "".join(traceback.format_exception(type(error), error, error.__traceback__))
            if error
            else "",
        )

        # 环节 1：平台可用性（is_available）
        try:
            available = self.is_available()
            logger.error(
                "  [diag] is_available=%s (started=%s, browser_context=%s, playwright=%s)",
                available,
                self._started,
                "set" if self._browser_context else "None",
                "set" if self._playwright else "None",
            )
        except Exception as exc:
            logger.error(f"  [diag] is_available check crashed: {exc}")

        # 环节 2：已有会话状态（has_active_session）
        try:
            has_session = self.has_active_session()
            session_page = self._sessions.get("default", {}).get("page")
            session_state = "<none>"
            if session_page is not None:
                try:
                    session_state = f"closed={session_page.is_closed()}, url={session_page.url}"
                except Exception as exc:
                    session_state = f"<state check failed: {exc}>"
            logger.error(f"  [diag] has_active_session={has_session}, session_page={session_state}")
        except Exception as exc:
            logger.error(f"  [diag] has_active_session check crashed: {exc}")

        # 环节 3：context/pages 实际状态（_async_create_page 依赖的部分）
        context = self._browser_context
        if context is None:
            logger.error("  [diag] browser_context is None (browser not started or already reset)")
            return
        try:
            pages = context.pages
            logger.error(f"  [diag] context.pages accessible, count={len(pages)}")
            for i, p in enumerate(pages):
                try:
                    logger.error(f"  [diag] page[{i}]: closed={p.is_closed()}, url={p.url}")
                except Exception as exc:
                    logger.error(f"  [diag] page[{i}]: state check failed: {exc}")
        except Exception as exc:
            logger.error(
                f"  [diag] context.pages check failed: {exc} "
                "(browser process may have exited or connection lost)"
            )

        try:
            valid = self._browser_context_is_valid()
            logger.error(f"  [diag] _browser_context_is_valid={valid}")
        except Exception as exc:
            logger.error(f"  [diag] _browser_context_is_valid crashed: {exc}")

        logger.error(
            f"  [diag] browser_type={self.browser_type}, headless={self.headless}, "
            f"timeout={self.timeout}, user_data_dir={self._get_user_data_dir()}"
        )

    def close_context(self, context: Any, close_session: bool = False) -> None:
        """关闭浏览器上下文。"""
        if context and isinstance(context, Page):
            try:
                if close_session:
                    self.close_session()
                else:
                    logger.info("Web context detached (keeping page open for session)")
            except Exception as e:
                logger.error(f"Failed to close context: {e}")

    # ========== 基础能力实现 ==========

    def click(self, x: int, y: int, duration: int = 0, context: Any = None, level: str = None) -> None:
        """点击指定坐标，支持长按。根据 _current_level 决定使用 Playwright 还是系统级操作。

        Args:
            x: X 坐标
            y: Y 坐标
            duration: 点击持续时间（毫秒），0=普通点击，>0=长按
            context: 执行上下文
            level: 执行层级（browser 或 system）
        """
        effective_level = level or self._current_level
        effective_monitor = self._current_monitor
        if effective_level == "system":
            self._system_click(x, y, duration, effective_monitor)
            return
        page = context or self._current_page
        if page:
            if duration > 0:
                # 长按：Playwright 使用 mouse.down + delay + mouse.up
                duration_sec = duration / 1000.0
                _run_async(page.mouse.move(x, y))
                _run_async(page.mouse.down())
                _run_async(asyncio.sleep(duration_sec))
                _run_async(page.mouse.up())
                logger.debug(f"Long click at ({x}, {y}) for {duration}ms")
            else:
                _run_async(page.mouse.click(x, y))

    def _system_click(self, x: int, y: int, duration: int = 0, monitor: int = 1) -> None:
        """系统级点击（使用 pyautogui），支持长按。

        坐标转换：截图是相对坐标，pyautogui 需要全局坐标。
        """
        if not SYSTEM_LEVEL_AVAILABLE:
            raise RuntimeError("System-level operations not available (mss/pyautogui not installed)")

        # 坐标转换：相对坐标 -> 全局坐标
        from worker.screen.monitor_utils import convert_to_global_coords
        global_x, global_y = convert_to_global_coords(x, y, monitor)

        if duration > 0:
            duration_sec = duration / 1000.0
            pyautogui.moveTo(global_x, global_y)
            pyautogui.mouseDown()
            pyautogui.mouseUp(duration=duration_sec)
            logger.debug(f"System-level long click at ({x}, {y}) -> global ({global_x}, {global_y}) for {duration}ms")
        else:
            pyautogui.click(global_x, global_y)
            logger.debug(f"System-level click at ({x}, {y}) -> global ({global_x}, {global_y})")

    def double_click(self, x: int, y: int, context: Any = None, level: str = None) -> None:
        """双击指定坐标。"""
        effective_level = level or self._current_level
        effective_monitor = self._current_monitor
        if effective_level == "system":
            self._system_double_click(x, y, effective_monitor)
            return
        page = context or self._current_page
        if page:
            _run_async(page.mouse.click(x, y, click_count=2))

    def _system_double_click(self, x: int, y: int, monitor: int = 1) -> None:
        """系统级双击（使用 pyautogui）。

        坐标转换：截图是相对坐标，pyautogui 需要全局坐标。
        """
        if not SYSTEM_LEVEL_AVAILABLE:
            raise RuntimeError("System-level operations not available")

        from worker.screen.monitor_utils import convert_to_global_coords
        global_x, global_y = convert_to_global_coords(x, y, monitor)

        pyautogui.doubleClick(global_x, global_y)
        logger.debug(f"System-level double click at ({x}, {y}) -> global ({global_x}, {global_y})")

    def right_click(self, x: int, y: int, context: Any = None, level: str = None) -> None:
        """右键点击指定坐标。"""
        effective_level = level or self._current_level
        effective_monitor = self._current_monitor
        if effective_level == "system":
            self._system_right_click(x, y, effective_monitor)
            return
        page = context or self._current_page
        if page:
            _run_async(page.mouse.click(x, y, button="right"))

    def _system_right_click(self, x: int, y: int, monitor: int = 1) -> None:
        """系统级右键点击（使用 pyautogui）。

        坐标转换：截图是相对坐标，pyautogui 需要全局坐标。
        """
        if not SYSTEM_LEVEL_AVAILABLE:
            raise RuntimeError("System-level operations not available")

        from worker.screen.monitor_utils import convert_to_global_coords
        global_x, global_y = convert_to_global_coords(x, y, monitor)

        pyautogui.rightClick(global_x, global_y)
        logger.debug(f"System-level right click at ({x}, {y}) -> global ({global_x}, {global_y})")

    def move(self, x: int, y: int, context: Any = None, level: str = None) -> None:
        """移动鼠标到指定坐标。"""
        effective_level = level or self._current_level
        effective_monitor = self._current_monitor
        if effective_level == "system":
            self._system_move(x, y, effective_monitor)
            return
        page = context or self._current_page
        if page:
            _run_async(page.mouse.move(x, y))

    def _system_move(self, x: int, y: int, monitor: int = 1) -> None:
        """系统级移动鼠标（使用 pyautogui）。

        坐标转换：截图是相对坐标，pyautogui 需要全局坐标。
        """
        if not SYSTEM_LEVEL_AVAILABLE:
            raise RuntimeError("System-level operations not available")

        from worker.screen.monitor_utils import convert_to_global_coords
        global_x, global_y = convert_to_global_coords(x, y, monitor)

        pyautogui.moveTo(global_x, global_y)
        logger.debug(f"System-level move to ({x}, {y}) -> global ({global_x}, {global_y})")

    def input_text(self, text: str, context: Any = None, level: str = None) -> None:
        """输入文本。"""
        effective_level = level or self._current_level
        if effective_level == "system":
            self._system_input(text)
            return
        page = context or self._current_page
        if page:
            _run_async(page.keyboard.type(text))

    def _system_input(self, text: str) -> None:
        """系统级输入文本（使用剪贴板粘贴，支持特殊字符）。"""
        if not SYSTEM_LEVEL_AVAILABLE:
            raise RuntimeError("System-level operations not available")
        pyperclip.copy(text)
        if sys.platform.startswith("darwin"):
            pyautogui.hotkey("command", "v")
        else:
            pyautogui.hotkey("ctrl", "v")
        logger.debug(f"System-level input: {text}")

    def swipe(self, start_x: int, start_y: int, end_x: int, end_y: int,
              duration: int = 500, steps: int | None = None, context: Any = None, level: str = None) -> None:
        """滑动/拖拽。

        Args:
            start_x: 起始 X 坐标
            start_y: 起始 Y 坐标
            end_x: 结束 X 坐标
            end_y: 结束 Y 坐标
            duration: 滑动持续时间（毫秒），默认 500ms
            steps: 滑动步数（Playwright 不支持，参数忽略，使用 duration*60 计算）
            context: 执行上下文
            level: 执行层级（browser 或 system）

        Note:
            Playwright mouse 不支持 steps 参数，使用 duration*60 计算步数模拟平滑移动。
        """
        effective_level = level or self._current_level
        effective_monitor = self._current_monitor
        if effective_level == "system":
            self._system_drag(start_x, start_y, end_x, end_y, duration, effective_monitor)
            return
        page = context or self._current_page
        if page:
            # Playwright mouse 不支持 duration，需要手动控制
            duration_sec = duration / 1000.0
            _run_async(page.mouse.move(start_x, start_y))
            _run_async(page.mouse.down())
            _run_async(page.mouse.move(end_x, end_y, steps=int(duration_sec * 60)))  # 60 steps/sec 模拟平滑移动
            _run_async(page.mouse.up())

    def _system_drag(self, start_x: int, start_y: int, end_x: int, end_y: int, duration: int = 500, monitor: int = 1) -> None:
        """系统级拖拽（使用 pyautogui）。

        坐标转换：截图是相对坐标，pyautogui 需要全局坐标。
        """
        if not SYSTEM_LEVEL_AVAILABLE:
            raise RuntimeError("System-level operations not available")

        from worker.screen.monitor_utils import convert_to_global_coords
        global_start_x, global_start_y = convert_to_global_coords(start_x, start_y, monitor)
        global_end_x, global_end_y = convert_to_global_coords(end_x, end_y, monitor)

        duration_sec = duration / 1000.0
        pyautogui.moveTo(global_start_x, global_start_y)
        pyautogui.drag(global_end_x - global_start_x, global_end_y - global_start_y, duration=duration_sec)
        logger.debug(f"System-level drag from ({start_x}, {start_y}) to ({end_x}, {end_y}) -> global ({global_start_x}, {global_start_y}) to ({global_end_x}, {global_end_y})")

    # 每齿滚轮对应的滚动量：与 Windows 120 wheel delta 对齐
    _SCROLL_DELTA_PER_NOTCH = 120

    def scroll(self, x: int, y: int, direction: str = "down", amount: int = 3,
               monitor: int | None = None, context: Any = None, level: str = None) -> None:
        """在指定坐标滚动滚轮。

        browser 层用 Playwright mouse.wheel（先移动鼠标到坐标），
        system 层用 pyautogui（与 Windows 相同的 120 wheel delta 换算）。
        """
        total_delta = max(1, int(amount)) * self._SCROLL_DELTA_PER_NOTCH
        # Playwright mouse.wheel 的 deltaY 正数向下，pyautogui.scroll 正数向上
        delta = total_delta if direction.lower() == "down" else -total_delta
        effective_level = level or self._current_level
        if effective_level == "system":
            if not SYSTEM_LEVEL_AVAILABLE:
                raise RuntimeError("System-level operations not available")
            from worker.screen.monitor_utils import convert_to_global_coords
            global_x, global_y = convert_to_global_coords(x, y, monitor or self._current_monitor)
            pyautogui.moveTo(global_x, global_y)
            pyautogui.scroll(-delta)
            logger.debug(f"System-level scroll {direction} x{amount} at ({x}, {y}) -> global ({global_x}, {global_y})")
            return
        page = context or self._current_page
        if not page:
            raise RuntimeError("No active page")
        _run_async(page.mouse.move(x, y))
        _run_async(page.mouse.wheel(0, delta))
        logger.debug(f"Browser-level scroll {direction} x{amount} at ({x}, {y}) delta={delta}")

    def press(self, key: str, context: Any = None, level: str = None) -> None:
        """按键。统一 pyautogui 风格（如 ctrl+a），browser/system 两层共用同一格式。"""
        parts = parse_key_combo(key)
        validate_combo(parts)
        effective_level = level or self._current_level
        if effective_level == "system":
            self._system_press(key, parts)
            return
        page = context or self._current_page
        if page:
            playwright_key = to_playwright_combo(parts, on_mac=sys.platform.startswith("darwin"))
            _run_async(page.keyboard.press(playwright_key))

    def press_for_duration(self, key: str, duration_ms: int, context: Any = None) -> None:
        """浏览器或系统层保持单个按键按下指定时间。"""
        parts = parse_key_combo(key)
        validate_combo(parts)
        if len(parts) != 1:
            raise ValueError("长按只支持单个按键，组合键按普通组合键操作")
        if self._current_level == "system":
            if not SYSTEM_LEVEL_AVAILABLE:
                raise RuntimeError("System-level operations not available")
            on_mac = sys.platform.startswith("darwin")
            native_key = to_pyautogui_mac(parts[0]) if on_mac else to_pyautogui_win(parts[0])
            pressed = False
            try:
                pyautogui.keyDown(native_key)
                pressed = True
                time.sleep(duration_ms / 1000)
            finally:
                if pressed:
                    pyautogui.keyUp(native_key)
            return

        page = context or self._current_page
        if not page:
            raise RuntimeError("No active page")
        on_mac = sys.platform.startswith("darwin")
        playwright_key = to_playwright_combo(parts, on_mac=on_mac)
        pressed = False
        try:
            _run_async(page.keyboard.down(playwright_key))
            pressed = True
            time.sleep(duration_ms / 1000)
        finally:
            if pressed:
                _run_async(page.keyboard.up(playwright_key))

    def _system_press(self, key: str, parts: list[str]) -> None:
        """系统级按键（pyautogui），键名按运行 host 平台适配，支持组合键。"""
        if not SYSTEM_LEVEL_AVAILABLE:
            raise RuntimeError("System-level operations not available")
        on_mac = sys.platform.startswith("darwin")
        native_parts = [to_pyautogui_mac(part) if on_mac else to_pyautogui_win(part) for part in parts]
        if len(native_parts) > 1:
            pyautogui.hotkey(*native_parts)
        else:
            pyautogui.press(native_parts[0])
        logger.debug(f"System-level press: {key} -> {native_parts}")

    def take_screenshot(self, context: Any = None, level: str = None, monitor: int = None) -> bytes:
        """获取截图。根据 _current_level 决定使用 Playwright 还是系统级截图。"""
        effective_level = level or self._current_level
        effective_monitor = monitor or self._current_monitor
        logger.debug(f"take_screenshot: level={effective_level}, monitor={effective_monitor}")
        if effective_level == "system":
            return self._take_system_screenshot(effective_monitor)
        page = context or self._current_page
        if page:
            try:
                screenshot_bytes = _run_async(page.screenshot(type="png"))
                logger.info(f"Playwright screenshot: {len(screenshot_bytes)} bytes")
                return screenshot_bytes
            except Exception as e:
                logger.error(f"Playwright screenshot failed: {e}")
                return b""
        logger.warning("take_screenshot: no page available")
        return b""

    def _take_system_screenshot(self, monitor: int = None) -> bytes:
        """系统级截图（使用 sidecar，截取指定显示器）。

        显示器编号规则（与用户直觉一致）：
        - monitor=1: 主屏幕（left=0 的显示器）
        - monitor=2: 副屏幕（另一个显示器）
        """
        if not SYSTEM_LEVEL_AVAILABLE:
            raise RuntimeError("System-level operations not available (mss/pyautogui not installed)")

        try:
            effective_monitor = monitor or self._current_monitor
            logger.info(f"Taking system-level screenshot (sidecar), monitor={effective_monitor}")

            # 使用 sidecar 截图
            from worker.screen.windows_sidecar import get_windows_sidecar_manager
            manager = get_windows_sidecar_manager(f"web/{effective_monitor}", monitor=effective_monitor)

            data = manager._client.request(
                "snapshot",
                {
                    "session_id": manager._session_id,
                    "format": "jpeg",
                    "quality": 85,
                },
            )
            image_b64 = data.get("image_b64")
            if image_b64:
                import base64
                return base64.b64decode(image_b64)

            raise RuntimeError("sidecar snapshot is empty")
        except Exception as e:
            logger.error(f"System-level screenshot failed: {e}")
            return b""

    def get_screenshot(self, context: Any, use_system_level: bool = True) -> bytes:
        """获取当前页面截图（兼容旧接口）。

        Args:
            context: 执行上下文
            use_system_level: 是否使用系统级截图（默认 True）。
                失败截图场景应使用系统级截图，以便捕获浏览器原生对话框、
                系统弹窗等 Playwright 无法截取的内容。

        Returns:
            bytes: 截图数据
        """
        if use_system_level:
            # 失败截图使用系统级截图，捕获完整屏幕（包括原生对话框）
            return self._take_system_screenshot(self._current_monitor)
        return self.take_screenshot(context)

    # ========== 动作执行 ==========

    def execute_action(self, context: Any, action: Action) -> ActionResult:
        """执行动作。"""
        start_time = time.time()

        try:
            # 重置执行层级和显示器为默认值（确保每个 action 独立控制）
            self._current_level = "browser"
            self._current_monitor = 1

            # 更新当前页面引用
            if context and isinstance(context, Page):
                self._current_page = context

            # 平台特有动作
            if action.action_type == "start_app":
                result = self._action_start_app(action)
            elif action.action_type == "stop_app":
                result = self._action_stop_app(action)
            elif action.action_type == "navigate":
                result = self._action_navigate(action, context)
            elif action.action_type == "new_page":
                result = self._action_new_page(action)
            elif action.action_type == "switched_page":
                result = self._action_switched_page(action)
            elif action.action_type == "close_page":
                result = self._action_close_page(action)
            else:
                # 使用 ActionRegistry 执行通用动作
                executor = ActionRegistry.get(action.action_type)
                if executor:
                    result = executor.execute(self, action, context)
                else:
                    result = ActionResult(
                        number=0,
                        action_type=action.action_type,
                        status=ActionStatus.FAILED,
                        error=f"Unknown action type: {action.action_type}",
                    )

            duration_ms = int((time.time() - start_time) * 1000)
            result.duration_ms = duration_ms
            return result

        except Exception as e:
            exc_type, exc_value, exc_tb = sys.exc_info()
            line_no = exc_tb.tb_lineno if exc_tb else "unknown"
            duration_ms = int((time.time() - start_time) * 1000)
            return ActionResult(
                number=0,
                action_type=action.action_type,
                status=ActionStatus.FAILED,
                duration_ms=duration_ms,
                error=f"Line {line_no}: {e}",
                error_type="其他",
            )

    # ========== 平台特有动作实现 ==========

    def _browser_context_is_valid(self) -> bool:
        """检查浏览器上下文是否仍然有效（未被手动关闭）。

        避免创建测试页面，通过检查现有页面状态来判断。
        """
        if not self._browser_context:
            return False
        try:
            # 检查现有页面状态，避免创建新页面产生副作用
            pages = self._browser_context.pages
            if not pages:
                # 没有页面不一定意味着 context 无效，需要进一步验证
                # 尝试获取 context 的浏览器连接状态（轻量操作）
                # 注意：BrowserContext 没有 closed 属性，但可以通过尝试访问 pages 来间接判断
                return True  # context 存在且 pages 可访问，认为有效

            # 检查是否有未关闭的页面
            for page in pages:
                try:
                    if not page.is_closed():
                        # 有活跃页面，context 一定有效
                        return True
                except Exception:
                    # 页面检查异常，可能页面已被销毁
                    continue

            # 所有页面都已关闭，context 可能仍然有效（可以创建新页面）
            # 但为安全起见，返回 False 触发重启
            logger.info("All pages are closed, context may need restart")
            return False
        except Exception as e:
            logger.info(f"Browser context check failed: {e}")
            return False

    def _reset_browser_state(self) -> None:
        """重置浏览器状态，准备重新启动。

        注意：不清除 _captured_tokens，token 缓存与浏览器生命周期解耦。
        """
        self._started = False
        self._browser_context = None
        self._playwright = None
        self._sessions.clear()
        self._current_page = None
        self._proxy_config = None  # 清除代理配置，下次启动时重新解析
        # 不清除 _captured_tokens，保持跨会话持久化

    def _action_start_app(self, action: Action) -> ActionResult:
        """启动/新建浏览器页面。"""
        browser_name = action.value or self.browser_type

        # 合并 token_headers 参数（追加去重；浏览器已运行时为新增 header 补挂监听）
        self._merge_action_token_headers(action)

        # 尝试复用已有会话
        if self.has_active_session():
            existing_page = self.get_session_context()
            if existing_page:
                try:
                    if not existing_page.is_closed():
                        self._current_page = existing_page
                        logger.info("Reusing existing browser session for start_app")
                        return ActionResult(
                            number=0,
                            action_type="start_app",
                            status=ActionStatus.SUCCESS,
                            output=f"Reused existing page for browser: {browser_name}",
                            context=existing_page,
                        )
                except Exception:
                    logger.info("Existing page check failed, will restart browser")

        # 启动或重试逻辑（最多 2 次）
        for retry in range(BROWSER_START_MAX_ATTEMPTS):
            # 检查并重置无效的 context
            if not self._browser_context_is_valid():
                logger.info(f"Browser context is invalid, resetting... (retry {retry + 1})")
                self._cleanup_failed_browser_start()

            # 启动浏览器
            if not self._browser_context:
                try:
                    # 解析代理和窗口尺寸参数：必须在 _reset_browser_state 之后，
                    # 否则刚解析的参数会被重置逻辑清掉（_reset_browser_state 会清 _proxy_config）
                    # 代理格式："http://user:pass@proxy.example.com:8080"（带认证）或
                    #           "http://proxy.example.com:8080"（无认证）；None 表示禁用代理
                    self._proxy_config = self._parse_proxy_string(action.proxy)
                    self._apply_window_size(action)
                    _run_async(
                        self._async_start(cleanup_residual_processes=retry == 0)
                    )
                    self._started = True
                    logger.info(f"Browser started: {browser_name}")
                except Exception as e:
                    self._cleanup_failed_browser_start()
                    if retry + 1 < BROWSER_START_MAX_ATTEMPTS:
                        logger.warning(f"Browser start failed, retrying once: {e}")
                        continue
                    return ActionResult(
                        number=0,
                        action_type="start_app",
                        status=ActionStatus.FAILED,
                        error=f"Failed to start browser: {e}",
                    )

            # 创建或获取页面
            try:
                pages = self._browser_context.pages
                # 找一个未关闭的页面
                new_page = None
                for p in pages:
                    try:
                        if not p.is_closed():
                            new_page = p
                            break
                    except Exception:
                        continue

                if not new_page:
                    new_page = _run_async(self._browser_context.new_page())

                new_page.set_default_timeout(self.timeout)

                self._sessions["default"] = {
                    "context": self._browser_context,
                    "page": new_page,
                }
                self._current_page = new_page

                return ActionResult(
                    number=0,
                    action_type="start_app",
                    status=ActionStatus.SUCCESS,
                    output=f"Started page for browser: {browser_name}",
                    context=new_page,
                )
            except Exception as e:
                logger.warning(f"Failed to get/create page: {e}")
                # 创建失败，重置后重试
                self._cleanup_failed_browser_start()
                if retry + 1 < BROWSER_START_MAX_ATTEMPTS:
                    logger.info("Browser page creation failed, retrying once")
                    continue
                return ActionResult(
                    number=0,
                    action_type="start_app",
                    status=ActionStatus.FAILED,
                    error=f"Failed to start app: {e}",
                )

        return ActionResult(
            number=0,
            action_type="start_app",
            status=ActionStatus.FAILED,
            error="Unexpected state in start_app",
        )

    def _action_stop_app(self, action: Action) -> ActionResult:
        """关闭浏览器（幂等操作）。"""
        if self.has_active_session():
            try:
                self.close_session()
                return ActionResult(
                    number=0,
                    action_type="stop_app",
                    status=ActionStatus.SUCCESS,
                    output="Closed browser session",
                )
            except Exception as e:
                return ActionResult(
                    number=0,
                    action_type="stop_app",
                    status=ActionStatus.FAILED,
                    error=f"Failed to stop app: {e}",
                )
        else:
            # 幂等操作：无活跃会话时也返回成功（目标已达成）
            return ActionResult(
                number=0,
                action_type="stop_app",
                status=ActionStatus.SUCCESS,
                output="No active session (already closed)",
            )

    def _action_navigate(self, action: Action, context: Any = None) -> ActionResult:
        """导航到 URL。

        使用 wait_until="domcontentloaded" 而不是默认的 "load"，
        避免 JS 文件加载慢导致超时。
        """
        url = action.value
        if not url:
            return ActionResult(
                number=0,
                action_type="navigate",
                status=ActionStatus.FAILED,
                error="URL is required",
            )

        page = context or self._current_page
        if not page:
            return ActionResult(
                number=0,
                action_type="navigate",
                status=ActionStatus.FAILED,
                error="No active page",
            )

        try:
            # 使用 domcontentloaded 而不是默认的 load
            # load 事件等待所有资源加载完成（包括 JS、CSS、图片等）
            # domcontentloaded 只等待 DOM 解析完成，更快且更可靠
            _run_async(page.goto(url, timeout=action.timeout, wait_until="domcontentloaded"))
            return ActionResult(
                number=0,
                action_type="navigate",
                status=ActionStatus.SUCCESS,
                output=page.url,
            )
        except Exception as e:
            return ActionResult(
                number=0,
                action_type="navigate",
                status=ActionStatus.FAILED,
                error=str(e),
            )

    # ========== 页面管理动作 ==========

    def _action_new_page(self, action: Action) -> ActionResult:
        """创建新空白标签页并切换焦点。

        Returns:
            ActionResult: 包含新页面索引和上下文
        """
        # 验证浏览器上下文
        if not self._browser_context:
            return ActionResult(
                number=0,
                action_type="new_page",
                status=ActionStatus.FAILED,
                error="Browser context not available",
            )

        try:
            # 创建新空白页面
            new_page = _run_async(self._browser_context.new_page())
            new_page.set_default_timeout(self.timeout)

            # 激活新页面（确保它在浏览器中实际可见）
            _run_async(new_page.bring_to_front())

            # 更新当前页面引用
            self._current_page = new_page
            self._sessions["default"] = {
                "context": self._browser_context,
                "page": new_page,
            }

            # 获取新页面索引
            index = self._get_page_index(new_page)
            logger.info(f"Created new page {index}")

            return ActionResult(
                number=0,
                action_type="new_page",
                status=ActionStatus.SUCCESS,
                output=f"Created new page {index}",
                context=new_page,
            )
        except Exception as e:
            return ActionResult(
                number=0,
                action_type="new_page",
                status=ActionStatus.FAILED,
                error=f"Failed to create new page: {e}",
            )

    def _get_page_index(self, page: Page) -> int:
        """获取页面在有效页面列表中的索引（从 1 开始）。

        Args:
            page: 目标页面

        Returns:
            页面索引（从 1 开始），如果页面不在列表中或已关闭返回 0
        """
        if not self._browser_context or not page:
            return 0

        try:
            if page.is_closed():
                return 0
        except Exception:
            return 0

        pages = [p for p in self._browser_context.pages if not p.is_closed()]
        for i, p in enumerate(pages):
            if p == page:
                return i + 1
        return 0

    def _action_switched_page(self, action: Action) -> ActionResult:
        """切换到指定页面。

        Args:
            action: 动作参数，value 为页面索引（从 1 开始）

        Returns:
            ActionResult: 动作执行结果
        """
        # 验证浏览器上下文
        if not self._browser_context:
            return ActionResult(
                number=0,
                action_type="switched_page",
                status=ActionStatus.FAILED,
                error="Browser context not available",
            )

        # 解析索引
        if not action.value:
            return ActionResult(
                number=0,
                action_type="switched_page",
                status=ActionStatus.FAILED,
                error="Page index is required",
            )

        try:
            index = int(action.value)
        except (ValueError, TypeError):
            return ActionResult(
                number=0,
                action_type="switched_page",
                status=ActionStatus.FAILED,
                error=f"Invalid page index: {action.value}",
            )

        # 获取有效页面列表
        pages = [p for p in self._browser_context.pages if not p.is_closed()]

        # 验证范围
        if index < 1 or index > len(pages):
            return ActionResult(
                number=0,
                action_type="switched_page",
                status=ActionStatus.FAILED,
                error=f"Page index {index} out of range, only {len(pages)} pages available",
            )

        # 切换页面
        target_page = pages[index - 1]

        # 激活目标页面（让它在浏览器中实际可见）
        _run_async(target_page.bring_to_front())

        # 更新当前页面引用
        self._current_page = target_page
        self._sessions["default"] = {
            "context": self._browser_context,
            "page": target_page,
        }

        logger.info(f"Switched to page {index}")
        return ActionResult(
            number=0,
            action_type="switched_page",
            status=ActionStatus.SUCCESS,
            output=f"Switched to page {index}",
            context=target_page,
        )

    def _action_close_page(self, action: Action) -> ActionResult:
        """关闭当前页面并自动切换焦点。

        Args:
            action: 动作参数

        Returns:
            ActionResult: 动作执行结果
        """
        # 验证浏览器上下文
        if not self._browser_context:
            return ActionResult(
                number=0,
                action_type="close_page",
                status=ActionStatus.FAILED,
                error="Browser context not available",
            )

        # 验证当前页面
        if not self._current_page:
            return ActionResult(
                number=0,
                action_type="close_page",
                status=ActionStatus.FAILED,
                error="No active page to close",
            )

        # 获取有效页面列表
        pages = [p for p in self._browser_context.pages if not p.is_closed()]

        # 不允许关闭最后一页
        if len(pages) <= 1:
            return ActionResult(
                number=0,
                action_type="close_page",
                status=ActionStatus.FAILED,
                error="Cannot close the last page",
            )

        # 关闭当前页面
        old_index = self._get_page_index(self._current_page)
        try:
            _run_async(self._current_page.close())
            logger.info(f"Closed page {old_index}")
        except Exception as e:
            return ActionResult(
                number=0,
                action_type="close_page",
                status=ActionStatus.FAILED,
                error=f"Failed to close page: {e}",
            )

        # 刷新页面列表，找到新的焦点页面
        pages = [p for p in self._browser_context.pages if not p.is_closed()]
        if not pages:
            return ActionResult(
                number=0,
                action_type="close_page",
                status=ActionStatus.FAILED,
                error="No pages available after close",
            )

        # 更新状态（取第一个有效页面作为新焦点）
        new_page = pages[0]
        new_index = self._get_page_index(new_page)
        self._current_page = new_page
        self._sessions["default"] = {
            "context": self._browser_context,
            "page": new_page,
        }

        logger.info(f"Auto switched to page {new_index}")
        return ActionResult(
            number=0,
            action_type="close_page",
            status=ActionStatus.SUCCESS,
            output=f"Closed page {old_index}, now on page {new_index}",
            context=new_page,
        )

    def clear_browser_data(self) -> None:
        """清理整个浏览器数据目录。

        删除范围：
        - data/chrome_profile（整个目录）

        这会导致：
        - 清除所有 Cookie、Local Storage、Session Storage
        - 清除所有缓存（HTTP 缓存、代码缓存）
        - 清除登录状态（需要重新登录）
        - 清除浏览器设置

        边界处理：
        - 目录不存在时直接返回（幂等）
        - 浏览器进程占用时跳过清理，记录警告日志
        """
        user_data_dir = self._get_user_data_dir()

        if not os.path.exists(user_data_dir):
            logger.debug("User data dir not exists, skip data clear")
            return

        # 检查浏览器是否在运行（通过检查 context 是否有效）
        if self._browser_context:
            logger.warning("Browser is running, skip data clear to avoid lock")
            return

        try:
            shutil.rmtree(user_data_dir, ignore_errors=True)
            logger.info(f"Cleared browser data: {user_data_dir}")
        except Exception as e:
            logger.warning(f"Failed to clear browser data {user_data_dir}: {e}")


def _web_take_system_screenshot_sidecar(self, monitor: int = None) -> bytes:
    """使用 Rust sidecar 获取系统级截图。"""
    try:
        from worker.screen.windows_sidecar import get_windows_sidecar_manager

        effective_monitor = monitor or self._current_monitor
        session_id = f"web/system/{id(self)}/{effective_monitor}"
        manager = get_windows_sidecar_manager(session_id, monitor=effective_monitor)
        return manager.get_frame_jpeg()
    except Exception as exc:
        logger.error("Sidecar system screenshot failed, fallback to pyautogui: %s", exc)
        screenshot = pyautogui.screenshot()
        buffer = io.BytesIO()
        screenshot.save(buffer, format="PNG")
        return buffer.getvalue()


WebPlatformManager._take_system_screenshot = _web_take_system_screenshot_sidecar


