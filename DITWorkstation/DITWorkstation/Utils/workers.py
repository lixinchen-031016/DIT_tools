"""后台工作线程工具"""

import threading
from collections.abc import Callable
from enum import Enum

from PySide6.QtCore import QObject, QThread, QTimer, Signal

# 已 start() 的线程注册表（强引用）。PySide6 会在 Python 包装对象的最后一个
# 强引用被释放时立即析构底层 C++ QThread 对象；而 finished/error 结果信号是
# 在 run() 返回前（原生线程仍在运行）发射的，调用方一收到结果就会清空自己的
# 引用（如 TaskViewModel._clear_worker 的 self.worker = None）。若此时析构 QThread，
# Qt 会直接 abort（"QThread: Destroyed while thread '' is still running"）。
# 因此 start() 过的 worker 先在这里登记，等 QThread.finished（原生线程已退出）
# 投递到主线程后再释放，保证任何调用方都能安全地提前丢弃引用。
_running_workers = set()


class TaskState(str, Enum):
    """统一后台任务生命周期。"""

    IDLE = "idle"
    RUNNING = "running"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"
    RECOVERABLE = "recoverable"


_ACTIVE_STATES = frozenset((TaskState.IDLE, TaskState.RUNNING, TaskState.CANCELLING))


class _WorkerStateMixin:
    """统一 Worker 状态转换，避免两个线程实现产生不同协议。"""

    def _init_state(self):
        self._state_lock = threading.Lock()
        self._state = TaskState.IDLE

    @property
    def state(self) -> TaskState:
        with self._state_lock:
            return self._state

    def _set_state(self, state: TaskState):
        with self._state_lock:
            if self._state == state:
                return
            self._state = state
        self.state_changed.emit(state.value)

    def _begin_run(self):
        # 允许“启动前取消”保留 CANCELLING 状态，避免状态倒退为 RUNNING。
        with self._state_lock:
            state = self._state
        if state == TaskState.IDLE:
            self._set_state(TaskState.RUNNING)

    def cancel(self):
        with self._state_lock:
            if self._state not in _ACTIVE_STATES:
                return
            state_changed = self._state != TaskState.CANCELLING
            self._state = TaskState.CANCELLING
            self._cancel_event.set()
        if state_changed:
            self.state_changed.emit(TaskState.CANCELLING.value)


class WorkerSignals(QObject):
    """工作线程信号"""

    progress = Signal(str, float, str)  # target, progress, message
    finished = Signal(object)  # result
    error = Signal(str)  # error message
    file_completed = Signal(str, object)  # target, task
    state_changed = Signal(str)


class WorkerThread(_WorkerStateMixin, QThread):
    """通用后台工作线程

    回调注入采用显式契约：调用方通过 ``inject_progress`` /
    ``inject_file_completed`` 显式声明是否需要 worker 把自身的信号转发
    回调以关键字参数注入目标函数。相比旧版基于 ``inspect.signature`` 的
    反射推断，避免了「位置参数传 None 被误判为已覆盖」与
    "got multiple values for argument" 的坑。

    调用方若自行提供 ``progress_callback`` / ``file_completed_callback``
    调用方自行提供回调时，只需保持两个开关为 False（默认），传入的回调
    会原样透传，不会被覆盖。
    """

    progress = Signal(str, float, str)
    finished = Signal(object)
    # Keep the native QThread lifecycle signal accessible after ``finished``
    # is overridden by the result signal above.
    thread_finished = QThread.finished
    error = Signal(str)
    file_completed = Signal(str, object)
    state_changed = Signal(str)

    def __init__(
        self,
        func: Callable,
        *args,
        inject_progress: bool = False,
        inject_file_completed: bool = False,
        inject_cancel_check: bool = False,
        **kwargs,
    ):
        super().__init__()
        self._func = func
        self._args = args
        self._kwargs = kwargs
        self._inject_progress = inject_progress
        self._inject_file_completed = inject_file_completed
        self._inject_cancel_check = inject_cancel_check
        self._result = None
        self._cancel_event = threading.Event()
        self._init_state()
        self.thread_finished.connect(self._on_native_finished)

    def start(self, priority=QThread.Priority.InheritPriority):
        """启动线程；原生线程退出前保持 Python 包装对象存活。"""
        _running_workers.add(self)
        super().start(priority)

    def _on_native_finished(self):
        # QThread.finished 的其他监听者可能还未处理；延后一轮事件循环，避免
        # 调用方已丢弃引用时先释放 self，导致后续 thread_finished 槽位丢失。
        QTimer.singleShot(0, lambda: _running_workers.discard(self))

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self):
        self._begin_run()
        try:
            kwargs = dict(self._kwargs)
            if self._inject_cancel_check:
                kwargs["cancel_check"] = self.is_cancelled
            if self._inject_progress:
                kwargs["progress_callback"] = self._on_progress
            if self._inject_file_completed:
                kwargs["file_completed_callback"] = self._on_file_completed
            self._result = self._func(*self._args, **kwargs)
            if self.is_cancelled():
                self._set_state(TaskState.CANCELLED)
            else:
                self._set_state(TaskState.COMPLETED)
            self.finished.emit(self._result)
        except Exception as e:
            if self.is_cancelled() or isinstance(e, InterruptedError):
                self._set_state(TaskState.CANCELLED)
            else:
                self._set_state(TaskState.FAILED)
            from DITWorkstation.Utils.common import format_exception_message

            self.error.emit(format_exception_message(e))

    def _on_progress(self, target: str, progress: float, message: str):
        self.progress.emit(target, progress, message)

    def _on_file_completed(self, target: str, task):
        self.file_completed.emit(target, task)


class SimpleWorkerThread(_WorkerStateMixin, QThread):
    """简单后台工作线程（支持进度回调）"""

    finished = Signal(object)
    thread_finished = QThread.finished
    error = Signal(str)
    state_changed = Signal(str)

    def __init__(
        self, func: Callable, *args, inject_cancel_check: bool = False, **kwargs
    ):
        super().__init__()
        self.func = func
        self.args = args
        self.kwargs = kwargs
        self._inject_cancel_check = inject_cancel_check
        self._cancel_event = threading.Event()
        self._init_state()
        self.thread_finished.connect(self._on_native_finished)

    def start(self, priority=QThread.Priority.InheritPriority):
        """启动线程；原生线程退出前保持 Python 包装对象存活。"""
        _running_workers.add(self)
        super().start(priority)

    def _on_native_finished(self):
        QTimer.singleShot(0, lambda: _running_workers.discard(self))

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self):
        self._begin_run()
        try:
            kwargs = dict(self.kwargs)
            if self._inject_cancel_check:
                kwargs["cancel_check"] = self.is_cancelled
            result = self.func(*self.args, **kwargs)
            self._set_state(
                TaskState.CANCELLED if self.is_cancelled() else TaskState.COMPLETED
            )
            self.finished.emit(result)
        except Exception as e:
            self._set_state(
                TaskState.CANCELLED
                if self.is_cancelled() or isinstance(e, InterruptedError)
                else TaskState.FAILED
            )
            from DITWorkstation.Utils.common import format_exception_message

            self.error.emit(format_exception_message(e))
