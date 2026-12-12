"""
设置窗口模块。

PyQt5 实现的配置设置对话框，采用简洁现代的设计风格。
"""

import logging
import os
import re

import yaml
from PyQt5.QtCore import QEvent, QSize, Qt
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from worker.config import (
    merge_namespace_overrides,
    normalize_namespace_overrides,
    update_namespace_overrides_block,
)
from worker.constants import LOG_LEVEL_OPTIONS

logger = logging.getLogger(__name__)

# 可单独指定命名空间的平台，顺序与"设备发现"一行的勾选框一致。
NAMESPACE_PLATFORMS = {
    "android": "Android",
    "ios": "iOS",
    "harmony_mobile": "鸿蒙移动",
    "harmony_pc": "鸿蒙 PC",
}
# 归属区的最大高度，设备多时在区内滚动，窗口不会被越撑越高。
NAMESPACE_SECTION_MAX_HEIGHT = 220
# 归属行的命名空间输入框宽度；标签（平台、设备）的宽度上限，要给纵向滚动条留出位置，超出部分中间省略。
NAMESPACE_FIELD_WIDTH = 200
NAMESPACE_LABEL_MAX_WIDTH = 210
# 窗口高度不超过屏幕时预留的余量（任务栏、窗口边框）。
NAMESPACE_SCREEN_MARGIN = 40


def _available_screen_height() -> int | None:
    """主屏的可用高度；取不到屏幕时返回 None。"""
    screen = QApplication.primaryScreen()
    return screen.availableGeometry().height() if screen else None


class _FixedHeightScrollArea(QScrollArea):
    """定高的滚动区：sizeHint 只报设定的高度。

    QScrollArea 默认把 sizeHint 报成内容高度，窗口会跟着内容被撑高。
    """

    def sizeHint(self) -> QSize:  # noqa: N802 -- Qt 框架回调固定命名
        return QSize(super().sizeHint().width(), self.minimumHeight())


class SettingsWindow(QDialog):
    """设置窗口。"""

    def __init__(self, icon_path: str = None, parent=None, device_provider=None):
        super().__init__(parent)
        # 内部自动获取用户配置路径
        from worker.config import get_user_config_path
        self.config_path = get_user_config_path()
        self._config = self._load_config()

        # 返回 {平台: [设备字典]} 的回调，用于列出可单独指定命名空间的设备。
        self._device_provider = device_provider

        # 设置窗口图标
        if icon_path:
            self.setWindowIcon(QIcon(icon_path))

        self._init_namespace_state()
        self._setup_ui()
        self._apply_styles()
        self._load_values()

    def _init_namespace_state(self) -> None:
        """读取已配置的命名空间归属和当前设备，作为归属区的初始状态。"""
        worker = self._config.get("worker") or {}
        self._existing_overrides = normalize_namespace_overrides(worker.get("namespace_overrides"))

        # 归属区所有输入框的值：平台 → 命名空间，(平台, 设备ID) → 命名空间，空串表示沿用上一级。
        self._ns_values = {"platforms": {}, "devices": {}}
        for key, value in self._existing_overrides.items():
            if "/" in key:
                platform, device_id = key.split("/", 1)
                self._ns_values["devices"][(platform, device_id)] = value
            else:
                self._ns_values["platforms"][key] = value

        self._devices = self._load_devices()
        self._namespace_groups = {}
        self._platform_ns_inputs = {}
        self._device_ns_inputs = {}

    def _load_devices(self) -> dict[str, list[dict]]:
        """获取当前已连接的设备快照；Worker 未运行或读取失败时返回空。"""
        if not self._device_provider:
            return {}
        try:
            return self._device_provider() or {}
        except Exception as e:
            logger.warning(f"Failed to load devices for namespace settings: {e}")
            return {}

    def _load_config(self) -> dict:
        """加载配置文件。

        优先从根目录 config/worker.yaml 读取，
        若不存在则从 _internal/config/worker.yaml 复制一份。
        """
        from worker.config import (
            _remove_legacy_config_sections,
            get_default_template_path,
            get_user_config_path,
        )

        config_path = get_user_config_path()

        # 用户配置不存在，从默认模板复制
        if not os.path.exists(config_path):
            default_template = get_default_template_path()
            if os.path.exists(default_template):
                self._copy_default_config(default_template, config_path)
                logger.info(f"Default config copied to: {config_path}")

        if not os.path.exists(self.config_path):
            return {}

        _remove_legacy_config_sections(self.config_path)

        # 尝试多种编码
        # 兼容旧安装器在 Windows PowerShell 5.1 下生成的 UTF-16 配置。
        encodings = ["utf-8-sig", "utf-16", "gbk", "gb18030"]
        data = None
        last_error = None

        for encoding in encodings:
            try:
                with open(self.config_path, encoding=encoding) as f:
                    data = yaml.safe_load(f) or {}
                logger.info(f"Config loaded successfully with {encoding} encoding")
                return data
            except UnicodeDecodeError as e:
                last_error = f"编码错误 ({encoding}): {e}"
                logger.warning(f"Failed to load config with {encoding}: {e}")
                continue
            except yaml.YAMLError as e:
                last_error = f"YAML 格式错误: {e}"
                logger.error(f"YAML parse error: {e}")
                break
            except Exception as e:
                last_error = f"读取失败: {e}"
                logger.error(f"Failed to load config: {e}")
                break

        # 加载失败时弹出提示
        if data is None and last_error:
            QMessageBox.warning(
                self,
                "配置加载失败",
                f"无法加载配置文件:\n{self.config_path}\n\n错误: {last_error}\n\n将使用默认值，保存时会覆盖原有配置。"
            )

        return {}

    def _copy_default_config(self, src: str, dst: str) -> None:
        """复制默认配置模板到用户配置路径。

        Args:
            src: 默认配置模板路径
            dst: 用户配置文件路径
        """
        import shutil
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        logger.info(f"Default config copied from {src} to {dst}")

    def _setup_ui(self):
        """设置界面。"""
        self.setWindowTitle("设置")
        self.setMinimumWidth(500)
        self.setMinimumHeight(540)
        self.setModal(True)

        # 移除右上角问号按钮，保留关闭按钮
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint | Qt.CustomizeWindowHint | Qt.WindowCloseButtonHint | Qt.WindowTitleHint)

        # 主布局
        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        layout.setContentsMargins(30, 25, 30, 25)

        # 标题
        title_label = QLabel("配置参数")
        title_label.setStyleSheet("font-size: 18px; font-weight: bold; color: #333333;")
        layout.addWidget(title_label)

        # 配置项网格
        grid = QGridLayout()
        grid.setSpacing(12)
        grid.setColumnStretch(1, 1)

        row = 0

        # IP 地址
        grid.addWidget(self._create_label("IP 地址"), row, 0)
        self.ip_input = QLineEdit()
        self.ip_input.setPlaceholderText("自动获取")
        grid.addWidget(self.ip_input, row, 1)
        row += 1

        # 端口
        grid.addWidget(self._create_label("端口"), row, 0)
        self.port_input = QLineEdit()
        self.port_input.setPlaceholderText("8088")
        grid.addWidget(self.port_input, row, 1)
        row += 1

        # 默认命名空间
        grid.addWidget(self._create_label("默认命名空间"), row, 0)
        self.namespace_input = QLineEdit()
        self.namespace_input.setPlaceholderText("meeting_public")
        # 归属区的占位文字要显示沿用的是哪个默认命名空间。
        self.namespace_input.textChanged.connect(self._refresh_placeholders)
        grid.addWidget(self.namespace_input, row, 1)
        row += 1

        # 分隔线
        line1 = QFrame()
        line1.setFrameShape(QFrame.HLine)
        line1.setStyleSheet("background-color: #e8e8e8;")
        line1.setFixedHeight(1)
        grid.addWidget(line1, row, 0, 1, 3)
        row += 1

        # 平台 API
        grid.addWidget(self._create_label("平台 API"), row, 0)
        self.platform_api_input = QLineEdit()
        self.platform_api_input.setPlaceholderText("http://...")
        grid.addWidget(self.platform_api_input, row, 1)
        row += 1

        # OCR 服务
        grid.addWidget(self._create_label("OCR 服务"), row, 0)
        self.ocr_service_input = QLineEdit()
        self.ocr_service_input.setPlaceholderText("http://...")
        grid.addWidget(self.ocr_service_input, row, 1)
        row += 1

        # 分隔线
        line2 = QFrame()
        line2.setFrameShape(QFrame.HLine)
        line2.setStyleSheet("background-color: #e8e8e8;")
        line2.setFixedHeight(1)
        grid.addWidget(line2, row, 0, 1, 3)
        row += 1

        # 日志级别
        grid.addWidget(self._create_label("日志级别"), row, 0)
        self.log_level_combo = QComboBox()
        self.log_level_combo.addItems(LOG_LEVEL_OPTIONS)
        grid.addWidget(self.log_level_combo, row, 1)
        row += 1

        # 设备发现开关（同一行，紧凑排列）
        discover_label = self._create_label("设备发现")
        discover_row = QHBoxLayout()
        discover_row.setSpacing(20)
        discover_row.addWidget(discover_label)

        self.discover_android_checkbox = QCheckBox("Android")
        self.discover_android_checkbox.setStyleSheet("font-size: 14px; color: #555555;")
        discover_row.addWidget(self.discover_android_checkbox)

        self.discover_ios_checkbox = QCheckBox("iOS")
        self.discover_ios_checkbox.setStyleSheet("font-size: 14px; color: #555555;")
        discover_row.addWidget(self.discover_ios_checkbox)

        self.discover_harmony_mobile_checkbox = QCheckBox("鸿蒙移动")
        self.discover_harmony_mobile_checkbox.setStyleSheet("font-size: 14px; color: #555555;")
        discover_row.addWidget(self.discover_harmony_mobile_checkbox)

        self.discover_harmony_pc_checkbox = QCheckBox("鸿蒙 PC")
        self.discover_harmony_pc_checkbox.setStyleSheet("font-size: 14px; color: #555555;")
        discover_row.addWidget(self.discover_harmony_pc_checkbox)

        discover_row.addStretch()
        grid.addLayout(discover_row, row, 0, 1, 3)

        row += 1

        # 命名空间归属：勾选设备发现后，可把该平台或单台设备注册到其它命名空间。
        # 设备多时在区内滚动，窗口高度有上限。
        self._discover_checkboxes = {
            "android": self.discover_android_checkbox,
            "ios": self.discover_ios_checkbox,
            "harmony_mobile": self.discover_harmony_mobile_checkbox,
            "harmony_pc": self.discover_harmony_pc_checkbox,
        }
        for checkbox in self._discover_checkboxes.values():
            checkbox.stateChanged.connect(self._refresh_namespace_section)

        grid.addWidget(self._create_label("命名空间归属"), row, 0)
        self.namespace_hint = self._create_hint_label("")
        grid.addWidget(self.namespace_hint, row, 1)
        row += 1

        # 归属行整行铺满，设备名和命名空间输入框都有足够宽度。
        # 各平台的行在打开窗口时一次建好，勾选只切换显示：窗口可见时新加入布局的控件要等事件循环
        # 跑过一轮才计入尺寸，销毁重建会让归属区的高度瞬间算成 0。
        # 平台分组之间的间距比行间距大，便于看出哪几行属于同一个平台。
        self.namespace_layout = QVBoxLayout()
        self.namespace_layout.setContentsMargins(0, 0, 0, 0)
        self.namespace_layout.setSpacing(14)
        self.namespace_body = QWidget()
        self.namespace_body.setLayout(self.namespace_layout)
        for platform in NAMESPACE_PLATFORMS:
            group = self._build_namespace_group(platform)
            self._namespace_groups[platform] = group
            self.namespace_layout.addWidget(group)
        # 归属区以外的窗口高度，显示时才能量准（见 showEvent）。
        self._namespace_rest_height = 0
        self.namespace_scroll = _FixedHeightScrollArea()
        self.namespace_scroll.setWidgetResizable(True)
        self.namespace_scroll.setFrameShape(QFrame.NoFrame)
        self.namespace_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.namespace_scroll.setWidget(self.namespace_body)
        grid.addWidget(self.namespace_scroll, row, 0, 1, 3)
        row += 1

        # 分隔线
        line3 = QFrame()
        line3.setFrameShape(QFrame.HLine)
        line3.setStyleSheet("background-color: #e8e8e8;")
        line3.setFixedHeight(1)
        grid.addWidget(line3, row, 0, 1, 3)
        row += 1

        # 开机自启开关
        grid.addWidget(self._create_label("开机自启"), row, 0)
        self.autostart_checkbox = QCheckBox("开机时自动启动 Worker")
        self.autostart_checkbox.setStyleSheet("font-size: 14px; color: #555555;")
        grid.addWidget(self.autostart_checkbox, row, 1)
        row += 1

        layout.addLayout(grid)

        # 弹性空间
        layout.addStretch()

        # 按钮区域
        button_layout = QHBoxLayout()
        button_layout.setSpacing(15)

        cancel_button = QPushButton("取消")
        cancel_button.setFixedSize(100, 36)
        cancel_button.setObjectName("cancelBtn")
        cancel_button.clicked.connect(self.reject)
        button_layout.addWidget(cancel_button)

        button_layout.addStretch()

        save_button = QPushButton("保存并重启")
        save_button.setFixedSize(120, 36)
        save_button.setObjectName("saveBtn")
        save_button.clicked.connect(self._on_save)
        save_button.setDefault(True)
        button_layout.addWidget(save_button)

        layout.addLayout(button_layout)

    def _create_label(self, text: str) -> QLabel:
        """创建标签。"""
        label = QLabel(text)
        label.setStyleSheet("color: #555555; font-size: 14px;")
        return label

    def _apply_styles(self):
        """应用样式。"""
        self.setStyleSheet("""
            QDialog {
                background-color: #ffffff;
            }
            QLineEdit {
                border: 1px solid #d0d0d0;
                border-radius: 6px;
                padding: 8px 12px;
                background-color: #fafafa;
                font-size: 14px;
                color: #333333;
            }
            QLineEdit:focus {
                border: 2px solid #1a73e8;
                background-color: #ffffff;
            }
            QComboBox {
                border: 1px solid #d0d0d0;
                border-radius: 6px;
                padding: 8px 12px;
                background-color: #fafafa;
                font-size: 14px;
                color: #333333;
            }
            QComboBox:focus {
                border: 2px solid #1a73e8;
            }
            QComboBox::drop-down {
                border: none;
                width: 30px;
            }
            QComboBox::down-arrow {
                width: 14px;
                height: 14px;
            }
            QScrollArea {
                background-color: transparent;
            }
            QScrollArea > QWidget > QWidget {
                background-color: transparent;
            }
            QPushButton {
                border: 1px solid #d0d0d0;
                border-radius: 6px;
                padding: 8px 20px;
                font-size: 14px;
                background-color: #f5f5f5;
                color: #333333;
            }
            QPushButton:hover {
                background-color: #e8e8e8;
                border: 1px solid #b0b0b0;
            }
            QPushButton:pressed {
                background-color: #d8d8d8;
            }
            QPushButton#cancelBtn {
                background-color: #f5f5f5;
                color: #333333;
                border: 1px solid #d0d0d0;
            }
            QPushButton#cancelBtn:hover {
                background-color: #e8e8e8;
                border: 1px solid #b0b0b0;
            }
            QPushButton#saveBtn {
                background-color: #1a73e8;
                color: #ffffff;
                border: 1px solid #1a73e8;
            }
            QPushButton#saveBtn:hover {
                background-color: #1557b0;
                border: 1px solid #1557b0;
            }
            QPushButton#saveBtn:pressed {
                background-color: #0d47a1;
            }
        """)

    def _load_values(self):
        """从配置加载值。"""
        worker = self._config.get("worker", {})
        external = self._config.get("external_services", {})

        ip = worker.get("ip")
        if ip:
            self.ip_input.setText(ip)

        port = worker.get("port", 8088)
        self.port_input.setText(str(port))

        namespace = worker.get("namespace", "meeting_public")
        self.namespace_input.setText(namespace)

        platform_api = external.get("platform_api", "")
        self.platform_api_input.setText(platform_api)

        ocr_service = external.get("ocr_service", "")
        self.ocr_service_input.setText(ocr_service)

        from worker.config import load_log_level

        log_level = load_log_level()
        index = self.log_level_combo.findText(log_level)
        if index >= 0:
            self.log_level_combo.setCurrentIndex(index)

        # 设备发现开关
        discover_android = worker.get("discover_android_devices", False)
        self.discover_android_checkbox.setChecked(discover_android)

        discover_ios = worker.get("discover_ios_devices", False)
        self.discover_ios_checkbox.setChecked(discover_ios)

        discover_harmony_mobile = worker.get("discover_harmony_mobile_devices", False)
        discover_harmony_pc = worker.get("discover_harmony_pc_devices", False)
        self.discover_harmony_mobile_checkbox.setChecked(discover_harmony_mobile)
        self.discover_harmony_pc_checkbox.setChecked(discover_harmony_pc)

        # 开机自启
        from common.autostart import is_enabled
        self.autostart_checkbox.setChecked(is_enabled())

        self._refresh_namespace_section()

    # ========== 命名空间归属 ==========

    def _namespace_devices(self, platform: str) -> list[tuple[str, str]]:
        """返回归属区要显示的设备：(设备ID, 展示名)。

        当前已连接的设备，加上已有设备级规则但此刻未连接的设备（否则无法查看或清除）。
        """
        devices: dict[str, str] = {}
        items = self._devices.get(platform)
        for item in items if isinstance(items, list) else []:
            device_id = item.get("udid") or item.get("device_id")
            status = str(item.get("connection_status", "")).lower()
            if not device_id or status in ("disconnected", "offline"):
                continue
            devices[device_id] = "  ".join(str(part) for part in (item.get("name"), item.get("model")) if part)

        prefix = f"{platform}/"
        for key in self._existing_overrides:
            if key.startswith(prefix):
                devices.setdefault(key[len(prefix):], "")
        return list(devices.items())

    def _build_namespace_group(self, platform: str) -> QWidget:
        """建好一个平台的归属行：平台行 + 每台设备一行。打开窗口时调用一次，之后只切换显示。"""
        group = QWidget()
        rows = QGridLayout(group)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(8)
        rows.setColumnStretch(0, 1)

        field = self._new_namespace_field(self._ns_values["platforms"].get(platform, ""))
        field.textChanged.connect(self._sync_namespace_values)
        self._platform_ns_inputs[platform] = field
        # 平台标签和设备标签用同样的宽度上限，各平台的输入框才能对在同一列。
        platform_label = self._create_label(f"{NAMESPACE_PLATFORMS[platform]} · 全部设备")
        platform_label.setMaximumWidth(NAMESPACE_LABEL_MAX_WIDTH)
        rows.addWidget(platform_label, 0, 0)
        rows.addWidget(field, 0, 1)

        devices = self._namespace_devices(platform)
        if not devices:
            # 占满整行，避免长提示把标签列撑宽、挤出输入框。
            rows.addWidget(self._create_hint_label("暂未发现设备，新勾选的平台需保存重启后才会发现"), 1, 0, 1, 2)

        for row, (device_id, name) in enumerate(devices, start=1):
            device_field = self._new_namespace_field(self._ns_values["devices"].get((platform, device_id), ""))
            device_field.textChanged.connect(self._sync_namespace_values)
            self._device_ns_inputs[(platform, device_id)] = device_field
            rows.addWidget(self._create_device_label(device_id, name), row, 0)
            rows.addWidget(device_field, row, 1)
        return group

    def _shown_platforms(self) -> list[str]:
        """勾选了设备发现的平台，也就是归属区当前显示的平台。"""
        return [platform for platform, checkbox in self._discover_checkboxes.items() if checkbox.isChecked()]

    def _refresh_namespace_section(self) -> None:
        """按勾选状态显示对应平台的归属行，并同步提示文字和归属区高度。"""
        shown = self._shown_platforms()
        for platform, group in self._namespace_groups.items():
            group.setVisible(platform in shown)
        self.namespace_hint.setText(
            "留空沿用上一级（平台用默认，设备用所属平台）"
            if shown
            else "勾选上方「设备发现」后可为对应平台或设备指定"
        )
        self._refresh_placeholders()
        self._fit_namespace_scroll()

    def _sync_namespace_values(self) -> None:
        """把归属区输入框的值写回内存，并刷新占位文字。"""
        for platform, field in self._platform_ns_inputs.items():
            self._ns_values["platforms"][platform] = field.text().strip()
        for key, field in self._device_ns_inputs.items():
            self._ns_values["devices"][key] = field.text().strip()
        self._refresh_placeholders()

    def _refresh_placeholders(self) -> None:
        """占位文字显示留空时沿用的是哪个命名空间，随默认值和平台值实时变化。"""
        default_namespace = self.namespace_input.text().strip()
        for platform, field in self._platform_ns_inputs.items():
            platform_namespace = field.text().strip()
            field.setPlaceholderText(self._inherit_text("默认", default_namespace))
            for (device_platform, _), device_field in self._device_ns_inputs.items():
                if device_platform != platform:
                    continue
                if platform_namespace:
                    device_field.setPlaceholderText(self._inherit_text("平台", platform_namespace))
                else:
                    device_field.setPlaceholderText(self._inherit_text("默认", default_namespace))

    @staticmethod
    def _inherit_text(level: str, namespace: str) -> str:
        return f"同{level}：{namespace}" if namespace else f"同{level}"

    def _fit_namespace_scroll(self) -> None:
        """归属区高度跟随内容；超过上限、或窗口会高过屏幕时，在区内滚动。"""
        content_height = self.namespace_body.sizeHint().height()
        previous_height = self.namespace_scroll.minimumHeight()

        max_height = NAMESPACE_SECTION_MAX_HEIGHT
        screen_height = _available_screen_height()
        if self._namespace_rest_height and screen_height:
            max_height = min(max_height, screen_height - self._namespace_rest_height - NAMESPACE_SCREEN_MARGIN)
        height = max(0, min(content_height, max_height))
        self.namespace_scroll.setFixedHeight(height)

        if not self._namespace_rest_height:
            return
        # 窗口不会自动跟随归属区：先让布局吃到新的高度，再把窗口调到刚好装下。
        # 被手动拉高的部分保留；首次显示时窗口也可能比内容矮（Qt 只给到屏幕的 2/3），这里一并撑开。
        QApplication.sendPostedEvents(self, QEvent.LayoutRequest)
        extra = max(0, self.height() - self._namespace_rest_height - previous_height)
        target = self._namespace_rest_height + height + extra
        if self.height() != target:
            self.resize(self.width(), target)

    def showEvent(self, event) -> None:  # noqa: N802 -- Qt 框架回调固定命名
        super().showEvent(event)
        # 显示之前布局缓存不可靠；显示时布局已生效，按实际尺寸记下归属区以外的窗口高度。
        self._namespace_rest_height = self.layout().sizeHint().height() - self.namespace_scroll.minimumHeight()
        self._fit_namespace_scroll()

    def _collect_namespace_overrides(self) -> dict[str, str]:
        """把归属区的值合并回 namespace_overrides，未勾选的平台保持原样。"""
        self._sync_namespace_values()
        shown = self._shown_platforms()
        return merge_namespace_overrides(
            self._existing_overrides,
            {platform: self._ns_values["platforms"].get(platform, "") for platform in shown},
            {key: value for key, value in self._ns_values["devices"].items() if key[0] in shown},
        )

    @staticmethod
    def _create_hint_label(text: str) -> QLabel:
        hint = QLabel(text)
        hint.setStyleSheet("color: #999999; font-size: 12px;")
        return hint

    @staticmethod
    def _new_namespace_field(text: str) -> QLineEdit:
        field = QLineEdit()
        field.setFixedWidth(NAMESPACE_FIELD_WIDTH)
        field.setText(text)
        return field

    @staticmethod
    def _create_device_label(device_id: str, name: str) -> QLabel:
        full_text = f"{device_id}  {name}" if name else device_id
        label = QLabel()
        label.setStyleSheet("color: #777777; font-size: 13px;")
        # 设备行相对平台行缩进；限宽并中间省略，过长的设备名不挤压输入框，完整内容在悬停提示里。
        # 缩进用 setIndent：QLabel 把 setContentsMargins 当作自身 margin，会让布局按内容区对齐而错位。
        label.setIndent(12)
        label.setMaximumWidth(NAMESPACE_LABEL_MAX_WIDTH)
        label.ensurePolished()
        label.setText(label.fontMetrics().elidedText(full_text, Qt.ElideMiddle, NAMESPACE_LABEL_MAX_WIDTH - 12))
        label.setToolTip(full_text)
        return label

    def _validate(self) -> bool:
        """验证输入。"""
        port_text = self.port_input.text().strip()
        if not port_text:
            logger.warning("Validation failed: port is empty")
            self._show_warning("端口不能为空")
            return False
        try:
            port = int(port_text)
            if port < 1 or port > 65535:
                logger.warning(f"Validation failed: port range {port}")
                self._show_warning("端口范围应为 1-65535")
                return False
        except ValueError:
            logger.warning(f"Validation failed: port not number {port_text}")
            self._show_warning("端口应为数字")
            return False

        ip_text = self.ip_input.text().strip()
        if ip_text:
            ipv4_pattern = r"^(\d{1,3}\.){3}\d{1,3}$"
            if not re.match(ipv4_pattern, ip_text):
                logger.warning(f"Validation failed: invalid IP {ip_text}")
                self._show_warning("IP 格式错误")
                return False

        namespace_text = self.namespace_input.text().strip()
        if not namespace_text:
            logger.warning("Validation failed: namespace empty")
            self._show_warning("命名空间不能为空")
            return False

        url_pattern = r"^https?://.+"

        platform_api_text = self.platform_api_input.text().strip()
        if not platform_api_text:
            logger.warning("Validation failed: platform API empty")
            self._show_warning("平台 API 不能为空")
            return False
        if not re.match(url_pattern, platform_api_text):
            logger.warning(f"Validation failed: invalid platform API {platform_api_text}")
            self._show_warning("平台 API 格式错误")
            return False

        ocr_service_text = self.ocr_service_input.text().strip()
        if not ocr_service_text:
            logger.warning("Validation failed: OCR service empty")
            self._show_warning("OCR 服务不能为空")
            return False
        if not re.match(url_pattern, ocr_service_text):
            logger.warning(f"Validation failed: invalid OCR service {ocr_service_text}")
            self._show_warning("OCR 服务格式错误")
            return False

        return True

    def _show_warning(self, message: str) -> None:
        """显示警告提示对话框。"""
        QMessageBox.warning(self, "配置验证", message)

    def _on_save(self):
        """保存按钮点击。"""
        if not self._validate():
            return

        # 开机自启：写 db + 同步注册表（独立于 worker.yaml）
        try:
            from common.autostart import set_enabled
            set_enabled(self.autostart_checkbox.isChecked())
        except Exception as e:
            logger.warning(f"保存开机自启设置失败: {e}")
            # 不阻断，继续保存其它配置

        namespace_overrides = self._collect_namespace_overrides()

        # Read original file content to preserve comments and format
        original_content = ""
        try:
            if os.path.exists(self.config_path):
                original_content = self._read_config_content()
                logger.info("Config file read successfully")
        except Exception as e:
            logger.error(f"Failed to read config file: {e}")

        if original_content:
            # Update specific fields using string replacement (preserve comments)
            original_content = self._update_yaml_value(original_content, "ip", self.ip_input.text().strip() or "null")
            original_content = self._update_yaml_value(original_content, "port", self.port_input.text().strip())
            original_content = self._update_yaml_value(original_content, "namespace", self.namespace_input.text().strip())
            original_content = self._update_yaml_value(original_content, "platform_api", self.platform_api_input.text().strip())
            original_content = self._update_yaml_value(original_content, "ocr_service", self.ocr_service_input.text().strip())
            original_content = self._update_yaml_value(original_content, "discover_android_devices", "true" if self.discover_android_checkbox.isChecked() else "false")
            original_content = self._update_yaml_value(original_content, "discover_ios_devices", "true" if self.discover_ios_checkbox.isChecked() else "false")
            original_content = self._update_yaml_value(original_content, "discover_harmony_mobile_devices", "true" if self.discover_harmony_mobile_checkbox.isChecked() else "false")
            original_content = self._update_yaml_value(original_content, "discover_harmony_pc_devices", "true" if self.discover_harmony_pc_checkbox.isChecked() else "false")
            original_content = update_namespace_overrides_block(original_content, namespace_overrides)

            try:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    f.write(original_content)
                from worker.config import save_log_level

                save_log_level(self.log_level_combo.currentText())
                logger.info(f"Configuration saved: {self.config_path}")
                QMessageBox.information(self, "保存成功", "配置已保存，程序将重启以应用新配置。")
                self.accept()
            except Exception as e:
                logger.error(f"Failed to save config: {e}")
                QMessageBox.warning(self, "保存失败", f"无法保存配置文件:\n{self.config_path}\n\n错误: {e}")
        else:
            # Fallback: create new config if original file doesn't exist
            self._config.setdefault("worker", {})
            self._config["worker"]["ip"] = self.ip_input.text().strip() or None
            self._config["worker"]["port"] = int(self.port_input.text().strip())
            self._config["worker"]["namespace"] = self.namespace_input.text().strip()
            if namespace_overrides:
                self._config["worker"]["namespace_overrides"] = namespace_overrides
            else:
                self._config["worker"].pop("namespace_overrides", None)
            self._config["worker"]["discover_android_devices"] = self.discover_android_checkbox.isChecked()
            self._config["worker"]["discover_ios_devices"] = self.discover_ios_checkbox.isChecked()
            self._config["worker"]["discover_harmony_mobile_devices"] = self.discover_harmony_mobile_checkbox.isChecked()
            self._config["worker"]["discover_harmony_pc_devices"] = self.discover_harmony_pc_checkbox.isChecked()

            self._config.setdefault("external_services", {})
            self._config["external_services"]["platform_api"] = self.platform_api_input.text().strip()
            self._config["external_services"]["ocr_service"] = self.ocr_service_input.text().strip()

            try:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    yaml.dump(self._config, f, allow_unicode=True, default_flow_style=False, sort_keys=False)
                from worker.config import save_log_level

                save_log_level(self.log_level_combo.currentText())
                logger.info(f"Configuration saved: {self.config_path}")
                QMessageBox.information(self, "保存成功", "配置已保存，程序将重启以应用新配置。")
                self.accept()
            except Exception as e:
                logger.error(f"Failed to save config: {e}")
                QMessageBox.warning(self, "保存失败", f"无法保存配置文件:\n{self.config_path}\n\n错误: {e}")

    def _update_yaml_value(self, content: str, key: str, value: str) -> str:
        """Update YAML value while preserving comments and format.

        Uses simple string replacement to update specific key values.
        """
        import re

        # Boolean values should not be quoted
        if value in ("true", "false"):
            # Keep boolean value without quotes
            pass
        elif value != "null" and not value.isdigit() and not value.startswith('"'):
            # Quote string values (except null, numbers, and already quoted)
            value = f'"{value}"'

        # Pattern: match "  key: value" (with possible comment after)
        # Handles: key: value, key: "value", key: null
        pattern = rf'^(\s+){key}:\s*([^\s#]+)(\s*(#.*)?)$'

        lines = content.split('\n')
        updated = False
        for i, line in enumerate(lines):
            match = re.match(pattern, line)
            if match:
                indent = match.group(1)
                comment_part = match.group(3) or ""
                lines[i] = f"{indent}{key}: {value}{comment_part}"
                updated = True
                break

        # 老版本配置没有新鸿蒙字段时，插入到 worker 配置块中。
        if not updated and key in {
            "discover_harmony_mobile_devices",
            "discover_harmony_pc_devices",
        }:
            for i, line in enumerate(lines):
                if re.match(r"^worker:\s*$", line):
                    lines.insert(i + 1, f"  {key}: {value}")
                    break

        return '\n'.join(lines)

    def _read_config_content(self) -> str:
        """读取配置文件，兼容旧安装器生成的 UTF-16 文件。"""
        encodings = ["utf-8-sig", "utf-16", "gbk", "gb18030"]
        last_error = None
        for encoding in encodings:
            try:
                with open(self.config_path, encoding=encoding) as f:
                    return f.read()
            except UnicodeDecodeError as error:
                last_error = error
        if last_error:
            raise last_error
        return ""
