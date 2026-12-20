"""后台任务 ViewModel。

把 QThread 的创建、状态、错误、取消和清理集中起来，视图只处理展示与用户操作。
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from PySide6.QtCore import QObject, Signal

from DITWorkstation.Utils import now_local
from DITWorkstation.Utils.common import begin_user_activity, end_user_activity
from DITWorkstation.Utils.workers import TaskState, WorkerThread


def _history_value(value):
    """Keep task parameters useful while remaining JSON-serializable."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_history_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _history_value(item) for key, item in value.items()}
    return repr(value)


@dataclass
class TaskRecord:
    """任务观测基线；后续可直接映射至持久化任务历史。"""

    task_name: str
    task_id: str | None = None
    project_id: str | None = None
    recovery_info: dict[str, Any] = field(default_factory=dict)
    state: TaskState = TaskState.IDLE
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error_summary: str = ""


class TaskViewModel(QObject):
    """管理一个可取消的 WorkerThread 实例。"""

    state_changed = Signal(str)
    progress = Signal(str, float, str)
    file_completed = Signal(str, object)
    finished = Signal(object)
    error = Signal(str)

    def __init__(self, parent=None, task_store=None):
        super().__init__(parent)
        self.task_store = task_store
        self.worker: WorkerThread | None = None
        self._last_state = TaskState.IDLE
        self.current_record: TaskRecord | None = None
        self.history: list[TaskRecord] = []

    @property
    def state(self) -> TaskState:
        return self.worker.state if self.worker else self._last_state

    def start(
        self,
        func: Callable,
        *args,
        inject_progress: bool = False,
        inject_file_completed: bool = False,
        inject_cancel_check: bool = False,
        task_name: str = "",
        project_id: str | None = None,
        recovery_info: dict[str, Any] | None = None,
        **kwargs,
    ) -> bool:
        """启动任务；已有任务运行时返回 False。"""
        if self.worker is not None and self.worker.isRunning():
            return False

        worker = WorkerThread(
            func,
            *args,
            inject_progress=inject_progress,
            inject_file_completed=inject_file_completed,
            inject_cancel_check=inject_cancel_check,
            **kwargs,
        )
        self.worker = worker
        self._last_state = TaskState.IDLE
        self.current_record = TaskRecord(
            task_name=task_name or getattr(func, "__name__", "task"),
            project_id=project_id,
            recovery_info=dict(recovery_info or {}),
        )
        self._user_activity = begin_user_activity()
        if self.task_store is not None:
            try:
                self.current_record.task_id = self.task_store.create_task_history(
                    self.current_record.task_name,
                    project_id,
                    parameters={
                        "args_count": len(args),
                        "kwargs": {
                            str(key): _history_value(value)
                            for key, value in kwargs.items()
                        },
                    },
                    recovery_info=self.current_record.recovery_info,
                )
            except Exception:
                # 任务本身不能因为观测存储不可用而被阻塞。
                self.current_record.task_id = None
        worker.state_changed.connect(self._on_state_changed)
        worker.progress.connect(self.progress)
        worker.file_completed.connect(self.file_completed)
        # 先在主线程完成内部清理，再向外转发终态信号，避免调用方收到
        # finished/error 时仍观察到已结束的 worker。
        worker.finished.connect(self._on_finished)
        worker.error.connect(self._on_error)
        # Delete the QThread wrapper only after the native thread has exited.
        # The result/error signals are emitted from run() before QThread has
        # completed its teardown, so using them for deleteLater() can race
        # with Qt's native thread cleanup.
        worker.thread_finished.connect(worker.deleteLater)
        worker.start()
        return True

    def cancel(self):
        """请求取消当前任务。"""
        if self.worker is not None:
            self.worker.cancel()

    def is_running(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    def _clear_worker(self):
        if self.worker is not None:
            self._last_state = self.worker.state
        self.worker = None

    def _on_state_changed(self, value: str):
        state = TaskState(value)
        if self.current_record is not None:
            self.current_record.state = state
            if state == TaskState.RUNNING and self.current_record.started_at is None:
                self.current_record.started_at = now_local()
            if state in (TaskState.COMPLETED, TaskState.CANCELLED, TaskState.FAILED):
                self.current_record.completed_at = now_local()
            self._persist_current()
        self.state_changed.emit(value)

    def mark_recoverable(self, recovery_info: dict[str, Any] | None = None):
        """把失败/取消任务标为可恢复，并保存恢复所需的最小上下文。"""
        if self.current_record is not None:
            self.current_record.state = TaskState.RECOVERABLE
            self.current_record.recovery_info.update(recovery_info or {})
            self.current_record.completed_at = now_local()
            self._persist_current()
        self._last_state = TaskState.RECOVERABLE
        self.state_changed.emit(TaskState.RECOVERABLE.value)

    def _on_finished(self, value):
        if self.current_record is not None:
            self.current_record.completed_at = now_local()
            self._persist_current(output={"result": _history_summary(value)})
            self.history.append(self.current_record)
            self.current_record = None
        self._clear_worker()
        end_user_activity(self._user_activity)
        self._user_activity = None
        self.finished.emit(value)


    def _on_error(self, message):
        if self.current_record is not None:
            self.current_record.error_summary = message
            self.current_record.completed_at = now_local()
            self._persist_current(error_summary=message)
            self.history.append(self.current_record)
            self.current_record = None
        self._clear_worker()
        end_user_activity(self._user_activity)
        self._user_activity = None
        self.error.emit(message)

    def _persist_current(self, *, output: dict | None = None, error_summary: str = ""):
        """尽力写入任务历史，不影响前台任务的执行结果。"""
        record = self.current_record
        if self.task_store is None or record is None or not record.task_id:
            return
        try:
            self.task_store.update_task_history(
                record.task_id,
                record.state.value,
                output=output,
                error_summary=error_summary or record.error_summary,
                recovery_info=record.recovery_info,
            )
        except Exception:
            return


def _history_summary(value):
    """Keep large task results out of the SQLite history payload."""
    if not isinstance(value, dict):
        return value
    summary = {
        key: item
        for key, item in value.items()
        if key not in {"details", "file_snapshots"}
    }
    details = value.get("details")
    if isinstance(details, list):
        summary["detail_count"] = len(details)
        summary["details_sample"] = details[:200]
    snapshots = value.get("file_snapshots")
    if isinstance(snapshots, list):
        summary["file_snapshot_count"] = len(snapshots)
    return summary
