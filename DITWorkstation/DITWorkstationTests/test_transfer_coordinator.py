"""跨作业存储设备配额测试。"""

import threading

import pytest
from DITWorkstation.Services.transfer_coordinator import DeviceQuotaManager


def test_device_quota_is_shared_between_threads(tmp_path):
    manager = DeviceQuotaManager(default_limit=1)
    held = manager.acquire([tmp_path])
    held.__enter__()
    entered = threading.Event()

    def acquire_in_worker():
        with manager.acquire([tmp_path]):
            entered.set()

    worker = threading.Thread(target=acquire_in_worker)
    worker.start()
    assert not entered.wait(0.15)
    held.__exit__(None, None, None)
    assert entered.wait(1)
    worker.join(timeout=1)
    assert not worker.is_alive()


def test_waiting_for_device_quota_can_be_cancelled(tmp_path):
    manager = DeviceQuotaManager(default_limit=1)
    held = manager.acquire([tmp_path])
    held.__enter__()
    cancelled = threading.Event()
    timer = threading.Timer(0.05, cancelled.set)
    timer.start()
    try:
        with (
            pytest.raises(InterruptedError),
            manager.acquire([tmp_path], cancel_check=cancelled.is_set),
        ):
            pass
    finally:
        held.__exit__(None, None, None)
        timer.join(timeout=1)
