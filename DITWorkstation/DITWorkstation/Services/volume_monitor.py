"""存储卡 / 可移动卷自动识别

通过轮询系统挂载点（macOS /Volumes、Windows 盘符、Linux /media 等）检测
新插入的存储卡，识别为媒体卡后发出 volume_mounted 信号，供主窗口自动跳转
到导入视图并预填源目录。
"""

import os
import platform
import plistlib
import string
import subprocess
import threading
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QFileSystemWatcher, QObject, QTimer, Signal

from DITWorkstation.Utils import logger
from DITWorkstation.Utils.common import is_network_or_synced_path

CAMERA_MARKER_DIRS = ("DCIM", "AVCHD", "PRIVATE", "M4ROOT")


def has_camera_markers(path: str) -> bool:
    """检查卷顶层是否存在相机/摄像机目录结构。"""
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.upper() in CAMERA_MARKER_DIRS and entry.is_dir(
                    follow_symlinks=False
                ):
                    return True
    except OSError:
        return False
    return False


def is_removable_volume(path: str) -> bool | None:
    """macOS：查询 DiskArbitration 属性判断卷是否为可移动/外置设备。

    返回 True/False；非 macOS、非 /Volumes 路径或查询失败返回 None（未知）。
    使用 diskutil 在后台线程查询，避免轮询/事件线程阻塞。
    """
    if platform.system() != "Darwin":
        return None
    try:
        if Path(path).parent != Path("/Volumes"):
            return None
        result = subprocess.run(
            ["diskutil", "info", "-plist", path],
            capture_output=True,
            timeout=2,
            check=False,
        )
        if result.returncode != 0 or not result.stdout:
            return None
        info = plistlib.loads(result.stdout)
        value = info.get("RemovableMediaOrExternalDevice")
        if isinstance(value, bool):
            return value
    except (OSError, plistlib.InvalidFileException, subprocess.SubprocessError):
        return None
    return None


def list_volume_roots() -> list:
    """返回当前系统挂载根目录的候选路径列表（含已存在的卷）。"""
    system = platform.system()
    if system == "Darwin":
        vol = Path("/Volumes")
        try:
            if vol.is_dir():
                roots = []
                for path in vol.iterdir():
                    if path.name.startswith(".") or not path.is_dir():
                        continue
                    try:
                        volume_flags = os.statvfs(path).f_flag
                        if volume_flags & getattr(os, "ST_RDONLY", 1):
                            continue
                    except OSError:
                        continue
                    network, _reason = is_network_or_synced_path(path)
                    if not network:
                        roots.append(str(path))
                return roots
        except OSError as exc:
            logger.warning(f"枚举 macOS 挂载卷失败: {exc}")
        return []
    if system == "Windows":
        roots = []
        try:
            import ctypes
            from ctypes import wintypes

            windll = getattr(ctypes, "windll", None)
            if windll is None:
                return []
            kernel32 = windll.kernel32
            get_logical_drives = kernel32.GetLogicalDrives
            get_logical_drives.restype = wintypes.DWORD
            mask = int(get_logical_drives())
            get_type = kernel32.GetDriveTypeW
            get_type.argtypes = [wintypes.LPCWSTR]
            get_type.restype = wintypes.UINT
            for index, letter in enumerate(string.ascii_uppercase):
                if not mask & (1 << index):
                    continue
                drive = f"{letter}:\\"
                # 只自动检测可移动设备（DRIVE_REMOVABLE=2），
                # 避免固定硬盘被当成素材卡。
                if get_type(drive) == 2:
                    roots.append(drive)
        except (AttributeError, ImportError, OSError) as exc:
            logger.warning(f"枚举 Windows 驱动器失败: {exc}")
        return roots
    # Linux / 其他类 Unix
    roots = []
    for base in ("/media", "/mnt", "/run/media"):
        b = Path(base)
        if b.is_dir():
            roots.extend(str(p) for p in b.iterdir() if p.is_dir())
    return roots


def looks_like_card(path: str) -> bool:
    """判断路径是否像存储卡：顶层含 DCIM 目录，或至少 3 个媒体文件。

    只扫描顶层（不递归），避免大容量卡/大量小文件时轮询阻塞。
    """
    try:
        root = Path(path)
        media_count = 0
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.name.upper() in (
                    "DCIM",
                    "AVCHD",
                    "PRIVATE",
                    "M4ROOT",
                ) and entry.is_dir(follow_symlinks=False):
                    return True
                if entry.is_file(follow_symlinks=False) and Path(
                    entry.name
                ).suffix.lower() in {
                    ".jpg",
                    ".jpeg",
                    ".png",
                    ".mp4",
                    ".mov",
                    ".mxf",
                    ".cr2",
                    ".cr3",
                    ".arw",
                    ".nef",
                }:
                    media_count += 1
                    if media_count >= 3:
                        return True
        return False
    except (OSError, PermissionError):
        return False


class VolumeMonitor(QObject):
    """在后台轮询挂载卷，避免访问休眠设备时阻塞界面。"""

    volume_mounted = Signal(str)
    volume_unmounted = Signal(str)

    def __init__(self, parent=None, interval_ms: int = 3000):
        super().__init__(parent)
        self._interval_ms = interval_ms
        self._known = set()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._poll_lock = threading.Lock()
        self._watcher: QFileSystemWatcher | None = None
        self._debounce_timer: QTimer | None = None
        self._debounce_ms = 500
        self._pending_event_poll = False

    def start(self):
        """启动监听。启动时已存在的卷不触发挂载事件（避免启动即跳转）。

        macOS 额外监听 /Volumes 目录变更事件并防抖，事件触发后台立即补扫；
        同时保留低频轮询兜底（休眠唤醒/事件丢失）。
        """
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        if (
            platform.system() == "Darwin"
            and Path("/Volumes").is_dir()
            and QCoreApplication.instance() is not None
        ):
            try:
                if self._watcher is None:
                    self._watcher = QFileSystemWatcher(self)
                    self._watcher.directoryChanged.connect(self._on_volumes_changed)
                if "/Volumes" not in self._watcher.directories():
                    self._watcher.addPath("/Volumes")
                if self._debounce_timer is None:
                    self._debounce_timer = QTimer(self)
                    self._debounce_timer.setSingleShot(True)
                    self._debounce_timer.setInterval(self._debounce_ms)
                    self._debounce_timer.timeout.connect(self._trigger_background_poll)
            except (RuntimeError, OSError) as exc:
                logger.debug(f"初始化 /Volumes 文件系统监听失败，退回轮询: {exc}")
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._watcher is not None:
            try:
                self._watcher.removePaths(self._watcher.directories())
            except (RuntimeError, OSError):
                pass
            self._watcher = None
        if self._debounce_timer is not None:
            self._debounce_timer.stop()
            self._debounce_timer = None
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        self._thread = None

    def _on_volumes_changed(self, _path: str = ""):
        """文件系统事件防抖：短时间多次挂载/卸载事件合并为一次后台扫描。"""
        if self._debounce_timer is not None:
            self._debounce_timer.start()
        else:
            self._trigger_background_poll()

    def _trigger_background_poll(self):
        with self._poll_lock:
            if self._pending_event_poll:
                return
            self._pending_event_poll = True

        def runner() -> None:
            try:
                self._poll()
            finally:
                with self._poll_lock:
                    self._pending_event_poll = False

        threading.Thread(
            target=runner, name="dit-volume-event-poll", daemon=True
        ).start()

    def _poll_loop(self):
        try:
            self._known = set(list_volume_roots())
        except OSError:
            self._known = set()
        while not self._stop_event.wait(self._interval_ms / 1000):
            self._poll()

    def _poll(self):
        with self._poll_lock:
            try:
                current = set(list_volume_roots())
            except OSError as exc:
                logger.warning(f"枚举挂载卷失败，保留上次状态: {exc}")
                return
            if not current and self._known:
                # 保守处理空枚举瞬态，避免导致所有挂载设备重复触发。
                logger.warning("挂载卷列表暂时为空，保留上次已知状态")
                return
            new_paths = sorted(current - self._known)
            removed_paths = sorted(self._known - current)
            self._known = current
        for path in new_paths:
            if not looks_like_card(path):
                continue
            if platform.system() == "Darwin" and not has_camera_markers(path):
                removable = is_removable_volume(path)
                if removable is False:
                    # 大容量外置固定硬盘默认不自动全盘扫描
                    logger.info(f"跳过非可移动外置卷自动识别: {path}")
                    continue
            logger.info(f"检测到存储卡: {path}")
            self.volume_mounted.emit(path)
        for path in removed_paths:
            self.volume_unmounted.emit(path)
