from __future__ import annotations

import logging
import time
import weakref
from collections.abc import Callable
from concurrent.futures import CancelledError
from typing import Any

from PyQt6.QtCore import QObject, QRunnable, QThreadPool, pyqtSignal

logger = logging.getLogger(__name__)

_task_pools: weakref.WeakSet[QThreadPool] = weakref.WeakSet()


def create_task_pool() -> QThreadPool:
    """A small private pool, so stuck downloads of one kind cannot starve other work."""
    pool = QThreadPool()
    # A cancelled load keeps its thread until its server answers or times out; leave room for the next.
    pool.setMaxThreadCount(4)
    _task_pools.add(pool)
    return pool


def wait_for_background_tasks(timeout_ms: int) -> bool:
    """Wait for every task pool and the global pool; False if work is still running."""
    deadline = time.monotonic() + timeout_ms / 1000
    idle = True
    for pool in (*_task_pools, QThreadPool.globalInstance()):
        if pool is not None:
            idle = pool.waitForDone(max(0, int((deadline - time.monotonic()) * 1000))) and idle
    return idle


class BackgroundTaskSignals(QObject):
    progress = pyqtSignal(int, str)
    succeeded = pyqtSignal(int, object)
    failed = pyqtSignal(int, str)
    finished = pyqtSignal(int)


class BackgroundTask(QRunnable):
    def __init__(
        self,
        task_id: int,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__()
        self.task_id = task_id
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = BackgroundTaskSignals()

    def run(self) -> None:
        try:
            result = self.fn(
                *self.args,
                progress_callback=lambda message: self._emit("progress", self.task_id, message),
                **self.kwargs,
            )
            self._emit("succeeded", self.task_id, result)
        except CancelledError:
            logger.info("Background task %s cancelled", self.task_id)
        except Exception as exc:
            logger.exception("Background task %s (%s) failed", self.task_id, getattr(self.fn, "__name__", self.fn))
            self._emit("failed", self.task_id, str(exc))
        finally:
            self._emit("finished", self.task_id)

    def _emit(self, signal_name: str, *args: Any) -> None:
        try:
            getattr(self.signals, signal_name).emit(*args)
        except RuntimeError:  # the signals object was deleted: the app is shutting down
            logger.debug("Dropped %s signal of background task %s", signal_name, self.task_id)


def create_background_task(
    task_id: int,
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> BackgroundTask:
    return BackgroundTask(task_id, fn, *args, **kwargs)
