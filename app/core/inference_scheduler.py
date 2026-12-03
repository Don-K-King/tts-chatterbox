"""FIFO scheduling for all Chatterbox model inference.

The model and its CUDA state are process-global.  Keeping this boundary in one
module makes it impossible for concurrent HTTP, streaming, long-text, and
warm-up work to overlap a real ``model.generate`` call.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Awaitable, Deque, Dict, Optional, Protocol, Tuple

if TYPE_CHECKING:
    from app.core.runaway_guard import SpeechReport

logger = logging.getLogger(__name__)


class InferenceObserver(Protocol):
    """Sees every real ``model.generate`` call; must not raise and must not block.

    The runaway guard repeats the inference inside one such call, so a regenerated
    sentence is one start and one finish, with the seconds of all its attempts and
    the one output that is kept.
    """

    def inference_started(self) -> Any:
        """Called on the event loop once the slot is granted; returns a token."""

    def inference_finished(
        self, token: Any, model: Any, result: Any, seconds: float
    ) -> None:
        """Called with the start token, the output (None on failure or
        cancellation) and the wall seconds from submitting the call to its
        executor thread until that thread was done."""


class GenerateGuard(Protocol):
    """Carries out one ``model.generate`` call (app.core.runaway_guard)."""

    def generate(self, model: Any, generate_kwargs: Dict[str, Any]) -> Any:
        """Called in the executor thread while the slot is held."""

    def stop(self) -> None:
        """Called on the event loop when the caller was cancelled; must not block."""


class _Waiter:
    def __init__(self, future: asyncio.Future[None]) -> None:
        self.future = future
        self.granted = False


class InferenceScheduler:
    """A cancellation-safe FIFO scheduler for blocking model inference."""

    def __init__(self, capacity: int = 1) -> None:
        if capacity != 1:
            raise ValueError("Chatterbox inference capacity must be exactly 1")
        self._capacity = capacity
        self._active = 0
        self._waiters: Deque[_Waiter] = deque()
        self._state_lock = asyncio.Lock()
        self._observer: Optional[InferenceObserver] = None

    def set_observer(self, observer: Optional[InferenceObserver]) -> None:
        """Install (or with None remove) the one observer of real inference."""
        self._observer = observer

    def _notify_started(self) -> Tuple[Optional[InferenceObserver], Any]:
        observer = self._observer
        if observer is None:
            return None, None
        try:
            return observer, observer.inference_started()
        except Exception:
            logger.exception("Inference observer failed at start")
            return None, None

    @staticmethod
    def _notify_finished(
        probe: Tuple[Optional[InferenceObserver], Any],
        model: Any,
        result: Any,
        seconds: float,
    ) -> None:
        observer, token = probe
        if observer is None:
            return
        try:
            observer.inference_finished(token, model, result, seconds)
        except Exception:
            logger.exception("Inference observer failed at finish")

    def get_stats(self) -> Dict[str, int]:
        """Return a non-blocking snapshot suitable for health endpoints."""
        return {
            "capacity": self._capacity,
            "active": self._active,
            "queued": sum(
                not waiter.granted and not waiter.future.cancelled()
                for waiter in self._waiters
            ),
        }

    def _dispatch_locked(self) -> None:
        while self._active < self._capacity and self._waiters:
            waiter = self._waiters.popleft()
            if waiter.future.cancelled():
                continue
            waiter.granted = True
            self._active += 1
            waiter.future.set_result(None)

    async def _release(self) -> None:
        async with self._state_lock:
            self._active -= 1
            if self._active < 0:  # pragma: no cover - invariant guard
                self._active = 0
                raise RuntimeError("Inference scheduler released an idle slot")
            self._dispatch_locked()

    @staticmethod
    async def _complete_cleanup(cleanup: Awaitable[None]) -> bool:
        """Finish scheduler cleanup despite repeated caller cancellation."""
        cleanup_task = asyncio.create_task(cleanup)
        cancellation_seen = False
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cancellation_seen = True
        cleanup_task.result()
        return cancellation_seen

    async def _remove_or_release_waiter(self, waiter: _Waiter) -> None:
        async with self._state_lock:
            if waiter.granted:
                self._active -= 1
                self._dispatch_locked()
            else:
                try:
                    self._waiters.remove(waiter)
                except ValueError:
                    pass

    @staticmethod
    def _generate(
        model: Any, generate_kwargs: Dict[str, Any], guard: Optional[GenerateGuard]
    ) -> Any:
        def generate() -> Any:
            if guard is None:
                return model.generate(**generate_kwargs)
            return guard.generate(model, generate_kwargs)

        try:
            import torch
        except ImportError:  # Allows dependency-free scheduler unit tests.
            return generate()

        with torch.no_grad():
            return generate()

    @staticmethod
    async def _finish_cancelled_inference(
        executor_future: asyncio.Future[Any],
    ) -> None:
        """Wait out a submitted thread even if the caller cancels repeatedly."""
        while not executor_future.done():
            try:
                await asyncio.shield(executor_future)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break

        # Retrieve a result or exception so the executor future never emits an
        # unhandled-exception warning.  Caller cancellation remains authoritative.
        try:
            executor_future.result()
        except BaseException:
            pass

    async def run_generate(
        self,
        model: Any,
        guard: Optional[GenerateGuard] = None,
        **generate_kwargs: Any,
    ) -> Any:
        """Run ``model.generate`` after acquiring the process-global GPU slot."""
        loop = asyncio.get_running_loop()
        waiter = _Waiter(loop.create_future())

        async with self._state_lock:
            self._waiters.append(waiter)
            self._dispatch_locked()

        try:
            await waiter.future
        except asyncio.CancelledError:
            await self._complete_cleanup(self._remove_or_release_waiter(waiter))
            raise

        cancelled = False
        result = None
        probe = self._notify_started()
        started = time.perf_counter()
        try:
            executor_future = loop.run_in_executor(
                None,
                self._generate,
                model,
                generate_kwargs,
                guard,
            )
            try:
                result = await asyncio.shield(executor_future)
            except asyncio.CancelledError:
                cancelled = True
                if guard is not None:
                    guard.stop()
                await self._finish_cancelled_inference(executor_future)
                result = None
        finally:
            # Before the release, so the next waiter's start is seen after this finish.
            self._notify_finished(probe, model, result, time.perf_counter() - started)
            cancelled = (await self._complete_cleanup(self._release())) or cancelled

        if cancelled:
            raise asyncio.CancelledError
        return result


_INFERENCE_SCHEDULER = InferenceScheduler(capacity=1)


async def run_model_generate(
    model: Any, report: Optional[SpeechReport] = None, **generate_kwargs: Any
) -> Any:
    """Run a guarded Chatterbox generation through the shared FIFO scheduler.

    The one way to the model for every endpoint and the warm-up. ``report``
    collects what the runaway guard did.
    """
    # Imported here: app.config and the app.core package need torch, this module does not.
    from app.config import Config
    from app.core.runaway_guard import RunawayGuard

    guard = RunawayGuard(Config.RUNAWAY_SPEECH_RETRIES, report)
    return await _INFERENCE_SCHEDULER.run_generate(model, guard, **generate_kwargs)


def get_inference_queue_stats() -> Dict[str, int]:
    """Return current process-global inference queue statistics."""
    return _INFERENCE_SCHEDULER.get_stats()


def set_inference_observer(observer: Optional[InferenceObserver]) -> None:
    """Observe every generation of the process-global scheduler (app.core.metrics)."""
    _INFERENCE_SCHEDULER.set_observer(observer)
