"""Focused tests for the single-slot FIFO Chatterbox inference boundary."""

from __future__ import annotations

import ast
import asyncio
import gc
import importlib.util
from pathlib import Path
import threading
import time

import pytest

from tests.torchless_imports import isolated_tts_imports

with isolated_tts_imports():
    import app.main as app_main
    from app.api.endpoints import health, status
    from app.core import tts_model
    from app.models.responses import HealthResponse, TTSStatusResponse


ROOT = Path(__file__).resolve().parents[1]
SCHEDULER_PATH = ROOT / "app" / "core" / "inference_scheduler.py"


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: these cases need no server."""
    yield


def _scheduler_module():
    if not SCHEDULER_PATH.exists():
        pytest.fail("app/core/inference_scheduler.py is missing")
    spec = importlib.util.spec_from_file_location(
        "inference_scheduler_under_test",
        SCHEDULER_PATH,
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition was not reached before timeout")
        await asyncio.sleep(0.005)


class RecordingModel:
    def __init__(
        self,
        *,
        delay: float = 0.02,
        blocking_text: str | None = None,
        fail_text: str | None = None,
    ) -> None:
        self.delay = delay
        self.blocking_text = blocking_text
        self.fail_text = fail_text
        self.release = threading.Event()
        self.started: list[str] = []
        self.finished: list[str] = []
        self.inflight = 0
        self.max_inflight = 0
        self._lock = threading.Lock()

    def generate(self, *, text: str):
        with self._lock:
            self.started.append(text)
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if text == self.blocking_text:
                if not self.release.wait(timeout=2):
                    raise TimeoutError("test did not release blocking inference")
            else:
                time.sleep(self.delay)
            if text == self.fail_text:
                raise RuntimeError(f"failed: {text}")
            return text
        finally:
            with self._lock:
                self.inflight -= 1
                self.finished.append(text)


def test_scheduler_runs_concurrent_requests_in_fifo_order_with_one_active_inference():
    scheduler_module = _scheduler_module()

    async def scenario():
        scheduler = scheduler_module.InferenceScheduler(capacity=1)
        model = RecordingModel(delay=0.03)
        tasks = []
        for name in ("first", "second", "third", "fourth"):
            tasks.append(asyncio.create_task(scheduler.run_generate(model, text=name)))
            await asyncio.sleep(0)

        results = await asyncio.gather(*tasks)

        assert results == ["first", "second", "third", "fourth"]
        assert model.started == results
        assert model.max_inflight == 1
        assert scheduler.get_stats() == {
            "capacity": 1,
            "active": 0,
            "queued": 0,
        }

    asyncio.run(scenario())


def test_scheduler_reports_active_and_queued_requests():
    scheduler_module = _scheduler_module()

    async def scenario():
        scheduler = scheduler_module.InferenceScheduler(capacity=1)
        model = RecordingModel(blocking_text="active")
        active = asyncio.create_task(scheduler.run_generate(model, text="active"))
        await _wait_until(lambda: model.started == ["active"])
        queued = asyncio.create_task(scheduler.run_generate(model, text="queued"))
        await _wait_until(lambda: scheduler.get_stats()["queued"] == 1)

        assert scheduler.get_stats() == {
            "capacity": 1,
            "active": 1,
            "queued": 1,
        }

        model.release.set()
        assert await asyncio.gather(active, queued) == ["active", "queued"]

    asyncio.run(scenario())


def test_cancellation_after_executor_submission_holds_slot_until_thread_finishes():
    scheduler_module = _scheduler_module()

    async def scenario():
        scheduler = scheduler_module.InferenceScheduler(capacity=1)
        model = RecordingModel(blocking_text="cancelled")
        cancelled = asyncio.create_task(scheduler.run_generate(model, text="cancelled"))
        await _wait_until(lambda: model.started == ["cancelled"])
        cancelled.cancel()

        follower = asyncio.create_task(scheduler.run_generate(model, text="follower"))
        await asyncio.sleep(0.05)
        assert model.started == ["cancelled"]
        assert scheduler.get_stats() == {
            "capacity": 1,
            "active": 1,
            "queued": 1,
        }

        model.release.set()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert await follower == "follower"
        assert model.finished == ["cancelled", "follower"]
        assert model.max_inflight == 1

    asyncio.run(scenario())


def test_repeated_cancellation_cannot_interrupt_slot_release():
    scheduler_module = _scheduler_module()

    async def scenario():
        scheduler = scheduler_module.InferenceScheduler(capacity=1)
        model = RecordingModel(blocking_text="cancelled")
        cancelled = asyncio.create_task(scheduler.run_generate(model, text="cancelled"))
        await _wait_until(lambda: model.started == ["cancelled"])

        cancelled.cancel()
        await scheduler._state_lock.acquire()
        try:
            model.release.set()
            await _wait_until(lambda: model.finished == ["cancelled"])
            await asyncio.sleep(0)
            cancelled.cancel()
            await asyncio.sleep(0)
        finally:
            scheduler._state_lock.release()

        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert scheduler.get_stats() == {
            "capacity": 1,
            "active": 0,
            "queued": 0,
        }
        assert await scheduler.run_generate(model, text="follower") == "follower"

    asyncio.run(scenario())


def test_cancellation_before_execution_removes_waiter_without_deadlock():
    scheduler_module = _scheduler_module()

    async def scenario():
        scheduler = scheduler_module.InferenceScheduler(capacity=1)
        model = RecordingModel(blocking_text="active")
        active = asyncio.create_task(scheduler.run_generate(model, text="active"))
        await _wait_until(lambda: model.started == ["active"])

        cancelled = asyncio.create_task(
            scheduler.run_generate(model, text="cancelled-before-start")
        )
        follower = asyncio.create_task(scheduler.run_generate(model, text="follower"))
        await _wait_until(lambda: scheduler.get_stats()["queued"] == 2)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        await _wait_until(lambda: scheduler.get_stats()["queued"] == 1)

        model.release.set()
        assert await active == "active"
        assert await follower == "follower"
        assert model.started == ["active", "follower"]
        assert scheduler.get_stats()["queued"] == 0

    asyncio.run(scenario())


def test_executor_submission_failure_releases_slot_and_next_request_recovers(
    monkeypatch,
):
    scheduler_module = _scheduler_module()

    async def scenario():
        scheduler = scheduler_module.InferenceScheduler(capacity=1)
        model = RecordingModel()
        loop = asyncio.get_running_loop()
        real_run_in_executor = loop.run_in_executor

        def fail_submission(*_args, **_kwargs):
            raise RuntimeError("executor unavailable")

        monkeypatch.setattr(loop, "run_in_executor", fail_submission)
        with pytest.raises(RuntimeError, match="executor unavailable"):
            await scheduler.run_generate(model, text="not-submitted")

        assert scheduler.get_stats() == {
            "capacity": 1,
            "active": 0,
            "queued": 0,
        }

        monkeypatch.setattr(loop, "run_in_executor", real_run_in_executor)
        assert await scheduler.run_generate(model, text="recovered") == "recovered"
        assert model.started == ["recovered"]

    asyncio.run(scenario())


def test_inference_exception_releases_slot_and_next_request_recovers():
    scheduler_module = _scheduler_module()

    async def scenario():
        scheduler = scheduler_module.InferenceScheduler(capacity=1)
        model = RecordingModel(fail_text="broken")
        broken = asyncio.create_task(scheduler.run_generate(model, text="broken"))
        recovered = asyncio.create_task(scheduler.run_generate(model, text="recovered"))

        with pytest.raises(RuntimeError, match="failed: broken"):
            await broken
        assert await recovered == "recovered"
        assert model.started == ["broken", "recovered"]
        assert model.max_inflight == 1
        assert scheduler.get_stats()["active"] == 0

    asyncio.run(scenario())


def _configure_lightweight_model_initialization(monkeypatch, model: object) -> None:
    monkeypatch.setattr(tts_model.Config, "validate", lambda: None)
    # Avoid the production-only CPU compatibility import in this Torch-free test.
    monkeypatch.setattr(tts_model, "detect_device", lambda: "cuda")
    monkeypatch.setattr(tts_model.os.path, "exists", lambda _path: True)
    monkeypatch.setattr(tts_model.os, "makedirs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        tts_model,
        "load_multilingual_model",
        lambda **_kwargs: model,
    )
    monkeypatch.setattr(
        tts_model,
        "_initialization_state",
        tts_model.InitializationState.NOT_STARTED.value,
    )
    monkeypatch.setattr(tts_model, "_initialization_error", None)
    monkeypatch.setattr(tts_model, "_warmup_task", None)
    monkeypatch.setattr(tts_model, "_warmup_future", None)


def test_model_is_not_ready_until_warmup_has_fully_completed(monkeypatch):
    async def scenario():
        model = object()
        _configure_lightweight_model_initialization(monkeypatch, model)
        warmup_started = asyncio.Event()
        finish_warmup = asyncio.Event()

        async def controlled_warmup():
            warmup_started.set()
            await finish_warmup.wait()

        monkeypatch.setattr(tts_model, "_warmup_model", controlled_warmup)
        initialization = asyncio.create_task(tts_model.initialize_model())
        await warmup_started.wait()

        assert tts_model.get_initialization_state() == "initializing"
        assert tts_model.is_ready() is False

        finish_warmup.set()
        assert await initialization is model
        await tts_model.wait_for_warmup_completion()
        assert tts_model.get_initialization_state() == "ready"
        assert tts_model.is_ready() is True

    asyncio.run(scenario())


def test_warmup_failure_sets_error_and_keeps_model_unready(monkeypatch):
    async def scenario():
        _configure_lightweight_model_initialization(monkeypatch, object())

        async def failing_warmup():
            raise RuntimeError("warmup exploded")

        monkeypatch.setattr(tts_model, "_warmup_model", failing_warmup)

        with pytest.raises(RuntimeError, match="warmup exploded"):
            await tts_model.initialize_model()

        assert tts_model.get_initialization_state() == "error"
        assert tts_model.is_ready() is False
        assert "warmup exploded" in tts_model.get_initialization_error()
        with pytest.raises(RuntimeError, match="warmup exploded"):
            await tts_model.wait_for_warmup_completion()

    asyncio.run(scenario())


def _configure_lightweight_lifespan(monkeypatch) -> None:
    class VoiceLibrary:
        @staticmethod
        def get_default_voice():
            return None

    monkeypatch.setattr(
        app_main, "ensure_default_voices_seeded", lambda **_kwargs: None
    )
    monkeypatch.setattr(app_main, "validate_protected_voices", lambda _path: None)
    monkeypatch.setattr(app_main, "get_voice_library", VoiceLibrary)

    async def no_op():
        return None

    monkeypatch.setattr(app_main, "start_background_processor", no_op)
    monkeypatch.setattr(app_main, "stop_background_processor", no_op)


def test_lifespan_observes_and_logs_completed_model_initialization_failure(
    monkeypatch,
    capsys,
):
    async def scenario():
        _configure_lightweight_lifespan(monkeypatch)
        _configure_lightweight_model_initialization(monkeypatch, object())

        async def failing_warmup():
            raise RuntimeError("observed initialization failure")

        monkeypatch.setattr(tts_model, "_warmup_model", failing_warmup)
        monkeypatch.setattr(app_main, "initialize_model", tts_model.initialize_model)
        monkeypatch.setattr(
            app_main,
            "wait_for_warmup_completion",
            tts_model.wait_for_warmup_completion,
        )

        unhandled_contexts = []
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(
            lambda _loop, context: unhandled_contexts.append(context)
        )
        try:
            async with app_main.lifespan(app_main.app):
                await _wait_until(
                    lambda: tts_model.get_initialization_state() == "error"
                )
                assert tts_model.is_ready() is False
                await asyncio.sleep(0)
            gc.collect()
            await asyncio.sleep(0)
        finally:
            loop.set_exception_handler(previous_handler)

        assert not [
            context
            for context in unhandled_contexts
            if "Task exception was never retrieved" in context.get("message", "")
        ]

    asyncio.run(scenario())

    assert (
        "Model initialization task failed: observed initialization failure"
        in capsys.readouterr().out
    )


def test_lifespan_cancels_and_observes_running_model_initialization_on_shutdown(
    monkeypatch,
):
    async def scenario():
        _configure_lightweight_lifespan(monkeypatch)
        initialization_started = asyncio.Event()
        initialization_cancelled = asyncio.Event()

        async def blocking_initialization():
            initialization_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                initialization_cancelled.set()
                raise

        async def blocking_warmup_wait():
            await asyncio.Event().wait()

        monkeypatch.setattr(app_main, "initialize_model", blocking_initialization)
        monkeypatch.setattr(
            app_main,
            "wait_for_warmup_completion",
            blocking_warmup_wait,
        )

        unhandled_contexts = []
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(
            lambda _loop, context: unhandled_contexts.append(context)
        )
        try:
            async with app_main.lifespan(app_main.app):
                await initialization_started.wait()
            assert initialization_cancelled.is_set()
            gc.collect()
            await asyncio.sleep(0)
        finally:
            loop.set_exception_handler(previous_handler)

        assert not [
            context
            for context in unhandled_contexts
            if "Task exception was never retrieved" in context.get("message", "")
        ]

    asyncio.run(scenario())


def test_health_exposes_queue_stats_additively(monkeypatch):
    expected_queue = {"capacity": 1, "active": 1, "queued": 2}
    monkeypatch.setattr(health, "get_model", lambda: object())
    monkeypatch.setattr(health, "get_device", lambda: "cuda")
    monkeypatch.setattr(health, "get_initialization_state", lambda: "ready")
    monkeypatch.setattr(health, "get_initialization_progress", lambda: "complete")
    monkeypatch.setattr(health, "get_initialization_error", lambda: None)
    monkeypatch.setattr(health, "get_memory_info", lambda: {})
    monkeypatch.setattr(health, "get_model_info", lambda: {})

    assert hasattr(health, "get_inference_queue_stats")
    monkeypatch.setattr(
        health,
        "get_inference_queue_stats",
        lambda: expected_queue,
    )

    result = asyncio.run(health.health_check()).model_dump()

    assert result["inference_queue"] == expected_queue
    assert HealthResponse(**result).inference_queue == expected_queue
    assert result["status"] == "healthy"


def test_status_exposes_queue_stats_additively(monkeypatch):
    base_status = {
        "status": "idle",
        "is_processing": False,
        "total_requests": 2,
    }
    expected_queue = {"capacity": 1, "active": 0, "queued": 3}
    monkeypatch.setattr(status, "get_tts_status", lambda: dict(base_status))
    monkeypatch.setattr(status, "get_model_info", lambda: {})

    assert hasattr(status, "get_inference_queue_stats")
    monkeypatch.setattr(
        status,
        "get_inference_queue_stats",
        lambda: expected_queue,
    )

    result = asyncio.run(
        status.get_processing_status(
            include_memory=False,
            include_history=False,
            include_stats=False,
            history_limit=5,
        )
    )

    assert result["inference_queue"] == expected_queue
    assert TTSStatusResponse(**result).inference_queue == expected_queue
    for key, value in base_status.items():
        assert result[key] == value


def test_all_application_model_generate_calls_are_owned_by_scheduler_module():
    """The runaway guard makes the call for the scheduler; nothing else creates a guard."""
    guard_path = SCHEDULER_PATH.with_name("runaway_guard.py")
    violations = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        if path in (SCHEDULER_PATH, guard_path):
            continue
        source = path.read_text(encoding="utf-8")
        assert "RunawayGuard" not in source, path
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "generate"
            ):
                violations.append(f"{path.relative_to(ROOT)}:{node.lineno}")

    assert violations == []


def test_entrypoints_do_not_enable_multiple_uvicorn_workers():
    for relative_path in ("main.py", "start.py"):
        source = (ROOT / relative_path).read_text(encoding="utf-8")
        assert "--workers" not in source
        tree = ast.parse(source, filename=relative_path)
        worker_keywords = [
            keyword
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            for keyword in node.keywords
            if keyword.arg == "workers"
        ]
        assert worker_keywords == []
