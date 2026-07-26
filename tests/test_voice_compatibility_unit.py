"""Focused tests for the protected Client voice compatibility boundary."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib.util
import json
import shutil
from pathlib import Path

import pytest
from fastapi import HTTPException

from tests.torchless_imports import isolated_tts_imports

with isolated_tts_imports():
    from app.api.endpoints import health, speech, status, voices
    from app.config import Config
    from app.core.voice_library import VoiceLibrary
    from app.core.voice_protection import (
        PROTECTED_VOICE_HASHES,
        ProtectedVoiceError,
        ProtectedVoiceValidationError,
        validate_protected_voices,
    )
    from app.models.responses import HealthResponse, TTSStatusResponse


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_VOICE_DIR = ROOT / "assets" / "default-voices"
EXPECTED_PROTECTED_VOICE_HASHES = {
    "ar_pat": "2f37af9bea1502a5eb6af9e7cd9497d7feec4101c42a7a974e4a8e3f2e5da9f8",
    "da_pat": "8e9e317cc49c1ff27d3a33fea1e100c5f274b31463c5293b1133d6e3a15a6220",
    "de_pat1": "65d9a67c65cd2b4ed4b492c48453c1376e1c4d1111bd6cf4dcce767ecff0a580",
    "el_pat": "c8d0ea459d896f354ec89aa514491f7ae670e1d97a0a3a234739b955c1c54f40",
    "es_pat": "0941c016e3df99a2f44091ba3d0855bebe8968b95a111e03084b2dea76dfbf62",
    "fi_pat": "4fd33906ae685b8127e6330a47e6dc4af007fac6b238bedb501fb5b666b15364",
    "fr_pat": "ddc05a0a3c8f7a10e80496b4d9461f6b6295fa27c4ab0815acfd25347ffbd487",
    "he_pat": "232924a9e4844fe7d1278650032215c22baaf6bddd4bc33aa8031418f23f310a",
    "hi_pat": "f2a1d18739bb17c188820756b7868ba60aee87efe1950dd8b93ca9a881bdf492",
    "it_pat": "d62a9de89fcb901e45d8d0a9e2525494156bb9b064d34140e65dd40af7c1951d",
    "ja_pat": "62f70c286aba8b9a0112fc066c146c00a454c514d632fdcefc4101cc37c9a8e7",
    "nl_pat": "87adeef80ab9ef2c8bbe8207750edd530890ba558b4ef418ee7b36e1cd2cd007",
    "no_pat": "b052408ab10fd3e4ee04e5db61eabce5f889c181801de60d4f4b17f7fc136cf3",
    "pl_pat": "f8eb4f1797534b89fb360510b739b9039e3622ab8855084979873bab3c67d747",
    "pt_pat": "08418dc0a51b38e9bd74b8bd19ad92c2258bc53feb94d85171a5450e11a5354a",
    "ru_pat": "f84cf7110b1724f7de8381efb7bd81ae7178033936817ee4a6b3efa59c50b400",
    "tr_pat": "8b36c483c8631161963ad07fbcf069c2be186e1e3003f85798b341c36c1c4676",
}


def _copy_protected_voices(target: Path) -> None:
    target.mkdir()
    for voice_name in EXPECTED_PROTECTED_VOICE_HASHES:
        shutil.copy2(DEFAULT_VOICE_DIR / f"{voice_name}.wav", target)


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


def test_protected_voice_manifest_pins_exact_names_and_sha256_values():
    assert PROTECTED_VOICE_HASHES == EXPECTED_PROTECTED_VOICE_HASHES


def test_protected_voice_manifest_matches_bundled_assets():
    actual = {
        path.stem: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in DEFAULT_VOICE_DIR.glob("*.wav")
    }

    assert actual == EXPECTED_PROTECTED_VOICE_HASHES


def test_validate_protected_voices_accepts_exact_files_without_mutation(tmp_path):
    voice_dir = tmp_path / "voices"
    _copy_protected_voices(voice_dir)
    before = _directory_snapshot(voice_dir)

    validate_protected_voices(voice_dir)

    assert _directory_snapshot(voice_dir) == before


def test_validate_protected_voices_reports_missing_names_without_mutation(tmp_path):
    voice_dir = tmp_path / "voices"
    _copy_protected_voices(voice_dir)
    (voice_dir / "de_pat1.wav").unlink()
    before = _directory_snapshot(voice_dir)

    with pytest.raises(ProtectedVoiceValidationError) as exc_info:
        validate_protected_voices(voice_dir)

    assert exc_info.value.missing == ("de_pat1",)
    assert exc_info.value.changed == ()
    assert "missing: de_pat1" in str(exc_info.value)
    assert _directory_snapshot(voice_dir) == before


def test_validate_protected_voices_reports_changed_names_without_mutation(tmp_path):
    voice_dir = tmp_path / "voices"
    _copy_protected_voices(voice_dir)
    (voice_dir / "fr_pat.wav").write_bytes(b"tampered")
    before = _directory_snapshot(voice_dir)

    with pytest.raises(ProtectedVoiceValidationError) as exc_info:
        validate_protected_voices(voice_dir)

    assert exc_info.value.missing == ()
    assert exc_info.value.changed == ("fr_pat",)
    assert "changed: fr_pat" in str(exc_info.value)
    assert _directory_snapshot(voice_dir) == before


def test_validate_protected_voices_ignores_additional_user_voices(tmp_path):
    voice_dir = tmp_path / "voices"
    _copy_protected_voices(voice_dir)
    (voice_dir / "speaker_voice.wav").write_bytes(b"user-owned")
    before = _directory_snapshot(voice_dir)

    validate_protected_voices(voice_dir)

    assert _directory_snapshot(voice_dir) == before


def test_missing_protected_voice_is_not_removed_from_metadata_by_list_or_get(
    tmp_path,
):
    library_dir = tmp_path / "library"
    missing_path = library_dir / "de_pat1.wav"
    metadata_file = _write_library_metadata(
        library_dir,
        {"de_pat1": _voice_metadata("de_pat1", missing_path, language="de")},
    )
    metadata_before = metadata_file.read_bytes()
    library = VoiceLibrary(library_dir=str(library_dir))

    listed = library.list_voices()
    path = library.get_voice_path("de_pat1")
    info = library.get_voice_info("de_pat1")

    assert listed == []
    assert path is None
    assert info is None
    assert "de_pat1" in library._metadata["voices"]
    assert metadata_file.read_bytes() == metadata_before


def test_compatibility_alias_resolves_in_populated_volume_without_persistence(
    tmp_path,
    monkeypatch,
):
    library_dir = tmp_path / "library"
    german_path = library_dir / "de_pat1.wav"
    user_path = library_dir / "speaker.wav"
    library_dir.mkdir()
    german_path.write_bytes(b"german")
    user_path.write_bytes(b"speaker")
    metadata_file = library_dir / "voices.json"
    metadata_file.write_text(
        json.dumps(
            {
                "voices": {
                    "de_pat1": _voice_metadata("de_pat1", german_path, language="de"),
                    "speaker": _voice_metadata("speaker", user_path, language="en"),
                },
                "version": "2.1",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    metadata_before = metadata_file.read_bytes()
    library = VoiceLibrary(library_dir=str(library_dir))
    monkeypatch.setattr(speech, "get_voice_library", lambda: library)

    voice_path, language = speech.resolve_voice_path_and_language("de_pat")

    assert voice_path == str(german_path)
    assert language == "de"
    assert not (library_dir / "de_pat.wav").exists()
    assert metadata_file.read_bytes() == metadata_before


@pytest.mark.parametrize("voice_name", ("en_pat", "ko_pat", "ms_pat", "sv_pat"))
def test_missing_mapper_voice_uses_default_prompt_and_exact_language(
    voice_name,
    monkeypatch,
    caplog,
):
    class EmptyVoiceLibrary:
        def get_voice_path(self, _voice_name):
            return None

        def get_voice_language(self, _voice_name):
            return None

        def resolve_voice_name(self, _voice_name):
            return None

    fallback_path = "/configured/fallback.wav"
    monkeypatch.setattr(speech, "get_voice_library", EmptyVoiceLibrary)
    monkeypatch.setattr(Config, "VOICE_SAMPLE_PATH", fallback_path)

    with caplog.at_level("INFO", logger=speech.__name__):
        result = speech.resolve_voice_path_and_language(voice_name)

    assert result == (fallback_path, voice_name.removesuffix("_pat"))
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event", None) == "voice_fallback"
    )
    assert record.levelname == "WARNING"
    assert "voice_fallback" in record.getMessage()
    assert f"requested_voice={voice_name}" in record.getMessage()
    assert f"resolved_language={voice_name.removesuffix('_pat')}" in record.getMessage()
    assert record.requested_voice == voice_name
    assert record.resolved_language == voice_name.removesuffix("_pat")
    assert record.fallback_path == fallback_path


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


def test_real_mapper_voice_takes_precedence_over_fallback(monkeypatch):
    class PopulatedVoiceLibrary:
        def get_voice_path(self, voice_name):
            assert voice_name == "en_pat"
            return "/voices/real-en.wav"

        def get_voice_language(self, voice_name):
            assert voice_name == "en_pat"
            return "fr"

        def resolve_voice_name(self, _voice_name):
            return "real-en"

    monkeypatch.setattr(speech, "get_voice_library", PopulatedVoiceLibrary)

    assert speech.resolve_voice_path_and_language("en_pat") == (
        "/voices/real-en.wav",
        "fr",
    )


@pytest.mark.parametrize("operation", ("delete", "rename"))
def test_core_rejects_protected_voice_mutation(tmp_path, operation):
    library_dir = tmp_path / "library"
    voice_path = library_dir / "de_pat1.wav"
    library_dir.mkdir()
    voice_path.write_bytes(b"protected")
    metadata_file = library_dir / "voices.json"
    metadata_file.write_text(
        json.dumps(
            {
                "voices": {
                    "de_pat1": _voice_metadata("de_pat1", voice_path, language="de")
                },
                "version": "2.1",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    before_metadata = metadata_file.read_bytes()
    library = VoiceLibrary(library_dir=str(library_dir))

    with pytest.raises(ProtectedVoiceError, match="de_pat1"):
        if operation == "delete":
            library.delete_voice("de_pat1")
        else:
            library.rename_voice("de_pat1", "renamed")

    assert voice_path.read_bytes() == b"protected"
    assert metadata_file.read_bytes() == before_metadata


def test_core_rejects_rename_onto_protected_name_even_if_metadata_is_missing(
    tmp_path,
):
    library_dir = tmp_path / "library"
    user_path = library_dir / "speaker.wav"
    library_dir.mkdir()
    user_path.write_bytes(b"speaker")
    _write_library_metadata(
        library_dir,
        {"speaker": _voice_metadata("speaker", user_path)},
    )
    library = VoiceLibrary(library_dir=str(library_dir))

    with pytest.raises(ProtectedVoiceError, match="de_pat1"):
        library.rename_voice("speaker", "de_pat1")

    assert user_path.exists()


def test_core_rejects_upload_onto_protected_name_without_writing(tmp_path):
    library_dir = tmp_path / "library"
    _write_library_metadata(library_dir, {})
    library = VoiceLibrary(library_dir=str(library_dir))

    with pytest.raises(ProtectedVoiceError, match="de_pat1"):
        library.add_voice("de_pat1", b"replacement", "replacement.wav", "de")

    assert not (library_dir / "de_pat1.wav").exists()


def test_user_voice_remains_renameable_and_deletable(tmp_path):
    library_dir = tmp_path / "library"
    user_path = library_dir / "speaker.wav"
    library_dir.mkdir()
    user_path.write_bytes(b"speaker")
    _write_library_metadata(
        library_dir,
        {"speaker": _voice_metadata("speaker", user_path)},
    )
    library = VoiceLibrary(library_dir=str(library_dir))

    assert library.rename_voice("speaker", "speaker-renamed") is True
    renamed_path = library_dir / "speaker-renamed.wav"
    assert renamed_path.exists()
    assert library.delete_voice("speaker-renamed") is True
    assert not renamed_path.exists()


@pytest.mark.parametrize("voice_name", ("de_pat1", "de_pat"))
def test_core_rejects_protected_voice_language_update(tmp_path, voice_name):
    library_dir = tmp_path / "library"
    protected_path = library_dir / "de_pat1.wav"
    library_dir.mkdir()
    protected_path.write_bytes(b"protected")
    _write_library_metadata(
        library_dir,
        {
            "de_pat1": _voice_metadata(
                "de_pat1",
                protected_path,
                language="de",
            )
        },
    )
    library = VoiceLibrary(library_dir=str(library_dir))

    with pytest.raises(ProtectedVoiceError, match="de_pat1"):
        library.update_voice_language(voice_name, "fr")

    assert library.get_voice_language("de_pat1") == "de"


def test_user_voice_language_remains_updateable(tmp_path):
    library_dir = tmp_path / "library"
    user_path = library_dir / "speaker.wav"
    library_dir.mkdir()
    user_path.write_bytes(b"speaker")
    _write_library_metadata(
        library_dir,
        {"speaker": _voice_metadata("speaker", user_path, language="en")},
    )
    library = VoiceLibrary(library_dir=str(library_dir))

    assert library.update_voice_language("speaker", "fr") is True
    assert library.get_voice_language("speaker") == "fr"


@pytest.mark.parametrize(
    ("endpoint", "args"),
    (
        (voices.delete_voice, ("de_pat1",)),
        (voices.rename_voice, ("de_pat1", "renamed")),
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


@pytest.mark.parametrize("voice_name", ("de_pat1", "de_pat"))
def test_api_returns_conflict_for_protected_voice_language_update(
    voice_name,
    monkeypatch,
):
    class ProtectedLibrary:
        def update_voice_language(self, name, _language):
            raise ProtectedVoiceError("de_pat1" if name == "de_pat" else name)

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
