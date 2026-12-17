"""Cross-platform path and data-safety regression tests."""

import subprocess
import sys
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


def test_windows_volume_enumeration_omits_remote_and_optical_drives(monkeypatch):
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

    assert volume_monitor.list_volume_roots() == ["C:\\"]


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

    def fail_after_partial_copy(*args, **kwargs):
        Path(args[1]).write_bytes(b"partial data")
        raise OSError("simulated disk failure")

    monkeypatch.setattr(
        service.checksum_service, "copy_file_with_checksum", fail_after_partial_copy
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
    assert calls[0][0] == program
    if platform_name == "win32":
        assert calls[0][1] == f"/select,{target}"
    else:
        assert calls[0][1] == str(tmp_path)
