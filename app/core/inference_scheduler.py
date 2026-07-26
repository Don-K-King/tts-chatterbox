"""FIFO scheduling for all Chatterbox model inference.

The model and its CUDA state are process-global.  Keeping this boundary in one
module makes it impossible for concurrent HTTP, streaming, long-text, and
warm-up work to overlap a real ``model.generate`` call.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, Awaitable, Deque, Dict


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
    def _generate(model: Any, generate_kwargs: Dict[str, Any]) -> Any:
        try:
            import torch
        except ImportError:  # Allows dependency-free scheduler unit tests.
            return model.generate(**generate_kwargs)

        with torch.no_grad():
            return model.generate(**generate_kwargs)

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

    async def run_generate(self, model: Any, **generate_kwargs: Any) -> Any:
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
        try:
            executor_future = loop.run_in_executor(
                None,
                self._generate,
                model,
                generate_kwargs,
            )
            try:
                result = await asyncio.shield(executor_future)
            except asyncio.CancelledError:
                cancelled = True
                await self._finish_cancelled_inference(executor_future)
                result = None
        finally:
            cancelled = (await self._complete_cleanup(self._release())) or cancelled

        if cancelled:
            raise asyncio.CancelledError
        return result


_INFERENCE_SCHEDULER = InferenceScheduler(capacity=1)


async def run_model_generate(model: Any, **generate_kwargs: Any) -> Any:
    """Run a Chatterbox generation through the shared FIFO scheduler."""
    return await _INFERENCE_SCHEDULER.run_generate(model, **generate_kwargs)


def get_inference_queue_stats() -> Dict[str, int]:
    """Return current process-global inference queue statistics."""
    return _INFERENCE_SCHEDULER.get_stats()
