"""Prometheus ``/metrics`` for the caller sampler.

The sampler reads these families BY NAME; names, types and when a family may be
absent are fixed by the caller's contract fixture.
One uvicorn process (no ``--workers``), so the default registry holds every value.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional, Tuple

from fastapi.responses import Response

from app.core import inference_scheduler
from app.core.aliases import ENDPOINT_ALIASES

try:
    from prometheus_client import (
        REGISTRY,
        Counter,
        Gauge,
        Histogram,
        generate_latest,
    )
    from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
    from prometheus_client.exposition import CONTENT_TYPE_PLAIN_0_0_4
except Exception:  # the torchless unit-test stub of prometheus_client offers only Counter
    PROMETHEUS_AVAILABLE = False
else:
    PROMETHEUS_AVAILABLE = True


logger = logging.getLogger(__name__)

_SYNTHESIS_PRIMARY_PATHS = (
    "/audio/speech",
    "/audio/speech/upload",
    "/audio/speech/stream",
    "/audio/speech/stream/upload",
)
# Long-text jobs are excluded: their POST only queues work, it answers no synthesis.
SYNTHESIS_PATHS = frozenset(
    path
    for primary in _SYNTHESIS_PRIMARY_PATHS
    for path in (primary, *ENDPOINT_ALIASES.get(primary, ()))
)

REQUEST_SECONDS_BUCKETS = (
    0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 7.5, 10.0, 15.0, 20.0, 30.0, 60.0, 120.0, 300.0,
)

CGROUP_ROOT = Path("/sys/fs/cgroup")
_NVML_RETRY_SECONDS = 300.0

_IN_SYNTHESIS_REQUEST: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "client_in_synthesis_request", default=False
)


class _RequestState:
    """Synthesis requests in flight and how many of them hold the model right now."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight = 0
        self._synthesizing = 0

    def add_inflight(self, delta: int) -> None:
        with self._lock:
            self._inflight += delta

    def add_synthesizing(self, delta: int) -> None:
        with self._lock:
            self._synthesizing += delta

    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    def queue_depth(self) -> int:
        with self._lock:
            return max(0, self._inflight - self._synthesizing)


_STATE = _RequestState()


@dataclass
class GpuReading:
    """One card as NVML reports it; a value NVML refused stays None."""

    uuid: str
    utilization_percent: Optional[float] = None
    memory_used_bytes: Optional[float] = None
    memory_total_bytes: Optional[float] = None
    temperature_celsius: Optional[float] = None


def audio_seconds(model: Any, result: Any) -> float:
    """Seconds of a generated waveform: its last dimension (samples) over ``model.sr``.

    Chatterbox ``generate`` returns a (1, samples) tensor at ``self.sr`` (upstream
    tts.py / mtl_tts.py at the pinned commit 5de7a54, read 2026-09-19).
    """
    shape = getattr(result, "shape", None)
    rate = getattr(model, "sr", None)
    if not shape or not rate:
        return 0.0
    try:
        samples = int(shape[-1])
        rate = float(rate)
    except (TypeError, ValueError, IndexError):
        return 0.0
    if samples <= 0 or rate <= 0:
        return 0.0
    return samples / rate


def runs_on_gpu(model: Any) -> bool:
    """True when ``model.device`` - the device string it was loaded with - is CUDA."""
    return str(getattr(model, "device", "")).lower().startswith("cuda")


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None


def read_cgroup() -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """CPU seconds, memory now and memory peak of this container (cgroup v2).

    A file the kernel does not offer yields None and its family stays absent
    (cgroup v1 hosts, kernels without ``memory.peak``) - absent, never a made-up 0.
    """
    cpu_seconds = None
    cpu_stat = _read_text(CGROUP_ROOT / "cpu.stat")
    if cpu_stat is not None:
        for line in cpu_stat.splitlines():
            key, _, value = line.partition(" ")
            if key == "usage_usec":
                try:
                    cpu_seconds = int(value) / 1e6
                except ValueError:
                    cpu_seconds = None
                break

    def _bytes(name: str) -> Optional[float]:
        text = _read_text(CGROUP_ROOT / name)
        if text is None:
            return None
        try:
            return float(int(text.strip()))
        except ValueError:
            return None

    return cpu_seconds, _bytes("memory.current"), _bytes("memory.peak")


def read_cuda_memory() -> Optional[Tuple[float, float]]:
    """``torch.cuda`` reserved and peak-allocated bytes, or None without CUDA.

    Safe from the scrape thread before the model loads: both return 0 while CUDA
    is uninitialised and create no context (torch 2.7.0 cuda/memory.py, read 2026-09-19).
    """
    try:
        import torch
    except Exception:
        return None
    try:
        if not torch.cuda.is_available():
            return None
        return (
            float(torch.cuda.memory_reserved()),
            float(torch.cuda.max_memory_allocated()),
        )
    except Exception as exc:
        logger.debug("torch.cuda memory read failed: %s", exc)
        return None


class _Nvml:
    """Lazy NVML: imported and initialised on the first scrape, never at import.

    A failed init (CPU image, no driver, no ``utility`` capability) is retried at
    most every ``_NVML_RETRY_SECONDS`` and logged once.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._module: Any = None
        self._next_attempt = 0.0
        self._failure_logged = False

    def module(self) -> Any:
        with self._lock:
            if self._module is not None:
                return self._module
            now = time.monotonic()
            if now < self._next_attempt:
                return None
            self._next_attempt = now + _NVML_RETRY_SECONDS
            try:
                import pynvml

                pynvml.nvmlInit()
            except Exception as exc:
                if not self._failure_logged:
                    logger.info("NVML unavailable, GPU card families omitted: %s", exc)
                    self._failure_logged = True
                return None
            self._module = pynvml
            return pynvml


_NVML = _Nvml()


def _nvml_call(read: Callable[[], Any]) -> Any:
    try:
        return read()
    except Exception:
        return None


def _as_float(value: Any) -> Optional[float]:
    return None if value is None else float(value)


def read_nvml_gpus() -> List[GpuReading]:
    """Every card this container sees (``NVIDIA_VISIBLE_DEVICES``), or [] without NVML."""
    pynvml = _NVML.module()
    if pynvml is None:
        return []
    try:
        count = pynvml.nvmlDeviceGetCount()
    except Exception as exc:
        logger.debug("nvmlDeviceGetCount failed: %s", exc)
        return []

    readings: List[GpuReading] = []
    for index in range(count):
        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(index)
            uuid = pynvml.nvmlDeviceGetUUID(handle)
        except Exception as exc:
            logger.debug("NVML device %s unreadable: %s", index, exc)
            continue
        if isinstance(uuid, bytes):
            uuid = uuid.decode("ascii", "replace")
        utilization = _nvml_call(lambda: pynvml.nvmlDeviceGetUtilizationRates(handle))
        memory = _nvml_call(lambda: pynvml.nvmlDeviceGetMemoryInfo(handle))
        temperature = _nvml_call(
            lambda: pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
        )
        readings.append(
            GpuReading(
                uuid=str(uuid),
                utilization_percent=_as_float(getattr(utilization, "gpu", None)),
                memory_used_bytes=_as_float(getattr(memory, "used", None)),
                memory_total_bytes=_as_float(getattr(memory, "total", None)),
                temperature_celsius=_as_float(temperature),
            )
        )
    return readings


if PROMETHEUS_AVAILABLE:
    REQUESTS = Counter(
        "client_tts_requests_total",
        "Synthesis requests answered, successful or not.",
    )
    ERRORS = Counter(
        "client_tts_errors_total",
        "Synthesis requests answered with an error status.",
    )
    REQUEST_SECONDS = Histogram(
        "client_tts_request_seconds",
        "Wall time per synthesis request, request read to response.",
        buckets=REQUEST_SECONDS_BUCKETS,
    )
    AUDIO_SECONDS = Counter(
        "client_tts_audio_seconds_total",
        "Seconds of audio produced (samples of the waveform divided by its rate).",
    )
    SYNTHESIS_SECONDS = Counter(
        "client_tts_synthesis_seconds_total",
        "Wall seconds spent inside the synthesis call.",
    )
    GPU_SECONDS = Counter(
        "client_tts_gpu_seconds_total",
        "Synthesis seconds while the model sits on a GPU; stays 0 on CPU.",
    )
    INFLIGHT = Gauge(
        "client_tts_inflight",
        "Synthesis requests accepted and not yet answered.",
    )
    INFLIGHT.set_function(_STATE.inflight)
    QUEUE_DEPTH = Gauge(
        "client_tts_queue_depth",
        "Requests accepted but not yet synthesizing (inflight minus the ones synthesizing).",
    )
    QUEUE_DEPTH.set_function(_STATE.queue_depth)


class _ScrapeTimeCollector:
    """Families read when /metrics is scraped; each one is absent while its source is."""

    def describe(self) -> List[Any]:
        # Without describe() the registry would collect() at registration, i.e. init NVML on import.
        return []

    def collect(self) -> Iterator[Any]:
        cpu_seconds, memory_bytes, memory_peak_bytes = read_cgroup()
        if cpu_seconds is not None:
            yield CounterMetricFamily(
                "client_cgroup_cpu_seconds_total",
                "CPU seconds of the container, usage_usec of /sys/fs/cgroup/cpu.stat divided by 1e6.",
                value=cpu_seconds,
            )
        if memory_bytes is not None:
            yield GaugeMetricFamily(
                "client_cgroup_memory_bytes",
                "Memory of the container now, /sys/fs/cgroup/memory.current.",
                value=memory_bytes,
            )
        if memory_peak_bytes is not None:
            yield GaugeMetricFamily(
                "client_cgroup_memory_peak_bytes",
                "Highest memory of the container, /sys/fs/cgroup/memory.peak.",
                value=memory_peak_bytes,
            )

        cuda_memory = read_cuda_memory()
        if cuda_memory is not None:
            reserved, max_allocated = cuda_memory
            yield GaugeMetricFamily(
                "client_tts_gpu_memory_reserved_bytes",
                "torch.cuda.memory_reserved() of this process, read at scrape time.",
                value=reserved,
            )
            yield GaugeMetricFamily(
                "client_tts_gpu_memory_max_allocated_bytes",
                "torch.cuda.max_memory_allocated() of this process, read at scrape time.",
                value=max_allocated,
            )

        gpus = read_nvml_gpus()
        for name, documentation, field in (
            (
                "client_gpu_utilization_percent",
                "Card utilization 0-100 per GPU, nvmlDeviceGetUtilizationRates().gpu.",
                "utilization_percent",
            ),
            (
                "client_gpu_memory_used_bytes",
                "Card memory used per GPU, nvmlDeviceGetMemoryInfo().used.",
                "memory_used_bytes",
            ),
            (
                "client_gpu_memory_total_bytes",
                "Card memory total per GPU, nvmlDeviceGetMemoryInfo().total.",
                "memory_total_bytes",
            ),
            (
                "client_gpu_temperature_celsius",
                "Card temperature per GPU, nvmlDeviceGetTemperature(NVML_TEMPERATURE_GPU).",
                "temperature_celsius",
            ),
        ):
            values = [(gpu.uuid, getattr(gpu, field)) for gpu in gpus]
            values = [(uuid, value) for uuid, value in values if value is not None]
            if not values:
                continue
            family = GaugeMetricFamily(name, documentation, labels=["uuid"])
            for uuid, value in values:
                family.add_metric([uuid], value)
            yield family


class SynthesisMetricsMiddleware:
    """Counts and times POSTs on the synthesis routes.

    The timer stops when the app call returns, which for a streamed answer is
    after its last body chunk. An error is an answer with status >= 400 or an
    exception out of the app, also after a 200 was already sent.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if (
            scope.get("type") != "http"
            or scope.get("method") != "POST"
            or scope.get("path") not in SYNTHESIS_PATHS
        ):
            await self.app(scope, receive, send)
            return

        status_code: Optional[int] = None

        async def send_with_status(message: Any) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)

        started = time.perf_counter()
        _STATE.add_inflight(1)
        context_token = _IN_SYNTHESIS_REQUEST.set(True)
        failed = True
        try:
            await self.app(scope, receive, send_with_status)
            failed = status_code is None or status_code >= 400
        finally:
            _IN_SYNTHESIS_REQUEST.reset(context_token)
            _STATE.add_inflight(-1)
            REQUESTS.inc()
            if failed:
                ERRORS.inc()
            REQUEST_SECONDS.observe(time.perf_counter() - started)


class _SynthesisObserver:
    """Fed by the inference scheduler for every real model.generate call.

    Counts warm-up and long-text jobs too: the card spends that time as well.
    Only a call made on behalf of a synthesis request counts as "synthesizing"
    for the queue depth.
    """

    def inference_started(self) -> bool:
        in_request = _IN_SYNTHESIS_REQUEST.get()
        if in_request:
            _STATE.add_synthesizing(1)
        return in_request

    def inference_finished(
        self, token: Any, model: Any, result: Any, seconds: float
    ) -> None:
        if token:
            _STATE.add_synthesizing(-1)
        seconds = max(0.0, seconds)
        SYNTHESIS_SECONDS.inc(seconds)
        if runs_on_gpu(model):
            GPU_SECONDS.inc(seconds)
        produced = audio_seconds(model, result)
        if produced > 0:
            AUDIO_SECONDS.inc(produced)


def metrics_endpoint() -> Response:
    """Plain def: FastAPI runs it in the threadpool, so NVML reads never block the loop.

    Text format 0.0.4 named explicitly, as the whisper and piper images and the
    supertonic sidecar serve it: CONTENT_TYPE_LATEST follows the library and reads
    `version=1.0.0` in prometheus-client 0.26.0 (measured 2026-09-20).
    """
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_PLAIN_0_0_4)


_INSTALLED = False


def install(app: Any) -> None:
    """Serve GET /metrics on ``app`` and start counting synthesis requests and inference.

    A route, not ``app.mount("/metrics", make_asgi_app())``: the mount answers
    GET /metrics with a 307 to /metrics/ (Starlette 1.6.0, measured 2026-09-19),
    which a scraper that does not follow redirects reads as empty.
    """
    global _INSTALLED
    if not PROMETHEUS_AVAILABLE:
        logger.warning("prometheus_client is not importable; /metrics is not served")
        return
    if not _INSTALLED:
        REGISTRY.register(_ScrapeTimeCollector())
        inference_scheduler.set_inference_observer(_SynthesisObserver())
        _INSTALLED = True
    app.add_middleware(SynthesisMetricsMiddleware)
    app.add_api_route(
        "/metrics", metrics_endpoint, methods=["GET"], include_in_schema=False
    )
