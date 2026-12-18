"""无头 UI 测试：布局、分页、设置持久化与模板入口（复用 conftest 的 offscreen QApplication）"""

from datetime import UTC

import pytest
from DITWorkstation.Services.database_service import DatabaseService
from DITWorkstation.Views.Widgets.workspace_project_selector import (
    WorkspaceProjectSelector,
)
from PySide6.QtGui import QAction, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import QComboBox, QGridLayout, QPushButton, QWidget

# ===== 工作区选择器：新建按钮置于下拉框下方 =====


def test_selector_buttons_below_layout(tmp_dir):
    db = DatabaseService(db_path=tmp_dir / "test.db")
    sel = WorkspaceProjectSelector(
        project_widget="combo",
        show_new_project=True,
        buttons_below=True,
        db_service=db,
    )
    sel.show()
    layout = sel.layout()
    assert isinstance(layout, QGridLayout)
    combos = sel.findChildren(QComboBox)
    buttons = [b for b in sel.findChildren(QPushButton)]
    assert buttons, "应存在新建按钮"
    combo_bottom = max(c.mapTo(sel, c.rect().bottomLeft()).y() for c in combos)
    btn_top = min(b.mapTo(sel, b.rect().topLeft()).y() for b in buttons)
    assert btn_top >= combo_bottom - 2, "新建按钮应位于下拉框下方，不能重叠"


def test_selector_horizontal_layout_no_buttons_below(tmp_dir):
    """默认（非 buttons_below）仍为水平布局，不影响其他视图"""
    db = DatabaseService(db_path=tmp_dir / "test.db")
    sel = WorkspaceProjectSelector(
        project_widget="combo",
        show_new_project=True,
        buttons_below=False,
        db_service=db,
    )
    sel.show()
    from PySide6.QtWidgets import QHBoxLayout

    assert isinstance(sel.layout(), QHBoxLayout)


# ===== 素材库：分页 =====


def test_library_view_pagination(tmp_dir, monkeypatch):
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Models import MediaAsset
    from DITWorkstation.Utils import common, reset_singletons
    from PySide6.QtCore import QEventLoop, QTimer

    reset_singletons()
    reset_session_state()
    db = DatabaseService(db_path=tmp_dir / "test.db")
    common._shared_db_service = db
    try:
        project = db.create_project(name="分页项目")
        assets = [
            MediaAsset(
                asset_id=f"a{i}",
                project_id=project.project_id,
                file_path=f"/p/{i}.jpg",
                file_name=f"DSC_{i:04d}.jpg",
                tags="日戏",
            )
            for i in range(1200)
        ]
        db.add_media_assets_batch(assets)

        from DITWorkstation.Views.library_view import LibraryView

        view = LibraryView()
        monkeypatch.setattr(
            view.selector, "get_current_project_id", lambda: project.project_id
        )

        def wait_until(predicate, timeout_ms=3000):
            loop = QEventLoop()
            timer = QTimer()
            timer.setInterval(10)
            timer.timeout.connect(lambda: loop.quit() if predicate() else None)
            timer.start()
            QTimer.singleShot(timeout_ms, loop.quit)
            loop.exec()
            timer.stop()
            assert predicate()

        view._search()
        wait_until(lambda: view._total == 1200)
        assert view._total == 1200
        assert view.asset_model.rowCount() == 500
        assert view.asset_page_label.text() == "第 1 / 3 页"
        assert not view.prev_asset_page_btn.isEnabled()
        assert view.next_asset_page_btn.isEnabled()

        view._search(go_to_page=2)
        wait_until(lambda: view.asset_page_label.text() == "第 3 / 3 页")
        assert view.asset_model.rowCount() == 200
        assert view.asset_page_label.text() == "第 3 / 3 页"
        assert view.next_asset_page_btn.isEnabled() is False

        # 标签自动补全来自 asset_tags
        completer = view.tag_edit.completer()
        assert completer is not None
        assert completer.model().rowCount() == 1
    finally:
        reset_singletons()
        reset_session_state()


def test_library_view_capture_timeline_drills_into_taken_date(tmp_dir, monkeypatch):
    from datetime import datetime

    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Models import MediaAsset
    from DITWorkstation.Utils import common, reset_singletons
    from PySide6.QtCore import QEventLoop, QTimer

    reset_singletons()
    reset_session_state()
    db = DatabaseService(db_path=tmp_dir / "timeline.db")
    common._shared_db_service = db
    try:
        project = db.create_project(name="时间线项目")
        for index, taken in enumerate(
            (
                datetime(2026, 8, 1, 10, tzinfo=UTC),
                datetime(2026, 8, 1, 11, tzinfo=UTC),
                datetime(2026, 8, 2, 10, tzinfo=UTC),
            )
        ):
            db.add_media_asset(
                MediaAsset(
                    asset_id=f"timeline-{index}",
                    project_id=project.project_id,
                    file_path=f"/media/{index}.jpg",
                    file_name=f"{index}.jpg",
                    file_type=".jpg",
                    date_taken=taken,
                )
            )
        from DITWorkstation.Views.library_view import LibraryView

        view = LibraryView()
        monkeypatch.setattr(
            view.selector, "get_current_project_id", lambda: project.project_id
        )

        def wait_until(predicate, timeout_ms=3000):
            loop = QEventLoop()
            timer = QTimer()
            timer.setInterval(10)
            timer.timeout.connect(lambda: loop.quit() if predicate() else None)
            timer.start()
            QTimer.singleShot(timeout_ms, loop.quit)
            loop.exec()
            timer.stop()
            assert predicate()

        view.view_mode_combo.setCurrentIndex(1)
        view._search()
        wait_until(lambda: view._total == 3 and view.timeline.cards_layout.count() == 3)
        assert view.timeline.summary_label.text() == "按拍摄日期聚合：2 天"

        first_card = view.timeline.cards_layout.itemAt(0).widget()
        first_card.click()
        wait_until(lambda: view._total == 2 and view.asset_model.rowCount() == 2)
        assert view._current_filters["taken_from"] == "2026-08-01"
        assert view.view_mode_combo.currentIndex() == 0
    finally:
        reset_singletons()
        reset_session_state()


# ===== 设置对话框：开关写入 settings.json =====


def test_settings_dialog_persists_toggles(tmp_dir, monkeypatch):
    from DITWorkstation.Utils import common, load_app_settings

    monkeypatch.setattr(common, "_get_settings_path", lambda: tmp_dir / "settings.json")
    from DITWorkstation.Views.Widgets.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    dlg._on_verify_after_copy_toggled(False)
    dlg._on_auto_detect_toggled(False)
    cfg = load_app_settings()
    assert cfg["verify_after_copy"] is False
    assert cfg["auto_detect_volume"] is False


def test_task_history_dialog_shows_recoverable_backup_and_retry_entry(tmp_dir):
    """任务中心展示恢复上下文，并仅对可恢复备份启用重试。"""
    from DITWorkstation.Views.Widgets.task_history_dialog import TaskHistoryDialog

    db = DatabaseService(db_path=tmp_dir / "task-history.db")
    project = db.create_project(name="任务中心项目")
    task_id = db.create_task_history(
        "数据备份",
        project.project_id,
        state="recoverable",
        recovery_info={"job_id": "job-123"},
    )
    db.update_task_history(
        task_id,
        "recoverable",
        error_summary="目标介质暂时不可用",
        output={"failed_files": ["clip.mov"]},
    )

    dialog = TaskHistoryDialog(db_service=db)
    assert dialog.task_table.rowCount() == 1
    assert dialog.task_table.item(0, 1).text() == "数据备份"
    assert dialog.task_table.item(0, 3).text() == "可恢复"

    dialog.task_table.selectRow(0)
    assert "job-123" in dialog.detail_edit.toPlainText()
    assert "目标介质暂时不可用" in dialog.detail_edit.toPlainText()
    assert dialog.retry_btn.isEnabled()

    retry_call = {}
    dialog.task_vm.start = lambda *args, **kwargs: (
        retry_call.update(args=args, kwargs=kwargs) or True
    )
    dialog._retry_selected()
    assert retry_call["args"][1] == "job-123"
    assert retry_call["kwargs"]["project_id"] == project.project_id
    assert retry_call["kwargs"]["recovery_info"] == {"job_id": "job-123"}

    failed_id = db.create_task_history("素材导入", project.project_id, state="failed")
    db.update_task_history(failed_id, "failed", error_summary="导入失败")
    dialog._reload()
    dialog.task_table.selectRow(0)
    assert not dialog.retry_btn.isEnabled()
    dialog.close()


def test_low_coverage_dialogs_construct_and_validate(tmp_dir):
    """关键对话框至少能在 offscreen 环境创建并完成基本字段校验。"""
    from DITWorkstation.Models import BackupTemplate, Project, Workspace
    from DITWorkstation.Views.Widgets.backup_template_dialog import BackupTemplateDialog
    from DITWorkstation.Views.Widgets.error_dialog import ErrorDialog
    from DITWorkstation.Views.Widgets.log_viewer_dialog import LogViewerDialog
    from DITWorkstation.Views.Widgets.project_template_dialog import (
        ProjectFromTemplateDialog,
        SaveProjectAsTemplateDialog,
    )
    from DITWorkstation.Views.Widgets.workspace_dialog import WorkspaceDialog
    from DITWorkstation.Views.Widgets.zoom import ZoomableMixin

    db = DatabaseService(db_path=tmp_dir / "dialogs.db")
    workspace = Workspace(workspace_id="ws-1", name="测试工作区", path=str(tmp_dir))
    project = Project(project_id="project-1", name="测试项目", workspace_id="ws-1")
    backup = BackupTemplate(
        template_id="backup-1",
        name="双盘备份",
        target_paths=["/tmp/A"],
    )

    error = ErrorDialog("失败", "操作失败", details="traceback")
    assert error.details_text.toPlainText() == "traceback"
    error.close()

    workspace_dialog = WorkspaceDialog(workspace=workspace)
    workspace_dialog.name_edit.setText("新名称")
    workspace_dialog._on_save()
    assert workspace_dialog.get_saved_workspace().name == "新名称"
    workspace_dialog.close()

    backup_dialog = BackupTemplateDialog(template=backup)
    backup_dialog.name_edit.setText("新备份方案")
    backup_dialog._save()
    assert backup_dialog.saved_values is not None
    assert backup_dialog.saved_values["name"] == "新备份方案"
    backup_dialog.close()

    project_dialog = ProjectFromTemplateDialog(db_service=db, templates=[])
    assert project_dialog.workspace_combo.count() >= 1
    project_dialog.close()
    save_dialog = SaveProjectAsTemplateDialog(project=project)
    assert "测试项目" in save_dialog.name_edit.text()
    save_dialog.close()

    log_dialog = LogViewerDialog()
    assert log_dialog.tabs.count() >= 2
    log_dialog.close()

    class ZoomProbe(ZoomableMixin, QWidget):
        pass

    zoom = ZoomProbe()
    zoom.zoom_in()
    assert zoom._zoom_factor > 1.0
    zoom.zoom_reset()
    assert zoom._zoom_factor == 1.0
    zoom.close()


def test_maybe_show_wizard_executes_only_on_first_run(monkeypatch):
    from DITWorkstation.Views import first_run_wizard

    class FakeWizard:
        def __init__(self, parent=None):
            self.parent = parent
            self.executed = False

        def exec(self):
            self.executed = True
            return 1

    monkeypatch.setattr(first_run_wizard, "should_show_wizard", lambda: True)
    monkeypatch.setattr(first_run_wizard, "FirstRunWizard", FakeWizard)
    monkeypatch.setattr(first_run_wizard, "get_db_service", lambda: object())
    wizard = first_run_wizard.maybe_show_wizard(parent="parent")
    assert isinstance(wizard, FakeWizard)
    assert wizard.executed is True

    monkeypatch.setattr(first_run_wizard, "should_show_wizard", lambda: False)
    assert first_run_wizard.maybe_show_wizard() is None


def test_main_startup_routes_wizard_and_restored_config(monkeypatch):
    """启动入口应应用配置、创建窗口，并将向导结果路由到导入页。"""
    import DITWorkstation.main as app_main

    events = []

    class FakeApp:
        def __init__(self, _argv):
            self._font = QFont()

        @staticmethod
        def setHighDpiScaleFactorRoundingPolicy(_policy):
            events.append("dpi")

        @staticmethod
        def instance():
            return None

        def setApplicationName(self, _name):
            pass

        def setOrganizationName(self, _name):
            pass

        def setApplicationVersion(self, _version):
            pass

        def setWindowIcon(self, _icon):
            pass

        def setFont(self, _font):
            pass

        def font(self):
            return self._font

        def exec(self):
            raise RuntimeError("APP_EXEC")

    class FakeWindow:
        def __init__(self):
            self.nav_list = type(
                "Nav",
                (),
                {"setCurrentRow": lambda _self, row: events.append(("nav", row))},
            )()

        def show(self):
            events.append("show")

        def _select_stack_index(self, index):
            self.nav_list.setCurrentRow(index)

    class FakeWizard:
        _created_workspace_id = "ws-created"
        _created_project_id = "project-created"

    monkeypatch.setattr(app_main, "QApplication", FakeApp)
    monkeypatch.setattr(app_main.config, "ensure_dirs", lambda: events.append("dirs"))
    monkeypatch.setattr(app_main, "_settings_recovery_path", "recovered.json")
    monkeypatch.setattr(app_main, "MainWindow", FakeWindow)
    monkeypatch.setattr(app_main, "maybe_show_wizard", lambda parent=None: FakeWizard())
    monkeypatch.setattr(
        app_main, "apply_global_style", lambda _app: events.append("style")
    )
    monkeypatch.setattr(app_main, "get_nav_index", lambda _key: 1)
    monkeypatch.setattr(
        app_main,
        "set_current_workspace",
        lambda value: events.append(("workspace", value)),
    )
    monkeypatch.setattr(
        app_main, "set_current_project", lambda value: events.append(("project", value))
    )
    monkeypatch.setattr(
        app_main.QMessageBox, "warning", lambda *_args: events.append("warning")
    )

    with pytest.raises(RuntimeError, match="APP_EXEC"):
        app_main.main()
    assert events[:4] == ["dirs", "dpi", "warning", "style"]
    assert "show" in events
    assert ("workspace", "ws-created") in events
    assert ("project", "project-created") in events
    assert ("nav", 1) in events


def test_settings_dialog_has_location_and_cleanup_controls(tmp_dir, monkeypatch):
    """设置对话框应包含存储位置重设与日志清理控件"""
    from DITWorkstation.Utils import common

    monkeypatch.setattr(common, "_get_settings_path", lambda: tmp_dir / "settings.json")
    from DITWorkstation.Views.Widgets.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    # 存储位置：四个目录行均有「更改…」按钮
    for label in (
        dlg.db_dir_label,
        dlg.report_dir_label,
        dlg.log_dir_label,
        dlg.thumb_dir_label,
    ):
        assert label.text(), "路径标签应显示当前目录"
    assert hasattr(dlg, "delete_logs_btn")
    assert hasattr(dlg, "clear_cache_btn")
    assert dlg.delete_logs_btn.text() == "🗑 删除日志文件"
    # 标签内容应包含「共 x 个文件」之类的统计信息
    assert "日志" in dlg.log_info_label.text() or "共" in dlg.log_info_label.text()
    assert hasattr(dlg, "auto_card_automation_check")
    assert hasattr(dlg, "auto_card_project_combo")
    assert hasattr(dlg, "auto_card_template_combo")
    assert hasattr(dlg, "export_settings_btn")
    assert hasattr(dlg, "import_settings_btn")


def test_settings_dialog_change_db_dir_moves_database(tmp_dir, monkeypatch):
    """更改数据库目录：移动数据库文件并持久化新位置（不重启分支）"""
    from DITWorkstation.App import config
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Utils import common, reset_singletons

    reset_singletons()
    reset_session_state()
    monkeypatch.setattr(common, "_get_settings_path", lambda: tmp_dir / "settings.json")
    monkeypatch.setattr(config, "db_dir", tmp_dir / "old")
    monkeypatch.setattr(config, "db_name", "test.db")
    old = tmp_dir / "old"
    old.mkdir()
    db = DatabaseService(db_path=old / "test.db")
    db.create_project(name="迁移项目")
    common._shared_db_service = db
    try:
        import PySide6.QtWidgets as QW
        from DITWorkstation.Views.Widgets import settings_dialog as sd

        monkeypatch.setattr(sd, "pick_directory", lambda *a, **k: str(tmp_dir / "new"))
        monkeypatch.setattr(
            QW.QMessageBox,
            "question",
            lambda *a, **k: QW.QMessageBox.No,
        )
        dlg = sd.SettingsDialog()
        dlg._change_db_dir()
        new = tmp_dir / "new"
        assert (new / "test.db").exists(), "数据库文件应移动到新目录"
        assert config.db_dir == new
        assert common.load_app_settings()["db_dir"] == str(new)
    finally:
        reset_singletons()
        reset_session_state()


# ===== 项目概览：模板入口存在 =====
def test_dashboard_has_template_buttons(tmp_dir, monkeypatch):
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Utils import common, reset_singletons

    reset_singletons()
    reset_session_state()
    db = DatabaseService(db_path=tmp_dir / "test.db")
    common._shared_db_service = db
    try:
        from DITWorkstation.Views.project_dashboard_view import ProjectDashboardView

        view = ProjectDashboardView()
        assert hasattr(view, "btn_template")
        assert hasattr(view, "btn_save_template")
        assert view.btn_template.isHidden()
        assert view.btn_archive.isHidden()
        assert view.btn_restore.isHidden()
        # emoji 图标已移除（§5.4），按钮为纯文字
        assert view.btn_template.text() == "从模板新建项目…"
        # 回归：_setup_ui 必须完整创建全部控件（recent_ops_label / task_progress）
        assert hasattr(view, "recent_ops_label")
        assert hasattr(view, "task_progress")
        # 触发刷新不应抛 AttributeError（模拟 showEvent 后的 _refresh 路径）
        view._on_show_refresh()
    finally:
        reset_singletons()
        reset_session_state()


# ===== 功能模式：主窗口构建与导航（对应设计文档 9.2 节）=====


def _build_main_window(tmp_dir, monkeypatch, mode: str):
    """以指定功能模式构建 MainWindow（隔离 settings.json 与数据库）。"""
    from DITWorkstation.App import config
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Utils import common, reset_singletons

    reset_singletons()
    reset_session_state()
    monkeypatch.setattr(common, "_get_settings_path", lambda: tmp_dir / "settings.json")
    monkeypatch.setattr(config, "usage_mode", mode)
    db = DatabaseService(db_path=tmp_dir / "test.db")
    common._shared_db_service = db
    from DITWorkstation.Views.main_window import MainWindow

    return MainWindow()


def _teardown_main_window(window):
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Utils import reset_singletons

    try:
        window.volume_monitor.stop()
        window.close()
        window.deleteLater()
    except Exception:  # noqa: S110
        pass
    reset_singletons()
    reset_session_state()


def test_main_window_task_poll_ignores_deleted_worker_wrapper():
    """后台任务轮询容忍 Qt 已销毁但 Python 仍引用的线程包装对象。"""
    from DITWorkstation.Views.main_window import MainWindow

    class DeletedWorker:
        def isRunning(self):
            raise RuntimeError("Internal C++ object already deleted")

    assert MainWindow._worker_is_running(DeletedWorker()) is False


def test_main_window_professional_mode_builds_all_nav(tmp_dir, monkeypatch):
    """专业版保留完整导航与现有工作流入口。"""
    window = _build_main_window(tmp_dir, monkeypatch, "team")
    try:
        # 导航行数 = 5 个专业导航项 + 2 个分组标题行
        assert window.nav_list.count() == 5 + 2
        assert window.stack.count() == 5
        assert [k for k, _, _ in window.active_nav_items] == [
            "dashboard",
            "import",
            "backup",
            "raw",
            "library",
        ]
        # 团队模式注册 Ctrl+L（打开素材库场记标签页）
        keys = [s.key().toString() for s in window.findChildren(QShortcut)]
        assert "Ctrl+L" in keys
        assert "Ctrl+5" in keys
        assert "Ctrl+6" not in keys
        # 场记/报告均不再实例化为一级视图
        assert "log" not in window.view_by_key
        assert "report" not in window.view_by_key
        assert not hasattr(window, "log_view")
        assert not hasattr(window, "report_view")
    finally:
        _teardown_main_window(window)


def test_main_window_personal_mode_builds_three_nav(tmp_dir, monkeypatch):
    """普通版只提供首页、导入和备份入口。"""
    window = _build_main_window(tmp_dir, monkeypatch, "personal")
    try:
        assert window.nav_list.count() == 3 + 2
        assert window.stack.count() == 3
        assert [k for k, _, _ in window.active_nav_items] == [
            "dashboard",
            "import",
            "backup",
        ]
        keys = [s.key().toString() for s in window.findChildren(QShortcut)]
        # 普通版不注册专业页面快捷键
        assert "Ctrl+L" not in keys
        assert "Ctrl+3" in keys
        assert "Ctrl+4" not in keys
        assert "Ctrl+8" not in keys
        assert "Ctrl+9" not in keys
        # 个人模式下隐藏视图不被实例化，view_by_key 中无对应条目
        assert "log" not in window.view_by_key
        assert "report" not in window.view_by_key
        assert not hasattr(window, "log_view")
    finally:
        _teardown_main_window(window)


def test_main_window_personal_f5_and_navigation_safe(tmp_dir, monkeypatch):
    """个人模式：F5 逐页刷新不访问隐藏页面；跳转到隐藏页静默忽略"""
    window = _build_main_window(tmp_dir, monkeypatch, "personal")
    try:
        for row in range(window.nav_list.count()):
            window.nav_list.setCurrentRow(row)
            window._refresh_current_view()  # 不应抛异常
        # 跳转到隐藏页面：get_nav_index 返回 None，静默忽略不越界
        window._navigate_to("log")
        # 分组标题行存在后，列表行号 ≠ 栈索引；经映射比较
        assert (
            window._stack_index_to_row[window.stack.currentIndex()]
            == window.nav_list.currentRow()
        )
        # 跨视图跳转入口（概览 SOP 按钮）不应抛异常
        window.dashboard_view._jump_to(None)
    finally:
        _teardown_main_window(window)


def test_main_window_personal_hides_team_dashboard_entries(tmp_dir, monkeypatch):
    """个人模式：概览页隐藏日志/报告/模板/归档/审计入口"""
    window = _build_main_window(tmp_dir, monkeypatch, "personal")
    try:
        dash = window.dashboard_view
        assert dash.btn_log.isHidden()
        assert dash.btn_report.isHidden()
        assert dash.btn_archive.isHidden()
        assert dash.btn_template.isHidden()
        assert not window.project_menu.menuAction().isVisible()
        assert dash.recent_ops_label.isHidden()
        assert dash.card_logs.isHidden()
        # 个人模式 SOP 文案不出现日志/报告
        dash._refresh()
        assert "拍摄日志" not in dash.sop_hint.text()
        assert "报告" not in dash.sop_hint.text()
    finally:
        _teardown_main_window(window)


def test_project_actions_live_in_professional_menu(tmp_dir, monkeypatch):
    window = _build_main_window(tmp_dir, monkeypatch, "professional")
    try:
        assert window.project_menu.menuAction().isVisible()
        assert set(window.project_menu_actions) == {
            "new_from_template",
            "archive",
            "restore",
            "save_template",
        }
        assert [
            window.project_menu_actions[key].text()
            for key in ("new_from_template", "archive", "restore")
        ] == ["从模板新建项目…", "归档当前项目…", "恢复项目…"]
        assert "color:" in window.styleSheet()
        assert window.dashboard_view.btn_archive.isHidden()
    finally:
        _teardown_main_window(window)


def test_usage_mode_hot_switch_preserves_workspace_and_cached_views(
    tmp_dir, monkeypatch
):
    """专业版与普通版即时切换，保留缓存页面与两级存储上下文。"""
    from DITWorkstation.App.feature_flags import set_usage_mode
    from DITWorkstation.App.session_context import (
        get_current_project_id,
        get_current_workspace_id,
    )

    window = _build_main_window(tmp_dir, monkeypatch, "professional")
    try:
        library = window._ensure_view("library")
        import_view = window._ensure_view("import")
        assert library is not None
        assert import_view is not None
        library_container = window._containers["library"]
        workspace_id = get_current_workspace_id()
        project_id = get_current_project_id()

        set_usage_mode("personal")
        window._apply_usage_mode()
        assert [key for key, _, _ in window.active_nav_items] == [
            "dashboard",
            "import",
            "backup",
        ]
        assert window.stack.currentWidget() is window._containers["dashboard"]
        assert not import_view.raw_extract_btn.isHidden()
        assert library_container.parent() is window
        assert not window.project_menu.menuAction().isVisible()

        set_usage_mode("professional")
        window._apply_usage_mode()
        assert "library" in [key for key, _, _ in window.active_nav_items]
        assert window._containers["library"] is library_container
        assert library_container.parent() is window.stack
        assert window.project_menu.menuAction().isVisible()
        assert import_view.raw_extract_btn.isHidden()
        assert get_current_workspace_id() == workspace_id
        assert get_current_project_id() == project_id
    finally:
        _teardown_main_window(window)


# ===== 功能模式：项目选择器 =====


def test_selector_personal_keeps_workspace_and_scopes_projects(tmp_dir, monkeypatch):
    """普通版保留工作区选择，项目列表仍限定在所选工作区。"""
    from DITWorkstation.App import config

    monkeypatch.setattr(config, "usage_mode", "personal")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    ws_a = db.create_workspace(name="工作区A")
    ws_b = db.create_workspace(name="工作区B")
    db.create_project(name="项目甲", workspace_id=ws_a.workspace_id)
    db.create_project(name="项目乙", workspace_id=ws_b.workspace_id)

    sel = WorkspaceProjectSelector(
        project_widget="combo",
        show_new_project=True,
        db_service=db,
    )
    sel.show()
    assert sel._show_workspace is True
    assert sel.workspace_combo.isVisible()
    assert sel.project_combo.isVisible()
    sel.refresh()
    # 选择器只显示当前工作区中的项目
    assert sel.project_combo.count() <= 3
    # 新建项目按钮始终可用
    assert sel.new_proj_btn.isEnabled()


def test_selector_personal_create_project_uses_selected_workspace(tmp_dir, monkeypatch):
    """普通版新建项目归入所选工作区，保留两级目录结构。"""
    import PySide6.QtWidgets as QW
    from DITWorkstation.App import config

    monkeypatch.setattr(config, "usage_mode", "personal")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    workspace = db.create_workspace(name="个人工作区")
    sel = WorkspaceProjectSelector(
        project_widget="combo",
        show_new_project=True,
        db_service=db,
    )
    sel.show()
    sel.refresh()
    for index in range(sel.workspace_combo.count()):
        if sel.workspace_combo.itemData(index) == workspace.workspace_id:
            sel.workspace_combo.setCurrentIndex(index)
            break
    monkeypatch.setattr(
        QW.QInputDialog,
        "getText",
        staticmethod(lambda *a, **k: ("个人新项目", True)),
    )
    sel._create_project()
    project = db.get_projects()[0]
    assert project.name == "个人新项目"
    assert project.workspace_id == workspace.workspace_id


# ===== 功能模式：备份页单目标限制 =====


def test_backup_view_personal_keeps_full_backup_controls(tmp_dir, monkeypatch):
    """普通版继续使用完整备份页面和多目标能力。"""
    import PySide6.QtWidgets as QW
    from DITWorkstation.App import config

    monkeypatch.setattr(config, "usage_mode", "personal")
    # 拦截模态提示框，避免 offscreen 环境下 exec() 阻塞
    monkeypatch.setattr(QW.QMessageBox, "information", lambda *a, **k: None)
    db = DatabaseService(db_path=tmp_dir / "test.db")
    from DITWorkstation.Views.backup_view import BackupView

    view = BackupView(db_service=db)
    try:
        # 两种模式共用完整备份页面
        assert not view.template_combo.isHidden()
        assert not view.mhl_btn.isHidden()
        monkeypatch.setattr(
            BackupView,
            "_pick_directory",
            lambda self, *a, **k: str(tmp_dir / "target1"),
        )
        view._add_target()
        assert len(view._target_paths) == 1
        assert view.add_target_btn.isEnabled()
        view._add_target()
        assert len(view._target_paths) == 2
    finally:
        view.close()
        view.deleteLater()


# ===== 功能模式：素材库不访问隐藏控件 =====


def test_library_view_personal_ignores_hidden_filters(tmp_dir, monkeypatch):
    """个人模式：日志/评级筛选隐藏，搜索显式传入 log_id=None / rating=None"""
    from DITWorkstation.App import config

    monkeypatch.setattr(config, "usage_mode", "personal")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    from DITWorkstation.Utils import common

    common._shared_db_service = db
    try:
        from DITWorkstation.Views.library_view import LibraryView

        view = LibraryView()
        assert view.log_combo.isHidden()
        assert view.rating_combo.isHidden()
        assert view.asset_table.isColumnHidden(5)  # 关联日志列
        assert view.asset_table.isColumnHidden(6)  # 评级列
        # 即使隐藏控件被写入值，filters 也强制为 None
        view.log_combo.addItem("某日志", "log-1")
        view.log_combo.setCurrentIndex(1)
        view.rating_combo.setCurrentIndex(3)
        filters = view._collect_filters()
        assert filters["log_id"] is None
        assert filters["rating"] is None
        view.close()
        view.deleteLater()
    finally:
        from DITWorkstation.App.session_context import reset_session_state
        from DITWorkstation.Utils import reset_singletons

        reset_singletons()
        reset_session_state()


def test_library_view_personal_hides_ratings(tmp_dir, monkeypatch):
    """个人模式：素材库详情面板隐藏评级行与批量评级按钮"""
    from DITWorkstation.App import config

    monkeypatch.setattr(config, "usage_mode", "personal")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    from DITWorkstation.Utils import common

    common._shared_db_service = db
    try:
        from DITWorkstation.Views.library_view import LibraryView

        view = LibraryView()
        assert view.rating_label.isHidden()
        for _value, btn in view._rating_buttons:
            assert btn.isHidden()
        for btn in view.batch_rating_buttons:
            assert btn.isHidden()
        # 删除按钮保留
        assert not view.batch_delete_btn.isHidden()
        view.close()
        view.deleteLater()
    finally:
        from DITWorkstation.App.session_context import reset_session_state
        from DITWorkstation.Utils import reset_singletons

        reset_singletons()
        reset_session_state()


# ===== 素材库：文件存在性验证 + 批量清理丢失素材 =====


def test_library_view_marks_and_cleans_missing_files(tmp_dir, monkeypatch):
    """素材库自动校验文件存在性并标识/清理「文件已丢失」记录（含二次确认）"""
    import PySide6.QtWidgets as QW
    from DITWorkstation.App import config
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Models import MediaAsset
    from DITWorkstation.Utils import common, reset_singletons
    from DITWorkstation.Views.library_view import LibraryView
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    reset_singletons()
    reset_session_state()
    monkeypatch.setattr(config, "usage_mode", "personal")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    common._shared_db_service = db
    project = db.create_project(name="丢失检测项目")

    real = tmp_dir / "real.cr2"
    real.write_text("data", encoding="utf-8")
    db.add_media_asset(
        MediaAsset(
            asset_id="a_present",
            project_id=project.project_id,
            file_path=str(real),
            file_name="real.cr2",
        )
    )
    db.add_media_asset(
        MediaAsset(
            asset_id="a_missing",
            project_id=project.project_id,
            file_path="/no/such/file.cr2",
            file_name="lost.cr2",
        )
    )
    try:
        view = LibraryView()
        # 让选择器返回测试项目（避免依赖全局会话状态）
        monkeypatch.setattr(
            view.selector,
            "get_current_project_id",
            lambda: project.project_id,
        )
        view._search()

        def wait_until(predicate, timeout_ms=2000):
            elapsed = 0
            while elapsed < timeout_ms and not predicate():
                QTest.qWait(20)
                elapsed += 20
            assert predicate()

        wait_until(
            lambda: not view._missing_scan_pending and view.asset_model.rowCount() == 2
        )

        # 1) 列表渲染：共 2 行，状态列正确标识
        assert view.asset_model.rowCount() == 2
        status_by_id = {}
        for r in range(view.asset_model.rowCount()):
            aid = view.asset_model.data(view.asset_model.index(r, 0), Qt.UserRole)
            status_by_id[aid] = view.asset_model.data(
                view.asset_model.index(r, 9), Qt.DisplayRole
            )
        assert status_by_id["a_present"] == "✓ 正常"
        assert status_by_id["a_missing"] == "⚠ 文件已丢失"
        # 计数文案包含丢失提示，清理按钮启用
        assert "文件已丢失" in view.asset_count_label.text()
        assert view.cleanup_missing_btn.isEnabled()

        # 2) 选中丢失素材：详情面板显示警告横幅（不触发缩略图生成）
        missing_row = next(
            r
            for r in range(view.asset_model.rowCount())
            if view.asset_model.data(view.asset_model.index(r, 0), Qt.UserRole)
            == "a_missing"
        )
        view.asset_table.selectRow(missing_row)
        view._on_asset_selected()
        assert not view.missing_banner.isHidden()
        assert "文件已丢失" in view.missing_banner.text()

        # 3) 一键清理：二次确认拦截默认 No；确认 Yes 后仅删除丢失记录
        monkeypatch.setattr(
            QW.QMessageBox,
            "question",
            staticmethod(lambda *a, **k: QW.QMessageBox.No),
        )
        monkeypatch.setattr(QW.QMessageBox, "information", lambda *a, **k: None)
        view._batch_cleanup_missing()
        wait_until(lambda: not view._missing_scan_pending)
        # 默认 No：记录仍在
        assert db.get_media_asset("a_missing") is not None

        monkeypatch.setattr(
            QW.QMessageBox,
            "question",
            staticmethod(lambda *a, **k: QW.QMessageBox.Yes),
        )
        view._batch_cleanup_missing()
        wait_until(
            lambda: (
                db.get_media_asset("a_missing") is None
                and not view._missing_scan_pending
            )
        )
        # 完成后：丢失记录删除，正常记录保留
        assert db.get_media_asset("a_missing") is None
        assert db.get_media_asset("a_present") is not None
        wait_until(lambda: view.asset_model.rowCount() == 1)
        assert not view.cleanup_missing_btn.isEnabled()
        # 磁盘真实文件不受影响
        assert real.exists()

        view.close()
        view.deleteLater()
    finally:
        reset_singletons()
        reset_session_state()


# ===== 功能模式：设置对话框入口 =====


def test_settings_dialog_usage_mode_switch(tmp_dir, monkeypatch):
    """设置对话框可在专业版与普通版之间切换。"""
    import PySide6.QtWidgets as QW
    from DITWorkstation.App import config
    from DITWorkstation.Utils import common, load_app_settings

    monkeypatch.setattr(common, "_get_settings_path", lambda: tmp_dir / "settings.json")
    # 注册原值以便测试后恢复（set_usage_mode 会直接写全局 config）
    monkeypatch.setattr(config, "usage_mode", "professional")
    from DITWorkstation.Views.Widgets.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    assert hasattr(dlg, "usage_mode_combo")
    assert dlg.usage_mode_combo.currentData() == "professional"
    # 选择「稍后重启」分支，避免真的退出进程
    monkeypatch.setattr(QW.QMessageBox, "exec", lambda self: 0)
    personal_idx = dlg.usage_mode_combo.findData("personal")
    dlg.usage_mode_combo.setCurrentIndex(personal_idx)
    assert load_app_settings()["usage_mode"] == "personal"
    dlg.close()
    dlg.deleteLater()


def test_settings_dialog_personal_hides_card_automation(tmp_dir, monkeypatch):
    """个人模式：设置对话框隐藏相机卡自动化配置，保留存储卡检测开关"""
    from DITWorkstation.App import config
    from DITWorkstation.Utils import common

    monkeypatch.setattr(common, "_get_settings_path", lambda: tmp_dir / "settings.json")
    monkeypatch.setattr(config, "usage_mode", "personal")
    from DITWorkstation.Views.Widgets.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    assert dlg.auto_card_automation_check.isHidden()
    assert dlg.auto_card_project_combo.isHidden()
    assert not dlg.auto_detect_check.isHidden()
    dlg.close()
    dlg.deleteLater()


# ===== 功能模式：数据兼容（对应设计文档 9.3 节）=====


def test_personal_mode_keeps_team_data_readable(tmp_dir, monkeypatch):
    """个人模式不删除团队数据；切回团队模式后日志/评级数据仍在"""
    from DITWorkstation.App import config

    db = DatabaseService(db_path=tmp_dir / "test.db")
    project = db.create_project(name="兼容项目")
    from DITWorkstation.Models import MediaAsset, ShootingLog

    log = db.create_shooting_log(
        ShootingLog(
            log_id="log-1",
            project_id=project.project_id,
            scene="S001",
            shot="001A",
            take="01",
        )
    )
    db.add_media_asset(
        MediaAsset(
            asset_id="a1",
            project_id=project.project_id,
            file_path="/p/1.cr2",
            file_name="1.cr2",
            log_id=log.log_id,
            rating=2,
        )
    )
    # 个人模式读取：数据完整
    monkeypatch.setattr(config, "usage_mode", "personal")
    asset = db.get_media_asset("a1")
    assert asset.log_id == "log-1"
    assert asset.rating == 2
    assert len(db.get_shooting_logs(project.project_id)) == 1
    # 个人模式新增项目可在团队模式看到
    db.create_project(name="个人期项目", workspace_id=None)
    monkeypatch.setattr(config, "usage_mode", "team")
    names = [p.name for p in db.get_projects()]
    assert "个人期项目" in names
    assert "兼容项目" in names
    assert db.get_shooting_log("log-1") is not None


def test_writable_directory_preserves_existing_probe_file(tmp_dir):
    """可写性检查不能删除目录中原有的同名文件"""
    from DITWorkstation.Utils import is_writable_directory

    probe = tmp_dir / ".write_test"
    probe.write_text("keep", encoding="utf-8")
    assert is_writable_directory(tmp_dir)
    assert probe.read_text(encoding="utf-8") == "keep"


# ===== 个人模式：导入界面路径选择（对应优化方案步骤2/步骤3）=====


def test_import_view_copy_check_enabled_when_ws_path_empty(tmp_dir, monkeypatch):
    """导入界面：工作区 path 为空时不禁用复选框，并显示「选择目录…」按钮"""
    from DITWorkstation.App import config
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Utils import common, reset_singletons
    from DITWorkstation.Views.media_import_view import MediaImportView

    reset_singletons()
    reset_session_state()
    monkeypatch.setattr(config, "usage_mode", "personal")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    common._shared_db_service = db
    try:
        view = MediaImportView()
        # 当前工作区 path 为空（个人模式 default 工作区初始情形）
        empty_ws = db.get_or_create_default_workspace()  # path=""
        view._get_current_workspace = lambda: empty_ws
        view.show()
        view._sync_copy_check_state()
        assert view.copy_mode_check.isEnabled()
        assert view.path_picker_btn.isVisible()
        # 补上 path 后重新同步：复选框仍可用，按钮隐藏
        empty_ws.path = str(tmp_dir / "ws")
        view._sync_copy_check_state()
        assert view.copy_mode_check.isEnabled()
        assert not view.path_picker_btn.isVisible()
        view.close()
        view.deleteLater()
    finally:
        reset_singletons()
        reset_session_state()


def test_import_view_picker_sets_workspace_path(tmp_dir, monkeypatch):
    """导入界面：点击「选择目录…」写回工作区路径并持久化（mock 文件对话框）"""
    from DITWorkstation.App import config
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Utils import common, reset_singletons
    from DITWorkstation.Views.media_import_view import MediaImportView

    reset_singletons()
    reset_session_state()
    monkeypatch.setattr(config, "usage_mode", "personal")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    common._shared_db_service = db
    try:
        view = MediaImportView()
        empty_ws = db.get_or_create_default_workspace()  # path=""
        view._get_current_workspace = lambda: empty_ws
        view.show()
        picked = str(tmp_dir / "picked_ws")
        from DITWorkstation.Views import media_import_view

        monkeypatch.setattr(media_import_view, "pick_directory", lambda *a, **k: picked)
        view._on_pick_workspace_path()
        # 路径写回并持久化
        assert empty_ws.path == picked
        assert db.get_workspace("default").path == picked
        assert view.path_picker_btn.isHidden()
        view.close()
        view.deleteLater()
    finally:
        reset_singletons()
        reset_session_state()


def test_import_view_syncs_project_state_on_show(tmp_dir, monkeypatch):
    """回归：跨页选择项目后进入导入页，项目状态与复制目标正确同步。

    根因场景：在项目概览页 set_current_project 时导入页不可见，
    WorkspaceProjectSelector._on_global_project_changed 因 isVisible()
    为 False 提前返回，project_changed 信号不发射；进入导入页后
    selector.refresh() 又以 blockSignals 重载下拉，同样不触发联动。
    结果视图 current_project 停留 None：复制目标提示停留 <项目名>
    占位符，导入按钮被禁用，导入无法执行。
    """
    from DITWorkstation.App import config
    from DITWorkstation.App.session_context import (
        reset_session_state,
        set_current_project,
        set_current_workspace,
    )
    from DITWorkstation.Utils import common, reset_singletons
    from DITWorkstation.Views.media_import_view import MediaImportView

    reset_singletons()
    reset_session_state()
    monkeypatch.setattr(config, "usage_mode", "team")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    common._shared_db_service = db
    try:
        ws = db.create_workspace(name="WS", path=str(tmp_dir / "ws"))
        project = db.create_project(name="跨页项目", workspace_id=ws.workspace_id)
        view = MediaImportView()
        # 模拟：在项目概览页选择项目（此时导入页尚未显示）
        set_current_workspace(ws.workspace_id)
        set_current_project(project.project_id)
        # 缺陷 precondition：导入页不可见期间 project_changed 不联动
        assert view.current_project is None
        # 进入导入页：showEvent 节流刷新后应同步项目状态
        view.show()
        view._on_show_refresh()
        assert view.current_project is not None
        assert view.current_project.project_id == project.project_id
        # 勾选「复制到工作区」：目标提示应为真实路径，而非 <项目名> 占位符
        assert view.copy_mode_check.isEnabled()
        view.copy_mode_check.setChecked(True)
        label_text = view.copy_dest_label.text()
        assert "<项目名>" not in label_text
        assert str(tmp_dir / "ws") in label_text
        assert "跨页项目" in label_text
        view.close()
        view.deleteLater()
    finally:
        reset_singletons()
        reset_session_state()


def test_import_view_e2e_copy_to_workspace_after_cross_page_select(
    tmp_dir, monkeypatch
):
    """回归 E2E：概览页选项目 → 进入导入页 → 勾选复制到工作区 → 导入成功。

    覆盖完整用户流程：跨页选择项目后，导入页地址提示显示真实工作区路径，
    勾选「复制到工作区」后导入按钮可用，导入执行成功且文件已复制到
    <工作区目录>/<项目名>/ 下。
    """
    from DITWorkstation.App import config
    from DITWorkstation.App.session_context import (
        reset_session_state,
        set_current_project,
        set_current_workspace,
    )
    from DITWorkstation.Utils import common, reset_singletons
    from DITWorkstation.Views.media_import_view import MediaImportView
    from PySide6.QtCore import QEventLoop, QTimer

    reset_singletons()
    reset_session_state()
    monkeypatch.setattr(config, "usage_mode", "team")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    common._shared_db_service = db
    try:
        ws = db.create_workspace(name="WS", path=str(tmp_dir / "ws"))
        # 工作区目录必须真实存在且可写，否则 _start_import 会按设计弹
        # 「选择工作区目录」对话框等待用户选择（offscreen 下无法交互）
        (tmp_dir / "ws").mkdir(parents=True, exist_ok=True)
        project = db.create_project(name="E2E项目", workspace_id=ws.workspace_id)
        source = tmp_dir / "card"
        source.mkdir()
        (source / "a.jpg").write_bytes(b"fake jpeg data")

        view = MediaImportView()
        # 第 1 步：在项目概览页选择项目（导入页此时不可见）
        set_current_workspace(ws.workspace_id)
        set_current_project(project.project_id)
        # 第 2 步：进入媒体导入页，节流刷新同步项目状态
        view.show()
        view._on_show_refresh()
        assert view.current_project is not None
        # 第 3 步：选择源目录并扫描（默认全勾选）
        scan_loop = QEventLoop()
        view._scan_vm.finished.connect(lambda *_: scan_loop.quit())
        view._scan_vm.error.connect(lambda *_: scan_loop.quit())
        QTimer.singleShot(15000, scan_loop.quit)
        view.set_source_folder(str(source), auto_scan=True)
        if view._scan_vm.is_running():
            scan_loop.exec()
        assert view._selected_files(), "扫描后文件应默认勾选"
        # 第 4 步：勾选「复制到工作区」，地址提示显示真实路径、导入按钮可用
        view.copy_mode_check.setChecked(True)
        assert "<项目名>" not in view.copy_dest_label.text()
        assert view.import_btn.isEnabled()
        # 第 5 步：执行导入并等待后台任务完成
        # （导入完成后视图会弹模态「导入完成」对话框，offscreen 环境下自动关闭，
        #   避免 QEventLoop 被模态 exec 阻塞；生产环境行为不变）
        import PySide6.QtWidgets as QW

        monkeypatch.setattr(QW.QMessageBox, "exec", lambda self: 0)
        loop = QEventLoop()
        view.task_vm.finished.connect(loop.quit)
        QTimer.singleShot(15000, loop.quit)
        view._start_import()
        loop.exec()
        assert not view.task_vm.is_running()
        # 校验：素材入库且文件已复制到 <工作区>/<项目名>/
        assets = db.get_media_assets(project.project_id)
        assert len(assets) == 1
        copied = tmp_dir / "ws" / "E2E项目" / "a.jpg"
        assert copied.exists()
        view.close()
        view.deleteLater()
    finally:
        reset_singletons()
        reset_session_state()


# ===== 功能模式：极简模式主窗口构建 =====


def test_main_window_minimal_legacy_mode_maps_to_personal(tmp_dir, monkeypatch):
    """旧极简配置兼容映射到普通版导航。"""
    window = _build_main_window(tmp_dir, monkeypatch, "minimal")
    try:
        assert window.nav_list.count() == 3 + 2
        assert window.stack.count() == 3
        assert [k for k, _, _ in window.active_nav_items] == [
            "dashboard",
            "import",
            "backup",
        ]
        assert list(window.view_by_key) == ["dashboard"]
        assert type(window.import_view).__name__ == "MediaImportView"
        assert window.raw_view is None
        assert window.library_view is None
        # 依赖备份视图的后台服务不应创建
        assert window.card_automation_service is None
        assert window.card_batch_queue is None
        assert window._integrity_scheduler is None
    finally:
        _teardown_main_window(window)


def test_main_window_minimal_legacy_shortcuts_match_personal(tmp_dir, monkeypatch):
    """旧极简配置映射为普通版快捷键集合。"""
    window = _build_main_window(tmp_dir, monkeypatch, "minimal")
    try:
        keys = [s.key().toString() for s in window.findChildren(QShortcut)]
        assert "Ctrl+I" in keys
        assert "Ctrl+1" in keys
        assert "Ctrl+K" in keys
        for key in ("Ctrl+L", "Ctrl+4", "Ctrl+9"):
            assert key not in keys, f"普通版不应注册 {key}"
        assert "Ctrl+F" in keys
        assert "Ctrl+B" in keys
    finally:
        _teardown_main_window(window)


def test_main_window_minimal_legacy_navigation_safe(tmp_dir, monkeypatch):
    """旧极简配置下专业页面跳转静默忽略，当前导航刷新安全。"""
    window = _build_main_window(tmp_dir, monkeypatch, "minimal")
    try:
        for key in (
            "dashboard",
            "raw",
            "library",
        ):
            window._navigate_to(key)
        window._refresh_current_view()
        assert window.stack.currentIndex() == 0
        # 首项（首页）位于「工作台」分组标题行之后
        assert window.nav_list.currentRow() == window._stack_index_to_row[0]
    finally:
        _teardown_main_window(window)


def test_main_window_minimal_hides_backup_menu_entries(tmp_dir, monkeypatch):
    """极简模式：不再有依赖备份模块的菜单入口，保留设置入口。"""
    window = _build_main_window(tmp_dir, monkeypatch, "minimal")
    try:
        visible = {
            a.text(): a.isVisible() for a in window.findChildren(QAction) if a.text()
        }
        # 恢复/立即校验已收口到数据备份页，不再出现在菜单中
        assert visible.get("从备份恢复素材…") is None
        assert visible.get("立即完整性校验…") is None
        assert visible.get("回收站…") is False
        assert visible.get("设置…") is True, "设置入口必须保留（切换模式的唯一出口）"
    finally:
        _teardown_main_window(window)


def test_library_embeds_shooting_log_tab(tmp_dir, monkeypatch):
    """专业版保留素材库场记页，普通版将素材检索合并到首页。"""
    window = _build_main_window(tmp_dir, monkeypatch, "professional")
    try:
        lib = window.library_view
        assert lib.main_tabs.count() == 2
        assert lib.log_view is not None
        window.open_shooting_log()
        assert lib.main_tabs.currentWidget() is lib.log_page
    finally:
        _teardown_main_window(window)

    window = _build_main_window(tmp_dir, monkeypatch, "personal")
    try:
        assert window.library_view is None
        assert window.dashboard_view.home_library_view is not None
        assert not window.dashboard_view.home_library_view.isHidden()
    finally:
        _teardown_main_window(window)


def test_dashboard_log_action_opens_library_tab(tmp_dir, monkeypatch):
    """工作台「③ 拍摄日志」打开素材库场记标签页，而不是独立导航页。"""
    window = _build_main_window(tmp_dir, monkeypatch, "team")
    try:
        calls = []
        monkeypatch.setattr(window, "open_shooting_log", lambda: calls.append("log"))
        window.dashboard_view._open_shooting_log()
        assert calls == ["log"]
    finally:
        _teardown_main_window(window)


def test_dashboard_report_action_opens_dialog(tmp_dir, monkeypatch):
    """报告生成是工作台动作：按钮/命令面板通过主窗口委托打开对话框。"""
    window = _build_main_window(tmp_dir, monkeypatch, "team")
    try:
        calls = []
        monkeypatch.setattr(
            window.dashboard_view,
            "open_report_dialog",
            lambda: calls.append("report"),
        )
        window.open_report_dialog()
        assert calls == ["report"]
        # 团队模式报告入口可见；个人模式隐藏由 _apply_usage_mode_visibility 负责
        assert not window.dashboard_view.btn_report.isHidden()
    finally:
        _teardown_main_window(window)


def test_report_dialog_wraps_report_view(tmp_dir, monkeypatch):
    """报告对话框内嵌 ReportView，关闭时不影响未运行的任务。"""
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Utils import common, reset_singletons
    from DITWorkstation.Views.Widgets.report_dialog import ReportDialog

    reset_singletons()
    reset_session_state()
    db = DatabaseService(db_path=tmp_dir / "report.db")
    common._shared_db_service = db
    try:
        dialog = ReportDialog()
        assert dialog.windowTitle() == "生成报告"
        assert dialog.report_view is not None
        assert hasattr(dialog.report_view, "generate_btn")
        dialog.close()
        dialog.deleteLater()
    finally:
        reset_singletons()
        reset_session_state()


def test_backup_view_security_overview_aggregates_health(tmp_dir, monkeypatch):
    """数据备份页聚合备份覆盖、校验、恢复入口与容量趋势。"""
    from DITWorkstation.App.session_context import reset_session_state
    from DITWorkstation.Utils import common, reset_singletons
    from DITWorkstation.Views.backup_view import BackupView

    reset_singletons()
    reset_session_state()
    db = DatabaseService(db_path=tmp_dir / "security.db")
    common._shared_db_service = db
    project = db.create_project(name="数据安全项目")
    try:
        view = BackupView(db_service=db)
        monkeypatch.setattr(
            view.selector, "get_current_project_id", lambda: project.project_id
        )
        view._refresh_security_overview(capture_capacity=False)

        assert "备份覆盖" in view.security_summary_label.text()
        assert "最后校验" in view.security_summary_label.text()
        assert view.capacity_trend is not None
        assert view.capacity_trend.isHidden()  # 默认收起，避免挤出主操作
        # 校验 / 恢复 / 刷新入口统一在数据安全概览内
        assert view.verify_backup_btn.parent() is not None
        assert view.restore_btn.parent() is not None
        assert view.refresh_security_btn.parent() is not None
        view.close()
        view.deleteLater()
    finally:
        reset_singletons()
        reset_session_state()


def test_dashboard_health_panels_moved_to_backup(tmp_dir, monkeypatch):
    """工作台只保留统计/SOP/最近操作，健康与容量趋势已迁移到数据备份页。"""
    window = _build_main_window(tmp_dir, monkeypatch, "team")
    try:
        dash = window.dashboard_view
        assert not hasattr(dash, "health_summary_label")
        assert not hasattr(dash, "capacity_trend")
        assert hasattr(window.backup_view, "security_summary_label")
        assert hasattr(window.backup_view, "capacity_trend")
        # 备份页刷新路径（含数据安全概览）不应访问已移除的工作台控件
        window.backup_view._on_show_refresh()
        dash._refresh()  # 不应再访问已移除的健康控件
    finally:
        _teardown_main_window(window)


def test_personal_mode_keeps_workspace_project_structure(tmp_dir, monkeypatch):
    """普通版继续使用工作区—项目两级目录结构。"""
    from DITWorkstation.App import config

    monkeypatch.setattr(config, "usage_mode", "personal")
    db = DatabaseService(db_path=tmp_dir / "test.db")
    workspace = db.create_workspace("个人工作区", path=str(tmp_dir / "workspace"))
    project = db.create_project(name="个人项目", workspace_id=workspace.workspace_id)
    assert project.workspace_id == workspace.workspace_id
    assert any(
        item.project_id == project.project_id
        for item in db.get_projects(workspace_id=workspace.workspace_id)
    )


def test_main_window_menu_roles_and_quit_action(tmp_dir, monkeypatch):
    """macOS 原生菜单角色：设置留在设置菜单栏，关于/退出由 MenuRole 归位。"""
    window = _build_main_window(tmp_dir, monkeypatch, "team")
    try:
        settings_action = next(
            a for a in window.findChildren(QAction) if a.text() == "设置…"
        )
        about_action = next(
            a for a in window.findChildren(QAction) if a.text() == "关于 DIT 工作站"
        )
        assert settings_action.menuRole() == QAction.MenuRole.NoRole
        assert settings_action in window.settings_menu.actions()
        assert about_action.menuRole() == QAction.MenuRole.AboutRole
        assert hasattr(window, "quit_action")
        assert window.quit_action.menuRole() == QAction.MenuRole.QuitRole
        assert window.quit_action.shortcut() == QKeySequence.StandardKey.Quit
    finally:
        _teardown_main_window(window)
