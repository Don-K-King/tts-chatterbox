"""Focused, dependency-free tests for the pinned Chatterbox V3 boundary."""

from __future__ import annotations

import base64
import csv
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import stat
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILES = tuple(sorted((ROOT / "docker").glob("Dockerfile*")))
UPSTREAM_COMMIT = "5de7a54aa4e5e2baadb0182dde554908b48b85c2"
UPSTREAM_ARCHIVE_SHA256 = "003f8c85dcfeb2d91b3a6f97f43b74703d15131e987dfabb7f3d9aee7c0da2cf"
UPSTREAM_ARCHIVE_URL = f"file:///store/chatterbox-src/chatterbox-{UPSTREAM_COMMIT}.tar.gz"
# Dockerfile -> the lock it installs (CPU torch or CUDA 12.8 torch).
DOCKERFILE_LOCKS = {
    "Dockerfile.cpu": "cpu",
    "Dockerfile.blackwell": "gpu",
}
MODEL_REVISION = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"
MODEL_SHA256 = "5abca8321ede76f8e61f1cc0d19aea6c946b28871017ce8726f8a69203f05953"
MODEL_FILE = "t3_mtl23ls_v3.safetensors"
PKUSEG_MODEL_URL = (
    "https://github.com/explosion/spacy-pkuseg/releases/download/"
    "v0.0.26/spacy_ontonotes.zip"
)
PKUSEG_MODEL_SHA256 = "b216e7f92de7ae285aeab8feba2faa8ea8216e5995ff6fb3d391cc8356db1bfe"
PKUSEG_MODEL_SIZE = 34567143
ORIGINAL_TORCH_REQUIREMENT = 'Requires-Dist: torch==2.6.0; python_version < "3.14"'
ORIGINAL_TORCHAUDIO_REQUIREMENT = (
    'Requires-Dist: torchaudio==2.6.0; python_version < "3.14"'
)
DOCKER_TORCH_REQUIREMENT = 'Requires-Dist: torch==2.7.0; python_version < "3.14"'
DOCKER_TORCHAUDIO_REQUIREMENT = (
    'Requires-Dist: torchaudio==2.7.0; python_version < "3.14"'
)
REQUIRED_MODEL_FILES = {
    "ve.pt",
    MODEL_FILE,
    "s3gen.pt",
    "grapheme_mtl_merged_expanded_v1.json",
    "conds.pt",
    "Cangjie5_TC.json",
}
CHATTERBOX_GIT_REF_RE = re.compile(
    r"git\+https://github\.com/"
    r"(?P<repository>[^/\s\"']+/[^@\s\"']*chatterbox[^@\s\"']*\.git)"
    r"@(?P<ref>[A-Za-z0-9._/-]+)"
)


def _chatterbox_git_refs(content: str):
    return [
        (match.group("repository"), match.group("ref"))
        for match in CHATTERBOX_GIT_REF_RE.finditer(content)
    ]


def _assert_only_pinned_chatterbox_ref(content: str, source: str) -> None:
    refs = _chatterbox_git_refs(content)
    assert refs == [("resemble-ai/chatterbox.git", UPSTREAM_COMMIT)], source


def _assert_no_direct_torch_dependency(content: str, source: str) -> None:
    direct_torch_dependency = re.search(
        r"(?m)^\s*[\"']?(?:torch|torchvision|torchaudio)"
        r"(?:\[[^\]]+\])?\s*(?:[<>=!~@;,\"']|$)",
        content,
    )
    assert direct_torch_dependency is None, source


def _v3_module():
    module_path = ROOT / "app/core/chatterbox_v3.py"
    if not module_path.exists():
        pytest.fail("app.core.chatterbox_v3 provenance/loader boundary is missing")
    spec = importlib.util.spec_from_file_location(
        "chatterbox_v3_under_test", module_path
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _metadata_patch_module():
    module_path = ROOT / "scripts/patch_chatterbox_metadata.py"
    if not module_path.exists():
        pytest.fail("scripts/patch_chatterbox_metadata.py is missing")
    spec = importlib.util.spec_from_file_location(
        "patch_chatterbox_metadata_under_test", module_path
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pkuseg_bake_module():
    module_path = ROOT / "scripts/bake_pkuseg_model.py"
    if not module_path.exists():
        pytest.fail("scripts/bake_pkuseg_model.py is missing")
    spec = importlib.util.spec_from_file_location(
        "bake_pkuseg_model_under_test",
        module_path,
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pkuseg_archive(
    *,
    entries: tuple[tuple[zipfile.ZipInfo | str, bytes], ...] | None = None,
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for member, content in entries or (
            ("features.msgpack", b"features"),
            ("weights.npz", b"weights"),
        ):
            archive.writestr(member, content)
    return buffer.getvalue()


class _FakePkusegDistribution:
    def __init__(self, *, name: str = "spacy-pkuseg", version: str = "1.0.1"):
        self.metadata = {"Name": name}
        self.version = version


def _configure_pkuseg_bake(monkeypatch, baker, archive_bytes):
    monkeypatch.setattr(baker, "MODEL_SIZE", len(archive_bytes))
    monkeypatch.setattr(
        baker,
        "MODEL_SHA256",
        hashlib.sha256(archive_bytes).hexdigest(),
    )
    monkeypatch.setattr(
        baker.importlib_metadata,
        "distributions",
        lambda: [_FakePkusegDistribution()],
    )


def _store_archive(tmp_path: Path, archive_bytes: bytes) -> Path:
    source = tmp_path / "store" / "spacy_ontonotes.zip"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(archive_bytes)
    return source


def _write_fake_distribution(
    tmp_path: Path,
    *,
    commit: str = UPSTREAM_COMMIT,
    metadata: str | None = None,
    direct_url_content: str | None = None,
) -> tuple[Path, Path]:
    dist_info = tmp_path / "chatterbox_tts-0.1.7.dist-info"
    dist_info.mkdir()
    metadata_path = dist_info / "METADATA"
    metadata_path.write_bytes(
        (
            metadata
            or "\r\n".join(
                (
                    "Metadata-Version: 2.4",
                    "Name: chatterbox-tts",
                    "Version: 0.1.7",
                    ORIGINAL_TORCH_REQUIREMENT,
                    'Requires-Dist: torch>=2.9.0; python_version >= "3.14"',
                    ORIGINAL_TORCHAUDIO_REQUIREMENT,
                    'Requires-Dist: torchaudio>=2.9.0; python_version >= "3.14"',
                    "",
                )
            )
        ).encode("utf-8")
    )
    default_direct_url = json.dumps(
        {
            "archive_info": {
                "hash": f"sha256={UPSTREAM_ARCHIVE_SHA256}",
                "hashes": {"sha256": UPSTREAM_ARCHIVE_SHA256},
            },
            "url": f"file:///store/chatterbox-src/chatterbox-{commit}.tar.gz",
        },
        separators=(",", ":"),
    )
    direct_url_path = dist_info / "direct_url.json"
    direct_url_path.write_text(
        direct_url_content or default_direct_url,
        encoding="utf-8",
    )
    metadata_bytes = metadata_path.read_bytes()
    direct_url_bytes = direct_url_path.read_bytes()
    metadata_digest = (
        base64.urlsafe_b64encode(hashlib.sha256(metadata_bytes).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    direct_url_digest = (
        base64.urlsafe_b64encode(hashlib.sha256(direct_url_bytes).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    record_buffer = io.StringIO(newline="")
    record_writer = csv.writer(record_buffer, lineterminator="\n")
    record_writer.writerows(
        (
            (
                f"{dist_info.name}/METADATA",
                f"sha256={metadata_digest}",
                str(len(metadata_bytes)),
            ),
            (
                f"{dist_info.name}/direct_url.json",
                f"sha256={direct_url_digest}",
                str(len(direct_url_bytes)),
            ),
            (f"{dist_info.name}/RECORD", "", ""),
        )
    )
    (dist_info / "RECORD").write_text(
        record_buffer.getvalue(),
        encoding="utf-8",
    )
    runtime_source = tmp_path / "chatterbox/mtl_tts.py"
    runtime_source.parent.mkdir()
    runtime_source.write_text("RUNTIME_SENTINEL = True\n", encoding="utf-8")
    return dist_info, runtime_source


class _FakeDistribution:
    def __init__(
        self,
        dist_info: Path,
        *,
        name: str = "chatterbox-tts",
        version: str = "0.1.7",
        include_direct_url: bool = True,
    ):
        self.metadata = {"Name": name}
        self.version = version
        self._path = dist_info
        filenames = ["METADATA", "RECORD"]
        if include_direct_url:
            filenames.append("direct_url.json")
        self.files = [
            PurePosixPath(dist_info.name) / filename for filename in filenames
        ]

    def locate_file(self, relative_path):
        return self._path.parent / Path(str(relative_path))


def _write_model_directory(path: Path, *, v3_payload: bytes = b"not-the-model") -> None:
    path.mkdir()
    for filename in REQUIRED_MODEL_FILES:
        (path / filename).write_bytes(v3_payload if filename == MODEL_FILE else b"stub")


def test_generic_manifests_pin_upstream_without_overriding_its_torch_family():
    expected = (
        "chatterbox-tts @ "
        f"git+https://github.com/resemble-ai/chatterbox.git@{UPSTREAM_COMMIT}"
    )

    for filename in ("pyproject.toml", "requirements.txt"):
        content = (ROOT / filename).read_text(encoding="utf-8")
        assert expected in content, filename
        _assert_only_pinned_chatterbox_ref(content, filename)
        _assert_no_direct_torch_dependency(content, filename)
        assert "travisvn/chatterbox-multilingual" not in content, filename
        assert "@exp" not in content, filename


def test_docker_upstream_requirement_is_the_hashed_store_archive_of_the_commit():
    """The images never clone GitHub: the pinned commit comes as the source
    archive the artefact store holds (item chatterbox-src), hash-checked."""
    upstream_file = ROOT / "docker/chatterbox-upstream.txt"
    content = upstream_file.read_text(encoding="utf-8")
    lines = [line for line in content.splitlines() if line and not line.startswith("#")]

    assert lines == [
        f"chatterbox-tts @ {UPSTREAM_ARCHIVE_URL} --hash=sha256:{UPSTREAM_ARCHIVE_SHA256}"
    ]
    assert not _chatterbox_git_refs(content)
    patcher = _metadata_patch_module()
    assert patcher.UPSTREAM_ARCHIVE_URL == UPSTREAM_ARCHIVE_URL
    assert patcher.UPSTREAM_ARCHIVE_SHA256 == UPSTREAM_ARCHIVE_SHA256


def test_install_script_uses_the_complete_generic_requirements_path():
    content = (ROOT / "install.sh").read_text(encoding="utf-8")

    assert "pip install -r requirements.txt" in content
    assert "pip install --no-deps" not in content
    assert "docker/chatterbox-upstream.txt" not in content
    assert not _chatterbox_git_refs(content)


def test_setup_metadata_reads_only_resolvable_requirements():
    setup_source = (ROOT / "setup.py").read_text(encoding="utf-8")
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")

    assert 'open("requirements.txt"' in setup_source
    assert "install_requires=requirements" in setup_source
    _assert_only_pinned_chatterbox_ref(requirements, "requirements.txt")
    _assert_no_direct_torch_dependency(requirements, "requirements.txt")


@pytest.mark.parametrize(
    "url",
    (
        "git+https://github.com/resemble-ai/chatterbox.git@main",
        "git+https://github.com/resemble-ai/chatterbox.git@master",
        f"git+https://github.com/a-fork/chatterbox.git@{UPSTREAM_COMMIT}",
        "git+https://github.com/resemble-ai/chatterbox.git@deadbeef",
    ),
)
def test_chatterbox_git_ref_guard_rejects_floating_forked_or_wrong_refs(url):
    with pytest.raises(AssertionError):
        _assert_only_pinned_chatterbox_ref(url, "synthetic")


def test_v3_provenance_is_exact_and_default_path_is_stable():
    v3 = _v3_module()

    assert v3.DEFAULT_MODEL_DIR == Path("/opt/chatterbox-models/v3")
    assert v3.MODEL_PROVENANCE == {
        "family": "chatterbox",
        "variant": "multilingual-v3",
        "package_version": "0.1.7",
        "upstream_commit": UPSTREAM_COMMIT,
        "model_revision": MODEL_REVISION,
        "model_file": MODEL_FILE,
        "model_sha256": MODEL_SHA256,
    }


def test_missing_v3_model_file_is_rejected(tmp_path):
    v3 = _v3_module()
    model_dir = tmp_path / "model"
    _write_model_directory(model_dir)
    (model_dir / MODEL_FILE).unlink()

    with pytest.raises(v3.ModelArtifactError, match=MODEL_FILE):
        v3.validate_model_directory(model_dir)


def test_wrong_v3_model_hash_is_rejected(tmp_path):
    v3 = _v3_module()
    model_dir = tmp_path / "model"
    _write_model_directory(model_dir, v3_payload=b"tampered")

    with pytest.raises(v3.ModelArtifactError, match="SHA-256 mismatch"):
        v3.validate_model_directory(model_dir)


def test_loader_validates_then_uses_from_local_v3(monkeypatch, tmp_path):
    v3 = _v3_module()
    model_dir = tmp_path / "model"
    calls = []
    sentinel = object()

    def fake_validate(path):
        calls.append(("validate", Path(path)))
        return Path(path)

    class FakeMultilingualTTS:
        @classmethod
        def from_local(cls, checkpoint_dir, device, t3_model):
            calls.append(("from_local", Path(checkpoint_dir), device, t3_model))
            return sentinel

        @classmethod
        def from_pretrained(cls, *args, **kwargs):
            raise AssertionError(
                "from_pretrained must never be used for multilingual V3"
            )

    monkeypatch.setattr(v3, "validate_model_directory", fake_validate)

    result = v3.load_multilingual_model(
        model_dir=model_dir,
        device="cuda",
        model_class=FakeMultilingualTTS,
    )

    assert result is sentinel
    assert calls == [
        ("validate", model_dir),
        ("from_local", model_dir, "cuda", "v3"),
    ]


def test_core_loader_does_not_use_multilingual_from_pretrained():
    source = (ROOT / "app/core/tts_model.py").read_text(encoding="utf-8")

    assert "load_multilingual_model" in source
    assert "ChatterboxMultilingualTTS.from_pretrained" not in source
    assert "snapshot_download" not in source
    assert "ChatterboxTTS.from_pretrained(" not in source
    assert "from chatterbox.tts import" not in source
    assert "USE_MULTILINGUAL_MODEL" not in (ROOT / "app/config.py").read_text(encoding="utf-8")


def test_core_model_info_exposes_v3_provenance_fields_additively():
    source = (ROOT / "app/core/tts_model.py").read_text(encoding="utf-8")

    assert "model_info.update(MODEL_PROVENANCE)" in source


def test_every_dockerfile_pins_code_model_hash_and_offline_runtime():
    assert DOCKERFILES

    for dockerfile in DOCKERFILES:
        content = dockerfile.read_text(encoding="utf-8")
        assert "travisvn/chatterbox-multilingual" not in content, dockerfile.name
        assert "@exp" not in content, dockerfile.name
        assert not _chatterbox_git_refs(content), dockerfile.name
        assert (
            "COPY docker/chatterbox-upstream.txt /tmp/chatterbox-upstream.txt"
            in content
        ), dockerfile.name
        assert "--no-deps -r /tmp/chatterbox-upstream.txt" in content, dockerfile.name
        assert "FROM scratch AS chatterbox-wheels" in content, dockerfile.name
        assert "FROM scratch AS chatterbox-src" in content, dockerfile.name
        assert "--mount=type=bind,from=chatterbox-src,target=/store/chatterbox-src" in content, dockerfile.name
        assert "BAKE_CHATTERBOX_MODEL" in content, dockerfile.name
        assert "id=hf_token" not in content, dockerfile.name
        assert "huggingface.co" not in content, dockerfile.name
        assert "FROM scratch AS chatterbox-model" in content, dockerfile.name
        assert "--mount=type=bind,from=chatterbox-model,target=/store/chatterbox" in content, dockerfile.name
        assert "--source-dir /store/chatterbox" in content, dockerfile.name
        assert "ARG HF_TOKEN" not in content, dockerfile.name
        assert "ENV HF_TOKEN" not in content, dockerfile.name
        assert MODEL_REVISION in content, dockerfile.name
        assert MODEL_SHA256 in content, dockerfile.name
        assert "/opt/chatterbox-models/v3" in content, dockerfile.name
        for switch in (
            "ENV HF_HUB_OFFLINE=1",
            "ENV TRANSFORMERS_OFFLINE=1",
            "ENV HF_DATASETS_OFFLINE=1",
            "ENV HF_HUB_DISABLE_TELEMETRY=1",
            "ENV DO_NOT_TRACK=1",
        ):
            assert switch in content, (dockerfile.name, switch)


def test_the_package_forces_every_hugging_face_offline_switch(monkeypatch):
    import importlib

    import app

    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "0")
    importlib.reload(app)
    for name in (
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HF_DATASETS_OFFLINE",
        "HF_HUB_DISABLE_TELEMETRY",
        "DO_NOT_TRACK",
    ):
        assert os.environ[name] == "1", name


def test_no_cdn_documentation_pages_and_no_web_font_fetch():
    main_source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    assert "docs_url=None" in main_source
    assert "redoc_url=None" in main_source
    index_html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    assert not re.search(r"(?:href|src)=\"(?:https?:)?//", index_html)


def test_docker_dependencies_pin_spacy_pkuseg_exactly():
    dependency_file = ROOT / "docker/chatterbox-dependencies.txt"
    requirements = [
        line.strip()
        for line in dependency_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    assert [line for line in requirements if line.startswith("spacy-pkuseg")] == [
        "spacy-pkuseg==1.0.1"
    ]


def test_pkuseg_bake_constants_are_immutable():
    baker = _pkuseg_bake_module()

    assert baker.EXPECTED_DISTRIBUTION == "spacy-pkuseg"
    assert baker.EXPECTED_VERSION == "1.0.1"
    assert baker.MODEL_RELEASE == "spacy-pkuseg v0.0.26 spacy_ontonotes.zip"
    assert not hasattr(baker, "MODEL_URL")
    assert baker.MODEL_SHA256 == PKUSEG_MODEL_SHA256
    assert baker.MODEL_SIZE == PKUSEG_MODEL_SIZE
    assert baker.DEFAULT_HOME == Path("/opt/pkuseg")


def test_pkuseg_bake_copies_validates_and_extracts(monkeypatch, tmp_path):
    baker = _pkuseg_bake_module()
    archive_bytes = _pkuseg_archive()
    _configure_pkuseg_bake(monkeypatch, baker, archive_bytes)
    home = tmp_path / "pkuseg"

    result = baker.bake_pkuseg_model(home, _store_archive(tmp_path, archive_bytes))

    assert result == home / "spacy_ontonotes"
    assert (home / "spacy_ontonotes.zip").read_bytes() == archive_bytes
    assert (result / "features.msgpack").read_bytes() == b"features"
    assert (result / "weights.npz").read_bytes() == b"weights"
    assert not list(home.glob(".*.tmp"))


def test_pkuseg_bake_is_idempotent_and_needs_no_second_source(monkeypatch, tmp_path):
    baker = _pkuseg_bake_module()
    archive_bytes = _pkuseg_archive()
    _configure_pkuseg_bake(monkeypatch, baker, archive_bytes)
    home = tmp_path / "pkuseg"

    first = baker.bake_pkuseg_model(home, _store_archive(tmp_path, archive_bytes))
    second = baker.bake_pkuseg_model(home)

    assert first == second == home / "spacy_ontonotes"


def test_pkuseg_bake_without_archive_names_the_store_and_never_downloads(monkeypatch, tmp_path):
    baker = _pkuseg_bake_module()
    _configure_pkuseg_bake(monkeypatch, baker, _pkuseg_archive())

    with pytest.raises(baker.PkusegBakeError, match="pkuseg-model context"):
        baker.bake_pkuseg_model(tmp_path / "pkuseg")

    source = (ROOT / "scripts/bake_pkuseg_model.py").read_text(encoding="utf-8")
    assert "urllib" not in source and "https://" not in source


@pytest.mark.parametrize("payload", (b"short", None))
def test_pkuseg_bake_rejects_a_source_of_wrong_size_or_content(monkeypatch, tmp_path, payload):
    baker = _pkuseg_bake_module()
    archive_bytes = _pkuseg_archive()
    _configure_pkuseg_bake(monkeypatch, baker, archive_bytes)
    wrong = payload if payload is not None else b"X" * len(archive_bytes)

    with pytest.raises(baker.PkusegBakeError, match="size|SHA-256"):
        baker.bake_pkuseg_model(tmp_path / "pkuseg", _store_archive(tmp_path, wrong))

    assert not (tmp_path / "pkuseg/spacy_ontonotes.zip").exists()


@pytest.mark.parametrize("filename", ("features.msgpack", "weights.npz"))
def test_pkuseg_bake_rejects_same_size_tampered_extracted_member(
    monkeypatch,
    tmp_path,
    filename,
):
    baker = _pkuseg_bake_module()
    archive_bytes = _pkuseg_archive()
    _configure_pkuseg_bake(monkeypatch, baker, archive_bytes)
    home = tmp_path / "pkuseg"
    model_dir = baker.bake_pkuseg_model(home, _store_archive(tmp_path, archive_bytes))
    extracted_file = model_dir / filename
    extracted_file.write_bytes(b"X" * extracted_file.stat().st_size)

    with pytest.raises(baker.PkusegBakeError, match="content|SHA-256"):
        baker.bake_pkuseg_model(home)


def test_pkuseg_bake_rejects_member_replaced_after_its_content_check(
    monkeypatch,
    tmp_path,
):
    baker = _pkuseg_bake_module()
    archive_bytes = _pkuseg_archive()
    _configure_pkuseg_bake(monkeypatch, baker, archive_bytes)
    home = tmp_path / "pkuseg"
    model_dir = baker.bake_pkuseg_model(home, _store_archive(tmp_path, archive_bytes))
    features_path = model_dir / "features.msgpack"
    external_path = tmp_path / "external.msgpack"
    external_path.write_bytes(b"external")
    original_open = baker._open_regular_readonly
    replaced = False

    def replace_first_member_while_opening_second(path, label):
        nonlocal replaced
        if path.name == "weights.npz" and not replaced:
            replaced = True
            features_path.unlink()
            features_path.symlink_to(external_path)
        return original_open(path, label)

    monkeypatch.setattr(
        baker,
        "_open_regular_readonly",
        replace_first_member_while_opening_second,
    )

    with pytest.raises(baker.PkusegBakeError, match="changed during validation"):
        baker.bake_pkuseg_model(home)

    assert replaced is True


@pytest.mark.parametrize(
    "distribution",
    (
        _FakePkusegDistribution(name="different-package"),
        _FakePkusegDistribution(version="1.0.2"),
    ),
)
def test_pkuseg_bake_rejects_wrong_distribution_or_version(
    monkeypatch,
    tmp_path,
    distribution,
):
    baker = _pkuseg_bake_module()
    monkeypatch.setattr(
        baker.importlib_metadata,
        "distributions",
        lambda: [distribution],
    )
    source = _store_archive(tmp_path, _pkuseg_archive())

    with pytest.raises(baker.PkusegBakeError, match="distribution|version"):
        baker.bake_pkuseg_model(tmp_path / "pkuseg", source)

    assert not (tmp_path / "pkuseg/spacy_ontonotes.zip").exists()


def _unsafe_pkuseg_member(kind):
    if kind == "absolute":
        return "/tmp/pkuseg-escape", b"escape"
    if kind == "traversal":
        return "../pkuseg-escape", b"escape"
    member = zipfile.ZipInfo("unsafe")
    member.create_system = 3
    file_type = stat.S_IFLNK if kind == "symlink" else stat.S_IFIFO
    member.external_attr = (file_type | 0o777) << 16
    return member, b"unsafe"


@pytest.mark.parametrize("kind", ("absolute", "traversal", "symlink", "nonregular"))
def test_pkuseg_bake_rejects_unsafe_zip_members(monkeypatch, tmp_path, kind):
    baker = _pkuseg_bake_module()
    archive_bytes = _pkuseg_archive(
        entries=(
            ("features.msgpack", b"features"),
            ("weights.npz", b"weights"),
            _unsafe_pkuseg_member(kind),
        )
    )
    _configure_pkuseg_bake(monkeypatch, baker, archive_bytes)

    with pytest.raises(baker.PkusegBakeError, match="ZIP|member|regular"):
        baker.bake_pkuseg_model(tmp_path / "pkuseg", _store_archive(tmp_path, archive_bytes))

    assert not (tmp_path / "pkuseg-escape").exists()
    assert not (tmp_path / "pkuseg/spacy_ontonotes").exists()


def test_every_dockerfile_bakes_pkuseg_before_runtime():
    assert len(DOCKERFILES) == 2

    for dockerfile in DOCKERFILES:
        content = dockerfile.read_text(encoding="utf-8")
        dependency_install = content.index("--require-hashes -r /tmp/requirements-")
        bake_copy = content.index(
            "COPY scripts/bake_pkuseg_model.py " "/usr/local/bin/bake_pkuseg_model.py"
        )
        bake_run = content.index(
            "RUN --mount=type=bind,from=pkuseg-model,target=/store/pkuseg \\\n"
            "    python /usr/local/bin/bake_pkuseg_model.py --archive /store/pkuseg/spacy_ontonotes.zip"
        )
        runtime_copy = content.index("COPY app/ ./app/")
        command = content.index("CMD [")

        assert dependency_install < bake_copy < bake_run < runtime_copy, dockerfile.name
        assert "ENV PKUSEG_HOME=/opt/pkuseg" in content, dockerfile.name
        assert bake_run < command, dockerfile.name
        assert "site-packages/spacy_pkuseg" not in content, dockerfile.name


def test_pkuseg_offline_fix_does_not_patch_runtime_sources():
    runtime_sources = [ROOT / "main.py", *(ROOT / "app").rglob("*.py")]

    for source_path in runtime_sources:
        content = source_path.read_text(encoding="utf-8")
        assert PKUSEG_MODEL_URL not in content, source_path
        assert "spacy_pkuseg" not in content, source_path
        assert "PKUSEG_HOME" not in content, source_path


def _model_bake_module():
    spec = importlib.util.spec_from_file_location(
        "bake_chatterbox_v3_under_test", ROOT / "scripts/bake_chatterbox_v3.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_model_bake_script_pins_the_snapshot_and_never_downloads():
    baker = _model_bake_module()
    source = (ROOT / "scripts/bake_chatterbox_v3.py").read_text(encoding="utf-8")

    assert baker.MODEL_REPO == "ResembleAI/chatterbox"
    assert baker.MODEL_REVISION == MODEL_REVISION
    assert baker.MODEL_SHA256 == MODEL_SHA256
    assert set(baker.REQUIRED_FILES) == REQUIRED_MODEL_FILES
    assert "snapshot_download" not in source
    assert "huggingface_hub" not in source
    assert "HF_TOKEN" not in source


def _model_store(tmp_path: Path, v3_payload: bytes) -> Path:
    store = tmp_path / "store"
    store.mkdir()
    for name in REQUIRED_MODEL_FILES:
        (store / name).write_bytes(v3_payload if name == MODEL_FILE else name.encode())
    return store


def test_model_bake_copies_every_file_and_checks_the_copied_weight(monkeypatch, tmp_path):
    baker = _model_bake_module()
    monkeypatch.setattr(baker, "MODEL_SHA256", hashlib.sha256(b"v3").hexdigest())
    target = tmp_path / "v3"

    baker.bake(target, _model_store(tmp_path, b"v3"))

    assert {p.name for p in target.iterdir()} == REQUIRED_MODEL_FILES
    assert (target / MODEL_FILE).read_bytes() == b"v3"


def test_model_bake_rejects_a_wrong_weight_and_a_missing_file(tmp_path):
    baker = _model_bake_module()
    store = _model_store(tmp_path, b"not the pinned weight")

    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        baker.bake(tmp_path / "v3", store)

    (store / "s3gen.pt").unlink()
    with pytest.raises(RuntimeError, match="chatterbox-model context lacks s3gen.pt"):
        baker.bake(tmp_path / "v3b", store)


def _instructions(text: str) -> list[str]:
    joined, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or (not current and not line):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        joined.append(current + line)
        current = ""
    return joined


def _lock_pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)", line)
        if match:
            pins[match.group(1).lower()] = match.group(2)
    return pins


@pytest.mark.parametrize("dockerfile_name", sorted(DOCKERFILE_LOCKS))
def test_every_package_install_reads_a_lock_out_of_the_store_wheelhouse(dockerfile_name):
    """No index at build time: PyPI, the PyTorch index and GitHub stay out of
    every image build; the wheels come from the chatterbox-wheels context."""
    variant = DOCKERFILE_LOCKS[dockerfile_name]
    content = (ROOT / "docker" / dockerfile_name).read_text(encoding="utf-8")
    assert "--index-url" not in content and "download.pytorch.org" not in content
    installs = [i for i in _instructions(content) if "pip install" in i]
    assert len(installs) == 2, installs
    locks = []
    for instruction in installs:
        assert instruction.startswith("RUN --mount=type=bind,from=chatterbox-wheels,target=/wheels "), instruction
        for command in re.findall(r"pip install\s+(.*?)(?=&&|;|$)", instruction):
            words = command.split()
            assert {"--no-index", "--require-hashes"} <= set(words), command
            assert words[words.index("--find-links") + 1] == "/wheels", command
            locks.append(words[words.index("-r") + 1])
    assert locks == [
        "/tmp/requirements-build.txt",
        f"/tmp/requirements-{variant}.txt",
        "/tmp/chatterbox-upstream.txt",
    ]
    assert f"COPY docker/requirements-build.txt docker/requirements-{variant}.txt /tmp/" in content


@pytest.mark.parametrize(("variant", "local"), (("cpu", "cpu"), ("gpu", "cu128")))
def test_each_lock_holds_the_torch_27_family_of_its_build(variant, local):
    pins = _lock_pins(ROOT / "docker" / f"requirements-{variant}.txt")

    assert pins["torch"] == f"2.7.0+{local}"
    assert pins["torchvision"] == f"0.22.0+{local}"
    assert pins["torchaudio"] == f"2.7.0+{local}"
    intent = (ROOT / "docker" / f"requirements-{variant}.in").read_text(encoding="utf-8")
    assert f"torch==2.7.0+{local}" in intent
    assert "-r chatterbox-dependencies.txt" in intent and "-r requirements-service.in" in intent


@pytest.mark.parametrize("lock", ("requirements-cpu.txt", "requirements-gpu.txt", "requirements-build.txt"))
def test_every_lock_entry_is_pinned_and_hashed(lock):
    text = (ROOT / "docker" / lock).read_text(encoding="utf-8")
    entries = re.split(r"\n(?=[A-Za-z0-9])", text.split("\n", 2)[2].strip())
    assert len(entries) >= 3, lock
    for entry in entries:
        requirement = entry.splitlines()[0]
        assert re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*==\S+", requirement), requirement
        assert "--hash=sha256:" in entry, requirement
        assert "://" not in requirement and " @ " not in requirement, requirement
    assert "chatterbox-tts" not in _lock_pins(ROOT / "docker" / lock)


def test_the_build_lock_brings_pip_and_the_setuptools_backend():
    pins = _lock_pins(ROOT / "docker" / "requirements-build.txt")
    assert {"pip", "setuptools", "wheel"} <= set(pins)


def test_metadata_patch_rewrites_only_exact_torch_requirements(tmp_path):
    patcher = _metadata_patch_module()
    dist_info, runtime_source = _write_fake_distribution(tmp_path)
    direct_url_path = dist_info / "direct_url.json"
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    metadata_before = metadata_path.read_bytes()
    direct_url_before = direct_url_path.read_bytes()
    runtime_before = runtime_source.read_bytes()

    patcher.patch_distribution_metadata(dist_info)

    metadata_bytes = metadata_path.read_bytes()
    expected_metadata = metadata_before
    expected_metadata = expected_metadata.replace(
        ORIGINAL_TORCH_REQUIREMENT.encode(),
        DOCKER_TORCH_REQUIREMENT.encode(),
    )
    expected_metadata = expected_metadata.replace(
        ORIGINAL_TORCHAUDIO_REQUIREMENT.encode(),
        DOCKER_TORCHAUDIO_REQUIREMENT.encode(),
    )
    assert metadata_bytes == expected_metadata
    metadata = metadata_bytes.decode()
    assert ORIGINAL_TORCH_REQUIREMENT not in metadata
    assert ORIGINAL_TORCHAUDIO_REQUIREMENT not in metadata
    assert metadata.count(DOCKER_TORCH_REQUIREMENT) == 1
    assert metadata.count(DOCKER_TORCHAUDIO_REQUIREMENT) == 1
    assert 'Requires-Dist: torch>=2.9.0; python_version >= "3.14"' in metadata
    assert 'Requires-Dist: torchaudio>=2.9.0; python_version >= "3.14"' in metadata
    assert direct_url_path.read_bytes() == direct_url_before
    assert runtime_source.read_bytes() == runtime_before
    record_rows = {
        row[0]: row
        for row in csv.reader(
            io.StringIO(record_path.read_text(encoding="utf-8"), newline="")
        )
    }
    metadata_record = record_rows[f"{dist_info.name}/METADATA"]
    expected_digest = (
        base64.urlsafe_b64encode(hashlib.sha256(metadata_bytes).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert metadata_record[1] == f"sha256={expected_digest}"
    assert metadata_record[2] == str(len(metadata_bytes))


def test_metadata_patch_accepts_the_empty_archive_info_uv_writes(tmp_path):
    """uv records the archive install without its hash (measured, uv 0.13.5);
    its --require-hashes run has checked the sha256 already."""
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(
        tmp_path,
        direct_url_content="{" + f'"url":"{UPSTREAM_ARCHIVE_URL}","archive_info":{{}}' + "}",
    )

    patcher.patch_distribution_metadata(dist_info)

    assert DOCKER_TORCH_REQUIREMENT in (dist_info / "METADATA").read_text(encoding="utf-8")


def test_metadata_patch_rejects_wrong_commit_without_mutation(tmp_path):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path, commit="deadbeef")
    metadata_path = dist_info / "METADATA"
    direct_url_path = dist_info / "direct_url.json"
    metadata_before = metadata_path.read_bytes()
    direct_url_before = direct_url_path.read_bytes()

    with pytest.raises(patcher.MetadataPatchError, match="archive URL"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before
    assert direct_url_path.read_bytes() == direct_url_before


def test_metadata_patch_rejects_unexpected_metadata_without_mutation(tmp_path):
    patcher = _metadata_patch_module()
    unexpected_metadata = "\n".join(
        (
            "Metadata-Version: 2.4",
            "Name: chatterbox-tts",
            "Version: 0.1.7",
            ORIGINAL_TORCH_REQUIREMENT.replace("2.6.0", "2.5.0"),
            ORIGINAL_TORCHAUDIO_REQUIREMENT,
            "",
        )
    )
    dist_info, _ = _write_fake_distribution(
        tmp_path,
        metadata=unexpected_metadata,
    )
    metadata_path = dist_info / "METADATA"
    direct_url_path = dist_info / "direct_url.json"
    metadata_before = metadata_path.read_bytes()
    direct_url_before = direct_url_path.read_bytes()

    with pytest.raises(patcher.MetadataPatchError, match="METADATA"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before
    assert direct_url_path.read_bytes() == direct_url_before


def test_metadata_patch_rejects_malformed_record_without_mutation(tmp_path):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    record_path.write_bytes(b"only,two\n")
    metadata_before = metadata_path.read_bytes()
    record_before = record_path.read_bytes()

    with pytest.raises(patcher.MetadataPatchError, match="RECORD"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before
    assert record_path.read_bytes() == record_before


def test_metadata_patch_rejects_inconsistent_record_without_mutation(tmp_path):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    record_before = record_path.read_bytes()
    record_path.write_bytes(record_before.replace(b"sha256=", b"sha256=wrong"))
    inconsistent_record = record_path.read_bytes()
    metadata_before = metadata_path.read_bytes()

    with pytest.raises(patcher.MetadataPatchError, match="RECORD"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before
    assert record_path.read_bytes() == inconsistent_record


def test_metadata_patch_rejects_inconsistent_direct_url_record_without_mutation(
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    direct_url_path = dist_info / "direct_url.json"
    record_path = dist_info / "RECORD"
    rows = list(
        csv.reader(io.StringIO(record_path.read_text(encoding="utf-8"), newline=""))
    )
    direct_url_record_path = f"{dist_info.name}/direct_url.json"
    for row in rows:
        if row[0] == direct_url_record_path:
            row[1:] = ["sha256=definitely-wrong", "1"]
    record_buffer = io.StringIO(newline="")
    csv.writer(record_buffer, lineterminator="\n").writerows(rows)
    record_path.write_text(record_buffer.getvalue(), encoding="utf-8")
    originals = {
        path: path.read_bytes()
        for path in (metadata_path, direct_url_path, record_path)
    }

    with pytest.raises(patcher.MetadataPatchError, match="direct_url.*RECORD"):
        patcher.patch_distribution_metadata(dist_info)

    assert {path: path.read_bytes() for path in originals} == originals


def test_metadata_patch_temp_failure_leaves_originals_unchanged(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    direct_url_path = dist_info / "direct_url.json"
    originals = {
        path: path.read_bytes()
        for path in (metadata_path, record_path, direct_url_path)
    }

    real_open = patcher.os.open

    def fail_temp(*args, **kwargs):
        if args[1] & patcher.os.O_CREAT:
            raise OSError("simulated temp failure")
        return real_open(*args, **kwargs)

    monkeypatch.setattr(patcher.os, "open", fail_temp)

    with pytest.raises(patcher.MetadataPatchError, match="temporary"):
        patcher.patch_distribution_metadata(dist_info)

    assert {path: path.read_bytes() for path in originals} == originals


def test_metadata_patch_rejects_target_swapped_after_validation(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    original_metadata_path = tmp_path / "original-METADATA"
    metadata_before = metadata_path.read_bytes()
    record_before = record_path.read_bytes()
    real_stage = patcher._stage_regular_temp
    swapped = False

    def swap_before_first_stage(target, content):
        nonlocal swapped
        if target == metadata_path and not swapped:
            metadata_path.rename(original_metadata_path)
            metadata_path.symlink_to(original_metadata_path)
            swapped = True
        return real_stage(target, content)

    monkeypatch.setattr(patcher, "_stage_regular_temp", swap_before_first_stage)

    with pytest.raises(patcher.MetadataPatchError, match="changed|regular"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.is_symlink()
    assert original_metadata_path.read_bytes() == metadata_before
    assert record_path.read_bytes() == record_before


def test_metadata_patch_rejects_direct_url_changed_in_place_before_commit(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    direct_url_path = dist_info / "direct_url.json"
    metadata_before = metadata_path.read_bytes()
    record_before = record_path.read_bytes()
    real_stage = patcher._stage_regular_temp

    def mutate_direct_url_after_staging(target, content):
        temp_path = real_stage(target, content)
        if target == record_path:
            direct_url_path.write_bytes(b'{"externally":"changed-before-commit"}')
        return temp_path

    monkeypatch.setattr(
        patcher,
        "_stage_regular_temp",
        mutate_direct_url_after_staging,
    )

    with pytest.raises(patcher.MetadataPatchError, match="direct_url"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before
    assert record_path.read_bytes() == record_before


def test_metadata_patch_holds_exclusive_input_locks_through_commit(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    input_paths = [
        dist_info / "METADATA",
        dist_info / "RECORD",
        dist_info / "direct_url.json",
    ]
    names_by_identity = {
        (path.stat().st_dev, path.stat().st_ino): path.name for path in input_paths
    }
    real_flock = fcntl.flock
    real_replace = patcher.os.replace
    acquisition_order = []
    locked_names = set()

    def track_flock(fd, operation):
        file_stat = os.fstat(fd)
        name = names_by_identity[(file_stat.st_dev, file_stat.st_ino)]
        if operation == fcntl.LOCK_EX:
            acquisition_order.append(name)
            locked_names.add(name)
        elif operation == fcntl.LOCK_UN:
            locked_names.remove(name)
        return real_flock(fd, operation)

    def require_all_locks(source, target):
        assert locked_names == {path.name for path in input_paths}
        return real_replace(source, target)

    monkeypatch.setattr(fcntl, "flock", track_flock)
    monkeypatch.setattr(patcher.os, "replace", require_all_locks)

    patcher.patch_distribution_metadata(dist_info)

    assert acquisition_order == sorted(path.name for path in input_paths)
    assert locked_names == set()


def test_metadata_patch_rolls_back_when_direct_url_changes_after_first_replace(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    direct_url_path = dist_info / "direct_url.json"
    metadata_before = metadata_path.read_bytes()
    record_before = record_path.read_bytes()
    real_replace = patcher.os.replace
    replace_calls = 0

    def mutate_after_first_replace(source, target):
        nonlocal replace_calls
        replace_calls += 1
        result = real_replace(source, target)
        if replace_calls == 1:
            direct_url_path.write_bytes(b'{"externally":"changed-after-replace"}')
        return result

    monkeypatch.setattr(patcher.os, "replace", mutate_after_first_replace)

    with pytest.raises(patcher.MetadataPatchError, match="direct_url|rollback"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before
    assert record_path.read_bytes() == record_before


def test_metadata_patch_second_replace_failure_rolls_back_originals(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    direct_url_path = dist_info / "direct_url.json"
    originals = {
        path: path.read_bytes()
        for path in (metadata_path, record_path, direct_url_path)
    }
    real_replace = patcher.os.replace
    replace_calls = 0

    def fail_second_replace(source, target):
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 2:
            raise OSError("simulated RECORD replace failure")
        return real_replace(source, target)

    monkeypatch.setattr(patcher.os, "replace", fail_second_replace)

    with pytest.raises(patcher.MetadataPatchError, match="rollback"):
        patcher.patch_distribution_metadata(dist_info)

    assert {path: path.read_bytes() for path in originals} == originals


def test_metadata_patch_keyboard_interrupt_on_second_replace_rolls_back_and_fsyncs(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    direct_url_path = dist_info / "direct_url.json"
    originals = {
        path: path.read_bytes()
        for path in (metadata_path, record_path, direct_url_path)
    }
    real_replace = patcher.os.replace
    real_fsync = patcher.os.fsync
    replace_calls = 0
    fsync_modes = []

    def interrupt_second_replace(source, target):
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 2:
            raise KeyboardInterrupt
        return real_replace(source, target)

    def track_fsync(fd):
        fsync_modes.append(patcher.os.fstat(fd).st_mode)
        return real_fsync(fd)

    monkeypatch.setattr(patcher.os, "replace", interrupt_second_replace)
    monkeypatch.setattr(patcher.os, "fsync", track_fsync)

    with pytest.raises(KeyboardInterrupt):
        patcher.patch_distribution_metadata(dist_info)

    assert {path: path.read_bytes() for path in originals} == originals
    assert any(patcher.stat.S_ISDIR(mode) for mode in fsync_modes)


def test_metadata_patch_interrupt_after_first_replace_rolls_back_originals(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    direct_url_path = dist_info / "direct_url.json"
    originals = {
        path: path.read_bytes()
        for path in (metadata_path, record_path, direct_url_path)
    }
    real_replace = patcher.os.replace
    replace_calls = 0

    def replace_then_interrupt(source, target):
        nonlocal replace_calls
        replace_calls += 1
        result = real_replace(source, target)
        if replace_calls == 1:
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(patcher.os, "replace", replace_then_interrupt)

    with pytest.raises(KeyboardInterrupt):
        patcher.patch_distribution_metadata(dist_info)

    assert {path: path.read_bytes() for path in originals} == originals


def test_metadata_patch_fsyncs_parent_directory_after_commit(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    real_fsync = patcher.os.fsync
    fsync_modes = []

    def track_fsync(fd):
        fsync_modes.append(patcher.os.fstat(fd).st_mode)
        return real_fsync(fd)

    monkeypatch.setattr(patcher.os, "fsync", track_fsync)

    patcher.patch_distribution_metadata(dist_info)

    assert any(patcher.stat.S_ISDIR(mode) for mode in fsync_modes)


@pytest.mark.parametrize(
    ("filename", "replacement_kind"),
    (
        ("METADATA", "symlink"),
        ("direct_url.json", "symlink"),
        ("RECORD", "directory"),
    ),
)
def test_metadata_patch_rejects_symlink_or_nonregular_inputs(
    tmp_path,
    filename,
    replacement_kind,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    target = dist_info / filename
    original = target.read_bytes()
    target.unlink()
    if replacement_kind == "symlink":
        backing = tmp_path / f"{filename}.backing"
        backing.write_bytes(original)
        target.symlink_to(backing)
    else:
        target.mkdir()

    with pytest.raises(patcher.MetadataPatchError, match="regular"):
        patcher.patch_distribution_metadata(dist_info)


@pytest.mark.parametrize(
    "additional_requirement",
    (
        ' requires-dist: Torch ==2.6.0 ; python_version < "3.14"',
        'REQUIRES-DIST:\ttorchaudio == 2.6.0; python_version < "3.14"',
    ),
)
def test_metadata_patch_rejects_semantic_torch_duplicates_without_mutation(
    tmp_path,
    additional_requirement,
):
    valid_metadata = "\n".join(
        (
            "Metadata-Version: 2.4",
            "Name: chatterbox-tts",
            "Version: 0.1.7",
            ORIGINAL_TORCH_REQUIREMENT,
            'Requires-Dist: torch>=2.9.0; python_version >= "3.14"',
            ORIGINAL_TORCHAUDIO_REQUIREMENT,
            'Requires-Dist: torchaudio>=2.9.0; python_version >= "3.14"',
            additional_requirement,
            "",
        )
    )
    dist_info, _ = _write_fake_distribution(tmp_path, metadata=valid_metadata)
    metadata_path = dist_info / "METADATA"
    metadata_before = metadata_path.read_bytes()

    patcher = _metadata_patch_module()
    with pytest.raises(patcher.MetadataPatchError, match="requirement"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before


def test_metadata_patch_rejects_embedded_source_bytes_without_mutation(tmp_path):
    embedded = f"X-Audit-Source: prefix {ORIGINAL_TORCH_REQUIREMENT} suffix"
    valid_metadata = "\n".join(
        (
            "Metadata-Version: 2.4",
            "Name: chatterbox-tts",
            "Version: 0.1.7",
            ORIGINAL_TORCH_REQUIREMENT,
            'Requires-Dist: torch>=2.9.0; python_version >= "3.14"',
            ORIGINAL_TORCHAUDIO_REQUIREMENT,
            'Requires-Dist: torchaudio>=2.9.0; python_version >= "3.14"',
            embedded,
            "",
        )
    )
    dist_info, _ = _write_fake_distribution(tmp_path, metadata=valid_metadata)
    metadata_path = dist_info / "METADATA"
    metadata_before = metadata_path.read_bytes()

    patcher = _metadata_patch_module()
    with pytest.raises(patcher.MetadataPatchError, match="embedded"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before


_ARCHIVE = f'"url":"{UPSTREAM_ARCHIVE_URL}"'
_HASHES = f'"archive_info":{{"hashes":{{"sha256":"{UPSTREAM_ARCHIVE_SHA256}"}}}}'


@pytest.mark.parametrize(
    ("direct_url_content", "error"),
    (
        (
            '{"url":"file:///tmp/chatterbox-other.tar.gz",' + _HASHES + "}",
            "archive URL",
        ),
        (
            '{"url":"https://github.com/resemble-ai/chatterbox.git",'
            f'"vcs_info":{{"commit_id":"{UPSTREAM_COMMIT}",'
            f'"requested_revision":"{UPSTREAM_COMMIT}","vcs":"git"}}}}',
            "keys",
        ),
        (
            "{" + _ARCHIVE + ',"archive_info":{"hashes":{"sha256":"' + "0" * 64 + '"}}}',
            "archive hashes",
        ),
        (
            "{" + _ARCHIVE + ',"archive_info":{"hash":"sha256=' + "0" * 64 + '"}}',
            "archive hash",
        ),
        (
            "{" + _ARCHIVE + ',"archive_info":{"hashes":{},"extra":true}}',
            "archive_info keys",
        ),
        (
            "{" + _ARCHIVE + ',"archive_info":[]}',
            "archive provenance",
        ),
        (
            "{" + _ARCHIVE + "," + _HASHES + ',"vcs_info":{}}',
            "keys",
        ),
        (
            '{"url":"file:///tmp/x.tar.gz",' + _ARCHIVE + "," + _HASHES + "}",
            "Duplicate",
        ),
    ),
)
def test_metadata_patch_rejects_untrusted_direct_url_without_mutation(
    tmp_path,
    direct_url_content,
    error,
):
    dist_info, _ = _write_fake_distribution(
        tmp_path,
        direct_url_content=direct_url_content,
    )
    metadata_path = dist_info / "METADATA"
    direct_url_path = dist_info / "direct_url.json"
    metadata_before = metadata_path.read_bytes()
    direct_url_before = direct_url_path.read_bytes()

    patcher = _metadata_patch_module()
    with pytest.raises(patcher.MetadataPatchError, match=error):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before
    assert direct_url_path.read_bytes() == direct_url_before


@pytest.mark.parametrize(
    "bad_requirement",
    (
        "Requires-Dist: this is not a valid requirement ???",
        'Requires-Dist: torch==2.6.0;\n python_version < "3.14"',
        'Requires-Dist: torch==2.6.0; "3.14" > python_version',
        'Requires-Dist: torch==2.6.0; python_version < "3.14" # comment',
    ),
)
def test_metadata_patch_rejects_invalid_folded_or_alternate_requirements(
    tmp_path,
    bad_requirement,
):
    metadata = "\n".join(
        (
            "Metadata-Version: 2.4",
            "Name: chatterbox-tts",
            "Version: 0.1.7",
            ORIGINAL_TORCH_REQUIREMENT,
            'Requires-Dist: torch>=2.9.0; python_version >= "3.14"',
            ORIGINAL_TORCHAUDIO_REQUIREMENT,
            'Requires-Dist: torchaudio>=2.9.0; python_version >= "3.14"',
            bad_requirement,
            "",
        )
    )
    dist_info, _ = _write_fake_distribution(tmp_path, metadata=metadata)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    originals = {
        path: path.read_bytes()
        for path in (metadata_path, record_path, dist_info / "direct_url.json")
    }

    patcher = _metadata_patch_module()
    with pytest.raises(patcher.MetadataPatchError, match="METADATA|requirement"):
        patcher.patch_distribution_metadata(dist_info)

    assert {path: path.read_bytes() for path in originals} == originals


def test_metadata_patch_rejects_core_metadata_parser_defects(tmp_path):
    malformed_metadata = "\n".join(
        (
            "Metadata-Version: 2.4",
            "Name: chatterbox-tts",
            "Version: 0.1.7",
            "not-a-header",
            ORIGINAL_TORCH_REQUIREMENT,
            ORIGINAL_TORCHAUDIO_REQUIREMENT,
            "",
        )
    )
    dist_info, _ = _write_fake_distribution(
        tmp_path,
        metadata=malformed_metadata,
    )
    metadata_path = dist_info / "METADATA"
    metadata_before = metadata_path.read_bytes()

    patcher = _metadata_patch_module()
    with pytest.raises(patcher.MetadataPatchError, match="defect"):
        patcher.patch_distribution_metadata(dist_info)

    assert metadata_path.read_bytes() == metadata_before


@pytest.mark.parametrize(
    "metadata_version_headers",
    (
        (),
        ("Metadata-Version: 2.4", "Metadata-Version: 2.4"),
        ("Metadata-Version: 2.3",),
    ),
)
def test_metadata_patch_rejects_unexpected_metadata_version(
    tmp_path,
    metadata_version_headers,
):
    metadata = "\n".join(
        (
            *metadata_version_headers,
            "Name: chatterbox-tts",
            "Version: 0.1.7",
            ORIGINAL_TORCH_REQUIREMENT,
            'Requires-Dist: torch>=2.9.0; python_version >= "3.14"',
            ORIGINAL_TORCHAUDIO_REQUIREMENT,
            'Requires-Dist: torchaudio>=2.9.0; python_version >= "3.14"',
            "",
        )
    )
    dist_info, _ = _write_fake_distribution(tmp_path, metadata=metadata)
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    originals = {
        path: path.read_bytes()
        for path in (metadata_path, record_path, dist_info / "direct_url.json")
    }

    patcher = _metadata_patch_module()
    with pytest.raises(patcher.MetadataPatchError, match="Metadata-Version"):
        patcher.patch_distribution_metadata(dist_info)

    assert {path: path.read_bytes() for path in originals} == originals


def test_distribution_discovery_accepts_canonical_name_variant(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    distribution = _FakeDistribution(dist_info, name="Chatterbox_TTS")
    monkeypatch.setattr(
        patcher.importlib_metadata,
        "distributions",
        lambda: [distribution],
    )

    assert patcher._installed_dist_info() == dist_info


def test_distribution_discovery_rejects_zero_or_duplicate_matches(
    monkeypatch,
    tmp_path,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)

    monkeypatch.setattr(patcher.importlib_metadata, "distributions", lambda: [])
    with pytest.raises(patcher.MetadataPatchError, match="exactly one"):
        patcher._installed_dist_info()

    duplicates = [
        _FakeDistribution(dist_info, name="chatterbox-tts"),
        _FakeDistribution(dist_info, name="Chatterbox.TTS"),
    ]
    monkeypatch.setattr(
        patcher.importlib_metadata,
        "distributions",
        lambda: duplicates,
    )
    with pytest.raises(patcher.MetadataPatchError, match="exactly one"):
        patcher._installed_dist_info()


@pytest.mark.parametrize(
    ("version", "include_direct_url", "error"),
    (
        ("0.1.8", True, "version"),
        ("0.1.7", False, "files"),
    ),
)
def test_distribution_discovery_rejects_wrong_version_or_file_listing(
    monkeypatch,
    tmp_path,
    version,
    include_direct_url,
    error,
):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path)
    distribution = _FakeDistribution(
        dist_info,
        version=version,
        include_direct_url=include_direct_url,
    )
    monkeypatch.setattr(
        patcher.importlib_metadata,
        "distributions",
        lambda: [distribution],
    )

    with pytest.raises(patcher.MetadataPatchError, match=error):
        patcher._installed_dist_info()


def test_dockerfiles_patch_metadata_after_upstream_install_then_run_pip_check():
    for dockerfile in DOCKERFILES:
        content = dockerfile.read_text(encoding="utf-8")
        upstream_install = content.index("--no-deps -r /tmp/chatterbox-upstream.txt")
        patch_copy = content.index(
            "COPY scripts/patch_chatterbox_metadata.py "
            "/usr/local/bin/patch_chatterbox_metadata.py"
        )
        patch_run = content.index(
            "RUN python /usr/local/bin/patch_chatterbox_metadata.py"
        )
        pip_check = content.index(
            "RUN uv pip check"
            if "uv pip install" in content
            else "RUN pip check"
        )

        assert upstream_install < patch_copy < patch_run < pip_check, dockerfile.name


IMPORT_CHECK = (
    'RUN HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HOME=/tmp/import-check \\\n'
    '    python -c "import chatterbox.mtl_tts, perth; assert perth.PerthImplicitWatermarker is not None, '
    "'perth has no watermarker: pkg_resources missing'\" && rm -rf /tmp/import-check\n"
)


def test_every_dockerfile_imports_the_model_module_right_after_pip_check():
    """pip check reads metadata only: onnx 1.19.0 with ml-dtypes 0.4.1 passed it
    and then failed `import chatterbox` (AttributeError float4_e2m1fn, measured),
    which the service hits only in its lifespan. The import stops the build."""
    for dockerfile in DOCKERFILES:
        content = dockerfile.read_text(encoding="utf-8")
        pip_check = "RUN uv pip check\n" if "uv pip install" in content else "RUN pip check\n"
        assert content.count(IMPORT_CHECK) == 1, dockerfile.name
        check_at = content.index(pip_check)
        import_at = content.index(IMPORT_CHECK)
        between = content[check_at + len(pip_check):import_at]
        assert all(line.startswith("#") for line in between.splitlines() if line), dockerfile.name
        assert import_at < content.index("COPY scripts/bake_pkuseg_model.py"), dockerfile.name
