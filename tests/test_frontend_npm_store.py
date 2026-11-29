"""The admin frontend image installs its npm packages from the artefact store, never from the registry.

``frontend/package-lock.json`` pins every package with its registry URL and a
sha512 ``integrity``. The store item ``chatterbox-frontend-npm`` holds each of
those tarballs once (url, sha256, size and the lock's integrity in the
manifest, written by ``tools/artifact-store/lock-chatterbox-frontend.sh``);
``frontend/Dockerfile`` mounts it as the named context of the same name, adds
the tarballs to a scratch npm cache and runs ``npm ci --offline`` against it.

The pin cases run on an injected opener over tmp_path; the offline install
reads the real store (ARTIFACT_STORE, else ./artifact-store) and writes only
below tmp_path. On a failure halfway only files under tmp_path are left.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FETCH = REPO / "tools" / "artifact-store" / "fetch.py"
MANIFEST = REPO / "tools" / "artifact-store" / "manifest.json"
LOCK = REPO / "frontend" / "package-lock.json"
DOCKERFILE = REPO / "frontend" / "Dockerfile"
ITEM = "chatterbox-frontend-npm"
CONTEXT = "chatterbox-frontend-npm"
DEAD_PROXY = "http://127.0.0.1:9"

_spec = importlib.util.spec_from_file_location("artifact_store_fetch_npm", FETCH)
assert _spec and _spec.loader
fetch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch)


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: these cases need no server."""
    yield


def _item() -> dict:
    (item,) = [i for i in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"] if i["name"] == ITEM]
    return item


def _lock_tarballs() -> dict[str, str]:
    packages = json.loads(LOCK.read_text(encoding="utf-8"))["packages"]
    return {e["resolved"]: e["integrity"] for key, e in packages.items() if key and not e.get("link")}


def _integrity(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def _instructions(text: str) -> list[str]:
    """Dockerfile instructions with continuations joined and comments dropped."""

    joined, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        joined.append(current + line)
        current = ""
    if current:
        joined.append(current)
    return joined


# --- the store item against the lock ------------------------------------------


def test_the_npm_item_pins_every_package_of_the_lock_and_nothing_else():
    item = _item()
    files = {entry["url"]: entry for entry in item["files"]}
    assert set(files) == set(_lock_tarballs())
    for url, integrity in _lock_tarballs().items():
        assert files[url]["integrity"] == integrity, url
        assert files[url]["path"] == fetch.npm_store_path(url)


def test_the_npm_item_records_the_lock_it_was_pinned_from():
    """A lock edited without re-running lock-chatterbox-frontend.sh turns this red."""

    item = _item()
    assert item["lock"] == "frontend/package-lock.json"
    assert item["revision"] == "sha256:" + hashlib.sha256(LOCK.read_bytes()).hexdigest()
    assert item["layout"] == "plain"
    assert item["dir"] == "npm/chatterbox-frontend"
    assert item["build_contexts"] == {"chatterbox-frontend": [CONTEXT]}


# --- the Dockerfile -----------------------------------------------------------


def test_the_frontend_dockerfile_installs_only_offline_from_its_store_context():
    instructions = _instructions(DOCKERFILE.read_text(encoding="utf-8"))
    assert f"FROM scratch AS {CONTEXT}" in instructions, "the store context needs its empty stand-in stage"
    # Quoted text (the error hint) is no command.
    runs = [re.sub(r'"[^"]*"', '""', i) for i in instructions if i.upper().startswith("RUN ")]
    npm_runs = [i for i in runs if re.search(r"(?<![\w-])npm\s", i)]
    assert npm_runs, "no RUN calls npm - the scan read nothing"
    install = [i for i in npm_runs if re.search(r"\bnpm\s+(?:ci|install|i)\b", i)]
    assert len(install) == 1, install
    (install_run,) = install
    assert f"--mount=type=bind,from={CONTEXT}," in install_run
    assert re.search(r"\bnpm ci --offline --cache /\S+", install_run), install_run
    assert re.search(r"\bnpm cache add --offline --cache /\S+", install_run), install_run
    # Every npm command of the build runs offline: none of them may reach a registry.
    for command in re.findall(r"(?<![\w-])npm\s+[^;&|]+", " ".join(npm_runs)):
        if command.split()[1] in ("run", "--version"):
            continue
        assert "--offline" in command, command


# --- the offline install itself -------------------------------------------------


@pytest.mark.store
def test_frontend_build_needs_no_network(tmp_path):
    """The real lock, the real store, a dead proxy: npm finds every package in a
    cache built from the store tarballs alone, exactly as frontend/Dockerfile does."""

    npm = shutil.which("npm")
    if npm is None:
        pytest.fail("npm is not installed (node 24, the line of node:24-alpine)")
    store = Path(os.environ.get("ARTIFACT_STORE") or REPO / "artifact-store")
    item = _item()
    folder = store / item["dir"]
    tarballs = [folder / entry["path"] for entry in item["files"]]
    missing = [str(path) for path in tarballs if not path.is_file()]
    assert missing == [], "store incomplete: run tools/artifact-store/fetch.py ensure --item " + ITEM

    project = tmp_path / "frontend"
    project.mkdir()
    shutil.copyfile(REPO / "frontend" / "package.json", project / "package.json")
    shutil.copyfile(LOCK, project / "package-lock.json")
    userconfig = tmp_path / "npmrc"
    userconfig.write_text("", encoding="utf-8")
    cache = tmp_path / "npm-cache"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "npm_config_userconfig": str(userconfig),
        "npm_config_update_notifier": "false",
        "https_proxy": DEAD_PROXY,
        "http_proxy": DEAD_PROXY,
        "HTTPS_PROXY": DEAD_PROXY,
        "HTTP_PROXY": DEAD_PROXY,
    }
    added = subprocess.run(
        [npm, "cache", "add", "--offline", "--cache", str(cache), *map(str, tarballs)],
        cwd=project, env=env, capture_output=True, text=True, check=False, timeout=600,
    )
    assert added.returncode == 0, added.stderr[-2000:]
    done = subprocess.run(
        [npm, "ci", "--offline", "--cache", str(cache), "--ignore-scripts", "--no-audit", "--no-fund"],
        cwd=project, env=env, capture_output=True, text=True, check=False, timeout=600,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert (project / "node_modules" / "vite" / "package.json").is_file()
    assert (project / "node_modules" / "react" / "package.json").is_file()


# --- pin-npm --------------------------------------------------------------------


class _Opener:
    def __init__(self, payloads: dict[str, bytes]):
        self.payloads = payloads
        self.calls: list[str] = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.calls.append(url)
        assert request.get_header("User-agent") == "artifact-store/1"
        return io.BytesIO(self.payloads[url])


def _write_lock(path: Path, packages: dict[str, dict]) -> Path:
    lock = {"name": "demo", "lockfileVersion": 3, "requires": True,
            "packages": {"": {"name": "demo"}, **packages}}
    path.write_text(json.dumps(lock), encoding="utf-8")
    return path


def _demo(tmp_path, monkeypatch, packages, payloads, items=()):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 1, "items": list(items) or [_other_item()]}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(fetch, "REPO_ROOT", tmp_path)
    lock = _write_lock(tmp_path / "package-lock.json", packages)
    args = fetch.build_parser().parse_args([
        "pin-npm", "--name", "demo-npm", "--dir", "npm/demo", "--target", "demo-frontend",
        "--context", "demo-npm", "--lock", str(lock),
    ])
    store = tmp_path / "store"
    opener = _Opener(payloads)
    return args, store, opener, manifest


def _other_item() -> dict:
    return {"name": "other", "source": "https://example.invalid", "revision": "1", "layout": "plain",
            "dir": "other", "build_contexts": {"other": ["other"]},
            "files": [{"path": "a", "url": "https://example.invalid/a", "sha256": "0" * 64, "size": 1}]}


A_URL = "https://registry.npmjs.org/a/-/a-1.0.0.tgz"
S_URL = "https://registry.npmjs.org/@s/b/-/b-2.0.0.tgz"


def test_pin_npm_stores_each_tarball_under_its_registry_path_and_records_it(tmp_path, monkeypatch):
    payloads = {A_URL: b"a-tarball", S_URL: b"b-tarball"}
    packages = {
        "node_modules/a": {"version": "1.0.0", "resolved": A_URL, "integrity": _integrity(b"a-tarball")},
        "node_modules/@s/b": {"version": "2.0.0", "resolved": S_URL, "integrity": _integrity(b"b-tarball")},
        "node_modules/x/node_modules/a": {"version": "1.0.0", "resolved": A_URL, "integrity": _integrity(b"a-tarball")},
    }
    args, store, opener, manifest = _demo(tmp_path, monkeypatch, packages, payloads)
    fetch.pin_npm(args, store, opener=opener)

    assert sorted(opener.calls) == sorted(payloads)
    assert (store / "npm/demo/a/-/a-1.0.0.tgz").read_bytes() == b"a-tarball"
    assert (store / "npm/demo/@s/b/-/b-2.0.0.tgz").read_bytes() == b"b-tarball"
    written = json.loads(manifest.read_text(encoding="utf-8"))
    assert fetch.manifest_problems(written) == []
    (item,) = [i for i in written["items"] if i["name"] == "demo-npm"]
    assert item["source"] == "https://registry.npmjs.org"
    assert item["revision"] == "sha256:" + hashlib.sha256((tmp_path / "package-lock.json").read_bytes()).hexdigest()
    assert item["lock"] == "package-lock.json"
    assert item["build_contexts"] == {"demo-frontend": ["demo-npm"]}
    assert item["files"] == [
        {"path": "@s/b/-/b-2.0.0.tgz", "url": S_URL, "sha256": hashlib.sha256(b"b-tarball").hexdigest(),
         "size": 9, "integrity": _integrity(b"b-tarball")},
        {"path": "a/-/a-1.0.0.tgz", "url": A_URL, "sha256": hashlib.sha256(b"a-tarball").hexdigest(),
         "size": 9, "integrity": _integrity(b"a-tarball")},
    ]


def test_pin_npm_refuses_a_tarball_that_does_not_match_the_lock_and_keeps_no_file(tmp_path, monkeypatch):
    packages = {"node_modules/a": {"resolved": A_URL, "integrity": _integrity(b"expected")}}
    args, store, opener, manifest = _demo(tmp_path, monkeypatch, packages, {A_URL: b"tampered"})
    before = manifest.read_text(encoding="utf-8")
    with pytest.raises(fetch.StoreError, match="integrity"):
        fetch.pin_npm(args, store, opener=opener)
    assert [p for p in store.rglob("*") if p.is_file()] == []
    assert manifest.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "entry, message",
    [
        ({"resolved": "http://registry.npmjs.org/a/-/a-1.0.0.tgz", "integrity": _integrity(b"x")}, "https"),
        ({"resolved": "file:../a", "integrity": _integrity(b"x")}, "https"),
        ({"resolved": A_URL}, "sha512"),
        ({"resolved": A_URL, "integrity": "sha1-" + base64.b64encode(hashlib.sha1(b"x").digest()).decode()}, "sha512"),
    ],
)
def test_pin_npm_refuses_a_lock_entry_npm_ci_could_not_take_offline(tmp_path, monkeypatch, entry, message):
    args, store, opener, _manifest = _demo(tmp_path, monkeypatch, {"node_modules/a": entry}, {})
    with pytest.raises(fetch.StoreError, match=message):
        fetch.pin_npm(args, store, opener=opener)
    assert opener.calls == []


def test_a_present_tarball_is_checked_never_downloaded_again(tmp_path, monkeypatch):
    packages = {"node_modules/a": {"resolved": A_URL, "integrity": _integrity(b"a-tarball")}}
    args, store, opener, _manifest = _demo(tmp_path, monkeypatch, packages, {})
    target = store / "npm/demo/a/-/a-1.0.0.tgz"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"a-tarball")
    fetch.pin_npm(args, store, opener=opener)
    assert opener.calls == []
    target.write_bytes(b"changed")
    with pytest.raises(fetch.StoreError, match="present"):
        fetch.pin_npm(args, store, opener=opener)
    assert target.read_bytes() == b"changed"


def test_a_re_pin_removes_the_tarballs_of_replaced_versions_and_nothing_else(tmp_path, monkeypatch):
    new_url = "https://registry.npmjs.org/a/-/a-1.1.0.tgz"
    packages = {"node_modules/a": {"resolved": new_url, "integrity": _integrity(b"new")}}
    old_item = {
        "name": "demo-npm", "source": "https://registry.npmjs.org", "revision": "sha256:" + "0" * 64,
        "layout": "plain", "dir": "npm/demo", "lock": "package-lock.json",
        "build_contexts": {"demo-frontend": ["demo-npm"]},
        "files": [{"path": "a/-/a-1.0.0.tgz", "url": A_URL, "sha256": hashlib.sha256(b"old").hexdigest(),
                   "size": 3, "integrity": _integrity(b"old")}],
    }
    args, store, opener, _manifest = _demo(tmp_path, monkeypatch, packages, {new_url: b"new"},
                                           items=[old_item, _other_item()])
    old = store / "npm/demo/a/-/a-1.0.0.tgz"
    foreign = store / "npm/demo/notes.txt"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    foreign.write_bytes(b"not ours")
    fetch.pin_npm(args, store, opener=opener)
    assert not old.exists()
    assert foreign.read_bytes() == b"not ours"
    assert (store / "npm/demo/a/-/a-1.1.0.tgz").read_bytes() == b"new"


def test_an_npm_file_entry_carries_a_sha512_integrity_if_any():
    item = {**_other_item(), "files": [{**_other_item()["files"][0], "integrity": "md5-abc"}]}
    problems = fetch.manifest_problems({"schema_version": 1, "items": [item]})
    assert any("integrity" in p for p in problems), problems
