"""The voice alias file (VOICE_ALIASES_FILE) and how speech resolves through it.

Every case writes its alias file and voice library below tmp_path and deletes
nothing; a setup that fails halfway leaves only tmp_path content, which pytest
manages. Names are neutral stand-ins: the aliases a deployment ships live with
that deployment, not here.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.torchless_imports import isolated_tts_imports

with isolated_tts_imports():
    from app.api.endpoints import speech
    from app.config import Config
    from app.core import voice_aliases
    from app.core.voice_aliases import (
        VoiceAliasError,
        load_voice_aliases,
        parse_voice_aliases,
    )
    from app.core.voice_library import VoiceLibrary


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield


def _write(tmp_path: Path, data, name: str = "voice-aliases.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def alias_file(tmp_path, monkeypatch):
    """Point Config at an alias file of the given content."""

    def use(data) -> Path:
        path = _write(tmp_path, data)
        monkeypatch.setattr(Config, "VOICE_ALIASES_FILE", str(path))
        return path

    return use


def _library(tmp_path: Path, voices: dict[str, str]) -> VoiceLibrary:
    library_dir = tmp_path / "library"
    library_dir.mkdir()
    metadata = {}
    for name, language in voices.items():
        path = library_dir / f"{name}.wav"
        path.write_bytes(name.encode())
        metadata[name] = {
            "name": name,
            "filename": path.name,
            "original_filename": path.name,
            "file_extension": ".wav",
            "file_size": path.stat().st_size,
            "file_hash": "test",
            "upload_date": "2026-01-01T00:00:00",
            "path": str(path),
            "language": language,
            "aliases": [],
        }
    (library_dir / "voices.json").write_text(
        json.dumps({"voices": metadata, "version": "2.1"}), encoding="utf-8"
    )
    return VoiceLibrary(library_dir=str(library_dir))


# --- the file ----------------------------------------------------------------


def test_unset_path_means_no_aliases():
    assert load_voice_aliases("").names() == frozenset()
    assert load_voice_aliases(None).names() == frozenset()


def test_the_two_kinds_are_read_apart(tmp_path):
    aliases = load_voice_aliases(
        str(
            _write(
                tmp_path,
                {
                    "old_name": {"voice": "voice_one"},
                    "missing_en": {"language": "en"},
                },
            )
        )
    )
    assert dict(aliases.voices) == {"old_name": "voice_one"}
    assert dict(aliases.languages) == {"missing_en": "en"}
    assert aliases.names() == {"old_name", "missing_en"}


def test_the_read_aliases_cannot_be_changed_afterwards(tmp_path):
    aliases = load_voice_aliases(
        str(_write(tmp_path, {"old_name": {"voice": "voice_one"}}))
    )
    with pytest.raises(TypeError):
        aliases.voices["other"] = "voice_two"  # type: ignore[index]


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"a": "voice_one"},
        {"a": {}},
        {"a": {"voice": "x", "language": "en"}},
        {"a": {"speaker": "x"}},
        {"a": {"voice": ""}},
        {"a": {"voice": " x"}},
        {"a": {"voice": "a"}},
        {"a/b": {"voice": "x"}},
        {"a": {"language": "EN"}},
        {"a": {"language": "english"}},
        {"a": {"language": 1}},
        {"a": {"voice": "b"}, "b": {"voice": "c"}},
    ],
)
def test_a_malformed_file_is_refused(data):
    with pytest.raises(VoiceAliasError):
        parse_voice_aliases(data)


def test_a_set_path_that_cannot_be_read_is_refused(tmp_path):
    with pytest.raises(VoiceAliasError, match="cannot read"):
        load_voice_aliases(str(tmp_path / "absent.json"))
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(VoiceAliasError, match="cannot read"):
        load_voice_aliases(str(broken))


def test_config_reads_the_path_from_the_environment():
    source = (Path(__file__).resolve().parents[1] / "app" / "config.py").read_text(
        encoding="utf-8"
    )
    assert "VOICE_ALIASES_FILE = os.getenv('VOICE_ALIASES_FILE', '')" in source


def test_the_service_names_no_alias_itself():
    """The aliases are deployment data: no module of the service carries one."""

    root = Path(__file__).resolve().parents[1] / "app"
    hits = [
        p
        for p in root.rglob("*.py")
        if "_ALIASES: Final" in p.read_text(encoding="utf-8")
    ]
    assert hits == []


# --- resolution ----------------------------------------------------------------


def test_a_voice_alias_resolves_to_its_library_voice_without_writing(
    tmp_path, alias_file, monkeypatch
):
    alias_file({"old_name": {"voice": "voice_one"}})
    library = _library(tmp_path, {"voice_one": "de", "user_voice": "en"})
    metadata = Path(library.library_dir) / "voices.json"
    before = metadata.read_bytes()
    monkeypatch.setattr(speech, "get_voice_library", lambda: library)

    voice_path, language = speech.resolve_voice_path_and_language("old_name")

    assert voice_path == str(Path(library.library_dir) / "voice_one.wav")
    assert language == "de"
    assert library.resolve_voice_name("old_name") == "voice_one"
    assert "old_name" in library.get_all_voice_names()
    assert not (Path(library.library_dir) / "old_name.wav").exists()
    assert metadata.read_bytes() == before


def test_a_voice_alias_whose_voice_is_absent_does_not_resolve(tmp_path, alias_file):
    alias_file({"old_name": {"voice": "voice_one"}})
    library = _library(tmp_path, {"user_voice": "en"})

    assert library.resolve_voice_name("old_name") is None
    assert "old_name" not in library.get_all_voice_names()


def test_a_language_alias_uses_the_default_prompt_in_its_language(
    alias_file, monkeypatch, caplog
):
    alias_file({"missing_ko": {"language": "ko"}})

    class EmptyVoiceLibrary:
        def get_voice_path(self, _name):
            return None

        def get_voice_language(self, _name):
            return None

        def resolve_voice_name(self, _name):
            return None

    monkeypatch.setattr(speech, "get_voice_library", EmptyVoiceLibrary)
    monkeypatch.setattr(Config, "VOICE_SAMPLE_PATH", "/configured/fallback.wav")

    with caplog.at_level("INFO", logger=speech.__name__):
        result = speech.resolve_voice_path_and_language("missing_ko")

    assert result == ("/configured/fallback.wav", "ko")
    (record,) = [
        r for r in caplog.records if getattr(r, "event", None) == "voice_fallback"
    ]
    assert record.levelname == "WARNING"
    assert record.requested_voice == "missing_ko"
    assert record.resolved_language == "ko"


def test_without_an_alias_file_an_unknown_name_keeps_the_english_default(monkeypatch):
    monkeypatch.setattr(Config, "VOICE_ALIASES_FILE", "")

    class EmptyVoiceLibrary:
        def get_voice_path(self, _name):
            return None

        def get_voice_language(self, _name):
            return None

        def resolve_voice_name(self, _name):
            return None

    monkeypatch.setattr(speech, "get_voice_library", EmptyVoiceLibrary)
    monkeypatch.setattr(Config, "VOICE_SAMPLE_PATH", "/configured/default.wav")

    assert speech.resolve_voice_path_and_language("missing_ko") == (
        "/configured/default.wav",
        "en",
    )


@pytest.mark.parametrize("operation", ("add", "rename", "alias"))
def test_a_voice_alias_name_is_reserved_in_the_library(tmp_path, alias_file, operation):
    alias_file({"old_name": {"voice": "voice_one"}})
    library = _library(tmp_path, {"voice_one": "de", "user_voice": "en"})

    with pytest.raises(FileExistsError, match="reserved"):
        if operation == "add":
            library.add_voice("old_name", b"x", "x.wav", "de")
        elif operation == "rename":
            library.rename_voice("user_voice", "old_name")
        else:
            library.add_alias("user_voice", "old_name")
    assert not (Path(library.library_dir) / "old_name.wav").exists()


def test_the_aliases_are_read_once_per_path(tmp_path, monkeypatch):
    first = _write(tmp_path, {"a": {"voice": "x"}}, "first.json")
    second = _write(tmp_path, {"b": {"voice": "y"}}, "second.json")
    monkeypatch.setattr(Config, "VOICE_ALIASES_FILE", str(first))
    assert voice_aliases.get_voice_aliases(Config.VOICE_ALIASES_FILE).names() == {"a"}
    first.write_text("{", encoding="utf-8")  # a second read would now fail
    assert voice_aliases.get_voice_aliases(Config.VOICE_ALIASES_FILE).names() == {"a"}
    monkeypatch.setattr(Config, "VOICE_ALIASES_FILE", str(second))
    assert voice_aliases.get_voice_aliases(Config.VOICE_ALIASES_FILE).names() == {"b"}


# --- the images ------------------------------------------------------------------

MODEL_DOCKERFILES = ("docker/Dockerfile.cpu", "docker/Dockerfile.blackwell")


@pytest.mark.parametrize("name", MODEL_DOCKERFILES)
def test_each_model_image_bakes_the_alias_file_of_its_build_context(name):
    """The deployment's aliases come in as the named build context
    chatterbox-voice-aliases; without it the empty stand-in stage makes the COPY
    fail, so no image is built without them."""

    text = (Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8")
    assert re.search(r"(?m)^FROM scratch AS chatterbox-voice-aliases$", text)
    (copy,) = re.findall(
        r"(?m)^COPY --from=chatterbox-voice-aliases (\S+) (\S+)$", text
    )
    assert copy[0] == "voice-aliases.json"
    assert re.search(rf"(?m)^ENV VOICE_ALIASES_FILE={re.escape(copy[1])}$", text)


def test_startup_reads_the_aliases_before_it_seeds_the_library():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(
        encoding="utf-8"
    )
    lifespan = source[source.index("async def lifespan") :]
    assert (
        0
        <= lifespan.index("get_voice_aliases(Config.VOICE_ALIASES_FILE)")
        < lifespan.index("ensure_default_voices_seeded(")
    )
