"""主窗口与导航框架"""

import threading
import time
from pathlib import Path

from PySide6.QtCore import QSettings, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from DITWorkstation.App import config

# 功能模式开关：主窗口按「当前激活导航列表」构建
# （个人模式隐藏 log/report；极简模式仅保留 import）
from DITWorkstation.App.feature_flags import (
    get_active_nav_items,
    is_enabled,
    is_nav_enabled,
    is_personal_mode,
)

# 导航配置（NAV_ITEMS / NAV_GROUPS / get_nav_index）已抽离到 App/navigation.py
# 作为单一事实源，消除 Views ↔ main_window 的循环依赖。
# 视图跳转请直接从 App.navigation 导入。
from DITWorkstation.App.navigation import NAV_GROUPS, get_nav_index

# 会话上下文（EventBus + 全局项目/工作区状态）已抽离到 App/session_context.py
# [DEPRECATED] 此处 re-export 仅为向后兼容；新代码应直接从 App.session_context 导入，
# 避免形成 main_window ↔ Views 的逻辑循环依赖。
from DITWorkstation.App.session_context import (
    get_data_bus,
    set_current_project,
    set_current_workspace,
)
from DITWorkstation.App.version import APP_VERSION
from DITWorkstation.Services.integrity_scheduler import (
    IntegrityScheduler,
    ScheduledTaskService,
)
from DITWorkstation.Services.volume_monitor import VolumeMonitor
from DITWorkstation.Utils import get_db_service, logger
from DITWorkstation.Utils.workers import WorkerThread
from DITWorkstation.Views.first_run_wizard import SOP_GUIDE_TEXT, FirstRunWizard
from DITWorkstation.Views.Styles.theme import COLOR, FONT_SIZE, RADIUS

# ===== 导航壳层布局常量（对应报告 §4.1 / §8.4）=====
NAV_WIDTH_EXPANDED = 220  # 完整导航宽度（显示文字）
NAV_WIDTH_COLLAPSED = 64  # 折叠后图标栏宽度（仅图标 + 单字占位）
NAV_AUTO_COLLAPSE_WIDTH = 1100  # 窗口窄于此宽度时自动折叠导航（§8.4）
CONTEXT_BAR_HEIGHT = 40  # 顶部上下文条高度

# 各导航项在列表中的图标：全部使用 Qt 内置标准图标（§5.4 不用 emoji），
# 折叠模式下作为图标占位显示。
_NAV_ICON_BY_KEY = {
    "dashboard": QStyle.StandardPixmap.SP_DesktopIcon,
    "import": QStyle.StandardPixmap.SP_DirOpenIcon,
    "backup": QStyle.StandardPixmap.SP_DriveHDIcon,
    "raw": QStyle.StandardPixmap.SP_FileIcon,
    "library": QStyle.StandardPixmap.SP_FileDialogContentsView,
}


# 视图工厂与「导航 key ↔ 属性名」映射：视图按需实例化（首次导航时才构建），
# 避免启动阶段一次性构建全部页面及其数据库查询 / 控件样式计算。
# 工厂内部惰性导入视图模块，主窗口壳层不再与具体页面实现强耦合。
def _new_dashboard_view():
    from DITWorkstation.Views.project_dashboard_view import ProjectDashboardView

    return ProjectDashboardView()


def _new_import_view():
    from DITWorkstation.Views.media_import_view import MediaImportView

    return MediaImportView()


def _new_backup_view():
    from DITWorkstation.Views.backup_view import BackupView

    return BackupView()


def _new_raw_view():
    from DITWorkstation.Views.raw_extraction_view import RawExtractionView

    return RawExtractionView()


def _new_library_view():
    from DITWorkstation.Views.library_view import LibraryView

    return LibraryView()


_VIEW_FACTORIES = {
    "dashboard": _new_dashboard_view,
    "import": _new_import_view,
    "backup": _new_backup_view,
    "raw": _new_raw_view,
    "library": _new_library_view,
}
_VIEW_ATTR_BY_KEY = {
    "dashboard": "dashboard_view",
    "import": "import_view",
    "backup": "backup_view",
    "raw": "raw_view",
    "library": "library_view",
}
_VIEW_KEY_BY_ATTR = {attr: key for key, attr in _VIEW_ATTR_BY_KEY.items()}


class MainWindow(QMainWindow):
    """主窗口"""

    _background_status = Signal(str, object)
    _card_identity_ready = Signal(str, str, object, object)

    def __getattr__(self, name: str):
        """按需创建尚未实例化的视图属性（懒加载）。

        仅对当前模式下激活的视图生效；未激活视图在构建阶段显式置为 None，
        因此不会走到这里（`hasattr` 行为与改造前一致）。
        """
        key = _VIEW_KEY_BY_ATTR.get(name)
        if key is not None and key in self.__dict__.get("_active_view_keys", ()):
            view = self._ensure_view(key)
            if view is not None:
                return view
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {name!r}"
        )

    def __init__(self):
        super().__init__()
        self._background_status.connect(self._set_task_status)
        self._card_identity_ready.connect(self._on_card_identity_ready)
        self._card_fingerprints: dict[str, str] = {}
        self.setWindowTitle(f"DIT工作站 {APP_VERSION} - 专业摄影数据管理")
        # 最小 1024x720（§8.4：适配小屏幕与系统缩放，不再固定 1200x800）
        self.setMinimumSize(1024, 720)
        self.resize(1400, 900)

        # 导航折叠状态（§8.4）：_nav_manually_toggled 记录用户是否手动切换过，
        # 手动折叠后窗口 resize 不再自动展开；折叠偏好持久化到 QSettings。
        self._nav_collapsed = False
        self._nav_manually_toggled = False
        self._nav_settings = QSettings("DITWorkstation", "mainwindow")

        self._setup_ui()
        self._apply_style()
        self._restore_nav_state()

    def _setup_ui(self):
        """设置界面"""
        self._setup_menu()

        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 顶部上下文条（§4.1）：折叠开关 + 工作区/项目上下文 + 任务中心/命令面板
        self._build_context_bar()

        # 下方内容区：左侧导航 + 视图栈
        content = QWidget()
        layout = QHBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.content_layout = layout
        self._build_navigation()
        self._build_view_stack()
        layout.addWidget(self.nav_list)
        layout.addWidget(self.stack, 1)

        outer.addWidget(self.context_bar)
        outer.addWidget(content, 1)

        bus = get_data_bus()
        self._build_shortcuts()
        self._build_status_bar(bus)
        self._build_background_services()

    def _build_navigation(self):
        self.nav_list = QListWidget()
        self.nav_list.setObjectName("navigation")
        self.nav_list.setFixedWidth(NAV_WIDTH_EXPANDED)
        self.nav_list.setIconSize(QSize(20, 20))
        self.nav_list.setSpacing(2)
        self._populate_navigation()
        self.nav_list.currentRowChanged.connect(self._on_nav_changed)

    def _populate_navigation(self):
        self.active_nav_items = get_active_nav_items()
        self.nav_list.clear()
        self._row_to_stack_index = {}
        self._stack_index_to_row = {}
        self._header_rows = []
        current_group = None
        for stack_index, (key, label, tooltip) in enumerate(self.active_nav_items):
            group = next((name for name, keys in NAV_GROUPS.items() if key in keys), "")
            if group and group != current_group:
                header = QListWidgetItem(group)
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                self._header_rows.append(self.nav_list.count())
                header.setSizeHint(QSize(NAV_WIDTH_EXPANDED, 32))
                self.nav_list.addItem(header)
            current_group = group
            item = QListWidgetItem(label)
            item.setIcon(
                self.style().standardIcon(
                    _NAV_ICON_BY_KEY.get(key, QStyle.StandardPixmap.SP_FileIcon)
                )
            )
            item.setToolTip(tooltip)
            item.setSizeHint(QSize(NAV_WIDTH_EXPANDED - 24, 44))
            row = self.nav_list.count()
            self._row_to_stack_index[row] = stack_index
            self._stack_index_to_row[stack_index] = row
            self.nav_list.addItem(item)
        self._set_nav_collapsed(self._nav_collapsed)

    def _build_context_bar(self):
        """创建顶部上下文条（§4.1）：折叠开关 + 工作区/项目 + 任务中心/命令面板。

        - 左侧：导航折叠开关（QToolButton + Qt 标准图标）、「工作区：XXX · 项目：XXX」
          （与状态栏标签由同一事件处理器同步更新）。
        - 右侧：任务中心入口（仅 is_enabled("task_history") 时显示）与命令面板按钮。
        - 版本号不放上下文条（已由「关于」对话框承载，§4.1）。
        """
        self.context_bar = QWidget()
        self.context_bar.setObjectName("contextBar")
        self.context_bar.setFixedHeight(CONTEXT_BAR_HEIGHT)

        # 导航折叠开关（§8.4）：Qt 内置标准图标 + tooltip
        self.nav_toggle_btn = QToolButton(self.context_bar)
        self.nav_toggle_btn.setAutoRaise(True)
        self.nav_toggle_btn.setIcon(
            self.style().standardIcon(QStyle.StandardPixmap.SP_FileDialogListView)
        )
        self.nav_toggle_btn.setToolTip("折叠 / 展开导航栏")
        self.nav_toggle_btn.setMinimumSize(28, 28)
        self.nav_toggle_btn.clicked.connect(self._toggle_nav_collapsed)

        # 工作区 / 项目上下文（与状态栏标签同步更新）
        self.context_label_workspace = QLabel("工作区: 未选择", self.context_bar)
        self.context_label_project = QLabel("项目: 未选择", self.context_bar)

        # 右侧：任务中心 + 命令面板（低干扰文字按钮，§7.1 工具层级）
        self.context_task_btn = QPushButton("任务中心", self.context_bar)
        self.context_task_btn.setToolTip("查看后台任务历史、错误摘要和可恢复任务")
        self.context_task_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.context_task_btn.clicked.connect(self._show_task_center)
        self.context_task_btn.setVisible(is_enabled("task_history"))

        self.context_palette_btn = QPushButton("命令面板", self.context_bar)
        self.context_palette_btn.setToolTip("全局命令面板（Ctrl+K）")
        self.context_palette_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.context_palette_btn.clicked.connect(self._show_command_palette)

        bar_layout = QHBoxLayout(self.context_bar)
        bar_layout.setContentsMargins(8, 4, 12, 4)
        bar_layout.setSpacing(8)
        bar_layout.addWidget(self.nav_toggle_btn)
        bar_layout.addWidget(self.context_label_workspace)
        bar_layout.addWidget(self.context_label_project)
        bar_layout.addStretch(1)
        bar_layout.addWidget(self.context_task_btn)
        bar_layout.addWidget(self.context_palette_btn)

    def _build_view_stack(self):
        """按当前功能模式布局内容栈，视图在首次导航时才实例化。

        - 团队/个人模式：6 个导航项；极简模式：仅媒体导入；
        - 每个导航项先放入轻量占位控件，保证栈索引与 get_nav_index 一致；
        - 首屏视图（栈索引 0）立即构建，其余视图首次切页时构建，
          避免启动阶段一次性付出全部 UI 构建与数据库查询成本；
        - 未激活视图属性统一置为 None，保持既有契约。
        """
        active_keys = [key for key, _text, _tooltip in self.active_nav_items]
        self._active_view_keys = tuple(
            key for key in active_keys if key in _VIEW_FACTORIES
        )

        # 未激活视图显式置 None（极简模式等场景按 None 探测）
        for key, attr in _VIEW_ATTR_BY_KEY.items():
            if key not in self._active_view_keys:
                setattr(self, attr, None)

        self.stack = QStackedWidget()
        self.view_by_key: dict[str, QWidget] = {}
        self._view_placeholders: dict[str, QWidget] = {}
        self._containers: dict[str, QWidget] = {}
        for key in self._active_view_keys:
            placeholder = QWidget()
            self.stack.addWidget(placeholder)
            self._view_placeholders[key] = placeholder

        # 首屏立即构建，保证窗口显示时内容就绪
        if self._active_view_keys:
            self._ensure_view(self._active_view_keys[0])

    def _ensure_view(self, key: str) -> QWidget | None:
        """返回导航 key 对应的视图；尚未构建时先构建并替换占位控件。"""
        view = self.view_by_key.get(key)
        if view is not None:
            return view
        factory = _VIEW_FACTORIES.get(key)
        if factory is None:
            return None

        view = factory()
        container = self._wrap_scrollable(view)
        self.view_by_key[key] = view
        self._containers[key] = container
        setattr(self, _VIEW_ATTR_BY_KEY[key], view)
        if key == "dashboard":
            view.task_running_changed.connect(
                lambda running: [
                    action.setEnabled(not running)
                    for action in self.project_menu_actions.values()
                ]
            )

        placeholder = self._view_placeholders.pop(key, None)
        if placeholder is not None:
            # QStackedWidget 没有 replaceWidget：按原索引原位替换，保持栈索引稳定
            index = self.stack.indexOf(placeholder)
            was_current = self.stack.currentWidget() is placeholder
            self.stack.removeWidget(placeholder)
            self.stack.insertWidget(index, container)
            placeholder.deleteLater()
            if was_current:
                self.stack.setCurrentIndex(index)
        else:
            self.stack.addWidget(container)
        return view

    def _build_shortcuts(self):
        """注册全局导航、刷新和取消快捷键。"""

        def add_shortcut(sequence, callback):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(callback)

        add_shortcut("Ctrl+I", self._focus_import)
        # Ctrl+F 按当前模式聚焦素材库检索或首页检索
        add_shortcut("Ctrl+F", self._focus_search)
        if is_nav_enabled("backup"):
            add_shortcut("Ctrl+B", self._focus_backup)
        # Ctrl+L 打开素材库的「场记」标签页（仅团队模式）
        if is_enabled("shooting_log"):
            add_shortcut("Ctrl+L", self._focus_log)
        # Ctrl+1~N 切换到对应导航页（N = 激活导航项数量：团队 6 / 个人 6 / 极简 1）
        # 索引为「激活导航列表中的位置」（栈索引），经映射转换为列表控件行号
        for i in range(1, len(self.active_nav_items) + 1):
            add_shortcut(f"Ctrl+{i}", lambda idx=i - 1: self._select_stack_index(idx))
        add_shortcut("F5", self._refresh_current_view)
        add_shortcut("Ctrl+K", self._show_command_palette)
        add_shortcut("Esc", self._cancel_running_workers)

    def _refresh_shortcuts(self):
        """重建依赖当前模式和导航项数量的快捷键。"""
        for shortcut in self.findChildren(
            QShortcut, options=Qt.FindChildOption.FindDirectChildrenOnly
        ):
            shortcut.setEnabled(False)
            shortcut.deleteLater()
        self._build_shortcuts()

    def _build_status_bar(self, bus):
        """创建状态栏并绑定会话上下文事件。"""
        self.status_bar = self.statusBar()  # QMainWindow 自带 statusBar()
        self.status_bar.setSizeGripEnabled(False)
        self.status_bar.setStyleSheet(f"""
            QStatusBar {{
                background-color: {COLOR.BG_GROUP};
                border-top: 1px solid {COLOR.BORDER};
                color: {COLOR.TEXT_SECONDARY};
                font-size: {FONT_SIZE.SM}px;
                padding: 2px 12px;
            }}
        """)
        self.status_label_workspace = QLabel("工作区: 未选择")
        self.status_label_project = QLabel("项目: 未选择")
        self.status_label_task = QLabel("就绪")
        # 版本号已从状态栏移除（§4.1）：由「帮助 → 关于」对话框承载
        self.status_bar.addWidget(self.status_label_workspace)
        self.status_bar.addWidget(self.status_label_project)
        self.status_bar.addPermanentWidget(self.status_label_task)
        bus.project_focus_changed.connect(self._on_project_focus_changed)
        bus.workspace_focus_changed.connect(self._on_workspace_focus_changed)

    def _build_background_services(self):
        """启动任务状态轮询和存储卡监控。"""
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(2000)
        self._status_timer.timeout.connect(self._update_task_status)
        self._status_timer.start()
        self._update_task_status()

        # 存储卡监控保留全部模式：极简模式下「检测到存储卡→跳转导入」是核心辅助能力
        self.volume_monitor = VolumeMonitor(self)
        self.volume_monitor.volume_mounted.connect(self._on_volume_mounted)
        self.volume_monitor.volume_unmounted.connect(self._on_volume_unmounted)
        self._recent_mount_events: dict[str, float] = {}
        self.volume_monitor.start()

        self.card_automation_worker = None
        self.card_automation_source_path = None
        self.card_camera_info = None  # 最近插卡识别到的相机信息（EXIF）
        self._kiosk_active = False  # KIOSK 窗口打开期间主窗口让出卡片事件
        self._kiosk_window = None
        # 相机卡自动化依赖备份能力（项目/备份方案模板查询），且受特性开关约束。
        # 这里只依赖数据库服务，不依赖备份视图实例；极简模式无备份能力时跳过。
        self.card_automation_service = None
        self.card_batch_queue = None
        if is_enabled("card_automation"):
            from DITWorkstation.Services.card_automation_service import (
                CardAutomationService,
            )
            from DITWorkstation.Services.card_identity import CardBatchQueue

            self.card_automation_service = CardAutomationService(get_db_service())
            # 多卡批处理队列
            self.card_batch_queue = CardBatchQueue(
                start_cb=self._start_card_from_queue,
                dedupe=bool(getattr(config, "skip_processed_cards", True)),
            )
        # 完整性校验定时调度
        self._integrity_scheduler = None
        self._init_integrity_scheduler()

    def _setup_menu(self):
        """创建菜单栏 — 提供帮助入口与新手向导重启"""
        menubar = self.menuBar()

        # 项目管理操作保留在专业版菜单中，避免启动首页堆叠过多按钮。
        project_menu = menubar.addMenu("项目(&P)")
        self.project_menu_actions = {}
        project_dashboard_actions = (
            ("new_from_template", "从模板新建项目…", "_create_from_template"),
            ("archive", "归档当前项目…", "_archive_project"),
            ("restore", "恢复项目…", "_restore_project"),
            ("save_template", "保存当前项目为模板…", "_save_as_template"),
        )
        for key, label, method_name in project_dashboard_actions:
            action = project_menu.addAction(label)
            action.triggered.connect(
                lambda _checked=False, name=method_name: self._run_dashboard_action(
                    name
                )
            )
            self.project_menu_actions[key] = action
        self.project_menu = project_menu
        project_menu.menuAction().setVisible(not is_personal_mode())

        # 设置菜单
        settings_menu = menubar.addMenu("设置(&S)")
        self.settings_menu = settings_menu
        settings_action = settings_menu.addAction("设置…")
        settings_action.setShortcut(QKeySequence.StandardKey.Preferences)
        # 保持「设置…」留在设置菜单栏（NoRole 防止 macOS 自动移入应用菜单）
        settings_action.setMenuRole(QAction.MenuRole.NoRole)
        settings_action.setToolTip("缩略图缓存清理、最近路径管理与数据目录信息")
        settings_action.triggered.connect(self._show_settings)

        recycle_action = settings_menu.addAction("回收站…")
        recycle_action.setToolTip("查看并恢复保留期内删除的项目和素材记录")
        recycle_action.triggered.connect(self._show_recycle_bin)
        # 极简模式仅保留媒体导入，回收站属于管理类入口，一并隐藏
        self.recycle_action = recycle_action
        recycle_action.setVisible(not is_personal_mode())

        log_viewer_action = settings_menu.addAction("日志查看器…")
        log_viewer_action.setToolTip("在应用内查看日志文件内容")
        log_viewer_action.triggered.connect(self._show_log_viewer)

        # 备份校验与回拷入口已收口到「数据备份 → 数据安全概览」，
        # 避免同一能力在菜单与视图各有一个入口。

        task_history_action = settings_menu.addAction("任务中心…")
        task_history_action.setToolTip("查看后台任务历史、错误摘要和可恢复任务")
        task_history_action.triggered.connect(self._show_task_center)
        self.task_history_action = task_history_action
        task_history_action.setVisible(is_enabled("task_history"))

        kiosk_action = settings_menu.addAction("KIOSK 跟机模式…")
        kiosk_action.setToolTip("进入插卡即自动备份的全屏跟机界面，适合交给跟机员操作")
        kiosk_action.triggered.connect(self._enter_kiosk_mode)
        self.kiosk_action = kiosk_action
        kiosk_action.setVisible(is_enabled("kiosk_mode"))

        # 帮助菜单
        help_menu = menubar.addMenu("帮助(&H)")

        manual_action = help_menu.addAction("用户手册...")
        manual_action.setToolTip("在应用内浏览完整用户手册（与仓库文档同步）")
        manual_action.triggered.connect(self._show_help_viewer)

        restart_action = help_menu.addAction("重新启动新手向导...")
        restart_action.setShortcut("Ctrl+Shift+H")
        restart_action.setToolTip(
            "重新打开首次启动向导，回顾工作区/项目创建流程与 SOP 说明"
        )
        restart_action.triggered.connect(self._restart_wizard)

        sop_action = help_menu.addAction("SOP 操作链说明...")
        sop_action.setToolTip("查看完整的标准操作流程说明")
        sop_action.triggered.connect(self._show_sop_guide)
        # 个人模式隐藏 SOP 团队引导（其文案包含日志/报告等团队流程）
        self.sop_action = sop_action
        sop_action.setVisible(is_enabled("sop_guide"))

        shortcuts_action = help_menu.addAction("快捷键大全...")
        shortcuts_action.setToolTip("查看所有全局快捷键")
        shortcuts_action.triggered.connect(self._show_shortcuts)

        help_menu.addSeparator()

        about_action = help_menu.addAction("关于 DIT 工作站")
        about_action.setMenuRole(QAction.MenuRole.AboutRole)
        about_action.triggered.connect(self._show_about)

        # 退出入口：macOS 自动归入应用菜单（Cmd+Q），Windows/Linux 位于设置菜单
        settings_menu.addSeparator()
        quit_action = settings_menu.addAction("退出 DIT 工作站")
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.setMenuRole(QAction.MenuRole.QuitRole)
        quit_action.setToolTip("退出 DIT 工作站（macOS: Cmd+Q）")
        quit_action.triggered.connect(QApplication.quit)
        self.quit_action = quit_action

    def _run_dashboard_action(self, method_name: str):
        """按需创建首页，再调用首页原有项目管理操作。"""
        dashboard = self._ensure_view("dashboard")
        callback = getattr(dashboard, method_name, None)
        if callable(callback):
            callback()

    def _restart_wizard(self):
        """重新启动新手向导，允许用户回顾 SOP 并创建新的工作区/项目"""
        wizard = FirstRunWizard(self)
        wizard.exec()
        # 如果向导创建了工作区/项目，设为全局当前并跳转到媒体导入
        if wizard._created_workspace_id:
            set_current_workspace(wizard._created_workspace_id)
        if wizard._created_project_id:
            set_current_project(wizard._created_project_id)
            # get_nav_index 在目标页未激活时返回 None，禁止直接传给 setCurrentRow
            import_idx = get_nav_index("import")
            if import_idx is not None:
                self._select_stack_index(import_idx)

    def _show_sop_guide(self):
        """弹出 SOP 操作链说明对话框"""
        QMessageBox.information(self, "SOP 操作链说明", SOP_GUIDE_TEXT)

    def _show_shortcuts(self):
        """弹出快捷键大全对话框（内容随功能模式裁剪）"""
        nav_count = len(self.active_nav_items)
        lines = [
            "全局快捷键：",
            f"• Ctrl+1~{nav_count}：切换到对应导航页",
            "• Ctrl+I：跳转到媒体导入",
        ]
        if is_nav_enabled("library"):
            lines.append("• Ctrl+F：跳转到素材库并聚焦搜索框")
        if is_nav_enabled("backup"):
            lines.append("• Ctrl+B：跳转到数据备份")
        lines += [
            "• Ctrl+,：打开设置对话框",
            "• Ctrl+K：打开命令面板（运行路径/URL/搜索跳转）",
        ]
        # Ctrl+L 打开素材库「场记」标签页
        if is_enabled("shooting_log"):
            lines.append("• Ctrl+L：打开素材库的「场记」标签页")
        lines += [
            "• Ctrl+Shift+H：重新启动新手向导",
            "• F5：刷新当前视图",
            "• Esc：取消当前后台任务",
        ]
        QMessageBox.information(self, "快捷键大全", "\n".join(lines))

    def _show_help_viewer(self):
        """打开应用内用户手册查看器（渲染 docs/用户手册.md）。"""
        from DITWorkstation.Views.Widgets.help_viewer_dialog import HelpViewerDialog

        HelpViewerDialog(self).show()

    def _show_about(self):
        """关于对话框"""
        QMessageBox.about(
            self,
            "关于 DIT 工作站",
            "<h3>DIT 工作站</h3>"
            f"<p>版本：{APP_VERSION}</p>"
            "<p>专业摄影数据管理应用</p>"
            "<p>支持媒体导入、多目标校验备份（ASC MHL v2 交接清单、断点续传、"
            "源卡复读校验）、存储卡自动化与擦除保护、KIOSK 跟机模式、"
            "JPG 筛选 RAW 提取、场记、素材库与报告生成。</p>",
        )

    def _show_settings(self):
        """打开设置对话框"""
        from DITWorkstation.Views.Widgets.settings_dialog import SettingsDialog

        dialog = SettingsDialog(self)
        dialog.usage_mode_changed.connect(self._apply_usage_mode)
        dialog.exec()

    def _focus_home_search(self):
        dashboard = self.view_by_key.get("dashboard")
        search = getattr(dashboard, "keyword_edit", None)
        if search is None:
            library = getattr(dashboard, "home_library_view", None)
            search = getattr(library, "keyword_edit", None)
        if search is not None:
            search.setFocus()

    def _focus_search(self):
        self._navigate_to("dashboard")
        if is_nav_enabled("library"):
            self._focus_library()
        else:
            self._focus_home_search()

    def _apply_usage_mode(self):
        """即时切换可见入口，复用已打开视图、当前项目和后台任务。"""
        selected_key = self.active_nav_items[self.stack.currentIndex()][0]
        if not is_nav_enabled(selected_key):
            selected_key = "dashboard"
        old_stack = self.stack
        old_nav = self.nav_list
        self.content_layout.removeWidget(old_nav)
        self.content_layout.removeWidget(old_stack)
        self.nav_list = QListWidget()
        self.nav_list.setObjectName("navigation")
        self.nav_list.setFixedWidth(NAV_WIDTH_EXPANDED)
        self.nav_list.setIconSize(QSize(20, 20))
        self.nav_list.setSpacing(2)
        self._populate_navigation()
        self.nav_list.currentRowChanged.connect(self._on_nav_changed)
        active_keys = [key for key, _, _ in self.active_nav_items]
        self._active_view_keys = tuple(
            key for key in active_keys if key in _VIEW_FACTORIES
        )
        self.stack = QStackedWidget()
        for key in self._active_view_keys:
            container = self._containers.get(key)
            if container is None:
                placeholder = QWidget()
                self._view_placeholders[key] = placeholder
                self.stack.addWidget(placeholder)
            else:
                self.stack.addWidget(container)
        # QStackedWidget reparents added pages. Detach every old page first so
        # deleting the previous stack cannot destroy cached, currently hidden
        # views (or placeholders) that may be reused after switching back.
        while old_stack.count():
            widget = old_stack.widget(0)
            if widget is None:
                break
            old_stack.removeWidget(widget)
            widget.hide()
            widget.setParent(self)
        self.content_layout.addWidget(self.nav_list)
        self.content_layout.addWidget(self.stack, 1)
        old_nav.deleteLater()
        old_stack.deleteLater()
        self._ensure_view(selected_key)
        self._navigate_to(selected_key)
        self._refresh_shortcuts()
        self.context_task_btn.setVisible(is_enabled("task_history"))
        self.project_menu.menuAction().setVisible(not is_personal_mode())
        self.recycle_action.setVisible(not is_personal_mode())
        self.task_history_action.setVisible(is_enabled("task_history"))
        self.kiosk_action.setVisible(is_enabled("kiosk_mode"))
        self.sop_action.setVisible(is_enabled("sop_guide"))
        if hasattr(self, "dashboard_view") and self.dashboard_view is not None:
            self.dashboard_view.apply_usage_mode()
        if hasattr(self, "import_view") and self.import_view is not None:
            self.import_view.apply_usage_mode()

    def _show_recycle_bin(self):
        """打开数据库回收站；恢复操作完成后会广播数据刷新事件。"""
        from DITWorkstation.Views.Widgets.recycle_bin_dialog import RecycleBinDialog

        RecycleBinDialog(self, db_service=get_db_service()).exec()

    def _show_log_viewer(self):
        """打开日志查看器对话框。"""
        from DITWorkstation.Views.Widgets.log_viewer_dialog import LogViewerDialog

        dialog = LogViewerDialog(self)

        def open_object(object_type: str, object_id: str):
            dialog.accept()
            self._open_logged_object(object_type, object_id)

        dialog.object_requested.connect(open_object)
        dialog.exec()

    def _open_logged_object(self, object_type: str, object_id: str):
        """从操作日志定位关联项目或素材。"""
        db_service = get_db_service()
        if object_type in {"project", "projects"}:
            project = db_service.get_project(object_id)
            if project is not None:
                set_current_project(project.project_id)
                self._navigate_to("dashboard")
                return
        elif object_type in {"asset", "media_asset"}:
            asset = db_service.get_media_asset(object_id)
            if asset is not None:
                set_current_project(asset.project_id)
                self._navigate_to("library")
                view = self.library_view
                if view is not None:
                    view.focus_asset(asset.asset_id)
                return
        elif object_type in {"log", "shooting_log"}:
            log = db_service.get_shooting_log(object_id)
            if log is not None:
                set_current_project(log.project_id)
                self._navigate_to("library")
                view = self.library_view
                if view is not None:
                    view.show_shooting_log_tab()
                    if view.log_view is not None:
                        view.log_view.focus_log(log.log_id)
                return
        elif object_type in {"backup_job", "backup"}:
            job = db_service.get_backup_job(object_id)
            if job is not None:
                if job.get("project_id"):
                    set_current_project(job["project_id"])
                self._navigate_to("backup")
                view = self.backup_view
                if view is not None:
                    view.focus_backup_job(object_id)
                return
        logger.info(f"日志关联对象无法打开: {object_type}/{object_id}")

    def open_report_dialog(self):
        """打开报告生成对话框（工作台动作；供命令面板等入口复用）。"""
        if self.dashboard_view is None:
            return
        self.dashboard_view.open_report_dialog()

    def _show_task_center(self):
        """打开后台任务历史中心。"""
        from DITWorkstation.Views.Widgets.task_history_dialog import TaskHistoryDialog

        TaskHistoryDialog(self).exec()

    def _enter_kiosk_mode(self):
        """进入 KIOSK 跟机模式：全屏插卡即备份界面，关闭后回到主窗口。"""
        if self._kiosk_window is not None:
            self._kiosk_window.raise_().activateWindow()
            return
        from DITWorkstation.Views.Widgets.kiosk_window import KioskWindow

        self._kiosk_window = KioskWindow(self)
        self._kiosk_window.show()
        self._set_task_status("已进入 KIOSK 跟机模式", COLOR.SUCCESS)

    def _wrap_scrollable(self, view: QWidget) -> QScrollArea:
        """把视图包裹在 QScrollArea 中，内容超出时自动出现滚动条。

        - setWidgetResizable(True)：视图随 ScrollArea 缩放，避免内容被裁剪
        - NoFrame：去除 ScrollArea 边框，与 QStackedWidget 背景融合
        - 透明背景：让视图自身的背景样式生效
        """
        scroll = QScrollArea()
        scroll.setWidget(view)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        return scroll

    def _on_nav_changed(self, row: int):
        """导航切换：列表行号 → 视图栈索引（分组标题行无映射，安全忽略）。"""
        stack_index = self._row_to_stack_index.get(row)
        if stack_index is None:
            return
        if 0 <= stack_index < len(self._active_view_keys):
            self._ensure_view(self._active_view_keys[stack_index])
        self.stack.setCurrentIndex(stack_index)

    def _select_stack_index(self, stack_index: int):
        """按「激活导航列表中的位置」（栈索引）选中导航行。

        get_nav_index 返回的索引即栈索引；经 _stack_index_to_row 转换为
        列表控件行号后再 setCurrentRow，确保含分组标题行时行号正确。
        """
        row = self._stack_index_to_row.get(stack_index)
        if row is not None:
            self.nav_list.setCurrentRow(row)

    def _focus_library(self):
        """Ctrl+F: 跳转到素材库并聚焦关键词输入框"""
        if self.library_view is None:
            return
        self._navigate_to("library")
        self.library_view.keyword_edit.setFocus()

    def _focus_import(self):
        """Ctrl+I: 跳转到媒体导入"""
        self._navigate_to("import")

    def _focus_backup(self):
        """Ctrl+B: 跳转到数据备份"""
        self._navigate_to("backup")

    def _focus_log(self):
        """Ctrl+L: 打开素材库的「场记」标签页"""
        self.open_shooting_log()

    def open_shooting_log(self):
        """打开素材库的「场记」标签页（工作台/命令面板/快捷键共用）。"""
        if self.library_view is None:
            return
        self._navigate_to("library")
        self.library_view.show_shooting_log_tab()

    def _navigate_to(self, key: str):
        """按 key 跳转到对应导航页"""
        idx = get_nav_index(key)
        if idx is not None:
            self._select_stack_index(idx)

    def _refresh_current_view(self):
        """F5: 刷新当前视图（索引基于激活导航列表，不会访问隐藏页面）"""
        idx = self.stack.currentIndex()
        if 0 <= idx < len(self.active_nav_items):
            key = self.active_nav_items[idx][0]
            view = self.view_by_key.get(key)
            if view and hasattr(view, "_trigger_refresh_now"):
                view._trigger_refresh_now()

    def _cancel_running_workers(self):
        """Esc: 取消当前正在运行的后台 worker"""
        running = self._running_workers()
        if not running:
            return
        for view, attr, w in running:
            try:
                task_vm = getattr(view, attr, None)
                if task_vm is not None and hasattr(task_vm, "cancel"):
                    task_vm.cancel()
                    continue
                # 优先用协作式中断，worker 自行检查 isInterruptionRequested()
                if hasattr(w, "requestInterruption"):
                    w.requestInterruption()
                elif hasattr(w, "quit"):
                    w.quit()
            except Exception as e:
                logger.warning(f"取消 worker 失败: {e}")

    def _running_workers(self):
        """收集所有已创建视图中仍在运行的后台 worker。

        用于关闭窗口前判断是否有未完成的长耗时操作（备份/导入/RAW提取/报告/批量EXIF），
        避免强杀 QThread 导致 DB 写半截或文件拷贝残留。
        只遍历已实例化的视图：未访问过的页面不会有正在运行的任务。
        """
        candidates = []
        seen_workers = set()
        task_models = {
            "backup": ("task_vm", "_post_backup_vm"),
            "import": ("task_vm", "_scan_vm"),
            "raw": ("task_vm", "_auto_import_vm", "_match_scan_vm"),
            "dashboard": ("task_vm",),
            "library": ("_page_vm", "_export_vm"),
        }
        worker_attrs = {
            "library": ("_batch_worker", "_missing_scan_worker"),
        }
        for key in (*task_models, *worker_attrs):
            view = self.view_by_key.get(key)
            if view is None:
                continue
            for attr in task_models.get(key, ()):
                task_vm = getattr(view, attr, None)
                worker = getattr(task_vm, "worker", None)
                if (
                    worker is not None
                    and self._worker_is_running(worker)
                    and id(worker) not in seen_workers
                ):
                    candidates.append((view, attr, worker))
                    seen_workers.add(id(worker))
            for attr in worker_attrs.get(key, ()):
                worker = getattr(view, attr, None)
                if (
                    worker is not None
                    and self._worker_is_running(worker)
                    and id(worker) not in seen_workers
                ):
                    candidates.append((view, attr, worker))
                    seen_workers.add(id(worker))
        return candidates

    @staticmethod
    def _worker_is_running(worker) -> bool:
        """Check a QThread wrapper that may have been deleted after task cleanup."""
        try:
            return worker.isRunning()
        except RuntimeError:
            # TaskViewModel and views release workers at completion. A timer tick
            # can still hold a Python reference after Qt deleted the C++ object.
            return False

    def _on_project_focus_changed(self, project_id):
        """当前项目切换时更新状态栏与顶部上下文条"""
        if not project_id:
            text = "项目: 未选择"
            self.status_label_project.setText(text)
            self.context_label_project.setText(text)
            return
        try:
            db = get_db_service()
            project = db.get_project(project_id)
            name = project.name if project else "未知"
            text = f"项目: {name}"
        except Exception:
            text = "项目: ?"
        self.status_label_project.setText(text)
        self.context_label_project.setText(text)

    def _on_workspace_focus_changed(self, workspace_id):
        """当前工作区切换时更新状态栏与顶部上下文条"""
        if not workspace_id:
            text = "工作区: 未选择"
            self.status_label_workspace.setText(text)
            self.context_label_workspace.setText(text)
            return
        try:
            db = get_db_service()
            ws = db.get_workspace(workspace_id)
            name = ws.name if ws else "未知"
            text = f"工作区: {name}"
        except Exception:
            text = "工作区: ?"
        self.status_label_workspace.setText(text)
        self.context_label_workspace.setText(text)

    def _update_task_status(self):
        """定时更新后台任务数指示（由 _status_timer 每 2 秒触发）"""
        running = self._running_workers()
        count = len(running)
        if count > 0:
            self._set_task_status(f"后台任务: {count} 个", COLOR.WARNING, bold=True)
        else:
            self._set_task_status("就绪")

    def _set_task_status(self, text: str, color: str | None = None, bold: bool = False):
        """更新状态栏任务指示：纯文字 + 颜色语义（§5.4/§9 不用 emoji）。

        Args:
            text: 状态文字。
            color: 语义色（WARNING/SUCCESS/DANGER），None 时用次要文本色。
            bold: 是否加粗（运行中状态）。
        """
        self.status_label_task.setText(text)
        weight = "600" if bold else "400"
        self.status_label_task.setStyleSheet(
            f"color: {color or COLOR.TEXT_SECONDARY}; font-weight: {weight};"
        )

    def closeEvent(self, event):
        """关闭窗口前检查后台 worker，避免强杀线程导致数据写半截。

        - 无运行中的 worker：直接关闭
        - 有运行中的 worker：弹确认框，用户确认后等待各 worker 最多 5 秒再关闭；
          用户取消则忽略关闭事件
        """
        running = self._running_workers()
        card_running = (
            self.card_automation_worker and self.card_automation_worker.isRunning()
        )
        if not running and not card_running:
            self.volume_monitor.stop()
            super().closeEvent(event)
            return
        if not running and card_running:
            self.volume_monitor.stop()
            self.card_automation_worker.cancel()
            self.card_automation_worker.wait(5000)
            super().closeEvent(event)
            return

        names = []
        view_name_map = {}
        for key, name in (
            ("backup", "数据备份"),
            ("import", "媒体导入"),
            ("raw", "RAW提取"),
            ("library", "批量EXIF读取"),
        ):
            view = self.view_by_key.get(key)
            if view is not None:
                view_name_map[id(view)] = name
        for view, _attr, _w in running:
            names.append(view_name_map.get(id(view), "后台任务"))
        task_text = "、".join(names)

        # 自定义按钮文案，避免 Qt 默认 Yes/No/Cancel 英文按钮
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("确认退出")
        box.setText(
            f"以下任务正在后台执行：{task_text}\n\n"
            "强制退出可能导致数据写不完整或文件拷贝残留。\n"
            "· 点击「等待完成」将等待最多 5 秒后退出\n"
            "· 点击「立即退出」可能产生残留文件\n"
            "· 点击「取消」返回程序继续操作"
        )
        wait_btn = box.addButton("等待完成", QMessageBox.AcceptRole)
        box.addButton("立即退出", QMessageBox.DestructiveRole)
        cancel_btn = box.addButton("取消", QMessageBox.RejectRole)
        box.exec()

        if box.clickedButton() is cancel_btn:
            event.ignore()
            return

        if box.clickedButton() is wait_btn:
            # 尝试等待各 worker 结束（最多 5 秒），避免半截写入
            for _view, _attr, w in running:
                try:
                    w.wait(5000)
                except Exception as e:
                    logger.debug(f"等待 worker 结束失败: {e}")
            logger.info(f"主窗口关闭：已等待 {len(running)} 个后台 worker 结束")

        self.volume_monitor.stop()
        if card_running:
            self.card_automation_worker.cancel()
            self.card_automation_worker.wait(5000)
        super().closeEvent(event)

    def _start_card_automation(self, source_path: str):
        """按设置启动一次相机卡自动任务；同一时间只允许一个自动任务。"""
        # 极简模式：相机卡自动化不可用（无自动化服务）
        if self.card_automation_service is None:
            return
        if self.card_automation_worker and self.card_automation_worker.isRunning():
            self._set_task_status("已有相机卡自动任务正在执行", COLOR.WARNING)
            return
        db_service = get_db_service()
        project_id = getattr(config, "auto_card_project_id", "")
        template_id = getattr(config, "auto_card_template_id", "")
        do_import = getattr(config, "auto_card_import", True)
        do_backup = getattr(config, "auto_card_backup", False)
        steps = getattr(config, "auto_card_steps", None) or None
        template = db_service.get_backup_template(template_id) if template_id else None
        if not project_id or (
            (do_backup or (steps and "backup" in steps)) and template is None
        ):
            self._set_task_status("相机卡自动化配置不完整，请检查设置", COLOR.WARNING)
            logger.warning(
                f"相机卡自动化配置不完整: project={project_id} template={template_id}"
            )
            return
        project = db_service.get_project(project_id)
        if project is None:
            self._set_task_status("自动化项目不存在，请检查设置", COLOR.WARNING)
            return
        set_current_project(project_id)
        self.card_automation_source_path = source_path
        self.card_automation_worker = WorkerThread(
            self.card_automation_service.execute,
            source_path,
            project_id,
            template=template,
            do_import=do_import,
            do_backup=do_backup,
            steps=steps,
            raw_config={
                "output_folder": getattr(config, "auto_card_raw_output_dir", "")
            }
            if steps and "raw_extract" in steps
            else None,
            report_path=getattr(config, "auto_card_report_path", "") or None,
            inject_progress=True,
            inject_cancel_check=True,
        )
        self.card_automation_worker.progress.connect(self._on_card_automation_progress)
        self.card_automation_worker.finished.connect(self._on_card_automation_finished)
        self.card_automation_worker.error.connect(self._on_card_automation_error)
        self.card_automation_worker.thread_finished.connect(
            self.card_automation_worker.deleteLater
        )
        self.card_automation_worker.start()
        self._set_task_status(
            f"自动处理相机卡: {Path(source_path).name}", COLOR.WARNING
        )

    @Slot(str, float, str)
    def _on_card_automation_progress(self, target: str, progress: float, message: str):
        self._set_task_status(f"{message} ({int(progress * 100)}%)", COLOR.WARNING)

    def _show_command_palette(self):
        """打开 Ctrl+K 全局命令面板。"""
        from DITWorkstation.Views.Widgets.command_palette import CommandPalette

        cp = CommandPalette(self)
        cp.exec()

    def _start_card_from_queue(self, path: str):
        """从多卡队列取出一张卡启动自动化（与单卡触发走同一流程）。"""
        self._start_card_automation(path)

    def _on_volume_unmounted(self, path: str):
        self._recent_mount_events.pop(path, None)
        # 卷卸载后清空设备归组缓存，避免复用盘符/设备号时沿用旧分组
        try:
            from DITWorkstation.Services.transfer_coordinator import DEVICE_QUOTAS

            DEVICE_QUOTAS.clear_device_cache()
        except Exception as exc:
            logger.debug(f"清理设备归组缓存失败: {exc}")

    def _on_volume_mounted(self, path: str):
        """检测到新存储卡：跳转导入视图，并按需入多卡自动队列。"""
        # KIOSK 窗口打开期间由其处理卡片事件（避免双重触发）
        if self._kiosk_active:
            return
        try:
            from DITWorkstation.Services.transfer_coordinator import DEVICE_QUOTAS

            DEVICE_QUOTAS.clear_device_cache()
        except Exception as exc:
            logger.debug(f"清理设备归组缓存失败: {exc}")
        # 同一挂载点短时间重复事件（文件系统事件 + 轮询兜底）防抖，避免重复扫描
        now = time.monotonic()
        last = self._recent_mount_events.get(path, 0.0)
        if now - last < 3.0:
            logger.debug(f"忽略重复挂载事件: {path}")
            return
        self._recent_mount_events[path] = now
        # 清理过期事件记录
        for stale in [
            p for p, ts in self._recent_mount_events.items() if now - ts > 60
        ]:
            self._recent_mount_events.pop(stale, None)
        auto_detect = getattr(config, "auto_detect_volume", True)
        auto_queue = (
            self.card_batch_queue is not None
            and getattr(config, "auto_card_automation_enabled", False)
            and is_enabled("card_automation")
        )
        if auto_detect:
            self._set_task_status(
                f"检测到存储卡: {Path(path).name or path}", COLOR.WARNING
            )
            self._navigate_to("import")
            if self.import_view is not None:
                self.import_view.set_source_folder(path, auto_scan=not auto_queue)
            self.card_camera_info = None
        if auto_detect or auto_queue:
            threading.Thread(
                target=self._inspect_card, args=(path,), daemon=True
            ).start()

    def _inspect_card(self, path: str):
        """后台采集卡指纹、擦除保护状态和相机信息。"""
        from DITWorkstation.Services.camera_identity_service import (
            identify_camera_for_card,
        )
        from DITWorkstation.Services.card_identity import (
            card_wipe_warning,
            compute_card_fingerprint,
        )

        try:
            fingerprint = compute_card_fingerprint(path)
            warning = card_wipe_warning(path, fingerprint)
            info = identify_camera_for_card(path)
        except Exception as e:
            logger.debug(f"存储卡身份识别异常 {path}: {e}")
            fingerprint, warning, info = "", None, None
        self._card_identity_ready.emit(path, fingerprint, warning, info)

    @Slot(str, str, object, object)
    def _on_card_identity_ready(self, path, fingerprint, warning, info):
        self._card_fingerprints[path] = fingerprint
        self.card_camera_info = info
        if warning:
            self._set_task_status(f"⚠️ {warning}", COLOR.WARNING)
        if info:
            label = f"{info['make']} {info['model']}".strip()
            self._set_task_status(f"识别到相机: {label}", COLOR.SUCCESS)
        if (
            self.card_batch_queue is not None
            and getattr(config, "auto_card_automation_enabled", False)
            and is_enabled("card_automation")
        ):
            self.card_batch_queue.enqueue(path, fingerprint=fingerprint)

    def _on_card_automation_finished(self, result):
        self.card_automation_worker = None
        source_path = self.card_automation_source_path
        # 多卡队列：记录指纹并派发下一张
        fingerprint = self._card_fingerprints.get(source_path or "", "")
        if source_path and self.card_batch_queue is not None:
            self.card_batch_queue.on_finished(fingerprint=fingerprint)
        backup = result.get("backup") if isinstance(result, dict) else None
        imported = (
            (result.get("import") or {}).get("imported", 0)
            if isinstance(result, dict)
            else 0
        )
        backup_text = ""
        if backup is not None:
            backup_text = f"，备份状态 {backup.status.value}"
        wipe_note = self._update_card_verification_state(result, fingerprint)
        self._set_task_status(
            f"相机卡自动处理完成：导入 {imported} 个{backup_text}", COLOR.SUCCESS
        )
        if wipe_note:
            self._set_task_status(wipe_note, COLOR.WARNING)
        if imported:
            get_data_bus().emit_data_changed("assets_changed")
        self._run_post_ingest_hook(result, source_path=source_path)

    def _update_card_verification_state(self, result, fingerprint: str) -> str:
        """根据自动流程结果更新卡的擦除保护状态（逻辑见 card_identity）。"""
        from DITWorkstation.Services.card_identity import (
            card_state_note_from_automation_result,
        )

        return card_state_note_from_automation_result(result, fingerprint)

    def _run_post_ingest_hook(self, result, source_path: str | None):
        """相机卡自动流程完成后异步执行 post-ingest 钩子（不阻塞 UI）。"""
        command = getattr(config, "post_ingest_hook_command", "") or ""
        if not command.strip():
            return
        context = {
            "source_path": source_path or "",
            "result": result if isinstance(result, dict) else {},
        }
        camera = getattr(self, "card_camera_info", None)
        if camera:
            context["camera_make"] = camera.get("make", "")
            context["camera_model"] = camera.get("model", "")
        project_id = getattr(config, "auto_card_project_id", "")
        if project_id:
            context["project_id"] = project_id

        def _run():
            from DITWorkstation.Services.hook_service import run_post_ingest_hook

            ok, summary = run_post_ingest_hook(command, context)
            if not ok:
                logger.warning(f"post-ingest 钩子执行失败: {summary}")
                self._background_status.emit(
                    "post-ingest 钩子执行失败，详见日志", COLOR.WARNING
                )
            else:
                self._background_status.emit("post-ingest 钩子执行完成", COLOR.SUCCESS)

        threading.Thread(target=_run, name="post-ingest-hook", daemon=True).start()

    def _on_card_automation_error(self, error: str):
        self.card_automation_worker = None
        if self.card_automation_source_path and self.card_batch_queue is not None:
            self.card_batch_queue.on_failed()
        self._set_task_status(f"相机卡自动处理失败: {error}", COLOR.DANGER)
        logger.error(f"相机卡自动处理失败: {error}")

    def _init_integrity_scheduler(self):
        """启动完整性校验定时调度（按配置间隔）。

        只依赖数据库服务，不触发备份视图实例化；极简模式无备份能力时跳过。
        """
        interval = int(getattr(config, "integrity_check_interval_hours", 0) or 0)
        if interval <= 0:
            return
        if "backup" not in self._active_view_keys:
            return
        try:
            from DITWorkstation.Services.backup_service import BackupService

            db_service = get_db_service()
            scheduler = ScheduledTaskService()
            integrity = IntegrityScheduler(
                BackupService(db_service=db_service),
                db_service,
                scheduler,
            )
            integrity.setup(interval_hours=interval)
            scheduler.start()
            self._integrity_scheduler = scheduler
            logger.info(f"完整性校验调度已启动，间隔 {interval} 小时")
        except Exception as exc:
            logger.warning(f"启动完整性校验调度失败: {exc}")

    # ===== 导航折叠（§8.4 响应式）=====

    def _toggle_nav_collapsed(self):
        """折叠开关点击：切换导航宽度并标记为用户手动操作（不再自动展开）。"""
        self._nav_manually_toggled = True
        self._set_nav_collapsed(not self._nav_collapsed, persist=True)

    def _set_nav_collapsed(self, collapsed: bool, persist: bool = False):
        """切换导航折叠状态。

        - 完整模式：宽度 220px，显示完整文字与分组标题行；
        - 折叠模式：宽度 64px，导航项仅显示首字占位（配合 Qt 标准图标），
          分组标题行隐藏（setRowHidden）。
        - persist=True 时写入 QSettings（用户手动切换才持久化；
          窗口过窄触发的自动折叠为临时状态，不写配置）。
        """
        self._nav_collapsed = collapsed
        self.nav_list.setFixedWidth(
            NAV_WIDTH_COLLAPSED if collapsed else NAV_WIDTH_EXPANDED
        )
        for row in self._header_rows:
            self.nav_list.setRowHidden(row, collapsed)
        for row, stack_index in self._row_to_stack_index.items():
            item = self.nav_list.item(row)
            if item is None:
                continue
            text = self.active_nav_items[stack_index][1]
            # 折叠时仅显示首字占位（§8.4：不用 emoji，配合标准图标）
            item.setText(text[0] if collapsed else text)
        if persist:
            try:
                self._nav_settings.setValue("nav_collapsed", collapsed)
            except Exception as exc:
                logger.debug(f"持久化导航折叠状态失败: {exc}")

    def _restore_nav_state(self):
        """启动时从 QSettings 恢复上次的导航折叠状态。"""
        try:
            collapsed = self._nav_settings.value("nav_collapsed", False, type=bool)
        except Exception:
            collapsed = False
        if collapsed:
            self._set_nav_collapsed(True)

    def resizeEvent(self, event):
        """窗口尺寸变化（§8.4）：宽度 <1100 自动折叠；恢复宽度且用户未手动
        操作过折叠时自动展开。"""
        super().resizeEvent(event)
        # __init__ 早期 resize 触发时导航尚未构建，安全跳过
        if getattr(self, "nav_list", None) is None:
            return
        if self.width() < NAV_AUTO_COLLAPSE_WIDTH:
            if not self._nav_collapsed:
                self._set_nav_collapsed(True)
        elif self._nav_collapsed and not self._nav_manually_toggled:
            self._set_nav_collapsed(False)

    def _apply_style(self):
        """应用样式（主窗口 + 侧栏 + 上下文条）。全局 QSS 由 main.py 通过 theme.apply_global_style 注入。"""
        self.setStyleSheet(f"""
            QMainWindow {{
                background-color: {COLOR.BG_APP};
            }}
            QListWidget#navigation {{
                background-color: {COLOR.SIDEBAR_BG};
                border: none;
                padding-top: 20px;
                font-size: {FONT_SIZE.MD}px;
                color: {COLOR.SIDEBAR_TEXT};
            }}
            /* 基础文字色同时保证未选中导航项和分组标题在深色侧栏上清晰可读。 */
            QListWidget#navigation::item {{
                padding: 9px 14px;
                border-radius: {RADIUS.BUTTON}px;
                margin: 2px 8px;
                border-left: 3px solid transparent;
            }}
            QListWidget#navigation::item:disabled {{ color: {COLOR.SIDEBAR_TEXT}; }}
            QListWidget#navigation::item:selected {{
                background-color: {COLOR.SIDEBAR_HOVER};
                color: {COLOR.SIDEBAR_TEXT};
                border-left: 3px solid {COLOR.PRIMARY};
            }}
            QListWidget#navigation::item:hover:!selected {{
                background-color: {COLOR.SIDEBAR_HOVER};
            }}
            QStackedWidget {{
                background-color: {COLOR.BG_CARD};
            }}
        """)
        # 顶部上下文条（§4.1）：卡片底色 + 底部 1px 分隔，右侧为低干扰文字按钮
        self.context_bar.setStyleSheet(f"""
            QWidget#contextBar {{
                background-color: {COLOR.BG_CARD};
                border-bottom: 1px solid {COLOR.BORDER};
            }}
            QWidget#contextBar QLabel {{
                color: {COLOR.TEXT_SECONDARY};
                font-size: {FONT_SIZE.SM}px;
                background: transparent;
            }}
            QWidget#contextBar QToolButton {{
                background: transparent;
                border: none;
                border-radius: {RADIUS.INPUT}px;
                padding: 4px;
            }}
            QWidget#contextBar QToolButton:hover {{
                background-color: {COLOR.BG_GROUP};
            }}
            QWidget#contextBar QPushButton {{
                background: transparent;
                border: none;
                border-radius: {RADIUS.INPUT}px;
                color: {COLOR.TEXT_SECONDARY};
                font-size: {FONT_SIZE.SM}px;
                padding: 4px 10px;
            }}
            QWidget#contextBar QPushButton:hover {{
                background-color: {COLOR.BG_GROUP};
                color: {COLOR.TEXT_PRIMARY};
            }}
        """)
