"""存储卡 / 可移动卷自动识别

通过轮询系统挂载点（macOS /Volumes、Windows 盘符、Linux /media 等）检测
新插入的存储卡，识别为媒体卡后发出 volume_mounted 信号，供主窗口自动跳转
到导入视图并预填源目录。
"""

import os
import platform
import string
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from DITWorkstation.Utils import logger
from DITWorkstation.Utils.common import is_network_or_synced_path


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

            mask = ctypes.windll.kernel32.GetLogicalDrives()
            get_type = ctypes.windll.kernel32.GetDriveTypeW
            for index, letter in enumerate(string.ascii_uppercase):
                if not mask & (1 << index):
                    continue
                drive = f"{letter}:\\"
                # 只自动检测可移动设备，避免固定硬盘被当成素材卡。
                if get_type(drive) == 2:
                    roots.append(drive)
        except (AttributeError, OSError) as exc:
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
                if entry.name.upper() in ("DCIM", "AVCHD", "PRIVATE", "M4ROOT") and entry.is_dir(follow_symlinks=False):
                    return True
                if entry.is_file(follow_symlinks=False) and Path(entry.name).suffix.lower() in {
                    ".jpg", ".jpeg", ".png", ".mp4", ".mov", ".mxf", ".cr2", ".cr3", ".arw", ".nef"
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

    def start(self):
        """启动监听。启动时已存在的卷不触发挂载事件（避免启动即跳转）。"""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        self._thread = None

    def _poll_loop(self):
        try:
            self._known = set(list_volume_roots())
        except OSError:
            self._known = set()
        while not self._stop_event.wait(self._interval_ms / 1000):
            self._poll()

    def _poll(self):
        try:
            current = set(list_volume_roots())
        except OSError as exc:
            logger.warning(f"枚举挂载卷失败，保留上次状态: {exc}")
            return
        if not current and self._known:
            # 保守处理空枚举瞬态，避免导致所有挂载设备重复触发。
            logger.warning("挂载卷列表暂时为空，保留上次已知状态")
            return
        for path in sorted(current - self._known):
            if looks_like_card(path):
                logger.info(f"检测到存储卡: {path}")
                self.volume_mounted.emit(path)
        for path in sorted(self._known - current):
            self.volume_unmounted.emit(path)
        self._known = current
