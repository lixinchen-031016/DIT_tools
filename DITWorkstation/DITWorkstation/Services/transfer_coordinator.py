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

    @staticmethod
    def _darwin_disk_key(candidate: Path) -> tuple[str, int | str] | None:
        """macOS 按物理磁盘 / APFS 容器归组。

        APFS 同一容器下多个卷（disk3s1、disk3s5）共享底层设备并发，
        若只按 st_dev 归组会误判为不同设备。解析 statfs 的挂载设备名，
        将 ``diskNsM`` 归一为 ``diskN``。
        """
        if sys.platform != "darwin":
            return None
        try:
            statvfs = os.statvfs(candidate)
            mounted = getattr(statvfs, "f_mntfromname", b"")
            if isinstance(mounted, bytes):
                mounted = mounted.decode("utf-8", errors="ignore")
            mounted = str(mounted or "")
            match = re.match(r"^/?dev/disk(\d+)", mounted)
            if match:
                return ("apfs-container", f"disk{match.group(1)}")
        except OSError:
            pass
        return None

    @classmethod
    def _device_key(cls, path: str | Path) -> tuple[str, int | str]:
        candidate = Path(path).expanduser()
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
        if sys.platform == "darwin":
            disk_key = cls._darwin_disk_key(candidate)
            if disk_key is not None:
                return disk_key
        if os.name == "nt":
            try:
                import ctypes

                kernel32 = ctypes.windll.kernel32
                volume_root = ctypes.create_unicode_buffer(32768)
                if kernel32.GetVolumePathNameW(
                    str(candidate), volume_root, len(volume_root)
                ):
                    serial = ctypes.c_uint32()
                    if kernel32.GetVolumeInformationW(
                        volume_root.value,
                        None,
                        0,
                        ctypes.byref(serial),
                        None,
                        None,
                        None,
                        0,
                    ):
                        return ("volume-serial", int(serial.value))
            except (AttributeError, OSError, TypeError):
                pass
        try:
            return ("device", candidate.stat().st_dev)
        except OSError:
            return ("path", os.path.normcase(str(candidate.resolve(strict=False))))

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
