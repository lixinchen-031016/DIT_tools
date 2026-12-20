"""轻量目录选择器：只枚举子目录且限制数量，避免大目录拖慢目录选择。"""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from DITWorkstation.Utils.common import list_subdirectories


class LightweightDirectoryDialog(QDialog):
    """轻量目录浏览器，保留「上一层/进入子目录/手动输入路径」能力。"""

    def __init__(self, parent=None, title: str = "选择目录", start_path: str = ""):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 440)
        self._limit = 500
        self._current = self._resolve_start(start_path)

        layout = QVBoxLayout(self)
        path_row = QHBoxLayout()
        self.up_btn = QPushButton("上一层")
        self.up_btn.clicked.connect(self._go_up)
        path_row.addWidget(self.up_btn)
        self.path_edit = QLineEdit(str(self._current))
        self.path_edit.returnPressed.connect(self._apply_path_edit)
        path_row.addWidget(self.path_edit, 1)
        self.go_btn = QPushButton("前往")
        self.go_btn.clicked.connect(self._apply_path_edit)
        path_row.addWidget(self.go_btn)
        layout.addLayout(path_row)

        self.list_widget = QListWidget()
        self.list_widget.itemDoubleClicked.connect(self._enter_item)
        layout.addWidget(self.list_widget, 1)

        self.hint_label = QLabel("")
        self.hint_label.setStyleSheet("color: #777; font-size: 12px;")
        layout.addWidget(self.hint_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        select_btn = QPushButton("选择当前目录")
        select_btn.clicked.connect(self.accept)
        btn_row.addWidget(select_btn)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

        self._refresh()

    @staticmethod
    def _resolve_start(start_path: str) -> Path:
        candidate = Path(start_path).expanduser() if start_path else Path.home()
        try:
            if candidate.is_file():
                candidate = candidate.parent
            if not candidate.is_dir():
                candidate = (
                    candidate.parent if candidate.parent.is_dir() else Path.home()
                )
        except OSError:
            candidate = Path.home()
        return candidate

    def current_path(self) -> str:
        return str(self._current)

    def _refresh(self):
        self.path_edit.setText(str(self._current))
        self.list_widget.clear()
        directories = list_subdirectories(self._current, limit=self._limit)
        for directory in directories:
            item = QListWidgetItem(f"📁 {directory.name}")
            item.setData(Qt.UserRole, str(directory))
            self.list_widget.addItem(item)
        if len(directories) >= self._limit:
            self.hint_label.setText(
                f"仅显示前 {self._limit} 个子目录；可直接输入路径前往或继续浏览。"
            )
        else:
            self.hint_label.setText(f"共 {len(directories)} 个子目录")

    def _go_up(self):
        parent = self._current.parent
        if parent != self._current and parent.is_dir():
            self._current = parent
            self._refresh()

    def _apply_path_edit(self):
        candidate = Path(self.path_edit.text().strip()).expanduser()
        if candidate.is_dir():
            self._current = candidate
            self._refresh()
        else:
            self.hint_label.setText("路径不存在或不是目录")

    def _enter_item(self, item):
        path = item.data(Qt.UserRole)
        if path and Path(path).is_dir():
            self._current = Path(path)
            self._refresh()

    def accept(self):
        items = self.list_widget.selectedItems()
        if items:
            selected = items[0].data(Qt.UserRole)
            if selected:
                self._current = Path(selected)
        super().accept()

    @classmethod
    def get_directory(
        cls, parent=None, title: str = "选择目录", start_path: str = ""
    ) -> str:
        dialog = cls(parent, title, start_path)
        if dialog.exec() == QDialog.Accepted:
            return dialog.current_path()
        return ""
