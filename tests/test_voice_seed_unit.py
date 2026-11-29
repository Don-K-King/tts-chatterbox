"""The voice seed copies the image's seed folder into the runtime voice library.

Its errors and log lines are English like every other output of the service.
Every case points the seed folder and the voice library at folders below
tmp_path; the one case with force=True clears only that tmp library. A setup
that fails halfway leaves files only below tmp_path.
"""

from __future__ import annotations

import json

import pytest

from tests.torchless_imports import isolated_tts_imports

with isolated_tts_imports():
    from app.core import voice_seed


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield


@pytest.fixture
def folders(tmp_path, monkeypatch):
    source = tmp_path / "seed"
    library = tmp_path / "library"
    monkeypatch.setattr(voice_seed, "_get_default_assets_dir", lambda: source)
    monkeypatch.setattr(voice_seed.Config, "VOICE_LIBRARY_DIR", str(library))
    return source, library


def _seed(source, voices):
    source.mkdir()
    (source / "voices.json").write_text(json.dumps({"voices": voices}), encoding="utf-8")
    for entry in voices.values():
        (source / entry["filename"]).write_bytes(b"RIFF")


def test_a_seed_copies_the_voices_and_points_the_metadata_at_the_library(folders, capsys):
    source, library = folders
    _seed(source, {"voice_one": {"filename": "voice_one.wav"}})

    assert voice_seed.ensure_default_voices_seeded() is True

    metadata = json.loads((library / "voices.json").read_text(encoding="utf-8"))
    assert metadata["voices"]["voice_one"]["path"] == str((library / "voice_one.wav").resolve())
    assert (library / "voice_one.wav").read_bytes() == b"RIFF"
    assert "written" in capsys.readouterr().out


def test_a_populated_library_is_left_alone(folders, capsys):
    source, library = folders
    _seed(source, {"voice_one": {"filename": "voice_one.wav"}})
    library.mkdir()
    (library / "mine.wav").write_bytes(b"own")

    assert voice_seed.ensure_default_voices_seeded() is False
    assert sorted(p.name for p in library.iterdir()) == ["mine.wav"]
    assert "already holds files - seed skipped" in capsys.readouterr().out


def test_force_replaces_the_library_with_the_seed(folders):
    source, library = folders
    _seed(source, {"voice_one": {"filename": "voice_one.wav"}})
    library.mkdir()
    (library / "mine.wav").write_bytes(b"own")

    assert voice_seed.ensure_default_voices_seeded(force=True) is True
    assert sorted(p.name for p in library.iterdir()) == ["voice_one.wav", "voices.json"]


def test_no_seed_folder_skips_with_an_english_line(folders, capsys):
    assert voice_seed.ensure_default_voices_seeded() is False
    assert "no seed folder" in capsys.readouterr().out


def test_a_seed_folder_without_metadata_is_named(folders, capsys):
    source, _library = folders
    source.mkdir()
    assert voice_seed.ensure_default_voices_seeded() is False
    assert "voices.json not found" in capsys.readouterr().out


@pytest.mark.parametrize(
    "metadata, message",
    [
        ({"voices": []}, "must hold a 'voices' object"),
        ({"voices": {"voice_one": "x"}}, "invalid entry for voice 'voice_one'"),
        ({"voices": {"voice_one": {}}}, "needs 'filename' or 'path'"),
    ],
)
def test_malformed_metadata_is_refused_in_english(tmp_path, metadata, message):
    with pytest.raises(ValueError, match=message):
        voice_seed._update_metadata_paths(metadata, tmp_path)
