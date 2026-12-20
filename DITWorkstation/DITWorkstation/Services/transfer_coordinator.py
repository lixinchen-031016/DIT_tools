"""Cross-job device quotas for media reads, writes, and verification."""

from __future__ import annotations

import os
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

    @staticmethod
    def _device_key(path: str | Path) -> tuple[str, int | str]:
        candidate = Path(path).expanduser()
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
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
        started = time.monotonic()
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
            yield keys
        finally:
            for semaphore in reversed(acquired):
                semaphore.release()

    @property
    def last_wait_seconds(self) -> float:
        with self._wait_lock:
            return self._last_wait_seconds


DEVICE_QUOTAS = DeviceQuotaManager()
