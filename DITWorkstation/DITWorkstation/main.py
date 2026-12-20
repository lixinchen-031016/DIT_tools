"""
DIT工作站 - 应用入口
专业摄影数据管理应用，支持安全备份、校验和验证、JPG筛选RAW提取等功能
"""

import os
import platform
import sys

# 确保项目根目录在路径中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMessageBox

from DITWorkstation.App import config, ensure_macos_packaged_path
from DITWorkstation.App.navigation import get_nav_index
from DITWorkstation.App.version import APP_VERSION
from DITWorkstation.Utils import apply_saved_config, get_last_settings_warnings

_settings_recovery_path = apply_saved_config()
_settings_warnings = get_last_settings_warnings()

# 视图模块（保持模块级导入：UI 测试通过 monkeypatch app_main.MainWindow 等名称）
from DITWorkstation.Views.first_run_wizard import maybe_show_wizard
from DITWorkstation.Views.main_window import (
    MainWindow,
    set_current_project,
    set_current_workspace,
)
from DITWorkstation.Views.Styles.theme import apply_global_style


def _pick_default_font_family() -> str:
    """按平台选择默认字体族（保证中文与 emoji 都能正确渲染）。

    - macOS：PingFang SC 含中文 + 拉丁字形；emoji 由系统自动回退到 Apple Color Emoji
    - Windows：Microsoft YaHei UI 含中文；emoji 需 Segoe UI Emoji，圆圈数字需 Segoe UI Symbol
    - Linux：Noto Sans CJK SC + Noto Color Emoji
    """
    system = platform.system()
    if system == "Darwin":
        return "PingFang SC"
    elif system == "Windows":
        return "Microsoft YaHei UI"
    else:
        return "Noto Sans CJK SC"


def _pick_default_font_point_size() -> int:
    """按平台选择默认字号（pt）。

    macOS @2x Retina 视觉上 13pt 偏大但符合系统默认；Windows 96 DPI 下 10pt 与系统控件协调。
    """
    system = platform.system()
    if system == "Darwin":
        return 13
    elif system == "Windows":
        return 10
    else:
        return 10


def _ensure_emoji_font_fallback():
    """补充 emoji / 符号字体回退，避免 Windows 上 emoji 渲染为缺字方块。

    Qt 在 setFont 后会按 family 链回退，但默认回退表可能不包含 Segoe UI Emoji。
    这里显式将 Segoe UI Emoji / Segoe UI Symbol / Apple Color Emoji 加入回退链。
    仅在对应字体存在时生效。

    回退策略：
    1. 尝试 QFont.setFamilies()（PySide6 6.x+），为主字体添加 emoji 字体回退
    2. 若 setFamilies 不可用，通过 QFont.setStyleHint 设置字体回退策略
    """
    system = platform.system()
    families = QFontDatabase.families()
    fallback: list[str] = []
    if system == "Windows":
        for name in ("Segoe UI Emoji", "Segoe UI Symbol"):
            if name in families:
                fallback.append(name)
    elif system == "Darwin":
        if "Apple Color Emoji" in families:
            fallback.append("Apple Color Emoji")
    else:
        for name in ("Noto Color Emoji", "Noto Emoji"):
            if name in families:
                fallback.append(name)

    if fallback:
        app = QApplication.instance()
        if app is not None:
            current = app.font()
            # QFont.setFamilies 在 PySide6 6.x 支持；若不可用则设置 style hint
            set_families = getattr(current, "setFamilies", None)
            if callable(set_families):
                primary = current.family()
                set_families([primary] + fallback)
            else:
                # 回退：设置 style strategy 让 Qt 自动搜索回退字体
                current.setStyleStrategy(QFont.PreferMatch)
            app.setFont(current)


def _create_app_icon() -> QIcon:
    """用代码生成应用图标（主蓝色圆角方块 + 白色 D），避免依赖外部资源文件。

    跨平台一致：macOS Dock、Windows 任务栏/标题栏、打包后可执行文件图标统一。
    在深色背景下通过白色描边保持可见性。
    """
    size = 256
    border = 6  # 白色描边宽度，确保深色 Dock/任务栏上可见
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    # 白色描边圆角方块（在深色背景下形成轮廓）
    painter.setBrush(QColor("#0a84ff"))
    painter.setPen(QColor("#ffffff"))
    painter.drawRoundedRect(
        border, border, size - 2 * border, size - 2 * border, size * 0.22, size * 0.22
    )
    # 白色 "D" 字母
    font = QFont("Helvetica", int(size * 0.6), QFont.Bold)
    painter.setFont(font)
    painter.setPen(QColor("#ffffff"))
    painter.drawText(QRect(0, int(-size * 0.03), size, size), Qt.AlignCenter, "D")
    painter.end()
    return QIcon(pixmap)


def _dependency_check() -> int:
    """打包冒烟检查：验证关键依赖与外部工具可用，不启动 GUI。"""
    import json
    import platform
    import shutil

    report = {
        "platform": platform.system(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "modules": {},
        "tools": {},
    }
    ok = True
    for module_name in (
        "PySide6.QtCore",
        "PySide6.QtWidgets",
        "exifread",
        "PIL",
        "xxhash",
        "rawpy",
        "av",
        "pymediainfo",
    ):
        try:
            __import__(module_name)
            report["modules"][module_name] = True
        except Exception as exc:
            report["modules"][module_name] = f"ERROR: {exc}"
            if module_name not in ("pymediainfo", "av", "rawpy"):
                ok = False
    try:
        from DITWorkstation.Services.thumbnail_service import ThumbnailService

        resolve_tool = ThumbnailService.resolve_tool_path
    except Exception:
        resolve_tool = shutil.which
    for tool in ("ffmpeg", "ffprobe", "mediainfo"):
        path = resolve_tool(tool)
        report["tools"][tool] = path or ""
        if path is None:
            report["tools"][f"{tool}_error"] = "not found in PATH or bundle"
            if tool in ("ffmpeg", "ffprobe"):
                ok = False
    try:
        from DITWorkstation.Services.thumbnail_service import ThumbnailService

        service = ThumbnailService.__new__(ThumbnailService)
        service._ffmpeg_path = resolve_tool("ffmpeg")
        service._ffprobe_path = resolve_tool("ffprobe")
        service._ffmpeg_available = service._ffmpeg_path is not None
        report["tools"]["diagnostics"] = service.diagnose_tools()
    except Exception as exc:
        report["tools"]["diagnostics_error"] = str(exc)
    # Windows windowed 打包产物 sys.stdout 可能为 None，不能直接 print
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    stream = sys.stdout if sys.stdout is not None else sys.stderr
    if stream is not None:
        try:
            stream.write(payload + "\n")
            stream.flush()
        except (AttributeError, OSError, ValueError):
            pass
    return 0 if ok else 1


def main():
    """应用主入口"""
    # 打包态 macOS：补齐 Homebrew PATH，确保 ffmpeg 等外部工具可被发现。
    ensure_macos_packaged_path()
    if "--dependency-check" in sys.argv:
        sys.exit(_dependency_check())
    # 确保必要目录存在
    config.ensure_dirs()
    try:
        from DITWorkstation.Utils import get_thumbnail_service

        get_thumbnail_service().diagnose_tools()
    except Exception as exc:
        from DITWorkstation.Utils import logger

        logger.debug(f"外部工具启动诊断失败: {exc}")

    # 设置已在模块导入阶段应用；保留首次读取时的损坏恢复提示。
    recovered_settings_path = _settings_recovery_path

    # 高DPI支持
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)
    from DITWorkstation.Utils.common import flush_debounced_settings

    about_to_quit = getattr(app, "aboutToQuit", None)
    if about_to_quit is not None:
        about_to_quit.connect(flush_debounced_settings)
    app.setApplicationName("DIT工作站")
    app.setOrganizationName("DITWorkstation")
    app.setApplicationVersion(APP_VERSION)
    app.setWindowIcon(_create_app_icon())

    if recovered_settings_path or _settings_warnings:
        notes = []
        if recovered_settings_path:
            notes.append(
                "设置文件无法读取，应用已使用默认设置启动。\n"
                f"原文件已保留在：\n{recovered_settings_path}"
            )
        if _settings_warnings:
            notes.append(
                "以下设置项不适用于当前系统，已忽略：\n"
                + "\n".join(f"· {item}" for item in _settings_warnings[:10])
            )
        QMessageBox.warning(
            None,
            "设置已恢复" if recovered_settings_path else "部分设置已忽略",
            "\n\n".join(notes),
        )

    # 设置默认字体（跨平台，含中文与 emoji 回退）
    font = QFont(_pick_default_font_family(), _pick_default_font_point_size())
    font.setStyleHint(QFont.SansSerif)
    app.setFont(font)
    _ensure_emoji_font_fallback()

    # 应用全局 QSS（颜色 / 字号 / 表格 / 输入框 / 滚动条 等统一基础样式）
    apply_global_style(app)

    # 创建并显示主窗口
    window = MainWindow()
    window.show()

    # 首启向导：无任何项目时弹出，引导新用户完成「工作区→项目」初始化
    # 在主窗口 show() 之后调用，让用户先看到主界面再弹向导
    wizard = maybe_show_wizard(parent=window)
    if wizard is not None:
        # 向导创建了工作区与项目：依次设为全局当前工作区/项目，并跳转到「媒体导入」
        if wizard._created_workspace_id:
            set_current_workspace(wizard._created_workspace_id)
        if wizard._created_project_id:
            set_current_project(wizard._created_project_id)
        # 目标页在当前模式下未激活时 get_nav_index 返回 None，禁止直接传给 setCurrentRow
        import_idx = get_nav_index("import")
        if import_idx is not None:
            if hasattr(window, "_select_stack_index"):
                window._select_stack_index(import_idx)
            else:
                window.nav_list.setCurrentRow(import_idx)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
