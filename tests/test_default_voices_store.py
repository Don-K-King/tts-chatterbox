"""The default voices: a store item without a public source, baked against the voice manifest.

The voice files are not in this repository. They are the store item
chatterbox-default-voices, whose files name the commit of this repository's
own history that held them; fetch.py restores a missing one from
there, never from the network. The image build copies them in with
scripts/bake_default_voices.py, which checks each against the voice manifest
the deployment passes as a build context.

Every case writes below tmp_path only (a throwaway git repository, a store, a
seed folder) and deletes nothing; a setup that fails halfway leaves tmp_path
content, which pytest manages.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FETCH = REPO / "tools" / "artifact-store" / "fetch.py"
MANIFEST = REPO / "tools" / "artifact-store" / "manifest.json"
BAKE = REPO / "scripts" / "bake_default_voices.py"
MODEL_DOCKERFILES = ("docker/Dockerfile.cpu", "docker/Dockerfile.blackwell")
ITEM = "chatterbox-default-voices"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch = _load("artifact_store_fetch_voices", FETCH)
baker = _load("bake_default_voices", BAKE)


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo.parent),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost",
    }
    done = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True,
                          check=True, timeout=60)
    return done.stdout.strip()


@pytest.fixture
def history(tmp_path):
    """A repository whose first commit holds two voices that its second removes."""

    repo = tmp_path / "repo"
    voices = repo / "assets" / "default-voices"
    voices.mkdir(parents=True)
    payloads = {"voice_a.wav": b"RIFF-a" * 100, "voice_b.wav": b"RIFF-b" * 50}
    for name, data in payloads.items():
        (voices / name).write_bytes(data)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "voices")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", "-r", "assets")
    _git(repo, "commit", "-q", "-m", "voices leave")
    return repo, commit, payloads


def _git_item(commit: str, payloads: dict[str, bytes], **extra) -> dict:
    item = {
        "name": "voices",
        "source": "git",
        "revision": commit,
        "layout": "plain",
        "dir": "demo/voices",
        "build_contexts": {"demo-target": ["demo-voices"]},
        "files": [
            {
                "path": name,
                "git": {"commit": commit, "path": f"assets/default-voices/{name}"},
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
            for name, data in payloads.items()
        ],
    }
    item.update(extra)
    return item


def _no_network(*_args, **_kwargs):
    raise AssertionError("a git-sourced file must never be downloaded")


# --- fetch.py: files without a public source -------------------------------------


def test_a_missing_git_file_is_restored_from_the_history_and_verified(history, tmp_path):
    repo, commit, payloads = history
    item = _git_item(commit, payloads)
    assert fetch.manifest_problems({"schema_version": 1, "items": [item]}) == []
    store = tmp_path / "store"

    fetch.ensure([item], store, log=lambda _m: None, opener=_no_network, repo_root=repo)

    for name, data in payloads.items():
        assert (store / "demo/voices" / name).read_bytes() == data
    assert not list((store / "demo/voices").glob("*.part"))
    # Present and recorded: a second run reads no history.
    fetch.ensure([item], store, log=lambda _m: None, opener=_no_network, repo_root=tmp_path / "absent")


def test_a_git_file_without_its_history_names_its_commit_and_has_no_download(history, tmp_path):
    _repo, commit, payloads = history
    item = _git_item(commit, payloads)
    with pytest.raises(fetch.StoreError, match=rf"no public source.*{commit[:12]}"):
        fetch.ensure([item], tmp_path / "store", log=lambda _m: None, opener=_no_network,
                     repo_root=tmp_path / "not-a-repo")


def test_a_git_file_that_differs_from_its_pin_is_refused_and_leaves_nothing(history, tmp_path):
    repo, commit, payloads = history
    item = _git_item(commit, payloads)
    item["files"][0]["sha256"] = "0" * 64
    store = tmp_path / "store"
    with pytest.raises(fetch.StoreError, match="sha256"):
        fetch.ensure([item], store, log=lambda _m: None, opener=_no_network, repo_root=repo)
    assert not (store / "demo/voices" / item["files"][0]["path"]).exists()
    assert not list((store / "demo/voices").glob("*.part"))


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda item: item["files"][0].update(url="https://example.invalid/x"), "exactly one of url and git"),
        (lambda item: item["files"][0].update(git={"commit": "main", "path": "a.wav"}), "40-hex"),
        (lambda item: item["files"][0].update(git={"commit": "a" * 40, "path": "../a.wav"}), "git.path"),
        (lambda item: item["files"][0].update(git={"commit": "a" * 40}), "git must hold"),
        (lambda item: item.update(source="https://example.invalid/x"), "source git"),
        (lambda item: item.update(layout="wheelhouse", resolved="2026-11-22"), "wheelhouse"),
    ],
)
def test_a_defective_git_entry_is_named_by_its_defect(mutate, message):
    item = _git_item("a" * 40, {"voice_a.wav": b"a", "voice_b.wav": b"b"})
    mutate(item)
    problems = fetch.manifest_problems({"schema_version": 1, "items": [item]})
    assert any(message in problem for problem in problems), problems


def test_an_https_item_cannot_name_source_git():
    item = _git_item("a" * 40, {"voice_a.wav": b"a"})
    item["files"][0].pop("git")
    item["files"][0]["url"] = "https://example.invalid/voice_a.wav"
    problems = fetch.manifest_problems({"schema_version": 1, "items": [item]})
    assert any("source git" in problem for problem in problems), problems


# --- the item in this repository's manifest --------------------------------------


def _manifest_item() -> dict:
    (item,) = [i for i in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"] if i["name"] == ITEM]
    return item


def test_the_default_voices_item_comes_from_one_commit_of_this_history():
    item = _manifest_item()
    assert item["source"] == "git"
    assert re.fullmatch(r"[0-9a-f]{40}", item["revision"])
    assert item["layout"] == "plain"
    assert item["dir"] == "chatterbox/default-voices"
    assert item["build_contexts"] == {
        "chatterbox-cpu": ["chatterbox-default-voices"],
        "chatterbox-gpu": ["chatterbox-default-voices"],
    }
    assert item["files"], "the item lists no voice"
    for entry in item["files"]:
        assert "url" not in entry, entry["path"]
        assert entry["path"].endswith(".wav") and "/" not in entry["path"], entry["path"]
        assert entry["git"] == {"commit": item["revision"], "path": f"assets/default-voices/{entry['path']}"}


@pytest.mark.store
def test_every_default_voice_restores_from_its_pinned_commit_of_this_history(tmp_path):
    """The fill path fetch.py takes for a missing voice, run against the
    history that holds the voices: a pin to a commit that history no
    longer holds (a rewritten history changes every hash) fails here, not at
    the next fill. A clone does not hold it, so the case is a `store` case:
    tools/check.sh deselects it on a CI runner. The tests run on a commit
    export without .git; tools/check.sh passes SOURCE_CHECKOUT, the checkout
    itself unless the caller names another one (a one-commit checkout must
    name a checkout of the full history)."""

    checkout = Path(os.environ.get("SOURCE_CHECKOUT") or REPO)
    if not (checkout / ".git").exists():
        pytest.fail(f"{checkout} has no history - name a checkout of the history that holds "
                    "the default voices through SOURCE_CHECKOUT")
    for entry in _manifest_item()["files"]:
        target = tmp_path / entry["path"]
        fetch.restore_from_git(checkout, entry["git"], target, entry["size"], entry["sha256"])
        assert target.stat().st_size == entry["size"], entry["path"]


def test_the_history_case_is_deselected_where_no_store_is():
    """A CI runner has no store and its clone no full history: the gate's
    `-m "not store"` must leave the history case out there."""

    marks = getattr(test_every_default_voice_restores_from_its_pinned_commit_of_this_history, "pytestmark", [])
    assert "store" in {mark.name for mark in marks}


def test_no_voice_file_is_part_of_the_repository():
    """The tests run on an export of the commit: what is here is what git tracks."""

    assert sorted(p.name for p in (REPO / "assets" / "default-voices").glob("*.wav")) == []


# --- the bake step ----------------------------------------------------------------


def _manifest_file(tmp_path: Path, payloads: dict[str, bytes], protected: bool = True) -> Path:
    path = tmp_path / "voices-manifest.json"
    path.write_text(json.dumps([
        {"file": name, "sha256": hashlib.sha256(data).hexdigest(), "protected": protected}
        for name, data in payloads.items()
    ]), encoding="utf-8")
    return path


def _source(tmp_path: Path, payloads: dict[str, bytes]) -> Path:
    source = tmp_path / "context"
    source.mkdir()
    for name, data in payloads.items():
        (source / name).write_bytes(data)
    return source


def test_the_bake_copies_exactly_the_manifest_voices(tmp_path):
    payloads = {"voice_a.wav": b"a" * 10, "voice_b.wav": b"b" * 20}
    source = _source(tmp_path, {**payloads, "stray.wav": b"x"})
    target = tmp_path / "seed"
    target.mkdir()
    (target / "voices.json").write_text("{}", encoding="utf-8")

    assert baker.main(["--source", str(source), "--manifest", str(_manifest_file(tmp_path, payloads)),
                       "--target", str(target)]) == 0

    assert sorted(p.name for p in target.iterdir()) == ["voice_a.wav", "voice_b.wav", "voices.json"]
    for name, data in payloads.items():
        assert (target / name).read_bytes() == data


@pytest.mark.parametrize("defect", ["missing", "changed"])
def test_the_bake_stops_before_copying_when_a_voice_is_missing_or_changed(tmp_path, defect, capsys):
    payloads = {"voice_a.wav": b"a" * 10, "voice_b.wav": b"b" * 20}
    present = dict(payloads)
    if defect == "missing":
        present.pop("voice_b.wav")
    else:
        present["voice_b.wav"] = b"tampered"
    source = _source(tmp_path, present)
    target = tmp_path / "seed"

    assert baker.main(["--source", str(source), "--manifest", str(_manifest_file(tmp_path, payloads)),
                       "--target", str(target)]) == 1

    assert "voice_b.wav" in capsys.readouterr().err
    assert not target.exists()


@pytest.mark.parametrize(
    "data",
    [{}, [{"file": "a.wav", "sha256": "0" * 64}], [{"file": "../a.wav", "sha256": "0" * 64, "protected": True}],
     [{"file": "a.wav", "sha256": "abc", "protected": True}]],
)
def test_the_bake_refuses_a_malformed_manifest(tmp_path, data):
    manifest = tmp_path / "voices-manifest.json"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(baker.BakeError):
        baker.bake(_source(tmp_path, {}), manifest, tmp_path / "seed")


# --- the images ---------------------------------------------------------------------


@pytest.mark.parametrize("name", MODEL_DOCKERFILES)
def test_each_model_image_bakes_the_voices_against_the_manifest_of_its_build_context(name):
    text = (REPO / name).read_text(encoding="utf-8")
    for stage in ("chatterbox-default-voices", "chatterbox-voices-manifest"):
        assert re.search(rf"(?m)^FROM scratch AS {stage}$", text), stage
    (copy,) = re.findall(r"(?m)^COPY --from=chatterbox-voices-manifest (\S+) (\S+)$", text)
    assert copy[0] == "voices-manifest.json"
    assert re.search(rf"(?m)^ENV VOICES_MANIFEST_FILE={re.escape(copy[1])}$", text)
    bake = re.search(
        r"(?m)^RUN --mount=type=bind,from=chatterbox-default-voices,target=(\S+) \\\n"
        r"\s+python /usr/local/bin/bake_default_voices\.py --source (\S+) --manifest (\S+) --target (\S+)$",
        text,
    )
    assert bake, "no RUN bakes the default voices from their build context"
    assert bake.group(2) == bake.group(1) and bake.group(3) == copy[1]
    assert bake.group(4) == "/app/assets/default-voices"
    assert "COPY scripts/bake_default_voices.py /usr/local/bin/bake_default_voices.py" in text
    # After the seed metadata: the seed folder of the image is then complete.
    assert text.index("COPY assets/default-voices/ ./assets/default-voices/") < bake.start()
