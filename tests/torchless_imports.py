"""Isolated lightweight imports for tests that must not require Torch."""

from __future__ import annotations

from contextlib import contextmanager
import importlib.util
import sys
import types
from typing import Dict, Iterator

_MISSING = object()
_DEPENDENCY_MODULES = (
    "torch",
    "torchaudio",
    "chatterbox",
    "chatterbox.tts",
    "prometheus_client",
    "sse_starlette",
    "sse_starlette.sse",
)


def _torch_stub() -> types.ModuleType:
    module = types.ModuleType("torch")
    module.Tensor = object
    module.cuda = types.SimpleNamespace(
        is_available=lambda: False,
        empty_cache=lambda: None,
    )
    module.backends = types.SimpleNamespace()
    module.int16 = object()
    module.zeros = lambda *_args, **_kwargs: object()
    return module


def _torchaudio_stub() -> types.ModuleType:
    module = types.ModuleType("torchaudio")
    module.load = lambda *_args, **_kwargs: None
    module.save = lambda *_args, **_kwargs: None
    return module


def _chatterbox_stubs() -> tuple[types.ModuleType, types.ModuleType]:
    package = types.ModuleType("chatterbox")
    tts_module = types.ModuleType("chatterbox.tts")
    tts_module.ChatterboxTTS = type("ChatterboxTTS", (), {})
    return package, tts_module


def _prometheus_stub() -> types.ModuleType:
    module = types.ModuleType("prometheus_client")

    class NoOpCounter:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def inc(self, _amount: int | float = 1) -> None:
            pass

    module.Counter = NoOpCounter
    return module


def _sse_starlette_stubs() -> tuple[types.ModuleType, types.ModuleType]:
    package = types.ModuleType("sse_starlette")
    sse_module = types.ModuleType("sse_starlette.sse")
    sse_module.EventSourceResponse = type("EventSourceResponse", (), {})
    return package, sse_module


@contextmanager
def isolated_tts_imports() -> Iterator[None]:
    """Provide lightweight dependencies while preserving global import state."""

    saved_dependencies = {
        name: sys.modules.get(name, _MISSING) for name in _DEPENDENCY_MODULES
    }
    saved_app_modules = {
        name: module
        for name, module in tuple(sys.modules.items())
        if name == "app" or name.startswith("app.")
    }

    for name in saved_app_modules:
        sys.modules.pop(name, None)

    chatterbox_package, chatterbox_tts = _chatterbox_stubs()
    sse_starlette_package, sse_starlette_sse = _sse_starlette_stubs()
    sys.modules["torch"] = _torch_stub()
    sys.modules["torchaudio"] = _torchaudio_stub()
    sys.modules["chatterbox"] = chatterbox_package
    sys.modules["chatterbox.tts"] = chatterbox_tts
    sys.modules["prometheus_client"] = _prometheus_stub()
    sys.modules["sse_starlette"] = sse_starlette_package
    sys.modules["sse_starlette.sse"] = sse_starlette_sse

    try:
        yield
    finally:
        for name in tuple(sys.modules):
            if name == "app" or name.startswith("app."):
                sys.modules.pop(name, None)
        sys.modules.update(saved_app_modules)

        for name, module in saved_dependencies.items():
            if module is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def _is_missing(name: str) -> bool:
    if name in sys.modules:
        return False
    return importlib.util.find_spec(name) is None


@contextmanager
def stubbed_missing_model_dependencies() -> Iterator[None]:
    """Stub torch, torchaudio, chatterbox and sse_starlette only where this interpreter lacks them.

    Unlike isolated_tts_imports, prometheus_client stays real and the app modules
    imported inside stay in sys.modules afterwards: prometheus registers each
    metric once in one process-wide registry, and importing the same app module
    a second time raises "Duplicated timeseries in CollectorRegistry".
    """

    stubs: Dict[str, types.ModuleType] = {}
    if _is_missing("torch"):
        stubs["torch"] = _torch_stub()
    if _is_missing("torchaudio"):
        stubs["torchaudio"] = _torchaudio_stub()
    if _is_missing("chatterbox"):
        stubs["chatterbox"], stubs["chatterbox.tts"] = _chatterbox_stubs()
    if _is_missing("sse_starlette"):
        stubs["sse_starlette"], stubs["sse_starlette.sse"] = _sse_starlette_stubs()

    saved = {name: sys.modules.get(name, _MISSING) for name in stubs}
    sys.modules.update(stubs)
    try:
        yield
    finally:
        for name, module in saved.items():
            if module is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
