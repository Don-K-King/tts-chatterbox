"""The protected bundled voices and the voice-name rules around them.

Every case builds its voice library below tmp_path and deletes only files it
created there; a setup that fails halfway leaves tmp_path content only.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from tests.torchless_imports import isolated_tts_imports

with isolated_tts_imports():
    from app.api.endpoints import health, speech, status, voices
    from app.config import Config
    from app.core.voice_library import VoiceLibrary
    from app.core import voice_protection
    from app.core.voice_protection import (
        ProtectedVoiceError,
        ProtectedVoiceValidationError,
        VoiceManifestError,
        load_voice_manifest,
        parse_voice_manifest,
        validate_protected_voices,
    )
    from app.models.responses import HealthResponse, TTSStatusResponse


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield


@pytest.fixture
def alias_file(tmp_path, monkeypatch):
    """Point Config at an alias file of the given content."""

    def use(data) -> Path:
        path = tmp_path / "voice-aliases.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(Config, "VOICE_ALIASES_FILE", str(path))
        return path

    return use


ROOT = Path(__file__).resolve().parents[1]
# Neutral stand-ins for a deployment's bundled voices: two protected, one not.
PROTECTED_PAYLOADS = {"voice_one": b"RIFF-one" * 64, "voice_two": b"RIFF-two" * 32}
UNPROTECTED_PAYLOAD = b"RIFF-free" * 16


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(autouse=True)
def voice_manifest(tmp_path, monkeypatch):
    """Every case runs with a voice manifest of the stand-in voices."""

    path = tmp_path / "voices-manifest.json"
    entries = [
        {"file": f"{name}.wav", "sha256": _digest(data), "protected": True}
        for name, data in PROTECTED_PAYLOADS.items()
    ]
    entries.append({"file": "voice_free.wav", "sha256": _digest(UNPROTECTED_PAYLOAD), "protected": False})
    path.write_text(json.dumps(entries), encoding="utf-8")
    monkeypatch.setattr(Config, "VOICES_MANIFEST_FILE", str(path))
    return path


def _copy_protected_voices(target: Path) -> None:
    target.mkdir()
    for voice_name, data in PROTECTED_PAYLOADS.items():
        (target / f"{voice_name}.wav").write_bytes(data)


def _directory_snapshot(directory: Path) -> dict[str, tuple[str, int]]:
    return {
        path.name: (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_mtime_ns,
        )
        for path in directory.iterdir()
        if path.is_file()
    }


def _write_library_metadata(
    library_dir: Path,
    voices_metadata: dict[str, dict],
) -> Path:
    library_dir.mkdir(exist_ok=True)
    metadata_file = library_dir / "voices.json"
    metadata_file.write_text(
        json.dumps({"voices": voices_metadata, "version": "2.1"}, indent=2),
        encoding="utf-8",
    )
    return metadata_file


def _voice_metadata(name: str, path: Path, language: str = "en") -> dict:
    return {
        "name": name,
        "filename": path.name,
        "original_filename": path.name,
        "file_extension": ".wav",
        "file_size": path.stat().st_size if path.exists() else 0,
        "file_hash": "test",
        "upload_date": "2026-01-01T00:00:00",
        "path": str(path),
        "language": language,
        "aliases": [],
    }


def test_the_manifest_protects_exactly_its_protected_entries():
    assert dict(voice_protection.protected_voices()) == {
        name: _digest(data) for name, data in PROTECTED_PAYLOADS.items()
    }
    assert voice_protection.is_protected_voice("voice_one")
    assert not voice_protection.is_protected_voice("voice_free")


def test_without_a_manifest_nothing_is_protected(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "VOICES_MANIFEST_FILE", "")
    assert dict(voice_protection.protected_voices()) == {}
    validate_protected_voices(tmp_path)


@pytest.mark.parametrize(
    "data",
    [
        {},
        [{"file": "a.wav", "sha256": "0" * 64}],
        [{"file": "a.wav", "sha256": "0" * 64, "protected": "yes"}],
        [{"file": "a.mp3", "sha256": "0" * 64, "protected": True}],
        [{"file": "sub/a.wav", "sha256": "0" * 64, "protected": True}],
        [{"file": "a.wav", "sha256": "ABC", "protected": True}],
        [{"file": "a.wav", "sha256": "0" * 64, "protected": True}] * 2,
    ],
)
def test_a_malformed_manifest_is_refused(data):
    with pytest.raises(VoiceManifestError):
        parse_voice_manifest(data)


def test_an_unreadable_manifest_is_refused(tmp_path):
    with pytest.raises(VoiceManifestError, match="cannot read"):
        load_voice_manifest(str(tmp_path / "absent.json"))


def test_config_reads_the_manifest_path_from_the_environment():
    source = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
    assert "VOICES_MANIFEST_FILE = os.getenv('VOICES_MANIFEST_FILE', '')" in source


def test_startup_reads_the_manifest_before_it_seeds_the_library():
    source = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    lifespan = source[source.index("async def lifespan"):]
    assert 0 <= lifespan.index("protected_voices()") < lifespan.index("ensure_default_voices_seeded(")


def test_validate_protected_voices_accepts_exact_files_without_mutation(tmp_path):
    voice_dir = tmp_path / "voices"
    _copy_protected_voices(voice_dir)
    before = _directory_snapshot(voice_dir)

    validate_protected_voices(voice_dir)

    assert _directory_snapshot(voice_dir) == before


def test_validate_protected_voices_reports_missing_names_without_mutation(tmp_path):
    voice_dir = tmp_path / "voices"
    _copy_protected_voices(voice_dir)
    (voice_dir / "voice_one.wav").unlink()
    before = _directory_snapshot(voice_dir)

    with pytest.raises(ProtectedVoiceValidationError) as exc_info:
        validate_protected_voices(voice_dir)

    assert exc_info.value.missing == ("voice_one",)
    assert exc_info.value.changed == ()
    assert "missing: voice_one" in str(exc_info.value)
    assert _directory_snapshot(voice_dir) == before


def test_validate_protected_voices_reports_changed_names_without_mutation(tmp_path):
    voice_dir = tmp_path / "voices"
    _copy_protected_voices(voice_dir)
    (voice_dir / "voice_two.wav").write_bytes(b"tampered")
    before = _directory_snapshot(voice_dir)

    with pytest.raises(ProtectedVoiceValidationError) as exc_info:
        validate_protected_voices(voice_dir)

    assert exc_info.value.missing == ()
    assert exc_info.value.changed == ("voice_two",)
    assert "changed: voice_two" in str(exc_info.value)
    assert _directory_snapshot(voice_dir) == before


def test_validate_protected_voices_ignores_additional_user_voices(tmp_path):
    voice_dir = tmp_path / "voices"
    _copy_protected_voices(voice_dir)
    (voice_dir / "user_voice.wav").write_bytes(b"user-owned")
    before = _directory_snapshot(voice_dir)

    validate_protected_voices(voice_dir)

    assert _directory_snapshot(voice_dir) == before


def test_missing_protected_voice_is_not_removed_from_metadata_by_list_or_get(
    tmp_path,
):
    library_dir = tmp_path / "library"
    missing_path = library_dir / "voice_one.wav"
    metadata_file = _write_library_metadata(
        library_dir,
        {"voice_one": _voice_metadata("voice_one", missing_path, language="de")},
    )
    metadata_before = metadata_file.read_bytes()
    library = VoiceLibrary(library_dir=str(library_dir))

    listed = library.list_voices()
    path = library.get_voice_path("voice_one")
    info = library.get_voice_info("voice_one")

    assert listed == []
    assert path is None
    assert info is None
    assert "voice_one" in library._metadata["voices"]
    assert metadata_file.read_bytes() == metadata_before


def test_unknown_voice_keeps_existing_default_english_fallback(monkeypatch):
    class EmptyVoiceLibrary:
        def get_voice_path(self, _voice_name):
            return None

        def get_voice_language(self, _voice_name):
            return None

        def resolve_voice_name(self, _voice_name):
            return None

    monkeypatch.setattr(speech, "get_voice_library", EmptyVoiceLibrary)
    monkeypatch.setattr(Config, "VOICE_SAMPLE_PATH", "/configured/default.wav")

    assert speech.resolve_voice_path_and_language("unknown_pat") == (
        "/configured/default.wav",
        "en",
    )


def test_real_mapper_voice_takes_precedence_over_fallback(monkeypatch, alias_file):
    alias_file({"missing_en": {"language": "en"}})

    class PopulatedVoiceLibrary:
        def get_voice_path(self, voice_name):
            assert voice_name == "missing_en"
            return "/voices/real-en.wav"

        def get_voice_language(self, voice_name):
            assert voice_name == "missing_en"
            return "fr"

        def resolve_voice_name(self, _voice_name):
            return "real-en"

    monkeypatch.setattr(speech, "get_voice_library", PopulatedVoiceLibrary)

    assert speech.resolve_voice_path_and_language("missing_en") == (
        "/voices/real-en.wav",
        "fr",
    )


@pytest.mark.parametrize("operation", ("delete", "rename"))
def test_core_rejects_protected_voice_mutation(tmp_path, operation):
    library_dir = tmp_path / "library"
    voice_path = library_dir / "voice_one.wav"
    library_dir.mkdir()
    voice_path.write_bytes(b"protected")
    metadata_file = library_dir / "voices.json"
    metadata_file.write_text(
        json.dumps(
            {
                "voices": {
                    "voice_one": _voice_metadata("voice_one", voice_path, language="de")
                },
                "version": "2.1",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    before_metadata = metadata_file.read_bytes()
    library = VoiceLibrary(library_dir=str(library_dir))

    with pytest.raises(ProtectedVoiceError, match="voice_one"):
        if operation == "delete":
            library.delete_voice("voice_one")
        else:
            library.rename_voice("voice_one", "renamed")

    assert voice_path.read_bytes() == b"protected"
    assert metadata_file.read_bytes() == before_metadata


def test_core_rejects_rename_onto_protected_name_even_if_metadata_is_missing(
    tmp_path,
):
    library_dir = tmp_path / "library"
    user_path = library_dir / "user_voice.wav"
    library_dir.mkdir()
    user_path.write_bytes(b"user_voice")
    _write_library_metadata(
        library_dir,
        {"user_voice": _voice_metadata("user_voice", user_path)},
    )
    library = VoiceLibrary(library_dir=str(library_dir))

    with pytest.raises(ProtectedVoiceError, match="voice_one"):
        library.rename_voice("user_voice", "voice_one")

    assert user_path.exists()


def test_core_rejects_upload_onto_protected_name_without_writing(tmp_path):
    library_dir = tmp_path / "library"
    _write_library_metadata(library_dir, {})
    library = VoiceLibrary(library_dir=str(library_dir))

    with pytest.raises(ProtectedVoiceError, match="voice_one"):
        library.add_voice("voice_one", b"replacement", "replacement.wav", "de")

    assert not (library_dir / "voice_one.wav").exists()


def test_user_voice_remains_renameable_and_deletable(tmp_path):
    library_dir = tmp_path / "library"
    user_path = library_dir / "user_voice.wav"
    library_dir.mkdir()
    user_path.write_bytes(b"user_voice")
    _write_library_metadata(
        library_dir,
        {"user_voice": _voice_metadata("user_voice", user_path)},
    )
    library = VoiceLibrary(library_dir=str(library_dir))

    assert library.rename_voice("user_voice", "user_voice-renamed") is True
    renamed_path = library_dir / "user_voice-renamed.wav"
    assert renamed_path.exists()
    assert library.delete_voice("user_voice-renamed") is True
    assert not renamed_path.exists()


@pytest.mark.parametrize("voice_name", ("voice_one", "old_name"))
def test_core_rejects_protected_voice_language_update(tmp_path, voice_name, alias_file):
    alias_file({"old_name": {"voice": "voice_one"}})
    library_dir = tmp_path / "library"
    protected_path = library_dir / "voice_one.wav"
    library_dir.mkdir()
    protected_path.write_bytes(b"protected")
    _write_library_metadata(
        library_dir,
        {
            "voice_one": _voice_metadata(
                "voice_one",
                protected_path,
                language="de",
            )
        },
    )
    library = VoiceLibrary(library_dir=str(library_dir))

    with pytest.raises(ProtectedVoiceError, match="voice_one"):
        library.update_voice_language(voice_name, "fr")

    assert library.get_voice_language("voice_one") == "de"


def test_user_voice_language_remains_updateable(tmp_path):
    library_dir = tmp_path / "library"
    user_path = library_dir / "user_voice.wav"
    library_dir.mkdir()
    user_path.write_bytes(b"user_voice")
    _write_library_metadata(
        library_dir,
        {"user_voice": _voice_metadata("user_voice", user_path, language="en")},
    )
    library = VoiceLibrary(library_dir=str(library_dir))

    assert library.update_voice_language("user_voice", "fr") is True
    assert library.get_voice_language("user_voice") == "fr"


@pytest.mark.parametrize(
    ("endpoint", "args"),
    (
        (voices.delete_voice, ("voice_one",)),
        (voices.rename_voice, ("voice_one", "renamed")),
    ),
)
def test_api_returns_conflict_for_protected_voice_mutation(
    endpoint,
    args,
    monkeypatch,
):
    class ProtectedLibrary:
        def delete_voice(self, name):
            raise ProtectedVoiceError(name)

        def rename_voice(self, name, _new_name):
            raise ProtectedVoiceError(name)

    monkeypatch.setattr(voices, "get_voice_library", ProtectedLibrary)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(endpoint(*args))

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"]["type"] == "protected_voice_error"


@pytest.mark.parametrize("voice_name", ("voice_one", "old_name"))
def test_api_returns_conflict_for_protected_voice_language_update(
    voice_name,
    monkeypatch,
):
    class ProtectedLibrary:
        def update_voice_language(self, name, _language):
            raise ProtectedVoiceError("voice_one" if name == "old_name" else name)

    monkeypatch.setattr(voices, "get_voice_library", ProtectedLibrary)
    monkeypatch.setattr(voices, "is_multilingual", lambda: True)
    monkeypatch.setattr(
        voices,
        "get_supported_languages",
        lambda: {"de": "German", "fr": "French"},
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(voices.update_voice_language(voice_name, "fr"))

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"]["type"] == "protected_voice_error"


def test_startup_seeds_then_validates_before_model_initialization():
    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    lifespan = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "lifespan"
    )
    calls = [node for node in ast.walk(lifespan) if isinstance(node, ast.Call)]

    seed_call = next(
        call
        for call in calls
        if isinstance(call.func, ast.Name)
        and call.func.id == "ensure_default_voices_seeded"
    )
    validate_call = next(
        call
        for call in calls
        if isinstance(call.func, ast.Name)
        and call.func.id == "validate_protected_voices"
    )
    initialize_call = next(
        call
        for call in calls
        if isinstance(call.func, ast.Name) and call.func.id == "initialize_model"
    )

    assert seed_call.lineno < validate_call.lineno < initialize_call.lineno
    assert len(seed_call.keywords) == 1
    assert seed_call.keywords[0].arg == "force"
    assert isinstance(seed_call.keywords[0].value, ast.Constant)
    assert seed_call.keywords[0].value.value is False


def test_health_adds_model_info_without_changing_existing_contract(monkeypatch):
    expected_model_info = {"family": "chatterbox", "variant": "multilingual-v3"}
    monkeypatch.setattr(health, "get_model", lambda: object())
    monkeypatch.setattr(health, "get_device", lambda: "cpu")
    monkeypatch.setattr(health, "get_initialization_state", lambda: "ready")
    monkeypatch.setattr(health, "get_initialization_progress", lambda: "complete")
    monkeypatch.setattr(health, "get_initialization_error", lambda: None)
    monkeypatch.setattr(health, "get_memory_info", lambda: {})
    monkeypatch.setattr(health, "get_model_info", lambda: expected_model_info)

    result = asyncio.run(health.health_check()).model_dump()

    assert result["status"] == "healthy"
    assert result["model_loaded"] is True
    assert result["device"] == "cpu"
    assert result["initialization_state"] == "ready"
    assert result["model_info"] == expected_model_info
    assert HealthResponse(**result).model_dump()["model_info"] == expected_model_info


def test_status_adds_model_info_without_changing_existing_contract(monkeypatch):
    base_status = {
        "status": "idle",
        "is_processing": False,
        "request_id": None,
        "total_requests": 3,
        "message": "No active TTS requests",
    }
    expected_model_info = {"family": "chatterbox", "variant": "multilingual-v3"}
    expected_queue = {"capacity": 1, "active": 0, "queued": 0}
    monkeypatch.setattr(status, "get_tts_status", lambda: dict(base_status))
    monkeypatch.setattr(status, "get_model_info", lambda: expected_model_info)
    monkeypatch.setattr(
        status,
        "get_inference_queue_stats",
        lambda: expected_queue,
        raising=False,
    )

    result = asyncio.run(
        status.get_processing_status(
            include_memory=False,
            include_history=False,
            include_stats=False,
            history_limit=5,
        )
    )
    filtered = TTSStatusResponse(**result).model_dump()

    for key, value in base_status.items():
        assert result[key] == value
    assert result["model_info"] == expected_model_info
    assert filtered["model_info"] == expected_model_info
    assert result["inference_queue"] == expected_queue
    assert filtered["inference_queue"] == expected_queue


def test_existing_nested_status_payload_remains_valid_without_model_info():
    payload = {
        "status": "idle",
        "is_processing": False,
        "total_requests": 3,
    }

    model = TTSStatusResponse(**payload)

    assert model.status == payload["status"]
    assert model.is_processing is payload["is_processing"]
    assert model.total_requests == payload["total_requests"]


def test_supported_languages_preserve_required_22_code_minimum_without_zh():
    module_path = ROOT / "app/core/mtl.py"
    spec = importlib.util.spec_from_file_location("mtl_under_test", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    required = {
        "ar",
        "da",
        "de",
        "el",
        "en",
        "es",
        "fi",
        "fr",
        "he",
        "hi",
        "it",
        "ja",
        "ko",
        "ms",
        "nl",
        "no",
        "pl",
        "pt",
        "ru",
        "sv",
        "sw",
        "tr",
    }

    assert set(module.SUPPORTED_LANGUAGES) >= required
    assert "zh" not in module.SUPPORTED_LANGUAGES
