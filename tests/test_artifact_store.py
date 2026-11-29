"""The artefact store: every model, archive, wheel and npm package an image bakes, pinned, fetched once.

The running service never opens an internet connection, and a build must not
depend on Hugging Face, GitHub, PyPI, the PyTorch index or the npm registry
staying reachable. Everything the three images of this repository bake
therefore sits in ``artifact-store/`` (gitignored,
never pushed) at the revision ``tools/artifact-store/manifest.json`` pins, with
its sha256 and size; ``tools/artifact-store/fetch.py`` downloads only what is
missing and refuses a present file that does not match. The lock-side rules
of the wheelhouses live in tests/test_python_locks.py, those of the npm item
in tests/test_frontend_npm_store.py.

No network and no store needed: downloads go through an injected opener over
a temporary store.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FETCH = REPO / "tools" / "artifact-store" / "fetch.py"
MANIFEST = REPO / "tools" / "artifact-store" / "manifest.json"

_spec = importlib.util.spec_from_file_location("artifact_store_fetch", FETCH)
assert _spec and _spec.loader
fetch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch)


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield

# Every build target, with the named contexts its Dockerfile mounts: the model
# images their weights, the PKUSEG model, their Python wheels, the source
# archive of the pinned chatterbox commit and the default voices; the frontend
# its npm packages.
# Spelled out rather than read from the manifest: an expectation derived from
# the file under test agrees with any edit, a deletion included.
MODEL_CONTEXTS = {
    "chatterbox-model", "pkuseg-model", "chatterbox-wheels", "chatterbox-src", "chatterbox-default-voices",
}
TARGET_CONTEXTS = {
    "chatterbox-cpu": MODEL_CONTEXTS,
    "chatterbox-gpu": MODEL_CONTEXTS,
    "chatterbox-frontend": {"chatterbox-frontend-npm"},
}
# Target -> context -> the item that feeds it. Both model images run Python
# 3.11; the CPU wheelhouse carries torch +cpu, the GPU one torch +cu128.
TARGET_ITEMS = {
    "chatterbox-cpu": {
        "chatterbox-model": "chatterbox-v3", "pkuseg-model": "pkuseg-spacy-ontonotes",
        "chatterbox-wheels": "chatterbox-wheels-cpu", "chatterbox-src": "chatterbox-src",
        "chatterbox-default-voices": "chatterbox-default-voices",
    },
    "chatterbox-gpu": {
        "chatterbox-model": "chatterbox-v3", "pkuseg-model": "pkuseg-spacy-ontonotes",
        "chatterbox-wheels": "chatterbox-wheels-gpu", "chatterbox-src": "chatterbox-src",
        "chatterbox-default-voices": "chatterbox-default-voices",
    },
    "chatterbox-frontend": {"chatterbox-frontend-npm": "chatterbox-frontend-npm"},
}
# The two Dockerfiles of the model targets (chatterbox-gpu builds from
# Dockerfile.blackwell) and every Dockerfile that installs the pinned chatterbox
# source archive.
MODEL_DOCKERFILE_KEYS = ("docker/Dockerfile.blackwell", "docker/Dockerfile.cpu")
ARCHIVE_DOCKERFILES = 2


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_the_manifest_is_well_formed():
    assert fetch.manifest_problems(_manifest()) == []


def test_every_hugging_face_file_resolves_at_the_pinned_commit():
    """`resolve/main/` is exactly the moving target the store exists to stop."""

    for item in _manifest()["items"]:
        if not item["source"].startswith("https://huggingface.co/"):
            continue
        repo = item["source"].removeprefix("https://huggingface.co/")
        assert re.fullmatch(r"[0-9a-f]{40}", item["revision"]), item["name"]
        prefix = f"https://huggingface.co/{repo}/resolve/{item['revision']}/"
        for entry in item["files"]:
            assert entry["url"].startswith(prefix), (item["name"], entry["url"])


def test_every_wheel_names_its_fixed_version_in_its_url():
    wheelhouses = [item for item in _manifest()["items"] if item["layout"] == "wheelhouse"]
    assert sorted(i["name"] for i in wheelhouses) == ["chatterbox-wheels-cpu", "chatterbox-wheels-gpu"]
    for item in wheelhouses:
        for entry in item["files"]:
            # A wheel's version is part of its file name, which the url ends in.
            assert fetch.url_file_name(entry["url"]) == entry["path"], (item["name"], entry["url"])


def test_the_manifest_feeds_exactly_the_three_targets_and_their_contexts():
    provided: dict[str, set[str]] = {}
    for item in _manifest()["items"]:
        for target, contexts in item["build_contexts"].items():
            provided.setdefault(target, set()).update(contexts)
    assert provided == TARGET_CONTEXTS


def test_each_target_gets_the_items_of_its_image():
    given: dict[str, dict[str, str]] = {}
    for item in _manifest()["items"]:
        for target, contexts in item["build_contexts"].items():
            for context in contexts:
                given.setdefault(target, {})[context] = item["name"]
    assert given == TARGET_ITEMS


def test_every_github_file_is_pinned_to_a_fixed_release_or_commit():
    """`archive/main.tar.gz` or a `latest` release is the moving target the store exists to stop."""

    for item in _manifest()["items"]:
        if not item["source"].startswith("https://github.com/"):
            continue
        for entry in item["files"]:
            assert item["revision"] in entry["url"], (item["name"], entry["url"])
            assert "/latest/" not in entry["url"] and "/main." not in entry["url"], entry["url"]


def test_the_model_revision_written_into_the_build_files_matches_the_manifest():
    items = {item["name"]: item for item in _manifest()["items"]}
    model = items["chatterbox-v3"]
    (weights,) = [e for e in model["files"] if e["path"] == "t3_mtl23ls_v3.safetensors"]
    for key in MODEL_DOCKERFILE_KEYS:
        text = (REPO / key).read_text(encoding="utf-8")
        assert f"--revision {model['revision']}" in text, key
        assert f"--expected-sha256 {weights['sha256']}" in text, key


def test_the_chatterbox_archive_is_pinned_alike_in_the_manifest_and_every_chatterbox_build_file():
    """chatterbox-src is pinned by hand: its commit and sha256 also stand in
    docker/chatterbox-upstream.txt, the `test -f` of both Dockerfiles and
    scripts/patch_chatterbox_metadata.py. A commit moved in one place only
    would otherwise fail late, in the image build."""

    item = {i["name"]: i for i in _manifest()["items"]}["chatterbox-src"]
    commit = item["revision"]
    (entry,) = item["files"]
    assert re.fullmatch(r"[0-9a-f]{40}", commit), commit
    assert entry["path"] == f"chatterbox-{commit}.tar.gz"
    assert entry["url"] == f"{item['source']}/archive/{commit}.tar.gz"

    requirements = [
        line for line in (REPO / "docker" / "chatterbox-upstream.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert requirements == [
        f"chatterbox-tts @ file:///store/chatterbox-src/{entry['path']} --hash=sha256:{entry['sha256']}"
    ]
    dockerfiles = sorted((REPO / "docker").glob("Dockerfile*"))
    assert len(dockerfiles) == ARCHIVE_DOCKERFILES, dockerfiles
    for dockerfile in dockerfiles:
        archives = re.findall(r"/store/chatterbox-src/(\S+)", dockerfile.read_text(encoding="utf-8"))
        assert archives == [entry["path"]], (dockerfile.name, archives)
    patch = (REPO / "scripts" / "patch_chatterbox_metadata.py").read_text(encoding="utf-8")
    assert re.search(rf'(?m)^UPSTREAM_COMMIT = "{commit}"$', patch)
    assert re.search(rf'(?m)^UPSTREAM_ARCHIVE_SHA256 = "{entry["sha256"]}"$', patch)


def test_the_store_root_follows_artifact_store(monkeypatch, tmp_path):
    """The build host runs fetch.py from a commit export and passes the
    checkout's store as ARTIFACT_STORE; it refuses any context path outside it."""

    monkeypatch.setenv("ARTIFACT_STORE", str(tmp_path))
    assert fetch.store_root() == tmp_path.resolve()
    monkeypatch.delenv("ARTIFACT_STORE")
    assert fetch.store_root() == REPO / "artifact-store"


def test_contexts_print_folders_inside_the_given_store(tmp_path):
    """What the build host reads: one name=path line per context, every path
    in ARTIFACT_STORE. The files are planted with their pinned sha256 by an
    injected opener, so nothing is downloaded."""

    (item,) = [i for i in _manifest()["items"] if i["name"] == "chatterbox-v3"]
    small = {**item, "files": [dict(e) for e in item["files"] if e["size"] < 1_000_000]}
    assert small["files"], "no model file below 1 MB - the case would plant nothing"
    payloads = {}
    for entry in small["files"]:
        data = entry["path"].encode()
        entry.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        payloads[entry["url"]] = data
    manifest = {"schema_version": 1, "items": [small]}
    fetch.ensure(fetch.select_items(manifest, targets=["chatterbox-cpu"]), tmp_path, log=lambda _m: None,
                 opener=_Opener(payloads))
    pairs = fetch.contexts_for(manifest, "chatterbox-cpu", tmp_path)
    assert sorted(name for name, _path in pairs) == ["chatterbox-model"]
    assert all(path.is_relative_to(tmp_path) and path.is_dir() for _name, path in pairs)
    assert sorted(p.name for p in (tmp_path / item["dir"]).iterdir()) == sorted(e["path"] for e in small["files"])


def test_no_request_names_a_product():
    """A generic User-Agent: the store and the registry see a tool, not who runs it."""

    request = fetch._request("https://huggingface.co/x/resolve/" + "a" * 40 + "/y")
    assert request.get_header("User-agent") == "artifact-store/1"


# --- fetch.py behaviour -----------------------------------------------------


class _Response(io.BytesIO):
    def __init__(self, payload: bytes, status: int = 200):
        super().__init__(payload)
        self.status = status


class _Opener:
    """Serves payloads by URL, honouring a Range header like a CDN does."""

    def __init__(self, payloads: dict[str, bytes]):
        self.payloads = payloads
        self.calls: list[tuple[str, str | None]] = []

    def __call__(self, request, timeout):
        url = request.full_url
        offset_header = request.get_header("Range")
        self.calls.append((url, offset_header))
        payload = self.payloads[url]
        if offset_header:
            offset = int(offset_header.removeprefix("bytes=").rstrip("-"))
            return _Response(payload[offset:], 206)
        return _Response(payload)


def _item(payloads: dict[str, bytes], layout: str = "plain", **extra) -> dict:
    files = [
        {
            "path": url.rsplit("/", 1)[1],
            "url": url,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
        for url, data in payloads.items()
    ]
    item = {
        "name": "demo",
        "source": "https://example.invalid/demo",
        "revision": "a" * 40,
        "layout": layout,
        "dir": "demo/item",
        "build_contexts": {"demo-target": ["demo-model"]},
        "files": files,
    }
    item.update(extra)
    return item


PAYLOADS = {
    "https://example.invalid/a/model.bin": b"weights" * 1000,
    "https://example.invalid/a/config.json": b'{"x": 1}',
}


def test_a_missing_file_is_downloaded_verified_and_never_fetched_again(tmp_path):
    item = _item(PAYLOADS)
    opener = _Opener(PAYLOADS)
    fetch.ensure([item], tmp_path, log=lambda _m: None, opener=opener)
    assert (tmp_path / "demo/item/model.bin").read_bytes() == PAYLOADS["https://example.invalid/a/model.bin"]
    assert len(opener.calls) == 2

    fetch.ensure([item], tmp_path, log=lambda _m: None, opener=opener)
    fetch.ensure([item], tmp_path, full_verify=True, log=lambda _m: None, opener=opener)
    assert len(opener.calls) == 2


def test_a_present_file_that_does_not_match_stops_the_run_and_is_kept(tmp_path):
    item = _item(PAYLOADS)
    target = tmp_path / "demo/item/model.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"tampered")
    with pytest.raises(fetch.StoreError, match="sha256"):
        fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_Opener(PAYLOADS))
    assert target.read_bytes() == b"tampered"


def test_a_changed_source_is_refused_and_leaves_no_file(tmp_path):
    item = _item(PAYLOADS)
    changed = {url: data.upper() for url, data in PAYLOADS.items()}
    with pytest.raises(fetch.StoreError, match="source changed"):
        fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_Opener(changed))
    assert not (tmp_path / "demo/item/model.bin").exists()
    assert list((tmp_path / "demo/item").glob("*.part")) == []


def test_an_interrupted_download_resumes_from_its_part_file(tmp_path):
    url = "https://example.invalid/a/model.bin"
    item = _item({url: PAYLOADS[url]})
    part = tmp_path / "demo/item/model.bin.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(PAYLOADS[url][:1234])
    opener = _Opener(PAYLOADS)
    fetch.ensure([item], tmp_path, log=lambda _m: None, opener=opener)
    assert opener.calls == [(url, "bytes=1234-")]
    assert (tmp_path / "demo/item/model.bin").read_bytes() == PAYLOADS[url]


def test_a_source_that_delivers_more_than_pinned_is_refused(tmp_path):
    url = "https://example.invalid/a/model.bin"
    item = _item({url: PAYLOADS[url]})
    with pytest.raises(fetch.StoreError, match="more than the pinned"):
        fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_Opener({url: PAYLOADS[url] + b"x"}))


def test_an_hf_cache_item_answers_its_ref_with_the_bare_commit(tmp_path):
    """huggingface_hub reads refs/<ref> with a bare read(): a newline would name no snapshot."""

    item = _item(PAYLOADS, layout="hf-cache", ref="main")
    fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_Opener(PAYLOADS))
    assert (tmp_path / "demo/item/refs/main").read_bytes() == b"a" * 40
    assert (tmp_path / "demo/item/snapshots" / ("a" * 40) / "model.bin").is_file()


def test_contexts_name_each_mount_of_a_target_with_its_store_folder(tmp_path):
    manifest = {"schema_version": 1, "items": [_item(PAYLOADS)]}
    assert fetch.contexts_for(manifest, "demo-target", tmp_path) == [("demo-model", tmp_path / "demo/item")]
    with pytest.raises(fetch.StoreError, match="no manifest item"):
        fetch.select_items(manifest, targets=["backend"])


def test_the_wheel_platforms_reach_from_the_given_glibc_down_to_the_legacy_tags():
    """pip download widens no explicit manylinux_2_36 to older tags itself: given
    only that one, pip 24.0 found no wheel for brotli 1.2.1 (manylinux2014 only)."""

    platforms = fetch.manylinux_platforms("2.36")
    assert platforms[0] == "manylinux_2_36_x86_64"
    assert "manylinux_2_17_x86_64" in platforms and "manylinux_2_5_x86_64" in platforms
    assert platforms[-3:] == ["manylinux2014_x86_64", "manylinux2010_x86_64", "manylinux1_x86_64"]
    with pytest.raises(fetch.StoreError):
        fetch.manylinux_platforms("2.12")


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda item: item.update(revision="main", layout="hf-cache", ref="main"), "40-hex"),
        (lambda item: item.update(dir="../outside"), "inside the store"),
        (lambda item: item["files"][0].update(url="http://example.invalid/x"), "https"),
        (lambda item: item["files"][0].update(sha256="abc"), "sha256"),
        (lambda item: item["files"][0].update(size=0), "size"),
        (lambda item: item["files"][1].update(path=item["files"][0]["path"]), "duplicate"),
        (lambda item: item.update(layout="wheelhouse"), "a wheelhouse file is a .whl"),
        (lambda item: item.update(layout="wheelhouse"), "resolved: YYYY-MM-DD"),
        (lambda item: item.update(layout="wheelhouse", resolved="20.11.2026"), "resolved: YYYY-MM-DD"),
        (lambda item: item.update(layout="wheelhouse", resolved="2026-02-30"), "resolved: YYYY-MM-DD"),
    ],
)
def test_a_defective_manifest_is_named_by_its_defect(mutate, message):
    item = _item(PAYLOADS)
    mutate(item)
    problems = fetch.manifest_problems({"schema_version": 1, "items": [item]})
    assert any(message in problem for problem in problems), problems


def _wheelhouse_item(*files: tuple[str, str], **extra) -> dict:
    item = _item({}, layout="wheelhouse", resolved="2026-11-22", **extra)
    item["files"] = [{"path": path, "url": url, "sha256": "b" * 64, "size": 1} for path, url in files]
    return item


def test_a_wheelhouse_file_is_named_as_its_percent_decoded_url_ends():
    """The PyTorch index spells the local version's '+' as %2B in its links."""

    url = "https://download-r2.pytorch.org/whl/cpu/torch-2.7.0%2Bcpu-cp311-cp311-manylinux_2_28_x86_64.whl"
    assert fetch.url_file_name(url) == "torch-2.7.0+cpu-cp311-cp311-manylinux_2_28_x86_64.whl"
    item = _wheelhouse_item((fetch.url_file_name(url), url))
    assert fetch.manifest_problems({"schema_version": 1, "items": [item]}) == []
    item["files"][0]["path"] = "torch-2.7.0-cp311-cp311-manylinux_2_28_x86_64.whl"
    assert fetch.manifest_problems({"schema_version": 1, "items": [item]})


def test_a_wheelhouse_holds_an_sdist_only_for_a_project_it_names_as_wheel_less():
    sdist = "antlr4-python3-runtime-4.9.3.tar.gz"
    url = f"https://files.pythonhosted.org/packages/3e/38/x/{sdist}"
    named = _wheelhouse_item((sdist, url), sdists=["antlr4_python3_runtime"])
    assert fetch.manifest_problems({"schema_version": 1, "items": [named]}) == []
    unnamed = _wheelhouse_item((sdist, url))
    problems = fetch.manifest_problems({"schema_version": 1, "items": [unnamed]})
    assert any("the sdist of a project in sdists" in problem for problem in problems), problems
    assert fetch.sdist_name(sdist) == "antlr4-python3-runtime"
    assert fetch.sdist_name("pkg-1.0-py3-none-any.whl") is None


def test_index_for_names_https_indexes_only():
    item = _wheelhouse_item(index_for={"torch": "http://download.pytorch.org/whl/cpu"})
    item["files"] = [{"path": "a-1-py3-none-any.whl", "url": "https://x.invalid/a-1-py3-none-any.whl",
                      "sha256": "b" * 64, "size": 1}]
    problems = fetch.manifest_problems({"schema_version": 1, "items": [item]})
    assert any("index_for" in problem for problem in problems), problems
    with pytest.raises(fetch.StoreError, match="--index-for"):
        fetch.parse_index_for(["torch"])
    assert fetch.parse_index_for(["Torch_Audio=https://download.pytorch.org/whl/cpu/"]) == {
        "torch-audio": "https://download.pytorch.org/whl/cpu"
    }


def test_each_project_is_asked_of_one_index_only():
    """Given PyPI and the PyTorch index together, the resolver took requests
    2.28.1 and urllib3 1.26.13 from the PyTorch mirror; split, each index
    answers only for its own projects."""

    lock = (
        "torch==2.7.0+cpu --hash=sha256:" + "a" * 64 + "\n"
        "requests==2.34.2 --hash=sha256:" + "b" * 64 + "\n"
        "torchaudio==2.7.0+cpu --hash=sha256:" + "c" * 64 + "\n"
    )
    index = "https://download.pytorch.org/whl/cpu"
    groups = fetch.split_by_index(lock, {"torch": index, "torchaudio": index})
    assert set(groups) == {index, None}
    assert [line.split("==")[0] for line in groups[index].split()[::2]] == ["torch", "torchaudio"]
    assert groups[None].startswith("requests==2.34.2 ")


def _report_runner(seen: list, installs: list[dict]):
    def runner(command, check):
        seen.append((command, Path(command[command.index("-r") + 1]).read_text(encoding="utf-8")))
        Path(command[command.index("--report") + 1]).write_text(json.dumps({"install": installs}), encoding="utf-8")
        return type("Done", (), {"returncode": 0})()

    return runner


def _install(name: str, url: str, sha256: str) -> dict:
    return {"metadata": {"name": name}, "download_info": {"url": url, "archive_info": {"hashes": {"sha256": sha256}}}}


TORCH_URL = "https://download-r2.pytorch.org/whl/cpu/torch-2.7.0%2Bcpu-cp311-cp311-manylinux_2_28_x86_64.whl"


def test_the_report_names_each_picked_file_with_its_url_and_sha256(tmp_path):
    """pip picks from the bare requirements - a --hash would switch on its
    hash-checking mode, which downloads every file in full instead of reading
    its PEP 658 metadata (measured: 4.80 GB into ~/.cache/pip) - and the
    sha256 it reports is checked against the lock's hashes here."""

    lock = tmp_path / "lock.txt"
    lock.write_text(f"torch==2.7.0+cpu --hash=sha256:{'c' * 64} --hash=sha256:{'d' * 64}\n", encoding="utf-8")
    seen: list = []
    runner = _report_runner(seen, [_install("torch", TORCH_URL, "d" * 64)])

    files = fetch.report_files(lock, "3.11", "2.35", "https://download.pytorch.org/whl/cpu",
                               ["antlr4-python3-runtime"], runner=runner)

    assert files == [{"path": "torch-2.7.0+cpu-cp311-cp311-manylinux_2_28_x86_64.whl", "url": TORCH_URL,
                      "sha256": "d" * 64}]
    ((command, requirements),) = seen
    assert requirements == "torch==2.7.0+cpu\n"
    assert {"--dry-run", "--no-deps", "--no-cache-dir", "--only-binary=:all:"} <= set(command)
    assert "--require-hashes" not in command
    assert command[command.index("--no-binary") + 1] == "antlr4-python3-runtime"
    assert command[command.index("--index-url") + 1] == "https://download.pytorch.org/whl/cpu"
    assert command[command.index("--abi") + 1] == "cp311"
    assert "manylinux_2_35_x86_64" in command and "manylinux_2_36_x86_64" not in command


def test_a_picked_file_whose_sha256_the_lock_does_not_list_stops_the_pin(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text(f"torch==2.7.0+cpu --hash=sha256:{'c' * 64}\n", encoding="utf-8")
    runner = _report_runner([], [_install("torch", TORCH_URL, "d" * 64)])

    with pytest.raises(fetch.StoreError, match="sha256 the lock does not list"):
        fetch.report_files(lock, "3.11", "2.35", None, [], runner=runner)


def test_a_report_that_skips_a_locked_package_stops_the_pin(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text(
        f"torch==2.7.0+cpu --hash=sha256:{'d' * 64}\nnumpy==1.26.4 --hash=sha256:{'e' * 64}\n", encoding="utf-8"
    )
    runner = _report_runner([], [_install("torch", TORCH_URL, "d" * 64)])

    with pytest.raises(fetch.StoreError, match=r"misses \['numpy'\]"):
        fetch.report_files(lock, "3.11", "2.35", None, [], runner=runner)


def test_a_lock_entry_without_a_hash_stops_the_pin(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text("torch==2.7.0+cpu\n", encoding="utf-8")

    with pytest.raises(fetch.StoreError, match="names no sha256"):
        fetch.report_files(lock, "3.11", "2.35", None, [], runner=_report_runner([], []))


def test_a_report_without_a_hashed_https_file_stops_the_pin(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text(f"local==1 --hash=sha256:{'a' * 64}\n", encoding="utf-8")
    runner = _report_runner([], [{"metadata": {"name": "local"},
                                  "download_info": {"url": "file:///x/local-1.tar.gz", "archive_info": {}}}])

    with pytest.raises(fetch.StoreError, match="no https file with a sha256"):
        fetch.report_files(lock, "3.11", "2.36", None, [], runner=runner)


def _store_with_pip_wheel(tmp_path: Path, filename: str, payload: bytes = b"pip wheel", sha256: str | None = None):
    store = tmp_path / "store"
    (store / "python" / "tools").mkdir(parents=True)
    (store / "python" / "tools" / filename).write_bytes(payload)
    item = _wheelhouse_item((filename, f"https://files.pythonhosted.org/packages/x/{filename}"))
    item["dir"] = "python/tools"
    item["files"][0]["sha256"] = sha256 or hashlib.sha256(payload).hexdigest()
    return {"schema_version": 1, "items": [item]}, store


def test_pin_wheels_runs_its_own_pip_where_the_dry_run_reads_metadata_only(tmp_path):
    manifest, store = _store_with_pip_wheel(tmp_path, "pip-26.3-py3-none-any.whl")

    assert fetch.pip_command(manifest, store, own="25.3") == [fetch.sys.executable, "-m", "pip"]
    assert fetch.pip_command(manifest, store, own="26.0.1") == [fetch.sys.executable, "-m", "pip"]


def test_an_older_pip_hands_the_pick_to_a_verified_pip_wheel_of_the_store(tmp_path):
    """pip 24.0 (the host's system pip) downloads every picked file at the end
    of a dry run; the store's hashed pip 26.3 wheel runs the pick instead."""

    manifest, store = _store_with_pip_wheel(tmp_path, "pip-26.3-py3-none-any.whl")
    lines: list[str] = []

    command = fetch.pip_command(manifest, store, own="24.0", log=lines.append)

    assert command == [fetch.sys.executable, str(store / "python" / "tools" / "pip-26.3-py3-none-any.whl" / "pip")]
    assert "picking with pip-26.3-py3-none-any.whl" in lines[0]


@pytest.mark.parametrize(
    "filename, sha256",
    [("pip-26.3-py3-none-any.whl", "0" * 64), ("pip-25.2-py3-none-any.whl", None)],
    ids=["wheel-that-does-not-match-its-pin", "pip-that-downloads-too"],
)
def test_an_older_pip_keeps_the_pick_without_a_usable_store_wheel_and_says_so(tmp_path, filename, sha256):
    manifest, store = _store_with_pip_wheel(tmp_path, filename, sha256=sha256)
    lines: list[str] = []

    assert fetch.pip_command(manifest, store, own="24.0", log=lines.append) == [fetch.sys.executable, "-m", "pip"]
    assert "crosses the network twice" in lines[0]


def test_a_re_pin_removes_the_files_of_replaced_releases_and_nothing_else(monkeypatch, tmp_path):
    """The re-pin of 2026-11-22 left ml-dtypes 0.4.1, onnx 1.19.0 and pandas
    2.3.3 in both Chatterbox wheelhouses; the folder is the image's build context."""

    manifest = tmp_path / "manifest.json"
    store = tmp_path / "store"
    folder = store / "python" / "demo"
    folder.mkdir(parents=True)
    kept, stale = b"onnx 1.23.2", b"onnx 1.19.0"
    new_wheel = "onnx-1.23.2-cp311-cp311-manylinux_2_28_x86_64.whl"
    old_wheel = "onnx-1.19.0-cp311-cp311-manylinux_2_17_x86_64.whl"
    (folder / new_wheel).write_bytes(kept)
    (folder / old_wheel).write_bytes(stale)
    (folder / "pandas-3.0.6-cp311-cp311-manylinux_2_28_x86_64.whl.part").write_bytes(b"half")
    (folder / "README").write_text("not a distribution", encoding="utf-8")
    shared = "shared-1.0-py3-none-any.whl"
    other = _wheelhouse_item((shared, f"https://files.pythonhosted.org/x/{shared}"))
    other.update(name="other-wheels", dir="python/demo")
    (folder / shared).write_bytes(b"other item")
    manifest.write_text(json.dumps({"schema_version": 1, "items": [other]}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)
    lock = tmp_path / "requirements.txt"
    sha256 = hashlib.sha256(kept).hexdigest()
    lock.write_text(f"onnx==1.23.2 --hash=sha256:{sha256}\n", encoding="utf-8")
    monkeypatch.setattr(fetch, "report_files", lambda *_args, **_kwargs: [
        {"path": new_wheel, "url": f"https://files.pythonhosted.org/packages/x/{new_wheel}", "sha256": sha256}])
    args = fetch.argparse.Namespace(
        name="demo-wheels", dir="python/demo", target=["demo"], context="demo-wheels", lock=[str(lock)],
        python="3.11", glibc="2.36", resolved="2026-11-22", index_for=[], sdist=[],
    )

    fetch.pin_wheels(args, store)

    assert sorted(path.name for path in folder.iterdir()) == sorted(
        [new_wheel, shared, "pandas-3.0.6-cp311-cp311-manylinux_2_28_x86_64.whl.part", "README"]
    )


def test_pin_wheels_refuses_an_sdist_option_the_locks_pin_no_sdist_of(monkeypatch, tmp_path):
    """A --sdist that yields no sdist is a stale claim (antlr4-python3-runtime:
    omegaconf 2.4.0 no longer needs it) - refused before anything is stored."""

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 1, "items": []}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)
    lock = tmp_path / "requirements.txt"
    lock.write_text(f"omegaconf==2.4.0 --hash=sha256:{'a' * 64}\n", encoding="utf-8")
    wheel = "omegaconf-2.4.0-py3-none-any.whl"
    monkeypatch.setattr(fetch, "report_files", lambda *_args, **_kwargs: [
        {"path": wheel, "url": f"https://files.pythonhosted.org/packages/x/{wheel}", "sha256": "a" * 64}])
    args = fetch.argparse.Namespace(
        name="demo-wheels", dir="python/demo", target=["demo"], context="demo-wheels", lock=[str(lock)],
        python="3.11", glibc="2.36", resolved="2026-11-22", index_for=[], sdist=["antlr4_python3_runtime"],
    )

    with pytest.raises(fetch.StoreError, match="--sdist antlr4-python3-runtime: the locks pin no sdist"):
        fetch.pin_wheels(args, tmp_path / "store")
    assert not (tmp_path / "store").exists()


def test_a_wheelhouse_keeps_its_resolve_day_unless_an_upgrade_gives_a_new_one():
    """The day feeds the six-month clock of tests/test_python_locks.py; a
    recompile without --upgrade keeps every pin, so it must keep the day."""

    manifest = {"items": [{"name": "demo-wheels", "resolved": "2026-11-20"}]}

    assert fetch.resolve_day(manifest, "demo-wheels", None) == "2026-11-20"
    assert fetch.resolve_day(manifest, "demo-wheels", "2027-05-01") == "2027-05-01"
    with pytest.raises(fetch.StoreError, match="--upgrade"):
        fetch.resolve_day(manifest, "other-wheels", None)


def test_pin_wheels_refuses_a_wheelhouse_without_a_day_before_it_downloads(monkeypatch, tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 1, "items": []}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)

    def no_download(*_args, **_kwargs):
        raise AssertionError("pip started")

    monkeypatch.setattr(fetch.subprocess, "run", no_download)
    args = fetch.argparse.Namespace(
        name="new-wheels", dir="python/new-wheels", target=["demo"], context="demo-wheels",
        lock=[str(tmp_path / "requirements.txt")], python="3.11", glibc="2.36", resolved=None,
    )

    with pytest.raises(fetch.StoreError, match="no resolve day recorded"):
        fetch.pin_wheels(args, tmp_path / "store")
    assert not (tmp_path / "store").exists()


@pytest.mark.parametrize("day", ["21.11.2026", "2026-11-31", "today"])
def test_pin_wheels_takes_only_a_calendar_day(day):
    argv = [
        "pin-wheels", "--name", "demo-wheels", "--dir", "python/demo", "--target", "demo",
        "--context", "demo-wheels", "--lock", "requirements.txt", "--python", "3.11",
        "--glibc", "2.36", "--resolved", day,
    ]
    with pytest.raises(SystemExit) as stopped:
        fetch.main(argv)
    assert stopped.value.code == 2


# --- the build paths read the store and nothing else -------------------------

# Dockerfile -> the build targets it serves, and the store context whose use
# proves the scan read the build path. Spelled out, see above.
MODEL_DOCKERFILES = {
    "docker/Dockerfile.blackwell": {"chatterbox-gpu"},
    "docker/Dockerfile.cpu": {"chatterbox-cpu"},
    "frontend/Dockerfile": {"chatterbox-frontend"},
}
READ_PROOF = {
    "docker/Dockerfile.blackwell": "from=chatterbox-model",
    "docker/Dockerfile.cpu": "from=chatterbox-model",
    "frontend/Dockerfile": "from=chatterbox-frontend-npm",
}

# What a model download looks like in a build path. PyPI and apt are packages,
# not models, and stay outside this rule.
FORBIDDEN = re.compile(
    r"huggingface\.co|raw\.githubusercontent\.com|/releases/download/|hf_hub_download"
    r"|snapshot_download|id=hf_token|urlopen|urllib\.request|requests\.get"
)


def _instructions(text: str) -> list[str]:
    """Dockerfile instructions with continuations joined and comments dropped."""

    joined, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not current and (not line or line.startswith("#")):
            continue
        if current and line.startswith("#"):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        joined.append(current + line)
        current = ""
    if current:
        joined.append(current)
    return joined


def _executed_scripts(instructions: list[str], root: Path) -> list[Path]:
    """Scripts the build COPYs in and then runs - they are part of the build path."""

    runs = " ".join(i for i in instructions if i.upper().startswith("RUN "))
    scripts = []
    for instruction in instructions:
        parts = instruction.split()
        if parts[0].upper() != "COPY" or any(p.startswith("--from") for p in parts[1:]):
            continue
        sources = [p for p in parts[1:-1] if not p.startswith("--")]
        for source in sources:
            # Run, not merely chmod-ed: an interpreter names it in some RUN.
            invoked = rf"(?:^|[\s;&|('\"])(?:python3?|bash|sh)\s+(?:-\S+\s+)*\S*{re.escape(Path(source).name)}\b"
            if source.endswith((".py", ".sh")) and re.search(invoked, runs):
                scripts.append(root / source)
    return scripts


def _python_payload(path: Path) -> str:
    """String constants and names of a module, its docstrings left out."""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    parts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            parts.append(node.value)
        elif isinstance(node, ast.Name):
            parts.append(node.id)
        elif isinstance(node, ast.Attribute):
            parts.append(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            parts.extend(alias.name for alias in node.names)
            if isinstance(node, ast.ImportFrom) and node.module:
                parts.append(node.module)
    return "\n".join(parts)


@pytest.mark.parametrize("key", sorted(MODEL_DOCKERFILES))
def test_no_model_build_path_can_download(key):
    path = REPO / key
    instructions = _instructions(path.read_text(encoding="utf-8"))
    hits = [i for i in instructions if FORBIDDEN.search(i)]
    # COPY sources are relative to the build context: the repository root for the
    # model images, frontend/ for the frontend.
    scripts = _executed_scripts(instructions, REPO if key.startswith("docker/") else path.parent)
    for script in scripts:
        payload = _python_payload(script) if script.suffix == ".py" else script.read_text(encoding="utf-8")
        hits += [f"{script.name}: {m.group(0)}" for m in FORBIDDEN.finditer(payload)]
    assert hits == []
    reads = [i for i in instructions if i.upper().startswith("RUN ") and READ_PROOF[key] in i]
    assert reads, f"{key}: no RUN mounts {READ_PROOF[key]} - the scan read nothing"


# Named contexts a model Dockerfile reads that the deployment passes, not the
# store (tests/test_voice_aliases_unit.py and tests/test_default_voices_store.py hold
# their rules).
STACK_CONTEXTS = {"chatterbox-voice-aliases", "chatterbox-voices-manifest"}


@pytest.mark.parametrize("key", sorted(MODEL_DOCKERFILES))
def test_every_store_context_a_dockerfile_mounts_is_exactly_what_its_targets_get(key):
    text = (REPO / key).read_text(encoding="utf-8")
    placeholders = set(re.findall(r"(?im)^FROM scratch AS ([a-z0-9-]+)\s*$", text))
    mounted = set(re.findall(r"(?:--mount=type=bind,from=|COPY --from=)([a-z0-9-]+)(?=[,\s])", text))
    # A build stage of the file itself (frontend: COPY --from=builder) is no store context.
    mounted -= set(re.findall(r"(?im)^FROM\s+(?!scratch\b)\S+\s+AS\s+([a-z0-9-]+)\s*$", text))
    expected = set().union(*(TARGET_CONTEXTS[t] for t in MODEL_DOCKERFILES[key]))
    if key.startswith("docker/"):
        expected |= STACK_CONTEXTS
    assert placeholders == expected, "every store context needs its empty stand-in stage"
    assert mounted == expected


def test_the_store_directory_is_ignored_by_git():
    lines = [line.strip() for line in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert "/artifact-store/" in lines
    assert fetch.DEFAULT_STORE == REPO / "artifact-store"


def test_verify_works_without_network(tmp_path):
    """The acceptance command of the store, run on a one-file store under a dead proxy."""

    data = b"weights"
    url = "https://example.invalid/m/model.bin"
    manifest = {"schema_version": 1, "items": [_item({url: data}, layout="hf-cache", ref="main")]}
    tools = tmp_path / "tools" / "artifact-store"
    tools.mkdir(parents=True)
    (tools / "fetch.py").write_bytes(FETCH.read_bytes())
    (tools / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    store = tmp_path / "store"
    target = store / "demo/item/snapshots" / ("a" * 40) / "model.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(data)
    env = {**os.environ, "ARTIFACT_STORE": str(store), "https_proxy": "http://127.0.0.1:9",
           "http_proxy": "http://127.0.0.1:9", "HF_HUB_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-I", str(tools / "fetch.py"), "verify"], env=env,
                          capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "1 item(s) present and verified" in done.stdout
