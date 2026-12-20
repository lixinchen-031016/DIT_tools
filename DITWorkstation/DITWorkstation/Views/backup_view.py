"""数据备份页面 - 安全拷贝与多重备份"""

import shutil
from pathlib import Path

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from DITWorkstation.App.feature_flags import is_enabled
from DITWorkstation.App.session_context import get_data_bus
from DITWorkstation.Models import BackupJob, BackupTemplate, ChecksumAlgorithm
from DITWorkstation.Services.backup_service import BackupService
from DITWorkstation.Services.media_import_service import MediaImportService
from DITWorkstation.Services.project_health_service import ProjectHealthService
from DITWorkstation.Utils import (
    find_overwrite_conflicts,
    format_size,
    get_db_service,
    logger,
    pick_directory,
    pick_open_file,
    pick_save_file,
    safe_slot,
)
from DITWorkstation.ViewModels import TaskViewModel
from DITWorkstation.Views.Styles.theme import (
    COLOR,
    DANGER_BUTTON_QSS,
    FONT_SIZE,
    PRIMARY_BUTTON_QSS,
    RADIUS,
    SECONDARY_BUTTON_QSS,
)
from DITWorkstation.Views.Widgets import (
    CapacityTrendWidget,
    PageHeader,
    RefreshOnShowView,
    StatusBanner,
    WorkspaceProjectSelector,
    edit_backup_template,
)
from DITWorkstation.Views.Widgets.error_dialog import show_error
from DITWorkstation.Views.Widgets.status_panel import StatusPanel


class BackupView(RefreshOnShowView):
    """数据备份视图"""

    # 独立校验已有备份的进度信号：(current, total, message)
    _verify_progress = Signal(int, int, str)

    def __init__(self, db_service=None):
        super().__init__()
        # 注入共享 db_service，使备份完成后能持久化 job + 回写 asset.backup_locations
        self.db_service = db_service or get_db_service()
        self.backup_service = BackupService(db_service=self.db_service)
        # 数据安全概览：备份覆盖、失联素材、最后校验与容量趋势的统一入口
        self.health_service = ProjectHealthService(self.db_service)
        # 复用 db_service 与 checksum_service，与备份共享哈希缓存
        self.import_service = MediaImportService(db_service=self.db_service)
        self.current_job: BackupJob = None
        self.task_vm = TaskViewModel(self, task_store=self.db_service)
        self.task_vm.progress.connect(self._on_progress)
        self.task_vm.file_completed.connect(self._on_file_completed)
        self.task_vm.finished.connect(self._on_task_finished)
        self.task_vm.error.connect(self._on_task_error)
        self._post_backup_vm = TaskViewModel(self, task_store=self.db_service)
        self._post_backup_vm.finished.connect(self._on_post_backup_finished)
        self._post_backup_vm.error.connect(self._on_post_backup_error)
        self._post_backup_job = None
        self._task_kind = None
        # 本次备份关联的项目（在 _start_backup 时锁定，_on_finished 时用于自动导入）
        self._backup_project_id: str | None = None
        # 备份目标路径列表（内联删除按钮式，替代 QListWidget）
        self._target_paths: list[str] = []
        self._backup_templates = []
        self._setup_ui()
        self._verify_progress.connect(self._on_verify_progress)
        # 项目切换后刷新数据安全概览（选择器由共享控件统一管理）
        self.selector.project_changed.connect(self._on_security_project_changed)

    def _setup_ui(self):
        """组装备份配置区和执行结果区。"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        self._build_header(layout)
        layout.addWidget(self._build_configuration())
        layout.addWidget(self._build_result_panel(), 1)

    def _build_header(self, layout):
        """创建页面头（§8.2 PageHeader：标题 + 副标题 + 分隔线）。"""
        self.page_header = PageHeader(
            "数据备份", "从存储卡安全拷贝素材，支持多目标并行备份与校验和验证"
        )
        layout.addWidget(self.page_header)

    def _build_security_overview(self):
        """数据安全概览：把校验、恢复、健康状态与容量趋势收口到备份页。"""
        group = QGroupBox("数据安全概览")
        layout = QVBoxLayout(group)
        layout.setSpacing(8)

        self.security_summary_label = QLabel(
            "请选择关联项目，查看备份覆盖、失联素材、失败任务与容量预警。"
        )
        self.security_summary_label.setWordWrap(True)
        self.security_summary_label.setStyleSheet(
            f"background-color: {COLOR.BG_CARD}; color: {COLOR.TEXT_PRIMARY}; "
            f"border: 1px solid {COLOR.BORDER}; border-radius: {RADIUS.INPUT}px; "
            f"padding: 10px 12px; font-size: {FONT_SIZE.SM}px;"
        )
        layout.addWidget(self.security_summary_label)

        action_row = QHBoxLayout()
        self.refresh_security_btn = QPushButton("刷新安全状态")
        self.refresh_security_btn.setToolTip(
            "重新检查备份覆盖、失联素材、失败任务、最后校验时间与备份盘容量"
        )
        self.refresh_security_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.refresh_security_btn.clicked.connect(
            lambda: self._refresh_security_overview(capture_capacity=True)
        )
        action_row.addWidget(self.refresh_security_btn)

        self.verify_backup_btn = QPushButton("校验已有备份")
        self.verify_backup_btn.setToolTip(
            "对已关联项目素材的 backup_locations 做完整性校验："
            "检查备份文件是否存在，并与入库时的校验和比对，检测位错误/丢失"
        )
        self.verify_backup_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.verify_backup_btn.clicked.connect(self._verify_existing_backup)
        action_row.addWidget(self.verify_backup_btn)

        self.restore_btn = QPushButton("从备份恢复素材…")
        self.restore_btn.setToolTip(
            "把已备份素材从备份卷复制回工作盘（回拷），可选校验和验证"
        )
        self.restore_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.restore_btn.clicked.connect(self._open_restore_wizard)
        action_row.addWidget(self.restore_btn)
        action_row.addStretch()
        layout.addLayout(action_row)

        # 容量趋势默认收起，避免把「开始备份」等主操作挤出首屏
        self.capacity_toggle = QCheckBox("显示容量趋势")
        self.capacity_toggle.setToolTip("展开备份盘剩余容量历史趋势图")
        layout.addWidget(self.capacity_toggle)
        self.capacity_trend = CapacityTrendWidget()
        self.capacity_trend.setMaximumHeight(220)
        self.capacity_trend.setVisible(False)
        self.capacity_toggle.toggled.connect(self.capacity_trend.setVisible)
        layout.addWidget(self.capacity_trend)
        return group

    def _on_security_project_changed(self, _project_id):
        self._refresh_security_overview(capture_capacity=False)

    @safe_slot("刷新数据安全状态失败")
    def _refresh_security_overview(self, capture_capacity: bool = False):
        """刷新数据安全概览；项目未选择时给出明确说明。"""
        project_id = self.selector.get_current_project_id()
        if not project_id:
            self.security_summary_label.setText(
                "未选择关联项目：当前仅显示备份作业记录。"
                "选择项目后可查看备份覆盖、失联素材、失败任务与容量预警。"
            )
            self.capacity_trend.set_snapshots([])
            self.capacity_trend.set_message("选择项目后显示备份盘容量趋势。")
            return

        try:
            stats = self.db_service.get_project_stats(project_id)
            report = self.health_service.get_health_report(
                project_id, capture_capacity=capture_capacity
            )
        except Exception as e:
            logger.warning(f"读取数据安全状态失败: {e}")
            self.security_summary_label.setText(f"读取数据安全状态失败：{e}")
            return

        asset_count = int(stats.get("asset_count", 0) or 0)
        backed_up = int(stats.get("backed_up_count", 0) or 0)
        issues = report.get("issues", {})
        check = report.get("last_integrity_check")
        check_text = (
            "从未校验"
            if not check
            else (
                check["created_at"].strftime("%Y-%m-%d %H:%M")
                if check.get("created_at")
                else "时间未知"
            )
        )
        capacity_lines = []
        for item in report.get("capacities", []):
            name = Path(item["path"]).name or item["path"]
            if item.get("available"):
                capacity_lines.append(f"{name}：剩余 {format_size(item['free_bytes'])}")
            else:
                capacity_lines.append(f"{name}：不可达")
        forecast = report.get("capacity_forecast", {})
        if forecast.get("warning"):
            days = forecast.get("days_remaining")
            warning_text = "容量不足"
            if days is not None:
                warning_text += f"，预计 {days} 天内耗尽"
            capacity_lines.append(f"⚠ {warning_text}")

        severity = report.get("severity", "healthy")
        color = COLOR.SUCCESS if severity == "healthy" else COLOR.WARNING
        self.security_summary_label.setStyleSheet(
            f"background-color: {COLOR.BG_CARD}; color: {color}; "
            f"border: 1px solid {COLOR.BORDER}; border-radius: {RADIUS.INPUT}px; "
            f"padding: 10px 12px; font-size: {FONT_SIZE.SM}px;"
        )
        self.security_summary_label.setText(
            f"备份覆盖：{backed_up}/{asset_count} 个素材  |  "
            f"备份作业：{int(stats.get('backup_job_count', 0) or 0)} 次  |  最后校验：{check_text}\n"
            f"未备份 {issues.get('unbacked_assets', 0)}  |  "
            f"失联路径 {issues.get('missing_assets', 0)}  |  "
            f"失败任务 {issues.get('failed_tasks', 0)}  |  "
            f"待重试 {issues.get('retry_files', 0)}"
            + ("\n" + "；".join(capacity_lines) if capacity_lines else "")
        )
        self.capacity_trend.set_snapshots(report.get("capacity_history", []))

    @safe_slot("从备份恢复素材失败")
    def _open_restore_wizard(self):
        from DITWorkstation.Views.Widgets.restore_wizard import RestoreWizard

        RestoreWizard(self, db_service=self.db_service).exec()
        self._load_backup_history()
        self._refresh_security_overview(capture_capacity=False)

    def _build_configuration(self):
        """创建项目、路径、模板和备份执行配置区。"""
        config_widget = QWidget()
        config_layout = QVBoxLayout(config_widget)
        config_layout.setContentsMargins(0, 0, 0, 0)
        config_layout.setSpacing(16)

        # 关联项目（可选，但建议选择以便回写 asset.backup_locations）
        project_group = QGroupBox("关联项目（可选，不选则仅做文件备份）")
        project_layout = QHBoxLayout(project_group)
        # 共享控件：broadcast_none=False 保留"不关联"语义（选 None 不清空全局项目）
        self.selector = WorkspaceProjectSelector(
            project_widget="combo",
            show_new_project=True,
            none_label="（不关联项目，仅做文件备份）",
            broadcast_none=False,
            db_service=self.db_service,
        )
        project_layout.addWidget(self.selector, 1)
        config_layout.addWidget(project_group)

        # 数据安全概览：备份覆盖 / 失联素材 / 最后校验 / 容量趋势 / 恢复入口
        config_layout.addWidget(self._build_security_overview())

        # 源路径选择
        source_group = QGroupBox("源路径（存储卡）")
        source_layout = QHBoxLayout(source_group)
        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText("选择存储卡路径...")
        self.source_edit.setReadOnly(True)
        source_btn = QPushButton("浏览…")
        source_btn.clicked.connect(self._select_source)
        source_layout.addWidget(self.source_edit, 1)
        source_layout.addWidget(source_btn)
        config_layout.addWidget(source_group)

        # 目标路径列表（内联删除按钮式，每行一个路径 + 独立删除按钮）
        target_group = QGroupBox("备份目标（支持多目标）")
        target_layout = QVBoxLayout(target_group)

        # 可滚动容器，路径多时自动出现滚动条
        self.target_scroll = QScrollArea()
        self.target_scroll.setWidgetResizable(True)
        self.target_scroll.setMinimumHeight(80)
        self.target_scroll.setFrameShape(QFrame.NoFrame)
        self.target_scroll.setStyleSheet(f"""
            QScrollArea {{
                background-color: {COLOR.BG_CARD};
                border: 1px solid {COLOR.BORDER};
                border-radius: {RADIUS.INPUT}px;
            }}
        """)

        # 内部容器，动态添加路径行
        self.target_container = QWidget()
        self.target_container.setStyleSheet(f"background-color: {COLOR.BG_CARD};")
        self.target_container_layout = QVBoxLayout(self.target_container)
        self.target_container_layout.setContentsMargins(0, 0, 0, 0)
        self.target_container_layout.setSpacing(2)
        self.target_container_layout.addStretch()
        self.target_scroll.setWidget(self.target_container)
        target_layout.addWidget(self.target_scroll)

        # 空状态提示
        self.target_empty_label = QLabel("（暂无备份目标，点击下方「添加目标」按钮）")
        self.target_empty_label.setStyleSheet(
            f"color: {COLOR.TEXT_SECONDARY}; font-size: {FONT_SIZE.SM}px; padding: 8px;"
        )
        target_layout.addWidget(self.target_empty_label)

        target_btn_layout = QHBoxLayout()
        self.add_target_btn = QPushButton("添加目标")
        self.add_target_btn.setToolTip("添加一个备份目标目录")
        self.add_target_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.add_target_btn.clicked.connect(self._add_target)
        clear_target_btn = QPushButton("清空全部")
        clear_target_btn.setToolTip("清空所有备份目标")
        clear_target_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        clear_target_btn.clicked.connect(self._clear_targets)
        target_btn_layout.addWidget(self.add_target_btn)
        target_btn_layout.addWidget(clear_target_btn)
        target_btn_layout.addStretch()
        target_layout.addLayout(target_btn_layout)
        config_layout.addWidget(target_group)

        # 备份方案模板
        template_row = QHBoxLayout()
        self.template_label = QLabel("备份方案:")
        template_row.addWidget(self.template_label)
        self.template_combo = QComboBox()
        self.template_combo.setMinimumWidth(240)
        self.template_combo.currentIndexChanged.connect(self._apply_selected_template)
        template_row.addWidget(self.template_combo)
        self.save_template_btn = QPushButton("保存当前方案")
        self.save_template_btn.setToolTip(
            "把当前备份目标、校验算法和验证选项保存为可复用模板"
        )
        self.save_template_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.save_template_btn.clicked.connect(self._save_backup_template)
        template_row.addWidget(self.save_template_btn)
        self.delete_template_btn = QPushButton("删除方案")
        self.delete_template_btn.setToolTip("删除当前选中的备份方案（不可恢复）")
        self.delete_template_btn.setStyleSheet(DANGER_BUTTON_QSS)
        self.delete_template_btn.clicked.connect(self._delete_backup_template)
        template_row.addWidget(self.delete_template_btn)
        template_row.addStretch()
        config_layout.addLayout(template_row)

        # 配置选项（内联，不再单独 GroupBox）
        config_row = QHBoxLayout()
        config_row.addWidget(QLabel("校验和:"))
        self.algorithm_combo = QComboBox()
        self.algorithm_combo.addItems(["XXHash64（推荐）", "MD5（兼容）"])
        self.algorithm_combo.setToolTip(
            "校验和用于验证文件完整性，检测拷贝是否产生位错误。\n"
            "• XXHash64（推荐）：速度极快，适合大文件批量校验，现代算法\n"
            "• MD5（兼容）：通用性最广，部分老系统/工作流要求使用"
        )
        config_row.addWidget(self.algorithm_combo)
        self.verify_check = QCheckBox("拷贝后验证完整性")
        self.verify_check.setChecked(True)
        self.verify_check.setToolTip(
            "拷贝完成后重新计算目标文件校验和，与源文件比对，确保拷贝无误差。建议始终勾选。"
        )
        config_row.addWidget(self.verify_check)
        self.incremental_check = QCheckBox("增量备份")
        self.incremental_check.setToolTip(
            "与同一来源和目标的上次成功备份快照比对。未变化文件不重复复制；"
            "目标文件丢失时仍会自动补拷。需要全面位错误检查时使用下方“校验已有备份”。"
        )
        config_row.addWidget(self.incremental_check)
        config_row.addStretch()
        config_layout.addLayout(config_row)

        # 操作按钮（§7.1：开始备份=主操作；其余为次操作）
        btn_layout = QHBoxLayout()
        self.start_btn = QPushButton("开始备份")
        self.start_btn.setToolTip("开始备份（将文件复制到所有目标目录）")
        self.start_btn.setStyleSheet(PRIMARY_BUTTON_QSS)
        self.start_btn.clicked.connect(self._start_backup)

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setToolTip("取消正在进行的备份任务")
        self.cancel_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_backup)

        self.mhl_btn = QPushButton("导出 MHL 校验清单")
        self.mhl_btn.setToolTip(
            "把本次备份的源文件哈希列表导出为 ASC MHL v2 规范 XML，"
            "可被 Silverstack / OffShoot / YoYotta 等工具读取"
        )
        self.mhl_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.mhl_btn.setEnabled(False)
        self.mhl_btn.clicked.connect(self._export_mhl)

        self.mhl_verify_btn = QPushButton("导入 MHL 校验")
        self.mhl_verify_btn.setToolTip(
            "选择一份 MHL 清单文件和对应目录，逐文件核对哈希，"
            "用于交接素材的核验（无需重新全量入库）"
        )
        self.mhl_verify_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.mhl_verify_btn.clicked.connect(self._verify_mhl)

        btn_layout.addWidget(self.start_btn)
        btn_layout.addWidget(self.cancel_btn)
        btn_layout.addWidget(self.mhl_btn)
        btn_layout.addWidget(self.mhl_verify_btn)
        btn_layout.addStretch()
        config_layout.addLayout(btn_layout)

        config_layout.addStretch()
        return config_widget

    def _build_result_panel(self):
        """创建执行状态、日志和备份历史面板。"""
        result_widget = QWidget()
        result_layout = QVBoxLayout(result_widget)
        result_layout.setContentsMargins(0, 0, 0, 0)
        result_layout.setSpacing(8)

        # 执行状态与日志（合并进度条 + 状态标签 + 日志输出）
        status_group = QGroupBox("执行状态")
        status_layout = QVBoxLayout(status_group)

        # 预检 / 任务结果状态横幅（§8.2）：预检通过=success、空间不足=error 等
        self.status_banner = StatusBanner()
        status_layout.addWidget(self.status_banner)

        self.status_panel = StatusPanel(progress_range=(0, 1000), log_min_height=80)
        status_layout.addWidget(self.status_panel)
        # 保留别名以减少方法体内 self.progress_bar / status_label / log_text 的改动
        self.progress_bar = self.status_panel.progress_bar
        self.status_label = self.status_panel.status_label
        self.log_text = self.status_panel.log_text
        result_layout.addWidget(status_group)

        # 备份历史：断点续传 / 失败重试入口
        history_group = QGroupBox("备份历史（可断点续传 / 重试失败文件）")
        history_layout = QVBoxLayout(history_group)
        self.history_table = QTableWidget(0, 6)
        self.history_table.setHorizontalHeaderLabels(
            ["时间", "项目", "源路径", "目标数", "状态", "失败文件"]
        )
        self.history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.history_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.history_table.setSelectionMode(QTableWidget.SingleSelection)
        self.history_table.setShowGrid(False)
        self.history_table.verticalHeader().setVisible(False)
        header = self.history_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self.history_table.setMaximumHeight(150)
        self.history_table.itemSelectionChanged.connect(
            self._on_history_selection_changed
        )
        history_layout.addWidget(self.history_table)

        history_detail = QHBoxLayout()
        self.history_failed_label = QLabel(
            "失败文件：选中上方记录后显示（可断点续传 / 重试）"
        )
        self.history_failed_label.setWordWrap(True)
        self.history_failed_label.setStyleSheet(
            f"color: {COLOR.TEXT_SECONDARY}; font-size: {FONT_SIZE.SM}px;"
        )
        history_detail.addWidget(self.history_failed_label, 1)
        self.retry_btn = QPushButton("重试失败文件")
        self.retry_btn.setToolTip(
            "只重新拷贝选中作业中上次失败的文件到对应目标；"
            "目标中已存在且校验一致的文件自动跳过（断点续传）"
        )
        self.retry_btn.setStyleSheet(SECONDARY_BUTTON_QSS)
        self.retry_btn.setEnabled(False)
        self.retry_btn.clicked.connect(self._retry_failed_files)
        history_detail.addWidget(self.retry_btn)
        history_layout.addLayout(history_detail)
        result_layout.addWidget(history_group)

        result_widget.setMinimumHeight(300)
        return result_widget

    def _on_show_refresh(self):
        """showEvent 节流后的实际刷新逻辑"""
        try:
            self.selector.refresh()
            self._load_backup_history()
            self._load_backup_templates()
            self._refresh_security_overview(capture_capacity=False)
        except Exception as e:
            self._log(f"刷新工作区/项目列表失败: {e}")

    def _load_backup_templates(self):
        try:
            self._backup_templates = self.db_service.get_backup_templates()
        except Exception as e:
            self._log(f"加载备份方案失败: {e}")
            self._backup_templates = []
        self.template_combo.blockSignals(True)
        self.template_combo.clear()
        self.template_combo.addItem("（手动配置）", None)
        for template in self._backup_templates:
            label = template.name
            if template.description:
                label += f" - {template.description}"
            self.template_combo.addItem(label, template.template_id)
        self.template_combo.blockSignals(False)
        self.delete_template_btn.setEnabled(bool(self._backup_templates))

    def _apply_selected_template(self, index: int):
        template_id = self.template_combo.itemData(index)
        if not template_id:
            return
        template = next(
            (t for t in self._backup_templates if t.template_id == template_id), None
        )
        if template is None:
            return
        self._target_paths = list(template.target_paths)
        self._rebuild_target_rows()
        self.algorithm_combo.setCurrentIndex(
            0 if template.algorithm == ChecksumAlgorithm.XXHASH64 else 1
        )
        self.verify_check.setChecked(template.verify_after_copy)
        self._log(f"已应用备份方案: {template.name}")

    def _save_backup_template(self):
        if not self._target_paths:
            QMessageBox.warning(self, "提示", "请先添加至少一个备份目标")
            return
        draft = BackupTemplate(
            template_id="",
            name="",
            target_paths=list(self._target_paths),
            algorithm=(
                ChecksumAlgorithm.XXHASH64
                if self.algorithm_combo.currentIndex() == 0
                else ChecksumAlgorithm.MD5
            ),
            verify_after_copy=self.verify_check.isChecked(),
        )
        values = edit_backup_template(self, draft)
        if not values:
            return
        try:
            template = self.db_service.create_backup_template(**values)
            self._load_backup_templates()
            index = self.template_combo.findData(template.template_id)
            if index >= 0:
                self.template_combo.setCurrentIndex(index)
            self._log(f"已保存备份方案: {template.name}")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存备份方案失败：{e}")

    def _delete_backup_template(self):
        template_id = self.template_combo.currentData()
        if not template_id:
            QMessageBox.information(self, "提示", "请选择要删除的备份方案")
            return
        template = next(
            (t for t in self._backup_templates if t.template_id == template_id), None
        )
        if template is None:
            return
        reply = QMessageBox.question(
            self,
            "确认删除",
            f"确定删除备份方案「{template.name}」？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        if self.db_service.delete_backup_template(template_id):
            self._load_backup_templates()
            self._log(f"已删除备份方案: {template.name}")

    def _load_backup_history(self):
        """加载备份作业历史（最近 20 条），供断点续传 / 重试选择。"""
        try:
            jobs = self.db_service.get_backup_job_summaries(limit=20)
        except Exception as e:
            self._log(f"加载备份历史失败: {e}")
            return
        self.history_table.setRowCount(0)
        status_text = {
            "completed": "完成",
            "partial": "部分完成",
            "failed": "失败",
            "running": "进行中",
        }
        for raw in jobs[:20]:
            row = self.history_table.rowCount()
            self.history_table.insertRow(row)
            values = [
                str(raw["created_at"])[:16].replace("T", " "),
                raw["project_id"] or "—",
                raw["source_path"],
                str(raw.get("target_count", 0)),
                status_text.get(raw["status"], raw["status"]),
                str(raw.get("failed_count", 0)),
            ]
            for col, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                if col == 0:
                    item.setData(Qt.UserRole, raw["job_id"])
                self.history_table.setItem(row, col, item)

    def focus_backup_job(self, job_id: str):
        """Select a backup job row opened from the operation log viewer."""
        for row in range(self.history_table.rowCount()):
            item = self.history_table.item(row, 0)
            if item is not None and item.data(Qt.UserRole) == job_id:
                self.history_table.selectRow(row)
                self.history_table.scrollToItem(item)
                return

    def _on_history_selection_changed(self):
        """选中历史作业 → 显示失败文件列表并启用重试按钮。"""
        self.retry_btn.setEnabled(False)
        self.history_failed_label.setText(
            "失败文件：选中上方记录后显示（可断点续传 / 重试）"
        )
        if self.task_vm.is_running():
            return
        rows = self.history_table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        job_id_item = self.history_table.item(row, 0)
        if job_id_item is None:
            return
        job_id = job_id_item.data(Qt.UserRole)
        try:
            summary = self.db_service.get_backup_failed_summary(job_id, limit=50)
        except Exception as e:
            self._log(f"加载备份失败摘要失败 {job_id}: {e}")
            return
        if summary is None:
            return
        failed_rows = summary.get("failed_files", [])
        failed_total = int(summary.get("failed_total", 0))
        if failed_total:
            shown = "\n".join(
                f"{Path(item['target_path']).name} / {item['relative_path']}"
                for item in failed_rows[:50]
            )
            if failed_total > len(failed_rows[:50]):
                shown += f"\n…（共 {failed_total} 个文件）"
            self.history_failed_label.setText(shown)
            if summary.get("status") in ("partial", "failed"):
                self.retry_btn.setEnabled(True)
        else:
            self.history_failed_label.setText("该作业无失败文件记录")

    @safe_slot("重试失败文件失败")
    def _retry_failed_files(self):
        """重试选中备份作业的失败文件（断点续传语义）。"""
        if self.task_vm.is_running():
            QMessageBox.warning(self, "提示", "已有后台任务正在运行，请稍候")
            return
        rows = self.history_table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        job_id_item = self.history_table.item(row, 0)
        if job_id_item is None:
            return
        job_id = job_id_item.data(Qt.UserRole)
        job = self.backup_service.load_job(job_id)
        if job is None:
            QMessageBox.warning(self, "提示", "找不到该备份作业记录")
            return
        failed_total = sum(len(t.failed_files) for t in job.targets)
        detail = "\n".join(
            f"· {t.name}: {len(t.failed_files)} 个文件"
            for t in job.targets
            if t.failed_files
        )
        reply = QMessageBox.question(
            self,
            "重试失败文件",
            f"将重新拷贝该作业中失败的 {failed_total} 个文件到对应目标：\n\n"
            f"{detail}\n\n"
            "目标中已存在且校验一致的文件会自动跳过（断点续传）。是否继续？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return

        raw = self.db_service.get_backup_job(job_id)
        project_id = raw["project_id"] if raw else None
        self._backup_project_id = project_id

        self.start_btn.setEnabled(False)
        self.retry_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress_bar.setValue(0)
        self.status_label.setText("正在重试失败文件…")
        self._log(
            f"开始重试备份作业 [{job_id}]：{failed_total} 个失败文件"
            + (f"，关联项目 {project_id}" if project_id else "")
        )

        self._task_kind = "backup"
        self.task_vm.start(
            self.backup_service.retry_failed_files,
            job_id,
            project_id=project_id,
            task_name="重试备份",
            recovery_info={"job_id": job_id},
            verify=self.verify_check.isChecked(),
            inject_progress=True,
            inject_file_completed=True,
        )

    def _pick_directory(self, title: str, category: str = "default") -> str:
        """统一的目录选择对话框（委托给共享工具函数，处理打包兼容）。"""
        return pick_directory(self, title, category=category)

    def _select_source(self):
        path = self._pick_directory("选择存储卡路径", category="backup_source")
        if path:
            self.source_edit.setText(path)
            # 扫描文件信息
            try:
                files = self.backup_service.scan_source(path)
                total_size = sum(f["size"] for f in files)
                self._log(f"已选择源路径: {path}")
                self._log(f"发现 {len(files)} 个文件，总大小 {format_size(total_size)}")
            except Exception as e:
                self._log(f"扫描失败: {e}")

    def _add_target(self):
        path = self._pick_directory("选择备份目标路径", category="backup_target")
        if path:
            self._target_paths.append(path)
            self._rebuild_target_rows()
            self._log(f"添加备份目标: {path}")
        else:
            self._log("未选择目录")

    def _remove_target_at(self, index: int):
        """移除指定索引的备份目标"""
        if 0 <= index < len(self._target_paths):
            removed = self._target_paths.pop(index)
            self._rebuild_target_rows()
            self._log(f"已移除备份目标: {removed}")

    def _rebuild_target_rows(self):
        """根据 _target_paths 重建内联行控件。

        每行：序号 + 路径（可选中复制）+ 独立删除按钮。
        空列表时隐藏容器，显示空状态提示。
        """
        # 清空旧行（保留末尾 stretch）
        while self.target_container_layout.count() > 1:
            item = self.target_container_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        has_targets = len(self._target_paths) > 0
        self.target_scroll.setVisible(has_targets)
        self.target_empty_label.setVisible(not has_targets)

        for i, path in enumerate(self._target_paths):
            row = QWidget()
            row.setStyleSheet(f"""
                QWidget {{
                    background-color: {COLOR.BG_APP};
                    border-radius: {RADIUS.ROW}px;
                }}
            """)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(8, 4, 4, 4)
            row_layout.setSpacing(8)

            idx_label = QLabel(f"{i + 1}.")
            idx_label.setFixedWidth(24)
            idx_label.setStyleSheet(
                f"color: {COLOR.TEXT_SECONDARY}; font-weight: bold; background: transparent;"
            )
            row_layout.addWidget(idx_label)

            path_label = QLabel(path)
            path_label.setToolTip(path)
            path_label.setStyleSheet(
                f"color: {COLOR.TEXT_PRIMARY}; background: transparent;"
            )
            path_label.setWordWrap(False)
            path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            row_layout.addWidget(path_label, 1)

            # 显示该目标的磁盘剩余空间（预检提示）
            try:
                usage = shutil.disk_usage(path)
                space_text = f"剩余 {format_size(usage.free)}"
            except Exception:
                space_text = "剩余 —"
            space_label = QLabel(space_text)
            space_label.setToolTip("备份前会校验目标剩余空间是否足够")
            space_label.setStyleSheet(
                f"color: {COLOR.TEXT_SECONDARY}; background: transparent; font-size: {FONT_SIZE.SM}px;"
            )
            row_layout.addWidget(space_label)

            del_btn = QPushButton()
            del_btn.setFixedSize(24, 24)
            # Qt 内置标准图标替代 ✕ 字形（§5.4）
            del_btn.setIcon(
                self.style().standardIcon(QStyle.StandardPixmap.SP_DialogCloseButton)
            )
            del_btn.setToolTip("移除此目标")
            del_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {COLOR.BORDER_LIGHT};
                    border: none;
                    border-radius: {RADIUS.ROW}px;
                    color: {COLOR.TEXT_SECONDARY};
                    font-size: {FONT_SIZE.SM}px;
                }}
                QPushButton:hover {{ background-color: {COLOR.DANGER_HOVER}; color: white; }}
            """)
            # 用默认参数捕获当前索引，避免闭包延迟绑定
            del_btn.clicked.connect(lambda _, idx=i: self._remove_target_at(idx))
            row_layout.addWidget(del_btn)

            self.target_container_layout.insertWidget(
                self.target_container_layout.count() - 1, row
            )

    def _clear_targets(self):
        """清空所有备份目标"""
        if not self._target_paths:
            return
        reply = QMessageBox.question(
            self,
            "确认",
            f"确定清空全部 {len(self._target_paths)} 个备份目标？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self._target_paths.clear()
            self._rebuild_target_rows()
            self._log("已清空所有备份目标")

    @safe_slot("启动备份失败")
    def _start_backup(self):
        source = self.source_edit.text()
        if not source:
            QMessageBox.warning(self, "提示", "请先选择源路径")
            return

        targets = list(self._target_paths)

        if not targets:
            QMessageBox.warning(self, "提示", "请至少添加一个备份目标")
            return

        # 覆盖确认：扫描源目录与各目标目录的同名文件冲突
        try:
            from pathlib import Path as _Path

            src_path = _Path(source)
            if src_path.is_dir():
                source_file_names = [p.name for p in src_path.iterdir() if p.is_file()]
                conflicts = find_overwrite_conflicts(source_file_names, targets)
                if conflicts:
                    detail_lines = []
                    total = 0
                    for t_dir, names in conflicts.items():
                        total += len(names)
                        preview = "、".join(names[:5]) + ("…" if len(names) > 5 else "")
                        detail_lines.append(
                            f"  · {t_dir}（{len(names)} 个）: {preview}"
                        )
                    detail = "\n".join(detail_lines)
                    reply = QMessageBox.question(
                        self,
                        "存在同名文件",
                        f"以下目标目录中已存在 {total} 个同名文件，继续备份将覆盖：\n\n{detail}\n\n是否继续？",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    if reply != QMessageBox.Yes:
                        self._log("用户取消备份：存在同名文件冲突")
                        return
        except Exception as e:
            # 冲突检测失败不阻塞备份流程，仅记日志
            self._log(f"（警告）覆盖冲突检测失败: {e}")

        # 确定算法
        algorithm = (
            ChecksumAlgorithm.XXHASH64
            if self.algorithm_combo.currentIndex() == 0
            else ChecksumAlgorithm.MD5
        )

        # 当前关联的项目（可空）
        project_id = self.selector.get_current_project_id()
        # 锁定本次备份关联的项目，避免备份过程中用户切换项目导致导入到错误项目
        self._backup_project_id = project_id

        # 创建备份作业；增量模式以持久化快照筛选不变文件。
        if self.incremental_check.isChecked():
            self.current_job = self.backup_service.create_incremental_backup_job(
                source,
                targets,
                algorithm,
                project_id=project_id,
            )
            unchanged = self.current_job.__dict__.get("_unchanged_files", 0)
            self._log(f"增量快照比对完成：{unchanged} 个未变化文件将跳过复制")
        else:
            self.current_job = self.backup_service.create_backup_job(
                source, targets, algorithm
            )
        self._log(
            f"创建备份作业 [{self.current_job.job_id}]: {len(targets)} 个目标, "
            f"{self.current_job.total_files} 个文件"
            + (f"，关联项目 {project_id}" if project_id else "")
        )

        # 磁盘空间预检：任一目标剩余空间不足 / FAT32 单文件 >4GiB 则拒绝启动
        job_files = getattr(self.current_job, "_files_cache", None) or []
        file_sizes = [int(item.get("size", 0)) for item in job_files]
        mapped_files = [
            item
            for item in job_files
            if isinstance(item, dict) and item.get("name_mapping")
        ]
        if mapped_files:
            self._log(
                f"（提示）{len(mapped_files)} 个文件名已按跨平台规则安全化/去重，"
                "目标文件以映射后的名称为准"
            )
        space_results = self.backup_service.check_target_space(
            targets, self.current_job.total_bytes, file_sizes=file_sizes
        )
        for r in space_results:
            state = "充足" if r["sufficient"] else "不足"
            self._log(
                f"  空间预检 {r['path']}: 需要 {format_size(r['needed'])}，"
                f"剩余 {format_size(r['free'])}（{state}）"
            )
        insufficient = [r for r in space_results if not r["sufficient"]]
        if insufficient:
            detail_lines = []
            for r in insufficient:
                error_note = f"（{r['error']}）" if r.get("error") else ""
                detail_lines.append(
                    f"  · {r['path']}: 需要 {format_size(r['needed'])}，"
                    f"剩余 {format_size(r['free'])} {error_note}"
                )
            self.status_banner.set_status(
                "error",
                f"预检未通过：{len(insufficient)} 个备份目标剩余空间不足，已取消备份",
            )
            QMessageBox.warning(
                self,
                "目标磁盘空间不足",
                f"以下 {len(insufficient)} 个备份目标剩余空间不足，已取消备份：\n\n"
                + "\n".join(detail_lines)
                + "\n\n请更换目标磁盘或清理空间后重试。",
            )
            self._log("备份已取消：目标磁盘空间不足")
            return

        # 预检通过（§6.3）：空间校验全部通过后再启动后台拷贝
        self.status_banner.set_status(
            "success",
            f"预检通过：{len(targets)} 个目标空间充足，共 {self.current_job.total_files} 个文件待备份",
        )

        # 启动后台线程
        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress_bar.setValue(0)

        # 显式契约：声明注入 progress / file_completed 信号转发回调，
        # 由 WorkerThread 在 run() 中以关键字参数注入 execute_backup
        self._task_kind = "backup"
        self.task_vm.start(
            self.backup_service.execute_backup,
            self.current_job,
            project_id=project_id,
            task_name="数据备份",
            recovery_info={"job_id": self.current_job.job_id},
            verify=self.verify_check.isChecked(),
            inject_progress=True,
            inject_file_completed=True,
        )
        self.mhl_btn.setEnabled(True)

    @safe_slot("校验已有备份失败")
    def _verify_existing_backup(self):
        """独立校验已关联项目素材的备份完整性（存在性 + 校验和比对）。"""
        project_id = self.selector.get_current_project_id()
        if not project_id:
            QMessageBox.warning(
                self,
                "提示",
                "请先在「关联项目」中选择要校验的项目。\n"
                "仅当备份时关联了项目，素材的备份位置才会被记录。",
            )
            return
        if self.task_vm.is_running():
            QMessageBox.warning(self, "提示", "已有后台任务正在运行，请稍候")
            return

        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.verify_backup_btn.setEnabled(False)
        self.progress_bar.setValue(0)
        self.status_label.setText("正在校验已有备份…")
        self._log(f"开始校验项目备份完整性: {project_id}")

        self._task_kind = "verify"
        self.task_vm.start(
            self.backup_service.verify_backup,
            project_id,
            task_name="备份完整性校验",
            recovery_info={"project_id": project_id},
            progress_callback=lambda cur, tot, msg: self._verify_progress.emit(
                cur, tot, msg
            ),
            inject_cancel_check=True,
        )

    @Slot(int, int, str)
    def _on_verify_progress(self, current: int, total: int, message: str):
        if total > 0:
            self.progress_bar.setValue(int(current / total * 1000))
        self.status_label.setText(message)

    @Slot(object)
    def _on_verify_finished(self, stats):
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.verify_backup_btn.setEnabled(True)
        self.progress_bar.setValue(1000)
        self.status_label.setText("备份校验完成")
        if stats["mismatch"] or stats["missing"]:
            self.status_banner.set_status(
                "warning",
                f"备份校验完成：不一致 {stats['mismatch']} 个，缺失 {stats['missing']} 个",
            )
        else:
            self.status_banner.set_status(
                "success", f"备份校验完成：{stats['matched']} 个文件校验一致"
            )
        self._log(
            f"备份校验完成: 检查 {stats['checked']}，一致 {stats['matched']}，"
            f"不一致 {stats['mismatch']}，缺失 {stats['missing']}"
        )

        parts = [
            f"共检查 {stats['checked']} 个备份文件",
            f"校验和一致：{stats['matched']}",
            f"校验和不一致：{stats['mismatch']}",
            f"文件缺失：{stats['missing']}",
            f"无校验和（仅检查存在）：{stats['unhashable']}",
        ]
        if stats["errors"]:
            parts.append(f"其他异常：{len(stats['errors'])} 条")
        QMessageBox.information(self, "备份校验结果", "\n".join(parts))
        self._refresh_security_overview(capture_capacity=False)

    @safe_slot("导出 MHL 失败")
    def _export_mhl(self):
        """导出当前备份作业的 ASC MHL v2 校验清单（XML）。"""
        if not self.current_job:
            return
        source_name = Path(self.current_job.source_path).name or "backup"
        default_name = f"{source_name}-ascmhl.xml"
        path = pick_save_file(
            self, "导出 MHL 校验清单", default_name, "MHL 文件 (*.xml);;所有文件 (*)"
        )
        if not path:
            return
        content = self.backup_service.generate_mhl_report(self.current_job)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        self._log(f"✅ ASC MHL 校验清单已导出: {path}")

    @safe_slot("导入 MHL 校验失败")
    def _verify_mhl(self):
        """选择外部 MHL 清单和基准目录，后台逐文件校验（交接素材核验）。"""
        if self.task_vm.is_running():
            QMessageBox.warning(self, "提示", "已有后台任务正在运行，请稍候")
            return
        mhl_path = pick_open_file(
            self, "选择 MHL 校验清单", "", "MHL 文件 (*.xml *.mhl);;所有文件 (*)"
        )
        if not mhl_path:
            return
        root_dir = pick_directory(self, "选择清单对应的素材目录", "mhl_verify_root")
        if not root_dir:
            return

        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.verify_backup_btn.setEnabled(False)
        self.progress_bar.setValue(0)
        self.status_label.setText("正在按 MHL 清单校验…")
        self._log(f"开始 MHL 校验: 清单 {mhl_path}，目录 {root_dir}")

        self._task_kind = "verify_mhl"
        self.task_vm.start(
            self.backup_service.verify_mhl_files,
            mhl_path,
            root_dir,
            task_name="MHL 清单校验",
            progress_callback=lambda cur, tot, msg: self._verify_progress.emit(
                cur, tot, msg
            ),
            inject_cancel_check=True,
        )

    def _on_mhl_verify_finished(self, result):
        """MHL 校验完成：展示汇总与失败明细。"""
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.verify_backup_btn.setEnabled(True)
        self.status_label.setText(f"MHL 校验完成: {result.summary()}")
        if result.cancelled:
            self.status_banner.set_status("warning", "MHL 校验已取消")
        elif result.mismatched or result.missing or result.skipped:
            self.status_banner.set_status(
                "warning", f"MHL 校验发现未校验条目: {result.summary()}"
            )
        else:
            self.status_banner.set_status(
                "success", f"MHL 校验通过: {result.summary()}"
            )
        self._log(f"MHL 校验结果: {result.summary()}")

        for d in result.details:
            if d["status"] == "verified":
                continue
            if d["status"] == "missing":
                self._log(f"  ⚠️ 缺失: {d['path']}")
            elif d["status"] == "mismatched":
                self._log(f"  ❌ 哈希不匹配: {d['path']}")
                self._log(f"      期望 {d.get('expected', '')}")
                self._log(f"      实际 {d.get('actual', '')}")
            elif d["status"] == "skipped":
                self._log(f"  ⏭️ 跳过: {d['path']}（{d.get('reason', '')}）")

        if result.mismatched or result.missing:
            lines = [f"MHL 校验发现 {result.mismatched + result.missing} 个问题："]
            for d in result.details:
                if d["status"] in ("missing", "mismatched"):
                    mark = "缺失" if d["status"] == "missing" else "哈希不匹配"
                    lines.append(f"[{mark}] {d['path']}")
            show_error(
                title="MHL 校验发现问题",
                description="部分文件与清单不一致，详见日志。",
                details="\n".join(lines),
                parent=self,
            )
        elif not result.cancelled:
            QMessageBox.information(
                self, "MHL 校验结果", f"全部通过：{result.verified} 个文件校验一致。"
            )

    def _cancel_backup(self):
        self.task_vm.cancel()
        self._post_backup_vm.cancel()
        self.backup_service.cancel()
        self._log("用户取消备份操作")
        self.cancel_btn.setEnabled(False)

    @Slot(str, object)
    def _on_file_completed(self, target: str, task):
        """单文件拷贝完成回调"""
        try:
            name = Path(task.source_path).name
        except Exception:
            name = task.source_path
        self._log(f"  ✓ {name} -> {target}")

    @Slot(str, float, str)
    def _on_progress(self, target: str, progress: float, message: str):
        self.progress_bar.setValue(int(progress * 1000))
        percent = int(progress * 100)
        self.status_label.setText(f"[{target}] {message} ({percent}%)")

    @Slot(object)
    def _on_finished(self, result):
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.progress_bar.setValue(1000)
        # worker 已连 deleteLater，这里清空引用避免悬挂

        job = result
        if job.status.value == "completed":
            self.status_label.setText("备份完成，所有目标验证通过")
            self.status_banner.set_status("success", "备份完成：所有目标验证通过")
            self._log(f"备份完成! 状态: {job.status.value}")
        elif job.status.value == "partial":
            self.status_label.setText("部分备份完成")
            self.status_banner.set_status(
                "warning", "部分目标备份失败，可在「备份历史」重试失败文件"
            )
            self._log("部分完成，请检查失败目标")
        else:
            self.status_label.setText("备份失败")
            self.status_banner.set_status("error", "备份失败，请查看日志定位原因")
            self._log(f"备份失败: {job.status.value}")

        # 失败/部分完成时，历史区提供断点续传入口
        if job.status.value in ("partial", "failed"):
            self._log(
                "提示：可在下方「备份历史」选中该作业，点击「重试失败文件」"
                "只补拷失败的文件"
            )

        for target in job.targets:
            status_icon = "✅" if target.status.value == "completed" else "❌"
            self._log(
                f"  {status_icon} {target.name}: {target.status.value} "
                f"({target.completed_files}/{target.total_files} 文件)"
            )

        job_files = getattr(job, "_files_cache", None) or []
        mappings = [
            item["name_mapping"]
            for item in job_files
            if isinstance(item, dict) and item.get("name_mapping")
        ]
        for mapping in mappings[:20]:
            self._log(
                f"  · 文件名映射: {mapping.get('from')} -> {mapping.get('to')} "
                f"（{'/'.join(mapping.get('reasons', []))}）"
            )

        project_id = self._backup_project_id
        if project_id and job.status.value in ("completed", "partial"):
            self._post_backup_job = job
            self._post_backup_vm.start(
                self._register_backup_assets,
                job,
                project_id,
                inject_cancel_check=True,
                task_name="备份后登记素材",
                project_id=project_id,
            )
            self.start_btn.setEnabled(False)
            self.cancel_btn.setEnabled(True)
            self.status_label.setText("备份完成，正在后台登记素材…")
            return

        self._finish_backup_ui(job)

    def _register_backup_assets(self, job, project_id, cancel_check=None):
        """后台登记备份源素材并回写成功目标，避免 UI 线程读盘和算哈希。"""
        files = getattr(job, "_files_cache", None)
        if files is None:
            files = self.backup_service.scan_source(job.source_path)
        source_paths = [item["path"] for item in files]
        import_result = self.import_service.import_assets(
            project_id=project_id,
            file_paths=source_paths,
            compute_checksum=True,
            read_metadata=True,
            copy_to_workspace=False,
            cancel_check=cancel_check,
        )
        imported = import_result.get("imported", 0)
        for target in job.targets:
            if target.status.value == "completed":
                self.db_service.add_backup_location_to_assets(
                    source_paths, target.path, project_id=project_id
                )
        return {
            "source_count": len(source_paths),
            "imported": imported,
            "skipped": import_result.get("skipped", 0),
            "failed": import_result.get("failed", 0),
        }

    @Slot(object)
    def _on_post_backup_finished(self, result):
        job, self._post_backup_job = self._post_backup_job, None
        if job is None:
            return
        self._log(
            f"登记完成: 新增 {result['imported']}, 跳过 {result['skipped']}（已存在）, "
            f"失败 {result['failed']}"
        )
        self._finish_backup_ui(job)

    @Slot(str)
    def _on_post_backup_error(self, error):
        job, self._post_backup_job = self._post_backup_job, None
        self._log(f"自动登记素材失败（不影响备份结果）: {error}")
        if job is not None:
            self._finish_backup_ui(job)

    def _finish_backup_ui(self, job):
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        # 广播 assets_changed，让素材库知道 backup_locations 已更新
        if job.status.value in ("completed", "partial"):
            try:
                get_data_bus().emit_data_changed("assets_changed")
                self._log("已通知其他视图刷新素材备份位置信息")
            except Exception as e:
                self._log(f"通知其他视图失败（不影响备份结果）: {e}")

        # 备份完成提示；团队模式提供跳转拍摄日志的快捷入口（个人模式隐藏）
        if job.status.value in ("completed", "partial"):
            status_text = (
                "所有目标验证通过"
                if job.status.value == "completed"
                else "部分目标未完成，请检查失败目标"
            )
            msg_box = QMessageBox(self)
            msg_box.setIcon(QMessageBox.Information)
            msg_box.setWindowTitle("备份完成")
            mappings = [
                item["name_mapping"]
                for item in (getattr(job, "_files_cache", None) or [])
                if isinstance(item, dict) and item.get("name_mapping")
            ]
            mapping_note = (
                f"\n\n已按跨平台规则映射/去重 {len(mappings)} 个文件名（详见日志）。"
                if mappings
                else ""
            )
            msg_box.setText(f"备份完成！\n\n{status_text}{mapping_note}")
            goto_log_btn = None
            if is_enabled("shooting_log"):
                goto_log_btn = msg_box.addButton("去拍摄日志", QMessageBox.AcceptRole)
            ok_btn = msg_box.addButton("确定", QMessageBox.RejectRole)
            msg_box.setDefaultButton(ok_btn)
            msg_box.exec()
            if goto_log_btn is not None and msg_box.clickedButton() is goto_log_btn:
                try:
                    main_window = self.window()
                    if hasattr(main_window, "open_shooting_log"):
                        main_window.open_shooting_log()
                except Exception as e:
                    logger.warning(f"打开场记标签页失败: {e}")

        # 刷新备份历史表（含失败文件与最新状态）
        try:
            self._load_backup_history()
            self._refresh_security_overview(capture_capacity=True)
        except Exception as e:
            self._log(f"刷新备份历史失败: {e}")

    @Slot(str)
    def _on_error(self, error: str):
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.verify_backup_btn.setEnabled(True)
        self.status_label.setText(f"错误: {error}")
        self.status_banner.set_status("error", f"备份执行出错: {error}")
        self._log(f"错误: {error}")
        show_error(
            title="备份错误",
            description=error,
            details=error,
            parent=self,
        )

    @Slot(object)
    def _on_task_finished(self, result):
        """统一任务完成入口，避免每次启动任务重复连接信号。"""
        task_kind = self._task_kind
        self._task_kind = None
        if task_kind == "verify":
            self._on_verify_finished(result)
        elif task_kind == "verify_mhl":
            self._on_mhl_verify_finished(result)
        elif task_kind == "backup":
            self._on_finished(result)

    @Slot(str)
    def _on_task_error(self, error: str):
        """统一任务错误入口，避免重复弹出错误提示。"""
        self._task_kind = None
        self._on_error(error)

    def _log(self, message: str):
        self.status_panel.log(message)
