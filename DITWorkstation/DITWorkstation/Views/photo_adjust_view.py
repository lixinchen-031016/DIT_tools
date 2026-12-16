"""RAW 照片微调与 JPG 导出页面。"""

import platform
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from DITWorkstation.Services.ps_skill_bridge import (
    RawToJpgService,
    supported_raw_extensions,
)
from DITWorkstation.Utils import logger
from DITWorkstation.ViewModels import TaskViewModel
from DITWorkstation.Views.Styles.theme import (
    COLOR,
    PRIMARY_BUTTON_QSS,
    SUBTITLE_QSS,
    TITLE_QSS,
)
from DITWorkstation.Views.Widgets.base_views import RefreshOnShowView
from DITWorkstation.Views.Widgets.status_panel import StatusPanel


class PhotoAdjustView(RefreshOnShowView):
    """批量调整 RAW 并导出 JPG。"""

    def __init__(self):
        super().__init__()
        self.service = RawToJpgService()
        self.task_vm = TaskViewModel(self)
        self.task_vm.finished.connect(self._on_finished)
        self.task_vm.error.connect(self._on_error)
        self.task_vm.progress.connect(self._on_progress)
        self._settings: dict[Path, dict[str, float]] = {}
        self._current: Path | None = None
        self.raw_files: list[Path] = []
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        title = QLabel("照片微调与 RAW 转 JPG")
        title.setStyleSheet(TITLE_QSS)
        layout.addWidget(title)
        subtitle = QLabel(
            "选择多张 RAW 照片，导出时逐张自动调色。手动修改仅覆盖当前照片对应的参数。"
        )
        subtitle.setStyleSheet(SUBTITLE_QSS)
        layout.addWidget(subtitle)

        source_group = QGroupBox("文件")
        self.source_group = source_group
        source_form = QFormLayout(source_group)
        source_row = QHBoxLayout()
        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText("尚未选择 RAW 照片")
        self.source_edit.setReadOnly(True)
        source_button = QPushButton("添加 RAW 照片…")
        source_button.clicked.connect(self._select_raw)
        source_row.addWidget(self.source_edit, 1)
        source_row.addWidget(source_button)
        source_form.addRow("照片:", source_row)
        self.file_list = QListWidget()
        self.file_list.currentRowChanged.connect(self._switch_photo)
        source_form.addRow("已选文件:", self.file_list)
        remove = QPushButton("移除当前照片")
        remove.clicked.connect(self._remove_current)
        source_row.addWidget(remove)

        output_row = QHBoxLayout()
        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText("选择 JPG 输出目录…")
        self.output_edit.setReadOnly(True)
        output_button = QPushButton("选择目录…")
        output_button.clicked.connect(self._select_output)
        output_row.addWidget(self.output_edit, 1)
        output_row.addWidget(output_button)
        source_form.addRow("输出目录:", output_row)
        columns = QHBoxLayout()
        layout.addLayout(columns, 1)
        columns.addWidget(source_group, 1)
        source_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)

        adjust_group = QGroupBox("Camera Raw 微调")
        self.adjust_group = adjust_group
        adjust_form = QFormLayout(adjust_group)
        self.adjustment_controls = {}
        for key, label, minimum, maximum, step, decimals in (
            ("exposure", "曝光 (EV)", -5, 5, 0.05, 2),
            ("contrast", "对比度", -100, 100, 1, 0),
            ("highlights", "高光", -100, 100, 1, 0),
            ("shadows", "阴影", -100, 100, 1, 0),
            ("whites", "白色", -100, 100, 1, 0),
            ("blacks", "黑色", -100, 100, 1, 0),
            ("clarity", "清晰度", -100, 100, 1, 0),
            ("vibrance", "自然饱和度", -100, 100, 1, 0),
            ("saturation", "饱和度", -100, 100, 1, 0),
        ):
            control = QDoubleSpinBox()
            control.setRange(minimum, maximum)
            control.setSingleStep(step)
            control.setDecimals(decimals)
            control.setValue(0)
            self.adjustment_controls[key] = control
            control.valueChanged.connect(
                lambda value, key=key: self._save_value(key, value)
            )
            adjust_form.addRow(f"{label}:", control)

        self.custom_wb_check = QCheckBox("自定义白平衡")
        adjust_form.addRow(self.custom_wb_check)
        self.temperature_spin = QSpinBox()
        self.temperature_spin.setRange(2000, 50000)
        self.temperature_spin.setSingleStep(100)
        self.temperature_spin.setValue(5500)
        self.temperature_spin.setEnabled(False)
        self.tint_spin = QSpinBox()
        self.tint_spin.setRange(-150, 150)
        self.tint_spin.setValue(0)
        self.tint_spin.setEnabled(False)
        self.custom_wb_check.toggled.connect(self.temperature_spin.setEnabled)
        self.custom_wb_check.toggled.connect(self.tint_spin.setEnabled)
        self.custom_wb_check.toggled.connect(self._save_wb)
        self.temperature_spin.valueChanged.connect(self._save_wb)
        self.tint_spin.valueChanged.connect(self._save_wb)
        adjust_form.addRow("色温 (K):", self.temperature_spin)
        adjust_form.addRow("色调:", self.tint_spin)
        self.auto_tone_check = QCheckBox(
            "逐张自动设置 Camera Raw 数值（批量导出必启用）"
        )
        self.auto_tone_check.setChecked(True)
        self.auto_tone_check.setEnabled(False)
        self.auto_tone_check.setToolTip(
            "每张照片都会独立计算自动数值并导出。未修改的参数保留该照片的自动结果。"
        )
        adjust_form.addRow(self.auto_tone_check)
        reset = QPushButton("恢复当前照片的自动设置")
        reset.clicked.connect(self._reset_current)
        adjust_form.addRow(reset)
        columns.addWidget(adjust_group, 1)
        adjust_group.setEnabled(False)

        export_group = QGroupBox("JPG 导出")
        self.export_group = export_group
        export_form = QFormLayout(export_group)
        self.quality_spin = QSpinBox()
        self.quality_spin.setRange(1, 100)
        self.quality_spin.setValue(90)
        export_form.addRow("质量 (1–100):", self.quality_spin)
        layout.addWidget(export_group)

        buttons = QHBoxLayout()
        self.export_button = QPushButton("导出 JPG")
        self.export_button.setStyleSheet(PRIMARY_BUTTON_QSS)
        self.export_button.clicked.connect(self._start_export)
        buttons.addWidget(self.export_button)
        buttons.addStretch()
        layout.addLayout(buttons)

        self.status_panel = StatusPanel(show_log=False)
        self.status_panel.progress_bar.hide()
        layout.addWidget(self.status_panel)
        self.permission_button = QPushButton("打开 macOS 自动化设置")
        self.permission_button.setVisible(False)
        self.permission_button.clicked.connect(self._open_automation_settings)
        layout.addWidget(self.permission_button)

    def _select_raw(self):
        extensions = " ".join(
            f"*{suffix}" for suffix in sorted(supported_raw_extensions())
        )
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择 RAW 照片", "", f"RAW 照片 ({extensions})"
        )
        if paths:
            existing = {str(path).casefold() for path in self.raw_files}
            for value in paths:
                key = str(value).casefold()
                if key not in existing:
                    self.raw_files.append(Path(value))
                    existing.add(key)
            self._refresh_file_list()
            path = paths[0]
            if not self.output_edit.text():
                self.output_edit.setText(str(Path(path).parent))

    def _refresh_file_list(self):
        row = max(0, self.file_list.currentRow())
        self.file_list.clear()
        for path in self.raw_files:
            self.file_list.addItem(path.name)
            self.file_list.item(self.file_list.count() - 1).setToolTip(str(path))
        self.file_list.setCurrentRow(min(row, len(self.raw_files) - 1))
        self.source_edit.setText(f"已选择 {len(self.raw_files)} 张 RAW 照片")

    def _switch_photo(self, row):
        self._current = None
        self.adjust_group.setEnabled(row >= 0)
        if row < 0:
            return
        path = self.raw_files[row]
        settings = self._settings.get(path, {})
        for key, control in self.adjustment_controls.items():
            control.setValue(settings.get(key, 0))
        self.custom_wb_check.setChecked("temperature" in settings)
        self.temperature_spin.setValue(int(settings.get("temperature", 5500)))
        self.tint_spin.setValue(int(settings.get("tint", 0)))
        self._current = path

    def _save_value(self, key, value):
        if self._current:
            self._settings.setdefault(self._current, {})[key] = value

    def _save_wb(self):
        if not self._current:
            return
        settings = self._settings.setdefault(self._current, {})
        if self.custom_wb_check.isChecked():
            settings.update(
                temperature=self.temperature_spin.value(), tint=self.tint_spin.value()
            )
        else:
            settings.pop("temperature", None)
            settings.pop("tint", None)

    def _reset_current(self):
        if self._current:
            self._settings.pop(self._current, None)
            self._switch_photo(self.file_list.currentRow())

    def _remove_current(self):
        if self._current:
            self.raw_files.remove(self._current)
            self._settings.pop(self._current, None)
            self._refresh_file_list()

    def _select_output(self):
        path = QFileDialog.getExistingDirectory(
            self,
            "选择 JPG 输出目录",
            self.output_edit.text() or self.source_edit.text(),
        )
        if path:
            self.output_edit.setText(path)

    def _start_export(self):
        if self.task_vm.is_running():
            return
        output_dir = Path(self.output_edit.text())
        raw_files = self.raw_files
        if not raw_files:
            self._show_error("请至少选择一张有效的 RAW 照片。")
            return
        if not self.output_edit.text() or not output_dir.is_dir():
            self._show_error("请选择有效的 JPG 输出目录。")
            return

        conflicts = [
            output_dir / f"{path.stem}.jpg"
            for path in raw_files
            if (output_dir / f"{path.stem}.jpg").exists()
        ]
        output_names = [path.stem.casefold() for path in raw_files]
        if len(output_names) != len(set(output_names)):
            self._show_error(
                "所选照片中存在同名文件，无法导出到同一目录。请分批选择或更改文件名。"
            )
            return
        overwrite = False
        if conflicts:
            answer = QMessageBox.question(
                self,
                "确认覆盖",
                f"发现 {len(conflicts)} 个同名 JPG。是否覆盖？选择“否”将跳过已有文件。\n"
                + "\n".join(str(path) for path in conflicts[:5]),
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.No,
            )
            if answer == QMessageBox.Cancel:
                return
            overwrite = answer == QMessageBox.Yes

        self._set_busy(True)
        self.permission_button.hide()
        self.status_panel.progress_bar.show()
        self.status_panel.progress_bar.setValue(0)
        self.status_panel.status_label.setText(
            f"准备处理 {len(raw_files)} 张 RAW 照片…"
        )
        self.task_vm.start(
            self.service.convert_many,
            [str(path) for path in raw_files],
            str(output_dir),
            per_photo={
                str(path): dict(values) for path, values in self._settings.items()
            },
            confirmed_outputs={path.absolute() for path in conflicts},
            auto_tone=True,
            quality=self.quality_spin.value(),
            overwrite=overwrite,
            inject_progress=True,
            inject_cancel_check=True,
            task_name="批量 RAW 转 JPG",
        )

    def _on_progress(self, _target, progress, message):
        self.status_panel.progress_bar.setValue(round(progress * 100))
        self.status_panel.status_label.setText(message)

    def _on_finished(self, result):
        self._set_busy(False)
        self.permission_button.setVisible(False)
        summary = (
            f"批量导出完成：成功 {result['succeeded']} 张，"
            f"跳过 {result['skipped']} 张，失败 {result['failed']} 张。"
        )
        fallbacks = [
            item.get("fallback_reason", "")
            for item in result["results"]
            if item.get("backend") == "rawpy"
        ]
        if fallbacks:
            summary += f" 其中 {len(fallbacks)} 张使用 rawpy 自动亮度。首个原因为{fallbacks[0]}"
            self.permission_button.setVisible(
                platform.system() == "Darwin"
                and any("自动化" in reason for reason in fallbacks)
            )
        for row, item in enumerate(result["results"]):
            entry = self.file_list.item(row)
            if entry:
                entry.setToolTip(
                    item["source"]
                    + "\n"
                    + (
                        item.get("fallback_reason")
                        or item.get("message")
                        or "Photoshop Camera Raw"
                    )
                )
        self.status_panel.status_label.setText(summary)
        has_notices = fallbacks or result["failed"] or result["skipped"]
        self.status_panel.status_label.setStyleSheet(
            f"color: {COLOR.WARNING if has_notices else COLOR.SUCCESS};"
        )
        self.status_panel.status_label.setWordWrap(True)
        self.status_panel.progress_bar.setValue(100)
        failures = [
            f"{Path(item['source']).name}: {item.get('message', '')}"
            for item in result["results"]
            if item["status"] == "error"
        ]
        if failures:
            QMessageBox.warning(self, "部分照片导出失败", "\n".join(failures[:10]))

    @staticmethod
    def _open_automation_settings():
        QDesktopServices.openUrl(
            QUrl(
                "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation"
            )
        )

    def _set_busy(self, busy):
        for widget in (
            self.source_group,
            self.adjust_group,
            self.export_group,
            self.export_button,
        ):
            widget.setEnabled(not busy)

    def _on_error(self, message):
        self._set_busy(False)
        self.status_panel.status_label.setText("照片处理失败")
        self.permission_button.setVisible(
            platform.system() == "Darwin" and "自动化" in message
        )
        self._show_error(f"照片处理失败：{message}")

    def _show_error(self, message):
        logger.warning(f"照片微调页面：{message}")
        QMessageBox.warning(self, "RAW 转 JPG", message)
