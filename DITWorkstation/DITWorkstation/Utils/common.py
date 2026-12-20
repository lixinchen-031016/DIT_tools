"""通用工具模块"""

import contextlib
import functools
import json
import logging
import os
import platform
import re
import stat
import sys
import tempfile
import threading
import traceback
import unicodedata
from collections.abc import Callable
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path, PurePosixPath, PureWindowsPath

from DITWorkstation.App import config


def now_local() -> datetime:
    """Return the current local time with an explicit UTC offset."""
    return datetime.now().astimezone()


def now_local_iso() -> str:
    """Return an ISO-8601 local timestamp with an explicit UTC offset."""
    return now_local().isoformat()


def parse_iso_datetime(text: str) -> datetime:
    """安全解析 ISO-8601 时间戳字符串，兼容 timezone-aware 和 timezone-naive 格式。

    Python 3.10 及以下版本的 datetime.fromisoformat 不支持 'Z' 后缀（UTC），
    此函数先规范化 'Z' → '+00:00' 再解析，确保跨时区归档 manifest 兼容。

    Args:
        text: ISO-8601 格式的时间戳字符串（如 '2026-08-21T18:30:00+08:00'）

    Returns:
        解析后的 datetime 对象（始终带 timezone 信息）
    """
    normalized = text.replace("Z", "+00:00").replace("z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        # 无时区信息时视为本地时间
        dt = dt.astimezone()
    return dt


def format_size(size_bytes: int) -> str:
    """格式化文件大小"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024**2:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024**3:
        return f"{size_bytes / (1024**2):.1f} MB"
    else:
        return f"{size_bytes / (1024**3):.2f} GB"


def generate_timestamp() -> str:
    """生成时间戳字符串"""
    return now_local().strftime("%Y%m%d_%H%M%S")


def generate_log_message(message: str) -> str:
    """生成带时间戳的日志消息"""
    timestamp = now_local().strftime("%H:%M:%S")
    return f"[{timestamp}] {message}"


def normalize_name_key(name: str) -> str:
    """把文件名/路径片段归一化为可比较的键。

    - Unicode 统一为 NFC（macOS HFS+/APFS 以 NFD 存储文件名，
      Windows/Linux 使用 NFC；跨系统对比前必须先归一化，否则
      「café.cr2」的两种表示会被误判为不同文件）
    - 统一转为小写（Windows/APFS 默认不区分大小写，且与
      raw_extraction / find_overwrite_conflicts 现有的大小写不敏感
      语义保持一致）
    """
    return unicodedata.normalize("NFC", name).casefold()


#: 单个文件名片段的 UTF-8 字节上限。NTFS 为 255 个 UTF-16 单元，
#: ext4/APFS 为 255 字节；留出归档索引前缀等余量后取 180。
_MAX_FILENAME_BYTES = 180

#: Windows 非法字符（含控制字符 0x00-0x1F）+ 路径分隔符
_ILLEGAL_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节数截断字符串，且不截断半个字符。

    对 Linux 上以 surrogateescape 表示的非法字节文件名也能安全处理：
    编码时保留原始字节，截断后忽略不完整的字节序列，避免产生新的代理字符。
    """
    encoded = text.encode("utf-8", errors="surrogateescape")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


_DEVICE_NAME = re.compile(
    r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.IGNORECASE
)


def _reserved(name: str) -> bool:
    return bool(_DEVICE_NAME.fullmatch(name.partition(".")[0].rstrip(" ")))


def portable_relative_path(value: str) -> Path:
    """读取两种分隔符的快照。拒绝会在另一平台改变含义的路径。"""
    parts = value.replace("\\", "/").split("/")
    if any(
        part in ("", ".", "..")
        or part.endswith((" ", "."))
        or _ILLEGAL_FILENAME_CHARS.search(part)
        or _reserved(part)
        for part in parts
    ):
        raise ValueError(f"无效的跨平台相对路径: {value!r}")
    return Path(*parts)


def local_path(value: str) -> Path:
    """避免把另一平台的绝对路径作为当前工作目录下的相对路径写入。"""
    if (
        not value.strip()
        or (os.name != "nt" and (PureWindowsPath(value).drive or "\\" in value))
        or (
            os.name == "nt"
            and PureWindowsPath(value).anchor
            and not PureWindowsPath(value).is_absolute()
        )
    ):
        raise ValueError(f"请重新选择本机路径: {value!r}")
    return Path(value)


def contained_path(root: Path, relative: str) -> Path:
    candidate = root / portable_relative_path(relative)
    if not candidate.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"路径越出指定目录: {relative}")
    return candidate


def stored_relative_path(value: str, source: str) -> str:
    """迁移后旧卷可能离线。按来源路径的语法计算相对位置。"""
    if PureWindowsPath(source).drive:
        relative = PureWindowsPath(value).relative_to(PureWindowsPath(source))
    elif source.startswith("/") and value.startswith("/"):
        try:
            relative = PurePosixPath(value).relative_to(PurePosixPath(source))
        except ValueError:
            relative = Path(value).resolve().relative_to(Path(source).resolve())
    else:
        relative = Path(value).resolve().relative_to(Path(source).resolve())
    return relative.as_posix()


def reserve_copy_path(directory: Path, name: str) -> Path:
    """独占创建占位文件，避免另一个导入线程或进程抢占同名文件。"""
    path = directory / name
    candidate = path
    index = 0
    while True:
        try:
            candidate.touch(exist_ok=False)
            return candidate
        except FileExistsError:
            index += 1
            candidate = directory / f"{path.stem}_{index}{path.suffix}"


def ensure_user_writable(path: str | Path) -> bool:
    """确保文件对当前用户可写（两平台统一补写权限）。

    存储卡/只读源盘的素材复制后可能继承只读位，导致工作区副本后续
    重命名/删除失败。POSIX 补 S_IWUSR，Windows 清除只读属性。
    """
    try:
        target = Path(path)
        if os.name == "nt":
            os.chmod(target, stat.S_IREAD | stat.S_IWRITE)
        else:
            mode = target.stat().st_mode
            if not (mode & stat.S_IWUSR):
                os.chmod(target, mode | stat.S_IWUSR)
        return True
    except (OSError, ValueError):
        return False


def file_created_timestamp(stat_result) -> float:
    """返回文件创建时间戳：macOS 优先 st_birthtime（st_ctime 是元数据变更）。"""
    birthtime = getattr(stat_result, "st_birthtime", None)
    if birthtime is not None:
        return float(birthtime)
    return float(stat_result.st_ctime)


def sanitize_filename(filename: str) -> str:
    """清理文件名，移除非法字符（Windows 文件名规则，兼容各系统）。

    - 替换非法字符 \\ / : * ? " < > | 及控制字符 0x00-0x1F
    - 统一为 NFC 归一化形式（macOS 文件系统以 NFD 存储，归档/跨系统
      分发前归一化避免乱码与重复）
    - 去除 Windows 不允许的结尾点与空格（"file. " / "file "）
    - 规避 Windows 保留设备名（CON / PRN / AUX / NUL / COM1-9 / LPT1-9），
      命中时前缀 _ 避免生成无法创建的文件
    - 按 UTF-8 字节数截断，避免超过 NTFS / APFS / ext4 的单段文件名上限
    """
    name = unicodedata.normalize("NFC", filename)
    name = _ILLEGAL_FILENAME_CHARS.sub("_", name).rstrip(" .")
    if not name:
        return "_"

    # 保留扩展名，只截断主干，避免破坏文件类型
    dot = name.rfind(".")
    if dot > 0:
        stem, suffix = name[:dot], name[dot:]
    else:
        stem, suffix = name, ""
    max_stem_bytes = max(1, _MAX_FILENAME_BYTES - len(suffix.encode("utf-8")))
    name = f"{_truncate_utf8(stem, max_stem_bytes)}{suffix}"
    name = _truncate_utf8(name, _MAX_FILENAME_BYTES).rstrip(" .")
    if not name:
        return "_"

    if _reserved(name):
        return _truncate_utf8(f"_{name}", _MAX_FILENAME_BYTES).rstrip(" .")
    return name


def _is_path_under(path: Path, root: Path) -> bool:
    """判断 path 是否位于 root 之下（NFD/NFC + 大小写不敏感）。"""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        pass
    try:
        p = normalize_name_key(str(path).replace("\\", "/")).rstrip("/")
        r = normalize_name_key(str(root).replace("\\", "/")).rstrip("/")
        if not r:
            return p.startswith("/")
        return p == r or p.startswith(r + "/")
    except (OSError, ValueError):
        return False


def resolve_project_directory(base, project_name: str) -> Path:
    """返回项目在 ``base`` 下的子目录路径。

    - 默认使用 ``sanitize_filename(project_name)``，保证 Windows 可创建；
    - macOS/Linux 上若历史目录已使用含 ``:`` 等 Windows 非法字符的原始名，
      且净化后的目录尚不存在，则继续复用历史目录，避免素材被拆到两个目录。

    Args:
        base: 工作区根目录或极简模式保存目录。
        project_name: 项目显示名（用户输入）。

    Returns:
        项目子目录路径（未创建）。
    """
    base_path = Path(base)
    raw = str(project_name or "")
    safe_name = sanitize_filename(raw)
    safe_path = base_path / safe_name
    if (
        os.name != "nt"
        and raw
        and raw not in (".", "..")
        and "/" not in raw
        and "\\" not in raw
        and raw != safe_name
    ):
        try:
            legacy = base_path / raw
            if legacy.is_dir() and not safe_path.exists():
                return legacy
        except OSError:
            pass
    return safe_path


def is_network_or_synced_path(path) -> tuple[bool, str]:
    """判断路径是否位于网络盘或常见云同步目录。

    网络盘（SMB/NFS/UNC）和云同步目录上的 SQLite WAL 可能无法可靠工作，
    或在多端同步时产生锁冲突。调用方据此提示用户，而不是静默接受。

    Returns:
        (是否有风险, 风险原因)；安全路径返回 ``(False, "")``。
    """
    if not path:
        return False, ""
    try:
        target = Path(path).expanduser()
        absolute = target if target.is_absolute() else Path.cwd() / target
        # 用 normpath 而非 resolve：避免在失联的网络盘上阻塞
        resolved = Path(os.path.normpath(str(absolute)))
    except (OSError, ValueError, TypeError):
        return False, ""

    if os.name == "nt":
        text = str(resolved)
        if text.startswith(("\\\\", "//")):
            return True, "网络共享路径（SMB/UNC）"
        drive = resolved.drive
        if drive:
            with contextlib.suppress(Exception):
                import ctypes

                # DRIVE_REMOTE = 4
                if ctypes.windll.kernel32.GetDriveTypeW(f"{drive}\\") == 4:
                    return True, "网络映射盘"
    elif sys.platform == "darwin":
        fs_type = _darwin_filesystem_type(str(resolved))
        if fs_type in {"smbfs", "nfs", "afpfs", "webdav"}:
            return True, f"macOS 网络卷（{fs_type}）"

    sync_roots: list[tuple[Path, str]] = []
    for env_key, label in (
        ("OneDrive", "OneDrive"),
        ("OneDriveCommercial", "OneDrive"),
        ("OneDriveConsumer", "OneDrive"),
        ("Dropbox", "Dropbox"),
    ):
        value = (os.environ.get(env_key) or "").strip()
        if value:
            sync_roots.append((Path(value), label))

    home = Path.home()
    for rel, label in (
        ("Dropbox", "Dropbox"),
        ("Google Drive", "Google Drive"),
        ("GoogleDrive", "Google Drive"),
        ("Box", "Box"),
        ("pCloudDrive", "pCloud"),
        ("OneDrive", "OneDrive"),
        ("Library/Mobile Documents", "iCloud Drive"),
    ):
        sync_roots.append((home / rel, label))

    for root, label in sync_roots:
        try:
            candidate = root.expanduser()
            absolute_root = (
                candidate if candidate.is_absolute() else Path.cwd() / candidate
            )
            resolved_root = Path(os.path.normpath(str(absolute_root)))
        except (OSError, ValueError):
            resolved_root = root
        if _is_path_under(resolved, resolved_root):
            return True, f"{label} 同步目录"
    return False, ""


def _darwin_statfs_names(path: str) -> tuple[str, str]:
    """Return (fstype, mount source) via statfs(2) on macOS.

    Python 的 ``os.statvfs`` 在 macOS 上不暴露 ``f_mntfromname``，因此
    卷归组/文件系统识别必须直接调用 libSystem.statfs。
    """
    if sys.platform != "darwin":
        return "", ""
    try:
        import ctypes

        class StatFS(ctypes.Structure):
            _fields_ = [
                ("f_bsize", ctypes.c_int32),
                ("f_iosize", ctypes.c_int32),
                ("f_blocks", ctypes.c_uint64),
                ("f_bfree", ctypes.c_uint64),
                ("f_bavail", ctypes.c_int64),
                ("f_files", ctypes.c_uint64),
                ("f_ffree", ctypes.c_uint64),
                ("f_fsid", ctypes.c_int32 * 2),
                ("f_owner", ctypes.c_uint32),
                ("f_type", ctypes.c_uint32),
                ("f_flags", ctypes.c_uint32),
                ("f_fssubtype", ctypes.c_uint32),
                ("f_fstypename", ctypes.c_char * 16),
                ("f_mntonname", ctypes.c_char * 1024),
                ("f_mntfromname", ctypes.c_char * 1024),
                ("f_flags_ext", ctypes.c_uint32),
                ("f_reserved", ctypes.c_uint32 * 7),
            ]

        result = StatFS()
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        statfs = libc.statfs
        statfs.argtypes = [ctypes.c_char_p, ctypes.POINTER(StatFS)]
        statfs.restype = ctypes.c_int
        if statfs(os.fsencode(path), ctypes.byref(result)) == 0:
            filesystem = result.f_fstypename.decode("ascii", errors="ignore").lower()
            source = (
                result.f_mntfromname.decode("utf-8", errors="ignore")
                .rstrip("\x00")
                .strip()
            )
            return filesystem, source
    except (AttributeError, OSError, ValueError):
        pass
    return "", ""


def get_mount_source(path: str | Path) -> str:
    """返回路径所在卷的挂载源（macOS 如 /dev/disk3s5 或 //server/share）。"""
    if sys.platform == "darwin":
        _filesystem, source = _darwin_statfs_names(str(path))
        return source
    try:
        statvfs = os.statvfs(path)
    except OSError:
        return ""
    source = getattr(statvfs, "f_mntfromname", "")
    if isinstance(source, bytes):
        return source.decode("utf-8", errors="ignore")
    return str(source or "")


def _darwin_filesystem_type(path: str) -> str:
    """Read the mounted filesystem type through statfs without spawning mount."""
    filesystem, _source = _darwin_statfs_names(path)
    return filesystem


def is_cloud_placeholder(path: str | Path, item_stat=None) -> bool:
    """Recognize hydrated-on-demand files without reading their contents."""
    candidate = Path(path)
    if sys.platform == "darwin" and candidate.name.endswith(".icloud"):
        return True
    if os.name != "nt":
        return False
    attributes = getattr(item_stat, "st_file_attributes", 0)
    recall_flags = getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_OPEN", 0x00040000) | getattr(
        stat, "FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS", 0x00400000
    )
    return bool(attributes & recall_flags)


def ensure_directory(path: str) -> bool:
    """确保目录存在"""
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
        return True
    except (OSError, TypeError, ValueError):
        return False


def is_writable_directory(path, *, create: bool = False) -> bool:
    """验证目录实际可写；可选地先创建不存在的目录。"""
    try:
        target = Path(path)
        if not target.exists():
            if not create:
                return False
            target.mkdir(parents=True, exist_ok=True)
        if not target.is_dir():
            return False
        with tempfile.NamedTemporaryFile(
            dir=str(target), prefix=".dit-write-", delete=True
        ):
            pass
        return True
    except (OSError, TypeError, ValueError):
        return False


def get_file_extension(file_path: str, include_dot: bool = True) -> str:
    """获取文件扩展名"""
    ext = Path(file_path).suffix.lower()
    return ext if include_dot else ext.lstrip(".")


def normalize_path(file_path: str) -> str:
    """规范化文件路径，作为 DB 中 file_path 的统一存储/查询键。

    - 使用 Path.resolve() 解析符号链接（macOS /var → /private/var）、相对路径、`..`
    - resolve 失败（文件已删除/权限问题）时回退到原始字符串，保证查询不抛异常
    - 所有入库（media_import_service）与按路径查询（database_service /
      raw_extraction_service）必须经过本函数，避免表示形式
      不一致导致匹配失败（典型表现：重命名后 DB 路径未更新、RAW 提取无法
      继承 JPG 的 log_id）

    Args:
        file_path: 原始路径字符串

    Returns:
        规范化后的绝对路径字符串
    """
    if not file_path:
        return file_path
    try:
        resolved = (
            str(PureWindowsPath(file_path))
            if os.name != "nt" and PureWindowsPath(file_path).drive
            else str(Path(file_path).resolve())
        )
    except (OSError, ValueError):
        # resolve 失败（如文件已不存在、符号链接断裂），回退到原始字符串
        resolved = file_path
    # 统一为 NFC：macOS APFS 返回的文件名是 NFD，Windows/Linux 是 NFC，
    # 不归一化会导致同一文件的 DB 键跨系统不一致（查重/RAW 继承失效）
    return unicodedata.normalize("NFC", resolved)


_CASE_SENSITIVE_VOLUME_CACHE: dict[int, bool] = {}
_CASE_SENSITIVE_CACHE_LOCK = threading.Lock()


def _nearest_existing_path(path: str | Path) -> str:
    candidate = Path(path)
    try:
        while not candidate.exists() and candidate.parent != candidate:
            candidate = candidate.parent
    except OSError:
        pass
    return str(candidate)


def _probe_darwin_case_sensitive(path: str) -> bool:
    """探测 macOS 路径所在卷的大小写敏感属性（_PC_CASE_SENSITIVE=11）。"""
    try:
        import ctypes

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        pathconf = libc.pathconf
        pathconf.argtypes = [ctypes.c_char_p, ctypes.c_int]
        pathconf.restype = ctypes.c_long
        value = pathconf(os.fsencode(path), 11)
        if value != -1:
            return bool(value)
    except (OSError, AttributeError, ValueError):
        pass
    return False


def volume_is_case_sensitive(path: str | Path) -> bool:
    """判断路径所在卷是否大小写敏感。

    Windows 默认不区分大小写；Linux 常见文件系统区分大小写；macOS 默认
    APFS 不区分大小写，但用户可创建大小写敏感 APFS 卷，必须按卷属性决策，
    不能用平台常量一刀切。结果按 st_dev 缓存，避免逐文件调用 pathconf。
    """
    if os.name == "nt":
        return False
    if sys.platform != "darwin":
        return True
    target = _nearest_existing_path(path)
    device_key: int | None = None
    try:
        device_key = os.stat(target).st_dev
    except OSError:
        device_key = None
    if device_key is not None:
        with _CASE_SENSITIVE_CACHE_LOCK:
            cached = _CASE_SENSITIVE_VOLUME_CACHE.get(device_key)
        if cached is not None:
            return cached
    sensitive = _probe_darwin_case_sensitive(target)
    if device_key is not None:
        with _CASE_SENSITIVE_CACHE_LOCK:
            _CASE_SENSITIVE_VOLUME_CACHE[device_key] = sensitive
    return sensitive


def path_key(file_path: str | Path) -> str:
    """数据库路径比较键，统一 Unicode，并按卷属性匹配大小写规则。"""
    normalized = os.path.normcase(normalize_path(str(file_path)))
    if sys.platform == "darwin":
        if volume_is_case_sensitive(str(file_path)):
            return normalized
        return normalized.casefold()
    return normalized


def path_is_within(child: str | Path, parent: str | Path) -> bool:
    """判断 child 是否位于 parent 目录内（遵循当前卷大小写与跨盘规则）。

    替代直接 ``Path.is_relative_to`` 在 macOS 不区分大小写 APFS 上
    因大小写差异漏判嵌套、在 Windows 跨盘符抛错等问题。
    """
    try:
        child_key = path_key(child)
        parent_key = path_key(parent)
    except (OSError, ValueError):
        return False
    if child_key == parent_key:
        return True
    separator = os.sep
    # path_key 在 Windows 为反斜杠，POSIX 为正斜杠
    if "\\" in parent_key and separator != "\\":
        separator = "\\"
    prefix = parent_key if parent_key.endswith(separator) else parent_key + separator
    return child_key.startswith(prefix)


def copy_file_metadata(source_path: str | Path, dest_path: str | Path) -> bool:
    """复制文件属性（时间/权限/扩展属性），macOS 同时保留 ACL 与创建时间。

    普通 ``shutil.copystat`` 不复制 macOS ACL，且不保证创建时间（birthtime）
    与扩展属性（Resource Fork、Finder 标签）完整保留。macOS 上调用系统
    ``copyfile(3)`` 的 COPYFILE_METADATA（ACL | STAT | XATTR）一次复制；
    失败时回退 ``shutil.copystat``。返回是否完整成功。
    """
    source = Path(source_path)
    dest = Path(dest_path)
    if sys.platform == "darwin":
        try:
            import ctypes

            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            copyfile = libc.copyfile
            copyfile.argtypes = [
                ctypes.c_char_p,
                ctypes.c_char_p,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            copyfile.restype = ctypes.c_int
            # COPYFILE_ACL(1) | COPYFILE_STAT(2) | COPYFILE_XATTR(4)
            if copyfile(os.fsencode(source), os.fsencode(dest), None, 0x7) == 0:
                return True
        except (OSError, AttributeError, ValueError) as exc:
            logger.debug(f"macOS copyfile 元数据复制失败，回退 copystat: {exc}")
    try:
        import shutil as _shutil

        _shutil.copystat(source, dest, follow_symlinks=False)
        # 部分平台 copystat 不复制扩展属性，显式补充（Finder 标签 / 资源分支）
        if hasattr(os, "listxattr"):
            try:
                for attr in os.listxattr(source, follow_symlinks=False):
                    value = os.getxattr(source, attr, follow_symlinks=False)
                    os.setxattr(dest, attr, value, follow_symlinks=False)
            except OSError:
                pass
        if os.name == "nt":
            _windows_copy_creation_time(source, dest)
        return True
    except OSError as exc:
        logger.debug(f"复制文件属性失败 {source} -> {dest}: {exc}")
        return False


def _windows_copy_creation_time(source: Path, dest: Path) -> bool:
    """Windows 保留创建时间（shutil.copystat 只复制访问/修改时间）。"""
    try:
        import ctypes
        from ctypes import wintypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
        kernel32 = windll.kernel32
        file_read_attributes = 0x80
        file_write_attributes = 0x100
        share_all = 0x1 | 0x2
        open_existing = 3
        backup_semantics = 0x02000000
        invalid_handle = wintypes.HANDLE(-1).value

        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        get_file_time = kernel32.GetFileTime
        get_file_time.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        get_file_time.restype = wintypes.BOOL
        set_file_time = kernel32.SetFileTime
        set_file_time.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        set_file_time.restype = wintypes.BOOL

        source_handle = create_file(
            str(source),
            file_read_attributes,
            share_all,
            None,
            open_existing,
            backup_semantics,
            None,
        )
        if not source_handle or source_handle == invalid_handle:
            return False
        try:
            creation = wintypes.FILETIME()
            if not get_file_time(source_handle, ctypes.byref(creation), None, None):
                return False
        finally:
            close_handle(source_handle)

        dest_handle = create_file(
            str(dest),
            file_write_attributes,
            share_all,
            None,
            open_existing,
            backup_semantics,
            None,
        )
        if not dest_handle or dest_handle == invalid_handle:
            return False
        try:
            return bool(set_file_time(dest_handle, ctypes.byref(creation), None, None))
        finally:
            close_handle(dest_handle)
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return False


def _macos_set_xattr(path: str | Path, name: str, value: bytes) -> bool:
    """macOS 写入扩展属性（Python 标准库在 macOS 上无 os.setxattr）。"""
    try:
        import ctypes

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        setxattr = libc.setxattr
        setxattr.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        ]
        setxattr.restype = ctypes.c_int
        buffer = ctypes.create_string_buffer(value, len(value))
        return (
            setxattr(
                os.fsencode(str(path)),
                name.encode("utf-8"),
                buffer,
                len(value),
                0,
                0,
            )
            == 0
        )
    except (OSError, AttributeError, ValueError):
        return False


def apply_macos_storage_exclusions(
    path: str | Path,
    *,
    exclude_backup: bool = True,
    prevent_spotlight: bool = True,
) -> None:
    """对应用自有目录（日志/缓存/临时工作区）应用 macOS 排除策略。

    仅操作应用创建的可写目录，绝不向源素材卡写入任何标记。
    - Spotlight：创建 ``.metadata_never_index``
    - Time Machine：设置 ``com.apple.metadata:com_apple_backup_excludeItem``
    """
    if sys.platform != "darwin":
        return
    target = Path(path)
    try:
        target.mkdir(parents=True, exist_ok=True)
        if prevent_spotlight:
            marker = target / ".metadata_never_index"
            if not marker.exists():
                marker.touch(exist_ok=True)
        if exclude_backup:
            import plistlib

            payload = plistlib.dumps("com.apple.backupd", fmt=plistlib.FMT_BINARY)
            _macos_set_xattr(
                target,
                "com.apple.metadata:com_apple_backup_excludeItem",
                payload,
            )
    except OSError as exc:
        logger.debug(f"应用 macOS 排除属性失败 {target}: {exc}")


def open_macos_privacy_settings() -> bool:
    """打开 macOS「隐私与安全性」文件访问授权页面，辅助 TCC 权限引导。"""
    if sys.platform != "darwin":
        return False
    import subprocess

    try:
        subprocess.Popen(
            [
                "open",
                "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders",
            ]
        )
        return True
    except OSError:
        logger.warning("打开 macOS 隐私设置失败")
        return False


def list_subdirectories(path: str | Path, limit: int = 500) -> list[Path]:
    """轻量目录浏览：只枚举子目录并限制数量，避免大目录阻塞 UI。"""
    base = Path(path)
    directories: list[Path] = []
    try:
        with os.scandir(base) as entries:
            for entry in entries:
                if len(directories) >= max(1, limit):
                    break
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.name.startswith("."):
                        continue
                except OSError:
                    continue
                directories.append(Path(entry.path))
    except OSError:
        return []
    directories.sort(key=lambda item: item.name.casefold())
    return directories


def get_file_stem(file_path: str) -> str:
    """获取文件主干（不含扩展名）"""
    return Path(file_path).stem


def path_exists(path: str) -> bool:
    """检查路径是否存在"""
    return Path(path).exists()


def is_file(path: str) -> bool:
    """检查是否为文件"""
    return Path(path).is_file()


def is_directory(path: str) -> bool:
    """检查是否为目录"""
    return Path(path).is_dir()


def get_relative_path(base: str, target: str) -> str:
    """获取相对路径"""
    return str(Path(target).relative_to(base))


def calculate_speed(elapsed_seconds: float, bytes_transferred: int) -> float:
    """计算传输速度（Mbps）"""
    if elapsed_seconds <= 0:
        return 0.0
    return (bytes_transferred / 1024 / 1024) / elapsed_seconds


# ===== 最近使用路径管理 =====
_RECENT_PATHS_KEY = "recent_directories"
_MAX_RECENT = 10
_APP_SETTINGS_KEY = "app_config"
_PATH_CONFIG_FIELDS = {"db_dir", "report_dir", "log_dir", "thumbnail_cache_dir"}
_POSITIVE_INT_CONFIG_FIELDS = {
    "checksum_buffer_size",
    "checksum_cache_size",
    "operation_log_retention_days",
    "task_history_limit_per_project",
    "max_parallel_copies",
    "search_page_size",
    "max_import_workers",
    "import_page_size",
    "scan_batch_size",
    "thumbnail_video_workers",
    "checksum_cache_flush_batch",
    "file_manager_large_dir_threshold",
}
_settings_load_issue: str | None = None
#: 最近一次设置载入/导入时被忽略的配置项提示（供 UI 展示）
_settings_warnings: list[str] = []
_settings_debounce_lock = threading.Lock()
_settings_debounce_timer: threading.Timer | None = None
_settings_pending: dict[str, object] = {}
_recent_paths_cache: dict[str, list[str]] = {}


def get_last_settings_warnings() -> list[str]:
    """返回最近一次加载/导入设置时产生的路径/字段忽略提示。"""
    return list(_settings_warnings)


def _corrupt_settings_path(path: Path) -> Path:
    """Return an unused evidence-preserving filename for a bad settings file."""
    timestamp = now_local().strftime("%Y%m%d_%H%M%S")
    candidate = path.with_name(f"{path.name}.corrupt.{timestamp}")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.corrupt.{timestamp}.{suffix}")
        suffix += 1
    return candidate


def _quarantine_corrupt_settings(path: Path, reason: str) -> None:
    """Keep unreadable settings as evidence instead of silently overwriting them."""
    global _settings_load_issue
    try:
        quarantined = _corrupt_settings_path(path)
        os.replace(path, quarantined)
        _settings_load_issue = str(quarantined)
        logger.warning(f"settings.json 无法读取，已保留为 {quarantined}：{reason}")
    except OSError as exc:
        _settings_load_issue = str(path)
        logger.warning(f"settings.json 无法读取，且隔离失败 {path}：{exc}")


def _validate_settings(settings: object, warnings: list[str] | None = None) -> dict:
    """Validate the persisted settings envelope before application code consumes it.

    Unknown top-level keys remain for forward compatibility. Known sections must use
    the shapes their consumers expect so a malformed value cannot fail later in UI
    code after a successful JSON parse.
    """
    if not isinstance(settings, dict):
        raise ValueError("settings.json 根节点必须是对象")

    validated = dict(settings)
    app_config = validated.get(_APP_SETTINGS_KEY)
    if app_config is not None and not isinstance(app_config, dict):
        logger.warning("settings.json 的 app_config 不是对象，已回退为默认配置")
        validated.pop(_APP_SETTINGS_KEY, None)
    elif isinstance(app_config, dict):
        validated[_APP_SETTINGS_KEY] = _validate_app_config(app_config, warnings)

    for key, value in list(validated.items()):
        if key.startswith(f"{_RECENT_PATHS_KEY}_"):
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                logger.warning(f"settings.json 的最近路径 {key} 格式无效，已忽略")
                validated.pop(key, None)
            else:
                validated[key] = value[:_MAX_RECENT]
    return validated


def _validate_config_path(
    key: str, value: str, warnings: list[str] | None = None
) -> str | None:
    """校验路径配置是否为当前平台可用路径；无效时返回 None 并记录提示。"""
    try:
        parsed = local_path(value)
        if key == "db_dir":
            expanded = Path(value).expanduser()
            if not parsed.is_absolute() or not expanded.is_absolute():
                raise ValueError("db_dir 必须为绝对路径")
        # 统一转为本机绝对路径字符串（保留原始相对 report/log 的兼容性）
        if key == "db_dir":
            return str(expanded)
        return str(Path(value).expanduser()) if value.startswith("~") else str(parsed)
    except (ValueError, OSError) as exc:
        message = (
            f"settings.json 的配置字段 {key} 路径不适用于当前平台，已忽略: "
            f"{value!r}（{exc}）"
        )
        logger.warning(message)
        if warnings is not None:
            warnings.append(message)
        return None


def _validate_app_config(app_config: dict, warnings: list[str] | None = None) -> dict:
    """Discard malformed known AppConfig values while retaining future fields."""
    validated = {}
    for key, value in app_config.items():
        if not hasattr(config, key):
            validated[key] = value
            continue
        if key in _PATH_CONFIG_FIELDS:
            if key == "thumbnail_cache_dir" and value is None:
                validated[key] = None
                continue
            if not isinstance(value, str):
                message = f"settings.json 的配置字段 {key} 类型无效，已回退默认值"
                logger.warning(message)
                if warnings is not None:
                    warnings.append(message)
                continue
            checked = _validate_config_path(key, value, warnings)
            if checked is not None:
                validated[key] = checked
            continue
        default = getattr(config, key)
        if isinstance(default, bool):
            valid = isinstance(value, bool)
        elif isinstance(default, int):
            valid = isinstance(value, int) and not isinstance(value, bool)
            if key in _POSITIVE_INT_CONFIG_FIELDS:
                valid = valid and value > 0
        elif isinstance(default, str):
            valid = isinstance(value, str)
        elif isinstance(default, list):
            valid = isinstance(value, list) and all(
                isinstance(item, str) for item in value
            )
        else:
            valid = True
        if valid:
            validated[key] = value
        else:
            logger.warning(
                f"settings.json 的配置字段 {key} 类型或取值无效，已回退默认值"
            )
    return validated


def _get_settings_path() -> Path:
    """返回 settings.json 路径（固定目录，与数据库目录解耦）。

    设置必须保存在独立于数据库目录的固定位置：用户更换数据库存放点后，
    应用在下次启动时才能从原位置读到新的 db_dir 配置并生效。
    """
    return Path(config.effective_settings_dir) / "settings.json"


def _load_settings() -> dict:
    """加载并校验 settings.json；损坏文件会隔离后回退默认值。"""
    global _settings_load_issue
    _settings_load_issue = None
    path = _get_settings_path()
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            load_warnings: list[str] = []
            validated = _validate_settings(json.load(f), load_warnings)
            if load_warnings:
                _settings_warnings[:] = load_warnings
            return validated
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        _quarantine_corrupt_settings(path, str(exc))
        return {}


def _write_settings_file(path: Path, settings: dict) -> bool:
    """Atomically write an already validated settings envelope to ``path``."""
    temporary_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temporary_path = Path(f.name)
            json.dump(settings, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary_path, path)
        return True
    except (OSError, TypeError, ValueError) as exc:
        logger.warning(f"保存 settings.json 失败: {exc}")
        return False
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def _save_settings(settings: dict) -> bool:
    """原子保存 settings.json，避免进程中断留下半写入文件。"""
    try:
        return _write_settings_file(_get_settings_path(), _validate_settings(settings))
    except (TypeError, ValueError) as exc:
        logger.warning(f"保存 settings.json 失败: {exc}")
        return False


def save_app_settings_debounced(**updates) -> None:
    """Merge frequent state updates and write settings off the UI thread."""
    global _settings_debounce_timer
    with _settings_debounce_lock:
        current = _settings_pending.get(_APP_SETTINGS_KEY)
        app_config = dict(current) if isinstance(current, dict) else {}
        app_config.update(updates)
        _settings_pending[_APP_SETTINGS_KEY] = app_config
        if _settings_debounce_timer is not None:
            _settings_debounce_timer.cancel()
        _settings_debounce_timer = threading.Timer(0.35, flush_debounced_settings)
        _settings_debounce_timer.daemon = True
        _settings_debounce_timer.start()


def flush_debounced_settings() -> None:
    """Flush queued recent-path and card-state updates safely."""
    global _settings_debounce_timer
    with _settings_debounce_lock:
        updates = dict(_settings_pending)
        _settings_pending.clear()
        _settings_debounce_timer = None
    if not updates:
        return
    settings = _load_settings()
    for key, value in updates.items():
        if key == _APP_SETTINGS_KEY and isinstance(value, dict):
            current = settings.get(key)
            app_config = dict(current) if isinstance(current, dict) else {}
            app_config.update(value)
            settings[key] = app_config
        else:
            settings[key] = value
    _save_settings(settings)


def _merge_settings(current: dict, imported: dict) -> dict:
    """Deep-merge settings envelopes without discarding unknown future sections."""
    merged = dict(current)
    for key, value in imported.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _merge_settings(existing, value)
        else:
            merged[key] = value
    return merged


def export_settings(target_path: str | Path) -> bool:
    """Export the current validated settings snapshot using an atomic file replacement."""
    try:
        target = Path(target_path)
        if not target.name:
            return False
        return _write_settings_file(target, _load_settings())
    except (OSError, TypeError, ValueError) as exc:
        logger.warning(f"导出设置失败 {target_path}: {exc}")
        return False


def import_settings(source_path: str | Path, *, merge: bool = True) -> bool:
    """Validate an external JSON settings file and atomically save it locally.

    ``merge=True`` keeps local settings not mentioned by the imported file and
    recursively merges mapping sections such as ``app_config``.
    """
    imported_warnings: list[str] = []
    _settings_warnings.clear()
    try:
        source = Path(source_path)
        with open(source, encoding="utf-8") as file:
            imported = _validate_settings(json.load(file), imported_warnings)
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ) as exc:
        logger.warning(f"导入设置失败 {source_path}: {exc}")
        return False
    settings = _merge_settings(_load_settings(), imported) if merge else imported
    result = _save_settings(settings)
    _settings_warnings.clear()
    _settings_warnings.extend(imported_warnings)
    return result


def add_recent_path(path: str, category: str = "default"):
    """记录最近使用的路径。

    Args:
        path: 目录路径
        category: 路径分类（如 'import_source', 'backup_target' 等），
                  不同分类各自维护独立的最近列表
    """
    if not path:
        return
    key = f"{_RECENT_PATHS_KEY}_{category}"
    global _settings_debounce_timer
    with _settings_debounce_lock:
        if key not in _recent_paths_cache:
            settings = _load_settings()
            _recent_paths_cache[key] = list(settings.get(key, []))
        paths = _recent_paths_cache[key]
        if path in paths:
            paths.remove(path)
        paths.insert(0, path)
        _recent_paths_cache[key] = paths[:_MAX_RECENT]
        _settings_pending[key] = list(_recent_paths_cache[key])
        if _settings_debounce_timer is not None:
            _settings_debounce_timer.cancel()
        _settings_debounce_timer = threading.Timer(0.35, flush_debounced_settings)
        _settings_debounce_timer.daemon = True
        _settings_debounce_timer.start()


def get_recent_paths(category: str = "default") -> list:
    """获取最近使用的路径列表。

    Args:
        category: 路径分类

    Returns:
        最近路径字符串列表（最近使用的在最前），无记录时返回空列表
    """
    key = f"{_RECENT_PATHS_KEY}_{category}"
    with _settings_debounce_lock:
        if key not in _recent_paths_cache:
            settings = _load_settings()
            _recent_paths_cache[key] = list(settings.get(key, []))
        return list(_recent_paths_cache[key])


def clear_recent_paths(category: str = "default") -> int:
    """清空最近使用的路径记录，返回清空的条数。

    category 为 "all" 时清空全部类别的记录。
    """
    global _settings_debounce_timer
    settings = _load_settings()
    if category == "all":
        keys = {k for k in settings if k.startswith(f"{_RECENT_PATHS_KEY}_")}
        with _settings_debounce_lock:
            keys.update(_recent_paths_cache)
            count = 0
            for key in keys:
                value = _recent_paths_cache.get(key, settings.get(key, []))
                count += len(value) if isinstance(value, list) else 0
        for k in keys:
            settings.pop(k, None)
    else:
        key = f"{_RECENT_PATHS_KEY}_{category}"
        with _settings_debounce_lock:
            value = _recent_paths_cache.get(key, settings.get(key, []))
            count = len(value) if isinstance(value, list) else 0
        settings.pop(key, None)
        keys = [key]
    with _settings_debounce_lock:
        for key in keys:
            _recent_paths_cache[key] = []
            _settings_pending.pop(key, None)
        if _settings_debounce_timer is not None:
            _settings_debounce_timer.cancel()
        if _settings_pending:
            _settings_debounce_timer = threading.Timer(0.35, flush_debounced_settings)
            _settings_debounce_timer.daemon = True
            _settings_debounce_timer.start()
        else:
            _settings_debounce_timer = None
    _save_settings(settings)
    return count


def count_recent_paths() -> int:
    """统计所有类别最近路径记录的总条数。"""
    settings = _load_settings()
    with _settings_debounce_lock:
        for key, value in _recent_paths_cache.items():
            settings[key] = list(value)
        for key, value in _settings_pending.items():
            if key.startswith(f"{_RECENT_PATHS_KEY}_"):
                settings[key] = value
        return sum(
            len(value)
            for key, value in settings.items()
            if key.startswith(f"{_RECENT_PATHS_KEY}_") and isinstance(value, list)
        )


def begin_user_activity():
    """Prevent macOS App Nap while a user-started worker is active."""
    if sys.platform != "darwin":
        return None
    try:
        import subprocess

        return subprocess.Popen(
            ["caffeinate", "-i"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        logger.debug(f"无法启动 caffeinate: {exc}")
        return None


def end_user_activity(process) -> None:
    """Stop the short-lived App Nap guard associated with one worker."""
    if process is None:
        return
    try:
        process.terminate()
        process.wait(timeout=1)
    except Exception:
        try:
            process.kill()
        except OSError:
            pass


# ===== 应用配置持久化 =====


def load_app_settings() -> dict:
    """读取 settings.json 中保存的应用配置片段（不存在时返回空 dict）。"""
    settings = _load_settings()
    cfg = settings.get(_APP_SETTINGS_KEY, {})
    return cfg if isinstance(cfg, dict) else {}


def save_app_settings(**updates):
    """把一组应用配置合并写入 settings.json 的 app_config 段。

    只覆盖传入的键，不影响最近路径等其他配置。
    """
    flush_debounced_settings()
    settings = _load_settings()
    cfg = settings.get(_APP_SETTINGS_KEY, {})
    if not isinstance(cfg, dict):
        cfg = {}
    cfg.update(updates)
    settings[_APP_SETTINGS_KEY] = cfg
    _save_settings(settings)


def apply_saved_config():
    """把 settings.json 中保存的应用配置应用到全局 AppConfig。

    仅应用 AppConfig 上真实存在的字段；未知/旧字段静默忽略。
    路径类字段会把字符串值转换为 Path（thumbnail_cache_dir 默认为 None 也需转换）。
    在应用启动（创建主窗口前）调用一次。
    """
    from DITWorkstation.App import config

    _PATH_FIELDS = {"db_dir", "report_dir", "log_dir", "thumbnail_cache_dir"}
    _enum_validators = {
        "import_persistence_mode": {"fast", "standard", "strict"},
        "import_metadata_mode": {"fast", "standard", "full"},
    }
    for key, value in load_app_settings().items():
        if key in _enum_validators and value not in _enum_validators[key]:
            _settings_warnings.append(f"{key} 取值非法，已忽略: {value!r}")
            continue
        if key in _POSITIVE_INT_CONFIG_FIELDS and (
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
        ):
            _settings_warnings.append(f"{key} 必须为正整数，已忽略: {value!r}")
            continue
        if hasattr(config, key):
            if key in _PATH_FIELDS and isinstance(value, str):
                checked = _validate_config_path(key, value, _settings_warnings)
                if checked is None:
                    continue
                value = Path(checked)
            setattr(config, key, value)
    from DITWorkstation.App.feature_flags import get_usage_mode

    config.usage_mode = get_usage_mode().value
    if "rename" in config.auto_card_steps:
        config.auto_card_steps = [s for s in config.auto_card_steps if s != "rename"]
        if not config.auto_card_steps:
            config.auto_card_automation_enabled = False
    return _settings_load_issue


def _show_recent_paths_dialog(parent, title: str, recent_paths: list) -> str:
    """弹出最近路径选择对话框。

    Returns:
        选中的路径、'__browse__'（浏览新目录）或空字符串（取消）。
    """
    from PySide6.QtWidgets import (
        QDialog,
        QHBoxLayout,
        QLabel,
        QListWidget,
        QListWidgetItem,
        QPushButton,
        QVBoxLayout,
    )

    dialog = QDialog(parent)
    dialog.setWindowTitle(f"{title} - 最近使用")
    dialog.setMinimumWidth(500)
    layout = QVBoxLayout(dialog)

    layout.addWidget(QLabel("选择最近使用的目录，或点击「浏览…」选择新目录："))

    list_widget = QListWidget()
    for p in recent_paths:
        item = QListWidgetItem(p)
        item.setToolTip(p)
        list_widget.addItem(item)
    list_widget.itemDoubleClicked.connect(lambda item: dialog.done(QDialog.Accepted))
    layout.addWidget(list_widget)

    btn_row = QHBoxLayout()
    browse_btn = QPushButton("浏览…")
    browse_btn.clicked.connect(lambda: dialog.done(2))  # 自定义返回码 2 = 浏览
    btn_row.addWidget(browse_btn)
    btn_row.addStretch()

    # 如果列表非空，默认选中第一项
    if list_widget.count() > 0:
        list_widget.setCurrentRow(0)
        select_btn = QPushButton("选择")
        select_btn.clicked.connect(lambda: dialog.done(QDialog.Accepted))
        btn_row.addWidget(select_btn)

    cancel_btn = QPushButton("取消")
    cancel_btn.clicked.connect(lambda: dialog.done(QDialog.Rejected))
    btn_row.addWidget(cancel_btn)
    layout.addLayout(btn_row)

    result = dialog.exec()
    if result == QDialog.Accepted:
        item = list_widget.currentItem()
        return item.text() if item else ""
    elif result == 2:
        return "__browse__"
    else:
        return ""


def pick_directory(
    parent=None,
    title: str = "选择目录",
    start_path: str = "",
    category: str = "default",
) -> str:
    """统一的目录选择对话框，支持最近使用记录与轻量目录浏览。

    默认使用只枚举子目录并限制数量的轻量选择器，避免 TB 级/数十万文件目录
    在大目录 QFileDialog 中卡顿；设置环境变量 ``DIT_NATIVE_DIR_DIALOG=1``
    可显式降级回 QFileDialog（Windows 冻结态使用非原生对话框规避 COM 问题）。

    Args:
        parent: 父窗口
        title: 对话框标题
        start_path: 起始路径
        category: 路径分类（如 'import_source', 'backup_target', 'raw_jpg' 等），
                  不同分类各自维护独立的最近使用列表

    Returns: 选中的目录路径，未选择或取消返回空字符串。
    """
    from DITWorkstation.App import documents_dir

    if not start_path:
        start_path = str(documents_dir())
    recent = get_recent_paths(category)
    # 最近路径只作为起始位置，避免每次打开目录选择前再弹一个模态窗口。
    if recent:
        start_path = recent[0]

    import sys

    path = ""
    if os.environ.get("DIT_NATIVE_DIR_DIALOG") != "1":
        try:
            from PySide6.QtWidgets import QApplication

            if QApplication.instance() is not None:
                from DITWorkstation.Views.Widgets.lightweight_dir_dialog import (
                    LightweightDirectoryDialog,
                )

                path = LightweightDirectoryDialog.get_directory(
                    parent, title, start_path
                )
        except Exception as exc:
            logger.debug(f"轻量目录选择器不可用，降级 QFileDialog: {exc}")
            path = ""
    if not path and os.environ.get("DIT_NATIVE_DIR_DIALOG") == "1":
        from PySide6.QtWidgets import QFileDialog

        if getattr(sys, "frozen", False) and sys.platform == "win32":
            path = QFileDialog.getExistingDirectory(
                parent,
                title,
                start_path,
                options=(
                    QFileDialog.Option.DontUseNativeDialog
                    | QFileDialog.Option.DontUseCustomDirectoryIcons
                ),
            )
        else:
            path = QFileDialog.getExistingDirectory(parent, title, start_path)
    path = path or ""
    if path:
        add_recent_path(path, category)
    return path


def pick_save_file(
    parent=None,
    title: str = "保存文件",
    start_path: str = "",
    filter_str: str = "",
    default_suffix: str = "",
) -> str:
    """统一的保存文件对话框（打包后兼容，对应 pick_directory）。

    Windows 打包后原生 QFileDialog.getSaveFileName 同样可能返回空字符串
    （与 pick_directory 同因 COM/manifest）。frozen 环境下直接使用非原生对话框。

    Args:
        default_suffix: 若用户未输入扩展名，自动附加（如 "pdf"）

    Returns: 选中的文件完整路径，未选择或取消返回空字符串。
    """
    import sys

    from PySide6.QtWidgets import QFileDialog

    from DITWorkstation.App import documents_dir

    if not start_path:
        start_path = str(documents_dir())
    elif Path(start_path).parent == Path("."):
        # 仅传文件名时默认保存到用户「文档」目录
        start_path = str(documents_dir() / start_path)
    options = (
        QFileDialog.Option.DontUseNativeDialog
        if getattr(sys, "frozen", False)
        else QFileDialog.Option(0)
    )
    path, _ = QFileDialog.getSaveFileName(
        parent, title, start_path, filter_str, "", options
    )
    if not path:
        return ""
    if default_suffix and not Path(path).suffix:
        path = str(Path(path).with_suffix(f".{default_suffix.lstrip('.')}"))
    return path


def pick_open_file(
    parent=None,
    title: str = "选择文件",
    start_path: str = "",
    filter_str: str = "",
) -> str:
    """统一的打开文件对话框（打包后兼容，对应 pick_directory/pick_save_file）。

    frozen 环境下使用非原生对话框，避免 Windows 打包后 COM/manifest
    问题导致返回空字符串。

    Returns: 选中的文件完整路径，未选择或取消返回空字符串。
    """
    import sys

    from PySide6.QtWidgets import QFileDialog

    from DITWorkstation.App import documents_dir

    if not start_path:
        start_path = str(documents_dir())
    options = (
        QFileDialog.Option.DontUseNativeDialog
        if getattr(sys, "frozen", False)
        else QFileDialog.Option(0)
    )
    path, _ = QFileDialog.getOpenFileName(
        parent, title, start_path, filter_str, "", options
    )
    return path or ""


def _windows_select_in_explorer(path: str) -> bool:
    """调用 SHOpenFolderAndSelectItems 在资源管理器中打开并选中目标。"""
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        pidl = ctypes.c_void_p()
        sfgao = wintypes.ULONG()
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        parse_display_name = shell32.SHParseDisplayName
        try:
            parse_display_name.argtypes = [
                wintypes.LPCWSTR,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                wintypes.ULONG,
                ctypes.POINTER(wintypes.ULONG),
            ]
            parse_display_name.restype = ctypes.c_long
        except (AttributeError, TypeError):
            pass
        hr = parse_display_name(path, None, ctypes.byref(pidl), 0, ctypes.byref(sfgao))
        if hr != 0 or not pidl.value:
            return False
        try:
            open_and_select = shell32.SHOpenFolderAndSelectItems
            try:
                open_and_select.argtypes = [
                    ctypes.c_void_p,
                    wintypes.UINT,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                ]
                open_and_select.restype = ctypes.c_long
            except (AttributeError, TypeError):
                pass
            hr = open_and_select(pidl, 0, None, 0)
            return hr == 0
        finally:
            ole32.CoTaskMemFree(pidl)
    except Exception:
        return False


FILE_MANAGER_LARGE_DIR_THRESHOLD = 50_000


def _directory_entry_count_exceeds(directory: Path, limit: int) -> bool:
    """迭代统计目录条目数，超过阈值立即返回，避免大目录长时间阻塞。"""
    try:
        count = 0
        with os.scandir(directory) as entries:
            for _entry in entries:
                count += 1
                if count > limit:
                    return True
    except OSError:
        return False
    return False


def open_in_file_manager(path: str) -> bool:
    """跨平台在系统文件管理器中打开路径（目录或文件所在目录）。

    - 目录：直接打开
    - 文件：macOS 使用 ``open -R`` 高亮文件；Windows 优先 Shell API 选中
    - 超大目录（> 阈值）：跳过精确选中，只打开所在目录，避免 Explorer/Finder
      卡死或弹出大目录警告
    - 失败返回 False，调用方自行弹错
    """
    import subprocess
    import sys
    from pathlib import Path as _Path

    try:
        target = _Path(path)
        is_file = target.is_file()
        dir_path = str(target.parent) if is_file else str(target)
        large_dir = is_file and _directory_entry_count_exceeds(
            target.parent, FILE_MANAGER_LARGE_DIR_THRESHOLD
        )
        if large_dir:
            logger.info(f"目录条目过多，仅打开所在目录而非精确选中: {dir_path}")
        if sys.platform == "darwin":
            if is_file and not large_dir:
                subprocess.Popen(["open", "-R", str(target)])
            else:
                subprocess.Popen(["open", dir_path])
        elif sys.platform == "win32":
            # 优先使用 Shell API 选中文件（支持特殊字符/长路径），失败回退 explorer。
            # explorer 使用自有命令行解析，含空格路径必须传原始命令字符串，
            # 不能用 list2cmdline 二次转义引号。
            opened = False
            if is_file and not large_dir:
                opened = _windows_select_in_explorer(str(target))
            if not opened:
                if is_file and not large_dir:
                    subprocess.Popen(f'explorer /select,"{target}"')
                else:
                    subprocess.Popen(["explorer", dir_path])
        else:
            subprocess.Popen(["xdg-open", dir_path])
        return True
    except (OSError, ValueError):
        logger.exception("打开文件管理器失败")
        return False


def find_overwrite_conflicts(
    source_files: list,
    target_dirs: list,
    name_getter=None,
) -> dict:
    """扫描目标目录中与源文件同名的文件，返回冲突清单。

    用于备份/导入/提取等写操作启动前判断是否会覆盖已有文件。
    文件名比较不区分大小写（Windows/APFS 默认文件系统不区分大小写，
    避免 IMG_001.CR2 源文件与 IMG_001.cr2 目标文件被误判为不冲突）。

    Args:
        source_files: 源文件对象列表（字符串路径或对象）
        target_dirs: 目标目录字符串列表
        name_getter: 可选函数，从源文件对象中提取文件名；默认按 str 取 basename

    Returns:
        {目标目录路径: [冲突文件名列表]} 仅包含有冲突的目标目录
    """
    from pathlib import Path as _Path

    conflicts: dict = {}
    for target_dir in target_dirs:
        if not target_dir:
            continue
        target_path = _Path(target_dir)
        if not target_path.is_dir():
            continue
        existing = {
            normalize_name_key(p.name) for p in target_path.iterdir() if p.is_file()
        }
        if not existing:
            continue
        clashes = []
        for src in source_files:
            if name_getter is not None:
                name = name_getter(src)
            else:
                name = _Path(str(src)).name
            if normalize_name_key(name) in existing:
                clashes.append(name)
        if clashes:
            conflicts[target_dir] = clashes
    return conflicts


class Logger:
    """简易日志记录器"""

    def __init__(self, name: str = "DITWorkstation", log_level: str = "INFO"):
        self.logger = logging.getLogger(name)
        self.logger.setLevel(getattr(logging, log_level.upper()))

        if not self.logger.handlers:
            formatter = logging.Formatter(
                "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
            )
            if sys.stderr is not None:
                console_handler = logging.StreamHandler()
                console_handler.setFormatter(formatter)
                self.logger.addHandler(console_handler)

            self.set_log_dir(config.log_dir)

    def set_log_dir(self, log_dir):
        """重设日志文件目录：移除旧文件句柄，在新目录创建轮转日志文件。

        供「设置 → 修改日志存储位置」在运行期即时生效使用。
        """
        log_dir = Path(log_dir)
        # 移除旧的文件句柄（保留控制台句柄）
        self.close_file_handler()
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            apply_macos_storage_exclusions(
                log_dir, exclude_backup=True, prevent_spotlight=True
            )
            file_handler = RotatingFileHandler(
                log_dir / "dit_workstation.log",
                maxBytes=5 * 1024 * 1024,  # 单文件上限 5MB
                backupCount=10,  # 保留最近 10 个轮转文件，避免日志无限膨胀
                encoding="utf-8",
            )
            file_handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
                )
            )
            self.logger.addHandler(file_handler)
        except (PermissionError, OSError) as e:
            self.logger.warning(f"无法创建日志文件（仅控制台输出）: {e}")

    def close_file_handler(self):
        """关闭文件句柄（保留控制台句柄）。

        Windows 下被句柄占用的文件无法删除（WinError 32），
        删除日志文件前需先关闭句柄。
        """
        for handler in list(self.logger.handlers):
            if isinstance(handler, RotatingFileHandler):
                try:
                    handler.close()
                except Exception as exc:
                    logger.debug(f"关闭日志处理器失败: {exc}")
                self.logger.removeHandler(handler)

    def info(self, message: str):
        self.logger.info(message)

    def warning(self, message: str):
        self.logger.warning(message)

    def error(self, message: str, exc_info: bool = False):
        self.logger.error(message, exc_info=exc_info)

    def debug(self, message: str):
        self.logger.debug(message)


logger = Logger()


def log_files_summary() -> tuple:
    """返回日志目录下日志文件的数量与总字节数（含轮转文件）。"""
    log_dir = Path(config.log_dir)
    if not log_dir.is_dir():
        return 0, 0
    count = 0
    size = 0
    try:
        for p in log_dir.glob("dit_workstation.log*"):
            count += 1
            try:
                size += p.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return count, size


def delete_log_files() -> int:
    """删除日志目录下的日志文件（含轮转文件），返回删除的文件数。

    先关闭文件句柄再删除（Windows 下被占用的文件无法删除），
    删除后重新打开文件句柄，让后续日志写入全新文件。
    """
    log_dir = Path(config.log_dir)
    if not log_dir.is_dir():
        return 0
    # 先关闭旧句柄，避免 Windows 上删除被进程占用的日志文件失败
    logger.close_file_handler()
    removed = 0
    for p in log_dir.glob("dit_workstation.log*"):
        try:
            p.unlink()
            removed += 1
        except OSError as e:
            logger.warning(f"删除日志文件失败 {p}: {e}")
    if removed:
        logger.info(f"已删除 {removed} 个日志文件")
    # 重新打开文件句柄，创建全新的日志文件
    logger.set_log_dir(log_dir)
    return removed


# ===== 共享数据库服务单例 =====
_shared_db_service = None
_singleton_lock = threading.Lock()


def get_db_service():
    """
    返回全局共享的 DatabaseService 单例。

    各视图共用同一实例，避免启动时重复执行 _init_db / _migrate_db，
    也避免多实例并发写时无谓的锁竞争。

    线程安全：使用 _singleton_lock 保护 check-then-set，避免主线程与 worker
    线程同时首次调用时各自创建实例导致单例失效。
    """
    global _shared_db_service
    if _shared_db_service is None:
        with _singleton_lock:
            # double-check：拿到锁后再次确认，避免等待期间已被其他线程初始化
            if _shared_db_service is None:
                from DITWorkstation.Services.database_service import DatabaseService

                _shared_db_service = DatabaseService()
    return _shared_db_service


# ===== 共享校验和服务单例 =====
# ChecksumService 内部维护文件级缓存（path+size+algo -> hash），
# 多个 Service 实例各自缓存会导致重复计算和内存浪费。
_shared_checksum_service = None
_shared_metadata_service = None
_shared_thumbnail_service = None
_shared_report_service = None
_shared_asset_relink_service = None


def get_checksum_service():
    """返回全局共享的 ChecksumService 单例。

    让 MediaImportService / BackupService / RawExtractionService 复用同一缓存，
    避免导入时已算过的 hash 在备份时再算一次。

    线程安全：同 get_db_service，使用 double-checked locking。
    """
    global _shared_checksum_service
    if _shared_checksum_service is None:
        # get_db_service() 也使用 _singleton_lock，必须在取得本锁前完成，
        # 否则首次初始化校验和服务时会发生非可重入锁死锁。
        db_service = get_db_service()
        with _singleton_lock:
            if _shared_checksum_service is None:
                from DITWorkstation.Services.checksum_service import ChecksumService

                _shared_checksum_service = ChecksumService(db_service=db_service)
    return _shared_checksum_service


def get_metadata_service():
    """返回共享的无状态元数据服务实例。"""
    global _shared_metadata_service
    if _shared_metadata_service is None:
        with _singleton_lock:
            if _shared_metadata_service is None:
                from DITWorkstation.Services.metadata_service import MetadataService

                _shared_metadata_service = MetadataService()
    return _shared_metadata_service


def get_thumbnail_service():
    """返回共享的缩略图服务实例。

    该服务管理全局 QThreadPool；统一实例也统一缓存目录和完成信号来源。
    调用方应在 Qt 应用线程中首次调用。
    """
    global _shared_thumbnail_service
    expected_cache_dir = config.effective_thumbnail_dir
    with _singleton_lock:
        if _shared_thumbnail_service is None:
            from DITWorkstation.Services.thumbnail_service import ThumbnailService

            _shared_thumbnail_service = ThumbnailService()
        if _shared_thumbnail_service.cache_dir != expected_cache_dir:
            _shared_thumbnail_service.set_cache_dir(expected_cache_dir)
    return _shared_thumbnail_service


def get_report_service():
    """返回共享的报告服务实例，复用字体注册状态。"""
    global _shared_report_service
    if _shared_report_service is None:
        with _singleton_lock:
            if _shared_report_service is None:
                from DITWorkstation.Services.report_service import ReportService

                _shared_report_service = ReportService()
    return _shared_report_service


def get_asset_relink_service(db_service=None, checksum_service=None):
    """返回素材重新链接服务；显式注入时创建隔离实例供测试使用。"""
    global _shared_asset_relink_service
    if db_service is not None or checksum_service is not None:
        from DITWorkstation.Services.asset_relink_service import AssetRelinkService

        return AssetRelinkService(
            db_service or get_db_service(),
            checksum_service or get_checksum_service(),
        )
    if _shared_asset_relink_service is None:
        with _singleton_lock:
            if _shared_asset_relink_service is None:
                from DITWorkstation.Services.asset_relink_service import (
                    AssetRelinkService,
                )

                _shared_asset_relink_service = AssetRelinkService(
                    get_db_service(), get_checksum_service()
                )
    return _shared_asset_relink_service


def reset_singletons():
    """重置全局服务单例。

    供单元测试在 setup/teardown 中调用，确保每个测试使用独立的 DB 实例，
    避免跨测试数据污染。生产代码不应调用此函数。
    """
    global _shared_db_service, _shared_checksum_service, _shared_metadata_service
    global \
        _shared_thumbnail_service, \
        _shared_report_service, \
        _shared_asset_relink_service
    with _singleton_lock:
        # 先停止仍可能持有数据库/服务引用的后台资源，再关闭数据库连接。
        for service in (
            _shared_thumbnail_service,
            _shared_asset_relink_service,
            _shared_report_service,
            _shared_metadata_service,
            _shared_checksum_service,
        ):
            close = getattr(service, "close", None) if service is not None else None
            if close is not None:
                try:
                    close()
                except Exception as exc:
                    logger.debug(f"关闭共享服务失败: {exc}")
        if _shared_db_service is not None:
            try:
                _shared_db_service.close_all()
            except Exception as exc:
                logger.debug(f"关闭数据库服务失败: {exc}")
        _shared_db_service = None
        _shared_checksum_service = None
        _shared_metadata_service = None
        _shared_thumbnail_service = None
        _shared_report_service = None
        _shared_asset_relink_service = None


# ===== Qt 槽函数异常安全装饰器 =====

# 异常类型 → 友好文案映射。命中后向用户展示口语化提示，而非裸 Python 异常。
# 未命中的异常走通用文案，但仍保留"复制错误信息"按钮以便排查。
_FRIENDLY_ERROR_MAP = {
    PermissionError: (
        "没有权限访问目标路径或文件。请检查：\n"
        "  · 路径是否被其他程序占用\n"
        "  · 是否需要管理员权限\n"
        "  · macOS 下是否在「系统设置 → 隐私与安全性 → 文件与文件夹」中授权"
    ),
    FileNotFoundError: "找不到文件或目录，可能已被移动或删除。请返回上一步重新选择。",
    FileExistsError: "目标已存在同名文件，请重命名或更换目标路径后重试。",
    IsADirectoryError: "期望文件路径但收到目录路径，请检查输入。",
    NotADirectoryError: "期望目录路径但收到文件路径，请检查输入。",
    TimeoutError: "操作超时，可能因磁盘响应过慢或网络驱动器中断。请稍后重试。",
    OSError: "系统 IO 错误，可能是磁盘空间不足或路径过长。请检查磁盘状态后重试。",
    ValueError: "输入值不合法，请检查表单内容（如命名规则、场景/镜头/镜次格式）。",
    KeyError: "缺少必要的数据字段，可能因数据库记录不完整。建议重建项目或联系开发者。",
    IndexError: "列表索引越界，可能因数据被并发修改。请刷新视图后重试。",
}


def _is_permission_error(exc: BaseException, message: str = "") -> bool:
    if isinstance(exc, PermissionError):
        return True
    errno = getattr(exc, "errno", None)
    if errno in (1, 13):
        return True
    text = message or str(exc)
    return any(
        token in text
        for token in (
            "Operation not permitted",
            "Permission denied",
            "Errno 1]",
            "Errno 13]",
            "权限",
        )
    )


def format_exception_message(exc: BaseException) -> str:
    """把异常转为可展示文本；macOS TCC 权限错误附加授权指引。"""
    message = str(exc) or type(exc).__name__
    if platform.system() == "Darwin" and _is_permission_error(exc, message):
        hint = (
            "macOS 权限提示：请在「系统设置 → 隐私与安全性 → 文件与文件夹 / "
            "完全磁盘访问权限」中允许本应用访问该位置后重试。"
        )
        if hint not in message:
            message = f"{message}\n{hint}"
    return message


def _friendly_message(e: Exception, error_title: str) -> str:
    """根据异常类型返回友好文案，未命中则返回通用文案。"""
    for exc_type, msg in _FRIENDLY_ERROR_MAP.items():
        if isinstance(e, exc_type):
            if exc_type is PermissionError and platform.system() == "Darwin":
                msg += (
                    "\n  · macOS TCC：在「系统设置 → 隐私与安全性 → "
                    "文件与文件夹 / 完全磁盘访问权限」中授权后重试"
                )
            return f"{msg}\n\n（技术细节：{type(e).__name__}: {e}）"
    # 通用兜底
    return f"{error_title}。\n\n详细信息：\n{type(e).__name__}: {e}"


def safe_slot(error_title: str = "操作失败"):
    """
    装饰 Qt 槽函数：捕获异常并弹出友好的 QMessageBox 提示，避免槽函数崩溃。

    改进点：
    - 异常类型 → 口语化文案映射（PermissionError/FileNotFoundError 等）
    - 未命中映射时仍保留技术细节，便于排查
    - 提供"复制错误信息"按钮，方便用户反馈

    用法：
        @safe_slot("删除项目失败")
        def _delete_project(self):
            ...
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            try:
                return func(self, *args, **kwargs)
            except Exception as e:
                logger.exception(error_title)
                try:
                    from PySide6.QtWidgets import QApplication, QMessageBox

                    msg = _friendly_message(e, error_title)
                    box = QMessageBox(self)
                    box.setIcon(QMessageBox.Critical)
                    box.setWindowTitle(error_title)
                    box.setText(msg)
                    copy_btn = box.addButton("复制错误信息", QMessageBox.ActionRole)
                    box.addButton(QMessageBox.Ok)
                    box.exec()
                    if box.clickedButton() is copy_btn:
                        clipboard = QApplication.clipboard()
                        if clipboard is not None:
                            clipboard.setText(
                                f"{error_title}\n{type(e).__name__}: {e}\n\n"
                                f"Traceback:\n{traceback.format_exc()}"
                            )
                except Exception as dialog_error:
                    logger.debug(f"错误对话框/剪贴板操作失败: {dialog_error}")

        return wrapper

    return decorator
