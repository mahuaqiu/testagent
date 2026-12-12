"""Worker 停止时优雅关闭 Windows sidecar。

背景：Worker.stop() 不关 sidecar，进程退出后管道断开，sidecar 写 stderr 时
panic 并 abort（WER 记一条 0xC0000409 崩溃），每次 Worker 重启产生一条。
"""

import threading
import time
from types import SimpleNamespace

import pytest

from worker.screen import windows_sidecar
from worker.worker import Worker


class FakeManager:
    def __init__(self) -> None:
        self.stopped = threading.Event()

    def stop(self) -> None:
        self.stopped.set()


class FakeClient:
    def __init__(self, block: threading.Event | None = None) -> None:
        self.shutdown_called = threading.Event()
        self._block = block

    def shutdown(self) -> None:
        self.shutdown_called.set()
        if self._block is not None:
            self._block.wait(timeout=5)


@pytest.fixture
def clean_sidecar_state(monkeypatch):
    monkeypatch.setattr(windows_sidecar, "_windows_managers", {})
    monkeypatch.setattr(windows_sidecar, "_shared_client", None)


def test_close_all_stops_managers_and_shuts_down_shared_client(clean_sidecar_state) -> None:
    manager = FakeManager()
    client = FakeClient()
    windows_sidecar._windows_managers["windows/1"] = manager
    windows_sidecar._shared_client = client

    windows_sidecar.close_all_windows_sidecar_managers()

    assert manager.stopped.is_set()
    assert client.shutdown_called.is_set()
    assert windows_sidecar._windows_managers == {}


def test_close_all_gives_up_when_sidecar_unresponsive(clean_sidecar_state) -> None:
    """sidecar 无响应：到超时即放弃等待，不阻塞 Worker 退出。"""
    client = FakeClient(block=threading.Event())  # shutdown 永不返回
    windows_sidecar._shared_client = client
    started_at = time.monotonic()

    windows_sidecar.close_all_windows_sidecar_managers(timeout=0.2)

    assert time.monotonic() - started_at < 3
    assert client.shutdown_called.is_set()


def test_close_all_without_any_sidecar_is_noop(clean_sidecar_state) -> None:
    windows_sidecar.close_all_windows_sidecar_managers()


def test_worker_stop_closes_windows_sidecar(monkeypatch) -> None:
    """Worker.stop() 必须在进程退出前关闭 sidecar。"""
    closed = threading.Event()
    monkeypatch.setattr("worker.screen.manager.close_all_screen_managers", lambda: None)
    monkeypatch.setattr(windows_sidecar, "close_all_windows_sidecar_managers", closed.set)
    monkeypatch.setattr("worker.platforms.pressed_key_registry.flush_all", lambda: 0)
    monkeypatch.setattr("worker.platforms.harmony_hdc_process.stop_owned_hdc_processes", lambda: None)

    worker = Worker.__new__(Worker)
    worker._started = True
    worker.worker_id = "worker-test"
    worker.runtime = SimpleNamespace(stop=lambda: None)
    worker.device_monitor = None
    worker.platform_managers = {}
    worker.reporter = None
    worker.ocr_client = None

    worker.stop()

    assert closed.wait(1)
    assert worker._started is False
