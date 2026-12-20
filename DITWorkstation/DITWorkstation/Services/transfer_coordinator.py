"""Cross-job device quotas for media reads, writes, and verification."""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path


class DeviceQuotaManager:
    """Serialize I/O per detected filesystem device across all service instances."""

    def __init__(self, default_limit: int = 1):
        if default_limit < 1:
            raise ValueError("设备并发上限必须大于零")
        self.default_limit = default_limit
        self._lock = threading.Lock()
        self._semaphores: dict[tuple[str, int | str], threading.BoundedSemaphore] = {}
        self._limits: dict[tuple[str, int | str], int] = {}
        self._wait_lock = threading.Lock()
        self._last_wait_seconds = 0.0
        self._queue_waiting = 0
        self._queue_active = 0
        self._max_queue_depth = 0
        self._device_cache_lock = threading.Lock()
        self._device_cache: dict[
            tuple[str, str], tuple[tuple[str, int | str], float]
        ] = {}
        self._device_cache_ttl = 30.0

    def clear_device_cache(self) -> None:
        """清除设备归组缓存（卷挂载/卸载或测试切换设备时调用）。"""
        with self._device_cache_lock:
            self._device_cache.clear()

    @staticmethod
    def _darwin_disk_key(candidate: Path) -> tuple[str, int | str] | None:
        """macOS 按物理磁盘 / APFS 容器归组。

        APFS 同一容器下多个卷（disk3s1、disk3s5）共享底层设备并发，
        若只按 st_dev 归组会误判为不同设备。解析 statfs 的挂载设备名，
        将 ``diskNsM`` 归一为 ``diskN``；网络卷按挂载来源归组。
        """
        if sys.platform != "darwin":
            return None
        try:
            mounted = ""
            # 优先 statvfs（可被测试/平台适配覆盖）；真实 macOS Python
            # 的 statvfs 不暴露 f_mntfromname，此时回退 libSystem.statfs。
            try:
                statvfs = os.statvfs(candidate)
                raw_mounted = getattr(statvfs, "f_mntfromname", b"")
                if isinstance(raw_mounted, bytes):
                    mounted = raw_mounted.decode("utf-8", errors="ignore")
                else:
                    mounted = str(raw_mounted or "")
            except OSError:
                mounted = ""
            if not mounted:
                from DITWorkstation.Utils.common import get_mount_source

                mounted = get_mount_source(candidate)
            if mounted.startswith("//"):
                return ("network", mounted.casefold())
            match = re.match(r"^/?dev/disk(\d+)", mounted)
            if match:
                return ("apfs-container", f"disk{match.group(1)}")
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def _windows_device_key(candidate: Path) -> tuple[str, int | str] | None:
        """Windows 卷归组：优先物理磁盘号，其次卷序列号。

        - 可移动/固定本地卷：``IOCTL_STORAGE_GET_DEVICE_NUMBER`` 获取
          物理磁盘号，使同一物理盘上的多个分区共享同一配额，避免多分区
          并发互相抢占 I/O。
        - 网络映射盘/UNC：按卷根或 ``\\\\server\\share`` 归组，避免所有
          网络卷因序列号为 0 被错误串行化。
        - 失败回退卷序列号，再失败使用 st_dev/path。
        """
        if os.name != "nt":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            windll = getattr(ctypes, "windll", None)
            if windll is None:
                return None
            kernel32 = windll.kernel32

            text = str(candidate)
            volume_root = ctypes.create_unicode_buffer(32768)
            get_volume_path = kernel32.GetVolumePathNameW
            get_volume_path.argtypes = [
                wintypes.LPCWSTR,
                wintypes.LPWSTR,
                wintypes.DWORD,
            ]
            get_volume_path.restype = wintypes.BOOL
            has_volume = bool(get_volume_path(text, volume_root, len(volume_root)))
            root = volume_root.value if has_volume else ""
            if not root and text.startswith("\\\\"):
                parts = [part for part in text[2:].split("\\") if part]
                if len(parts) >= 2:
                    return (
                        "network",
                        f"\\\\{parts[0].casefold()}\\{parts[1].casefold()}",
                    )
            if not root:
                return None

            get_drive_type = kernel32.GetDriveTypeW
            get_drive_type.argtypes = [wintypes.LPCWSTR]
            get_drive_type.restype = wintypes.UINT
            if get_drive_type(root) == 4:  # DRIVE_REMOTE
                return ("network", os.path.normcase(root))

            drive = root.rstrip("\\/")
            if len(drive) >= 2 and drive[1] == ":":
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
                handle = create_file(
                    f"\\\\.\\{drive}",
                    0,  # 仅查询设备信息
                    3,  # FILE_SHARE_READ | FILE_SHARE_WRITE
                    None,
                    3,  # OPEN_EXISTING
                    0x80,  # FILE_ATTRIBUTE_NORMAL
                    None,
                )
                invalid_handle = wintypes.HANDLE(-1).value
                if handle and handle != invalid_handle:
                    try:

                        class _StorageDeviceNumber(ctypes.Structure):
                            _fields_ = [
                                ("DeviceType", wintypes.DWORD),
                                ("DeviceNumber", wintypes.DWORD),
                                ("PartitionNumber", wintypes.DWORD),
                            ]

                        number = _StorageDeviceNumber()
                        returned = wintypes.DWORD()
                        ioctl = kernel32.DeviceIoControl
                        ioctl.argtypes = [
                            wintypes.HANDLE,
                            wintypes.DWORD,
                            ctypes.c_void_p,
                            wintypes.DWORD,
                            ctypes.c_void_p,
                            wintypes.DWORD,
                            ctypes.POINTER(wintypes.DWORD),
                            ctypes.c_void_p,
                        ]
                        ioctl.restype = wintypes.BOOL
                        ok = ioctl(
                            handle,
                            0x002D1080,  # IOCTL_STORAGE_GET_DEVICE_NUMBER
                            None,
                            0,
                            ctypes.byref(number),
                            ctypes.sizeof(number),
                            ctypes.byref(returned),
                            None,
                        )
                        if ok and number.DeviceNumber != 0xFFFFFFFF:
                            return ("physical-disk", f"disk{int(number.DeviceNumber)}")
                    finally:
                        close_handle = kernel32.CloseHandle
                        close_handle.argtypes = [wintypes.HANDLE]
                        close_handle.restype = wintypes.BOOL
                        close_handle(handle)

            get_volume_info = kernel32.GetVolumeInformationW
            get_volume_info.argtypes = [
                wintypes.LPCWSTR,
                wintypes.LPWSTR,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
                wintypes.LPWSTR,
                wintypes.DWORD,
            ]
            get_volume_info.restype = wintypes.BOOL
            serial = wintypes.DWORD()
            if get_volume_info(
                root, None, 0, ctypes.byref(serial), None, None, None, 0
            ):
                return ("volume-serial", int(serial.value))
        except (AttributeError, ImportError, OSError, TypeError, ValueError):
            pass
        return None

    @classmethod
    def _compute_device_key(cls, candidate: Path) -> tuple[str, int | str]:
        if sys.platform == "darwin":
            disk_key = cls._darwin_disk_key(candidate)
            if disk_key is not None:
                return disk_key
        if os.name == "nt":
            windows_key = cls._windows_device_key(candidate)
            if windows_key is not None:
                return windows_key
        try:
            return ("device", candidate.stat().st_dev)
        except OSError:
            return ("path", os.path.normcase(str(candidate.resolve(strict=False))))

    def _device_key(self, path: str | Path) -> tuple[str, int | str]:
        candidate = Path(path).expanduser()
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
        if os.name == "nt":
            cache_key = ("nt", str(candidate.drive).upper() or str(candidate))
        else:
            try:
                cache_key = ("posix", str(candidate.stat().st_dev))
            except OSError:
                cache_key = ("posix", os.path.normcase(str(candidate)))
        now = time.monotonic()
        with self._device_cache_lock:
            cached = self._device_cache.get(cache_key)
            if cached is not None and now - cached[1] < self._device_cache_ttl:
                return cached[0]
        key = self._compute_device_key(candidate)
        with self._device_cache_lock:
            self._device_cache[cache_key] = (key, now)
        return key

    def set_limit(self, path: str | Path, limit: int) -> None:
        """Set a device limit before transfers start, for measured device tuning."""
        if limit < 1:
            raise ValueError("设备并发上限必须大于零")
        key = self._device_key(path)
        with self._lock:
            current = self._limits.get(key, self.default_limit)
            if current != limit and key in self._semaphores:
                raise RuntimeError("设备已有并发配额，不能在运行时修改")
            self._limits[key] = limit
            self._semaphores.setdefault(key, threading.BoundedSemaphore(limit))

    @contextmanager
    def acquire(
        self,
        paths: list[str | Path],
        cancel_check: Callable[[], bool] | None = None,
        poll_interval: float = 0.1,
    ) -> Iterator[tuple[tuple[str, int | str], ...]]:
        keys = tuple(sorted({self._device_key(path) for path in paths}, key=repr))
        with self._lock:
            semaphores = [
                self._semaphores.setdefault(
                    key,
                    threading.BoundedSemaphore(
                        self._limits.get(key, self.default_limit)
                    ),
                )
                for key in keys
            ]
        acquired = []
        entered_active = False
        started = time.monotonic()
        with self._wait_lock:
            self._queue_waiting += 1
            self._max_queue_depth = max(
                self._max_queue_depth,
                self._queue_waiting + self._queue_active,
            )
        try:
            for semaphore in semaphores:
                while not semaphore.acquire(timeout=poll_interval):
                    if cancel_check and cancel_check():
                        raise InterruptedError("等待存储设备配额时已取消")
                acquired.append(semaphore)
                if cancel_check and cancel_check():
                    raise InterruptedError("等待存储设备配额时已取消")
            with self._wait_lock:
                self._last_wait_seconds = time.monotonic() - started
                self._queue_waiting = max(0, self._queue_waiting - 1)
                self._queue_active += 1
                entered_active = True
            yield keys
        finally:
            with self._wait_lock:
                if entered_active:
                    self._queue_active = max(0, self._queue_active - 1)
                else:
                    self._queue_waiting = max(0, self._queue_waiting - 1)
            for semaphore in reversed(acquired):
                semaphore.release()

    @property
    def last_wait_seconds(self) -> float:
        with self._wait_lock:
            return self._last_wait_seconds

    @property
    def queue_depth(self) -> int:
        with self._wait_lock:
            return self._queue_waiting

    @property
    def max_queue_depth(self) -> int:
        with self._wait_lock:
            return self._max_queue_depth

    def stats(self) -> dict[str, int | float]:
        """返回设备配额队列观测指标，供性能基准/日志采集。"""
        with self._wait_lock:
            return {
                "waiting": self._queue_waiting,
                "active": self._queue_active,
                "max_queue_depth": self._max_queue_depth,
                "last_wait_seconds": self._last_wait_seconds,
            }

    def reset_metrics(self) -> None:
        with self._wait_lock:
            self._max_queue_depth = 0
            self._last_wait_seconds = 0.0


DEVICE_QUOTAS = DeviceQuotaManager()
