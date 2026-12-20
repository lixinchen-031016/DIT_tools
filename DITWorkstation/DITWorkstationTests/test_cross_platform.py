"""Cross-platform path and data-safety regression tests."""

import subprocess
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest
from DITWorkstation.Utils.common import (
    contained_path,
    normalize_name_key,
    portable_relative_path,
    sanitize_filename,
    stored_relative_path,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (r"folder\image 01.CR3", Path("folder") / "image 01.CR3"),
        ("folder/image 01.CR3", Path("folder") / "image 01.CR3"),
    ],
)
def test_portable_relative_paths_accept_both_platform_separators(value, expected):
    assert portable_relative_path(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "../escape",
        r"..\escape",
        "/absolute/path",
        r"C:\outside",
        r"folder\CON.txt",
        "folder/name. ",
    ],
)
def test_portable_relative_paths_reject_cross_platform_unsafe_paths(value):
    with pytest.raises(ValueError):
        portable_relative_path(value)


def test_contained_path_rejects_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        contained_path(root, "escape/file.cr3")


def test_stored_relative_path_understands_windows_snapshot_on_macos():
    assert stored_relative_path(r"E:\Shoot\Card\A.CR3", r"E:\Shoot") == "Card/A.CR3"


def test_stored_relative_path_understands_macos_snapshot():
    assert (
        stored_relative_path("/Volumes/Card/Day 1/A.CR3", "/Volumes/Card")
        == "Day 1/A.CR3"
    )


@pytest.mark.parametrize(
    "name", ["CON.txt", "con .jpg", "COM¹.log", "LPT³", "CONIN$.txt"]
)
def test_sanitize_filename_avoids_windows_device_names(name):
    safe = sanitize_filename(name)
    assert safe.split(".", 1)[0].rstrip(" ").upper() not in {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
        "COM¹",
        "COM²",
        "COM³",
        "LPT¹",
        "LPT²",
        "LPT³",
    }


def test_unicode_and_case_collision_keys_match_windows_defaults():
    assert normalize_name_key("cafe\u0301.CR3") == normalize_name_key("café.cr3")


def test_windows_volume_enumeration_only_includes_removable_drives(monkeypatch):
    import ctypes

    from DITWorkstation.Services import volume_monitor

    monkeypatch.setattr(volume_monitor.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(
            kernel32=SimpleNamespace(
                GetLogicalDrives=lambda: (1 << 2) | (1 << 3) | (1 << 4),
                GetDriveTypeW=lambda path: {"C:\\": 3, "D:\\": 4, "E:\\": 2}[path],
            )
        ),
        raising=False,
    )
    monkeypatch.setattr(volume_monitor.os.path, "isdir", lambda path: True)

    assert volume_monitor.list_volume_roots() == ["E:\\"]


def test_backup_failure_preserves_existing_target_and_cleans_staging(
    tmp_path, monkeypatch
):
    from DITWorkstation.Services.backup_service import BackupService

    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "image.CR3").write_bytes(b"new content")
    existing = target / "image.CR3"
    existing.write_bytes(b"previous valid copy")

    service = BackupService()

    original_hash = service.checksum_service.compute_file_checksum_fresh

    def fail_after_partial_copy(src_path, destinations, algorithm, **kwargs):
        Path(destinations[0]).write_bytes(b"partial data")
        checksum = original_hash(src_path, algorithm)
        return checksum, {destinations[0]: "simulated disk failure"}

    monkeypatch.setattr(
        service.checksum_service,
        "copy_file_with_checksum_to_targets",
        fail_after_partial_copy,
    )
    result = service.execute_backup(
        service.create_backup_job(str(source), [str(target)])
    )

    assert existing.read_bytes() == b"previous valid copy"
    assert list(target.iterdir()) == [existing]
    assert result.targets[0].failed_files == ["image.CR3"]


def test_restore_failure_removes_partial_destination(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from DITWorkstation.Services import backup_restore_service
    from DITWorkstation.Services.backup_restore_service import BackupRestoreService

    source = tmp_path / "backup.CR3"
    destination = tmp_path / "restore.CR3"
    source.write_bytes(b"verified source")
    service = BackupRestoreService(db_service=SimpleNamespace())
    asset = SimpleNamespace(checksum_value="", checksum_algorithm="xxhash64")

    def fail_timestamp_update(*args, **kwargs):
        raise OSError("simulated metadata failure")

    monkeypatch.setattr(backup_restore_service.os, "utime", fail_timestamp_update)

    with pytest.raises(OSError, match="simulated metadata failure"):
        service._restore_one(asset, source, destination, verify=False)

    assert not destination.exists()


@pytest.mark.parametrize(
    ("platform_name", "program"),
    [("darwin", "open"), ("win32", "explorer"), ("linux", "xdg-open")],
)
def test_file_manager_uses_native_path_and_command(
    tmp_path, monkeypatch, platform_name, program
):
    from DITWorkstation.Utils import common

    target = tmp_path / "media file.CR3"
    target.write_bytes(b"media")
    calls = []
    monkeypatch.setattr(sys, "platform", platform_name)
    monkeypatch.setattr(subprocess, "Popen", lambda args: calls.append(args))

    assert common.open_in_file_manager(str(target))
    if platform_name == "win32":
        # explorer 回退使用原始命令字符串，避免 list2cmdline 二次转义引号
        assert calls[0] == f'explorer /select,"{target}"'
    elif platform_name == "darwin":
        assert calls[0][0] == program
        # macOS 使用 open -R 在 Finder 中精确选中文件
        assert calls[0][1:3] == ["-R", str(target)]
    else:
        assert calls[0][0] == program
        assert calls[0][1] == str(tmp_path)


# ===== 跨平台修复回归测试 =====

import json
import os
import stat
import zipfile


def test_settings_import_ignores_foreign_or_relative_paths(tmp_path, monkeypatch):
    from DITWorkstation.Utils import common

    target = tmp_path / "settings.json"
    monkeypatch.setattr(common, "_get_settings_path", lambda: target)
    foreign = r"C:\Data\db" if os.name != "nt" else "/Volumes/Card/db"
    source = tmp_path / "foreign.json"
    source.write_text(
        json.dumps(
            {
                "app_config": {
                    "db_dir": foreign,
                    "report_dir": foreign,
                    "verify_after_copy": False,
                }
            }
        ),
        encoding="utf-8",
    )
    assert common.import_settings(source, merge=True)
    assert common.load_app_settings() == {"verify_after_copy": False}
    warnings = common.get_last_settings_warnings()
    assert any("db_dir" in item for item in warnings)
    assert any("report_dir" in item for item in warnings)

    # db_dir 必须为绝对路径：相对路径忽略并提示
    relative = tmp_path / "relative.json"
    relative.write_text(
        json.dumps({"app_config": {"db_dir": "relative/db"}}), encoding="utf-8"
    )
    assert common.import_settings(relative, merge=True)
    assert "db_dir" not in common.load_app_settings()
    assert any("db_dir" in item for item in common.get_last_settings_warnings())


def test_apply_saved_config_skips_invalid_paths(tmp_path, monkeypatch):
    from DITWorkstation.App import config
    from DITWorkstation.Utils import common

    target = tmp_path / "settings.json"
    monkeypatch.setattr(common, "_get_settings_path", lambda: target)
    for field in ("db_dir", "report_dir"):
        monkeypatch.setattr(config, field, getattr(config, field))
    original_report = config.report_dir
    foreign = r"C:\Data\reports" if os.name != "nt" else "/Volumes/Card/reports"
    target.write_text(
        json.dumps({"app_config": {"report_dir": foreign}}), encoding="utf-8"
    )
    common.apply_saved_config()
    assert config.report_dir == original_report


def test_pick_save_and_open_default_to_documents(tmp_path, monkeypatch):
    from DITWorkstation.Utils import common
    from PySide6.QtWidgets import QFileDialog

    from DITWorkstation import App as app_pkg

    docs = tmp_path / "Documents"
    monkeypatch.setattr(app_pkg, "documents_dir", lambda: docs)
    captured = {}

    def fake_save(_parent, _title, start, *_args):
        captured["save_start"] = start
        return (str(docs / "out.json"), "")

    def fake_open(_parent, _title, start, *_args):
        captured["open_start"] = start
        return (str(docs / "in.json"), "")

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(fake_save))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(fake_open))
    assert common.pick_save_file(None, "导出", "settings.json", "JSON") == str(
        docs / "out.json"
    )
    assert captured["save_start"] == str(docs / "settings.json")
    assert common.pick_open_file(None, "导入", "", "JSON") == str(docs / "in.json")
    assert captured["open_start"] == str(docs)


def test_macos_packaged_path_adds_homebrew_dirs(monkeypatch):
    from DITWorkstation import App as app_pkg

    monkeypatch.setattr(app_pkg.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    added = app_pkg.ensure_macos_packaged_path()
    assert "/opt/homebrew/bin" in added
    assert os.environ["PATH"].startswith("/opt/homebrew/bin")
    assert app_pkg.ensure_macos_packaged_path() == []


def test_documents_dir_uses_known_folder_on_windows(tmp_path, monkeypatch):
    from DITWorkstation import App as app_pkg

    docs = tmp_path / "KnownDocs"
    monkeypatch.setattr(app_pkg.platform, "system", lambda: "Windows")
    monkeypatch.setattr(app_pkg, "_windows_documents_dir", lambda: docs)
    assert app_pkg.documents_dir() == docs


def test_backup_sanitizes_names_and_marks_collisions(tmp_path):
    if os.name == "nt":
        pytest.skip("Windows 不允许创建含保留名/非法字符的测试文件")
    from DITWorkstation.Services.backup_service import BackupService

    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for name in ("CON.txt", "_CON.txt", "a:b.txt", "a_b.txt"):
        (source / name).write_bytes(b"data")
    service = BackupService()
    files = service.scan_source(str(source))
    relatives = [item["relative"] for item in files]
    assert len(set(relatives)) == len(relatives) == 4
    assert all(":" not in rel for rel in relatives)
    assert not any(Path(rel).name.upper() == "CON.TXT" for rel in relatives)
    mappings = [item["name_mapping"] for item in files if item.get("name_mapping")]
    assert mappings
    assert any("sanitize" in item["reasons"] for item in mappings)
    assert any("collision" in item["reasons"] for item in mappings)
    # 映射后的目标名须与原始名一一对应且无重复（顺序无关）
    assert {item["from"] for item in mappings} <= {
        "CON.txt",
        "_CON.txt",
        "a:b.txt",
        "a_b.txt",
    }
    assert all(mapping["to"] in relatives for mapping in mappings)

    job = service.create_backup_job(str(source), [str(target)])
    result = service.execute_backup(job)
    assert result.status.value == "completed"
    copied = [p.name for p in target.iterdir() if p.is_file()]
    assert len(copied) == 4
    assert not any(":" in name for name in copied)
    assert all((target / rel).is_file() for rel in relatives)


def test_import_copy_sanitizes_name_and_adds_write_permission(tmp_path):
    from DITWorkstation.Services.database_service import DatabaseService
    from DITWorkstation.Services.media_import_service import MediaImportService

    db = DatabaseService(db_path=tmp_path / "import.db")
    project = db.create_project(name="导入映射")
    source = tmp_path / "source"
    source.mkdir()
    filename = "CON.txt" if os.name != "nt" else "readonly.txt"
    src = source / filename
    src.write_bytes(b"readonly-content")
    os.chmod(src, stat.S_IREAD | stat.S_IRUSR)
    workspace = tmp_path / "workspace"
    service = MediaImportService(db_service=db)
    result = service.import_assets(
        project.project_id,
        [str(src)],
        compute_checksum=False,
        read_metadata=False,
        copy_to_workspace=True,
        workspace_dir=str(workspace),
    )
    assert result["imported"] == 1
    asset = db.get_media_assets(project.project_id)[0]
    dest = Path(asset.file_path)
    assert dest.is_file()
    if os.name != "nt":
        assert dest.name == "_CON.txt"
        assert result["name_mappings"][0]["to"] == "_CON.txt"
        assert "sanitize" in result["name_mappings"][0]["reasons"]
    assert dest.stat().st_mode & stat.S_IWUSR
    # 再次导入同名文件到同目录：文件名碰撞追加序号并记录映射
    result2 = service._copy_to_workspace(src, str(workspace))
    assert result2.name != dest.name
    assert result2.is_file()


def test_archive_restore_ignores_foreign_base_path(db_service, tmp_path):
    from DITWorkstation.Services.archive_service import ArchiveService

    foreign = r"C:\Old\Shoot" if os.name != "nt" else "/Volumes/Old/Shoot"
    archive = tmp_path / "foreign.zip"
    manifest = {
        "version": 1,
        "project": {"name": "跨平台归档", "base_path": foreign},
    }
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("assets.json", "[]")
        zf.writestr("logs.json", "[]")
    result = ArchiveService(db_service=db_service).restore_project(
        str(archive), restore_files=False
    )
    assert result["project"].base_path == ""
    assert any(
        "base_path" in warning or "路径" in warning for warning in result["warnings"]
    )


def test_theme_svg_temp_files_use_content_hash(tmp_path, monkeypatch):
    from DITWorkstation.Views.Styles import theme

    monkeypatch.setattr(theme.tempfile, "gettempdir", lambda: str(tmp_path))
    first = theme._ensure_svg_file("dit_test.svg", "<svg id='a'/>")
    again = theme._ensure_svg_file("dit_test.svg", "<svg id='a'/>")
    second = theme._ensure_svg_file("dit_test.svg", "<svg id='b'/>")
    assert first == again
    assert first != second
    assert Path(first).name != "dit_test.svg"
    assert "dit_test_" in Path(first).name
    assert Path(first).is_file() and Path(second).is_file()


def test_mhl_verify_handles_nfc_nfd_path_differences(tmp_path):
    from DITWorkstation.Models import ChecksumAlgorithm
    from DITWorkstation.Services.checksum_service import ChecksumService
    from DITWorkstation.Services.mhl_service import generate_asc_mhl, verify_against_mhl

    root = tmp_path / "card"
    sub = root / "DCIM"
    sub.mkdir(parents=True)
    nfd_name = unicodedata.normalize("NFD", "café.NEF")
    actual = sub / nfd_name
    actual.write_bytes(b"raw data")
    checksum_service = ChecksumService()
    cached = checksum_service.compute_file_checksum(
        str(actual), ChecksumAlgorithm.XXHASH64
    )
    nfc_rel = unicodedata.normalize("NFC", "DCIM/café.NEF")
    xml = generate_asc_mhl(
        [
            {
                "path": str(actual),
                "relative": f"DCIM/{nfd_name}",
                "size": actual.stat().st_size,
                "checksum": cached.hash_value,
            }
        ],
        ChecksumAlgorithm.XXHASH64,
    )
    assert nfc_rel in xml
    mhl_path = tmp_path / "card-0001-ascmhl.xml"
    mhl_path.write_text(xml, encoding="utf-8")
    result = verify_against_mhl(mhl_path, root, checksum_service)
    assert result.verified == 1
    assert result.mismatched == result.missing == result.skipped == 0


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "gb18030"])
def test_csv_reader_supports_multiple_encodings(tmp_path, encoding):
    from DITWorkstation.Services.csv_export import read_csv_rows

    path = tmp_path / f"logs_{encoding.replace('-', '_')}.csv"
    path.write_text(
        "场景,镜头,镜次,备注\nS01,001A,01,中文场记\n",
        encoding=encoding,
        newline="",
    )
    rows, error = read_csv_rows(path)
    assert error is None
    assert rows[0]["场景"] == "S01"
    assert rows[0]["备注"] == "中文场记"


@pytest.mark.parametrize("encoding", ["utf-16", "gb18030"])
def test_shooting_log_import_multiple_encodings(
    db_service, project, tmp_path, encoding
):
    from DITWorkstation.Services.shooting_log_io import import_logs_csv

    path = tmp_path / f"log_{encoding}.csv"
    path.write_text(
        "scene,shot,take,description\nS01,001A,01,中文备注\n",
        encoding=encoding,
        newline="",
    )
    stats = import_logs_csv(path, project.project_id, db_service)
    assert stats["created"] == 1
    logs = db_service.get_shooting_logs(project.project_id)
    assert logs[0].description == "中文备注"


def test_permission_error_message_includes_tcc_hint(monkeypatch):
    from DITWorkstation.Utils import common

    monkeypatch.setattr(common.platform, "system", lambda: "Darwin")
    message = common.format_exception_message(
        PermissionError(1, "Operation not permitted")
    )
    assert "完全磁盘访问权限" in message
    assert "文件与文件夹" in message
    friendly = common._friendly_message(PermissionError("denied"), "失败")
    assert "TCC" in friendly


def test_font_dynamic_discovery(tmp_path, monkeypatch):
    from DITWorkstation.Services import report_service
    from DITWorkstation.Services.report_service import ReportService

    font_dir = tmp_path / "fonts"
    font_dir.mkdir()
    dynamic_font = font_dir / "PingFangCustom.ttf"
    dynamic_font.write_bytes(b"fake-font")
    (font_dir / "Random.txt").write_text("x")
    monkeypatch.setattr(
        ReportService, "_font_search_dirs", staticmethod(lambda _system: [font_dir])
    )
    monkeypatch.setattr(report_service.platform, "system", lambda: "Darwin")
    paths = ReportService()._get_system_font_paths()
    assert str(dynamic_font) in paths


def test_raw_scan_uses_scan_files_and_dedupes(tmp_path):
    from DITWorkstation.Services.raw_extraction_service import RawExtractionService

    jpg_dir = tmp_path / "jpg"
    raw_dir = tmp_path / "raw"
    jpg_dir.mkdir()
    raw_dir.mkdir()
    (jpg_dir / "A.JPG").write_bytes(b"a")
    (jpg_dir / "b.jpg").write_bytes(b"b")
    (jpg_dir / ".hidden.jpg").write_bytes(b"h")
    (raw_dir / "A.CR2").write_bytes(b"a")
    (raw_dir / "b.NEF").write_bytes(b"b")
    (raw_dir / ".hidden.cr2").write_bytes(b"h")
    service = RawExtractionService()
    jpgs = service.scan_jpg_folder(str(jpg_dir))
    assert sorted(p.name for p in jpgs) == ["A.JPG", "b.jpg"]
    raw_index = service.scan_raw_folder(str(raw_dir))
    assert set(raw_index) == {"a", "b"}


def test_fat32_oversize_file_precheck(tmp_path, monkeypatch):
    from DITWorkstation.Services.backup_service import BackupService

    target = tmp_path / "target"
    target.mkdir()
    service = BackupService()
    monkeypatch.setattr(
        BackupService, "_is_fat32_path", classmethod(lambda cls, _path: True)
    )
    results = service.check_target_space(
        [str(target)], total_bytes=1024, file_sizes=[5 * 1024**3]
    )
    assert results[0]["sufficient"] is False
    assert results[0]["fat32"] is True
    assert results[0]["oversized_files"] == 1
    assert "FAT32" in results[0]["error"]
    monkeypatch.setattr(
        BackupService, "_is_fat32_path", classmethod(lambda cls, _path: False)
    )
    results_ok = service.check_target_space(
        [str(target)], total_bytes=1024, file_sizes=[5 * 1024**3]
    )
    assert results_ok[0]["sufficient"] is True
    assert results_ok[0]["error"] == ""


def test_file_created_timestamp_uses_birthtime():
    from DITWorkstation.Utils.common import file_created_timestamp

    stat_like = SimpleNamespace(st_birthtime=111.5, st_ctime=222.0)
    assert file_created_timestamp(stat_like) == 111.5
    assert file_created_timestamp(SimpleNamespace(st_ctime=222.0)) == 222.0


def test_path_key_and_is_path_under_are_normalized(tmp_path, monkeypatch):
    from DITWorkstation.Utils import common

    target = tmp_path / "Café.CR3"
    target.write_bytes(b"x")
    expected = os.path.normcase(common.normalize_path(str(target)))
    if sys.platform == "darwin":
        expected = expected.casefold()
    assert common.path_key(str(target)) == expected
    monkeypatch.setattr(common.os.path, "normcase", lambda value: value.lower())
    assert common.path_key(str(target)) == expected.lower()

    root = tmp_path / "Volumes" / "Card"
    nfd_root = Path(unicodedata.normalize("NFD", str(root)))
    child = nfd_root / "Day 1" / "A.CR3"
    assert common._is_path_under(child, root)
    assert common._is_path_under(Path(str(root).lower()) / "x.cr3", root)


def test_network_path_database_disables_wal(tmp_path, monkeypatch):
    from DITWorkstation.Services import database_service
    from DITWorkstation.Services.database_service import DatabaseService

    monkeypatch.setattr(
        database_service, "is_network_or_synced_path", lambda _p: (True, "网络共享")
    )
    risky_db = DatabaseService(db_path=tmp_path / "network.db")
    try:
        assert risky_db.journal_mode == "DELETE"
        mode = risky_db._get_conn().execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "delete"
    finally:
        risky_db.close_all()

    monkeypatch.setattr(
        database_service, "is_network_or_synced_path", lambda _p: (False, "")
    )
    local_db = DatabaseService(db_path=tmp_path / "local.db")
    try:
        assert local_db.journal_mode == "WAL"
        mode = local_db._get_conn().execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
    finally:
        local_db.close_all()


def test_workspace_dialog_rejects_foreign_path(tmp_path, monkeypatch):
    from DITWorkstation.Models import Workspace
    from DITWorkstation.Views.Widgets.workspace_dialog import WorkspaceDialog
    from PySide6.QtWidgets import QMessageBox

    warnings = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        staticmethod(lambda *args, **kwargs: warnings.append(args)),
    )
    foreign = r"C:\Old\Shoot" if os.name != "nt" else "/Volumes/Old/Shoot"
    ws = Workspace(workspace_id="ws-test", name="原工作区", path=str(tmp_path))
    dialog = WorkspaceDialog(workspace=ws)
    dialog.name_edit.setText("改名")
    dialog.path_edit.setText(foreign)
    dialog._on_save()
    assert warnings
    assert dialog.get_saved_workspace() is None
    dialog.close()
