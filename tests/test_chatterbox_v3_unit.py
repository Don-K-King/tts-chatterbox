"""Focused, dependency-free tests for the pinned Chatterbox V3 boundary."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILES = tuple(sorted((ROOT / "docker").glob("Dockerfile*")))
UPSTREAM_COMMIT = "5de7a54aa4e5e2baadb0182dde554908b48b85c2"
MODEL_REVISION = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"
MODEL_SHA256 = "5abca8321ede76f8e61f1cc0d19aea6c946b28871017ce8726f8a69203f05953"
MODEL_FILE = "t3_mtl23ls_v3.safetensors"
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
            "url": "https://github.com/resemble-ai/chatterbox.git",
            "vcs_info": {
                "commit_id": commit,
                "requested_revision": commit,
                "vcs": "git",
            },
        },
        separators=(",", ":"),
    )
    (dist_info / "direct_url.json").write_text(
        direct_url_content or default_direct_url,
        encoding="utf-8",
    )
    runtime_source = tmp_path / "chatterbox/mtl_tts.py"
    runtime_source.parent.mkdir()
    runtime_source.write_text("RUNTIME_SENTINEL = True\n", encoding="utf-8")
    return dist_info, runtime_source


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


def test_docker_upstream_requirement_is_exact():
    upstream_file = ROOT / "docker/chatterbox-upstream.txt"
    content = upstream_file.read_text(encoding="utf-8")
    expected = (
        "chatterbox-tts @ "
        f"git+https://github.com/resemble-ai/chatterbox.git@{UPSTREAM_COMMIT}"
    )

    assert content.strip() == expected
    _assert_only_pinned_chatterbox_ref(content, upstream_file.name)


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
        assert "BAKE_CHATTERBOX_MODEL" in content, dockerfile.name
        assert "type=secret,id=hf_token" in content, dockerfile.name
        assert "ARG HF_TOKEN" not in content, dockerfile.name
        assert "ENV HF_TOKEN" not in content, dockerfile.name
        assert MODEL_REVISION in content, dockerfile.name
        assert MODEL_SHA256 in content, dockerfile.name
        assert "/opt/chatterbox-models/v3" in content, dockerfile.name
        assert "HF_HUB_OFFLINE=1" in content, dockerfile.name
        assert "TRANSFORMERS_OFFLINE=1" in content, dockerfile.name


def test_model_bake_script_uses_exact_snapshot_and_allowlist():
    source = (ROOT / "scripts/bake_chatterbox_v3.py").read_text(encoding="utf-8")

    assert "snapshot_download(" in source
    assert 'repo_id="ResembleAI/chatterbox"' in source
    assert f'revision="{MODEL_REVISION}"' in source
    assert "local_dir=model_dir" in source
    for filename in REQUIRED_MODEL_FILES:
        assert repr(filename) in source or f'"{filename}"' in source
    assert MODEL_SHA256 in source
    assert "HF_TOKEN" in source


@pytest.mark.parametrize(
    ("dockerfile_name", "index_url"),
    (
        ("Dockerfile.cpu", "https://download.pytorch.org/whl/cpu"),
        ("Dockerfile.uv", "https://download.pytorch.org/whl/cpu"),
        ("Dockerfile", "https://download.pytorch.org/whl/cu128"),
        ("Dockerfile.gpu", "https://download.pytorch.org/whl/cu128"),
        ("Dockerfile.uv.gpu", "https://download.pytorch.org/whl/cu128"),
        ("Dockerfile.blackwell", "https://download.pytorch.org/whl/cu128"),
    ),
)
def test_dockerfiles_hold_torch_27_family(dockerfile_name, index_url):
    content = (ROOT / "docker" / dockerfile_name).read_text(encoding="utf-8")

    assert "torch==2.7.0" in content
    assert "torchvision==0.22.0" in content
    assert "torchaudio==2.7.0" in content
    assert index_url in content
    assert "torch==2.6.0" not in content
    assert "torchaudio==2.6.0" not in content


def test_metadata_patch_rewrites_only_exact_torch_requirements(tmp_path):
    patcher = _metadata_patch_module()
    dist_info, runtime_source = _write_fake_distribution(tmp_path)
    direct_url_path = dist_info / "direct_url.json"
    metadata_path = dist_info / "METADATA"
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


def test_metadata_patch_rejects_wrong_commit_without_mutation(tmp_path):
    patcher = _metadata_patch_module()
    dist_info, _ = _write_fake_distribution(tmp_path, commit="deadbeef")
    metadata_path = dist_info / "METADATA"
    direct_url_path = dist_info / "direct_url.json"
    metadata_before = metadata_path.read_bytes()
    direct_url_before = direct_url_path.read_bytes()

    with pytest.raises(patcher.MetadataPatchError, match="commit"):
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


@pytest.mark.parametrize(
    ("direct_url_content", "error"),
    (
        (
            '{"url":"https://example.invalid/chatterbox.git",'
            f'"vcs_info":{{"commit_id":"{UPSTREAM_COMMIT}",'
            f'"requested_revision":"{UPSTREAM_COMMIT}","vcs":"git"}}}}',
            "URL",
        ),
        (
            '{"url":"https://github.com/resemble-ai/chatterbox.git",'
            f'"vcs_info":{{"commit_id":"{UPSTREAM_COMMIT}",'
            f'"requested_revision":"{UPSTREAM_COMMIT}","vcs":"hg"}}}}',
            "VCS",
        ),
        (
            '{"url":"https://github.com/resemble-ai/chatterbox.git",'
            f'"vcs_info":{{"commit_id":"{UPSTREAM_COMMIT}",'
            '"requested_revision":"main","vcs":"git"}}',
            "revision",
        ),
        (
            '{"url":"https://github.com/resemble-ai/chatterbox.git",'
            f'"vcs_info":{{"commit_id":"{UPSTREAM_COMMIT}",'
            f'"requested_revision":"{UPSTREAM_COMMIT}","vcs":"git"}},'
            '"archive_info":{}}',
            "keys",
        ),
        (
            '{"url":"https://github.com/resemble-ai/chatterbox.git",'
            f'"vcs_info":{{"commit_id":"{UPSTREAM_COMMIT}",'
            f'"requested_revision":"{UPSTREAM_COMMIT}","vcs":"git","extra":true}}}}',
            "keys",
        ),
        (
            '{"url":"https://example.invalid/chatterbox.git",'
            '"url":"https://github.com/resemble-ai/chatterbox.git",'
            f'"vcs_info":{{"commit_id":"{UPSTREAM_COMMIT}",'
            f'"requested_revision":"{UPSTREAM_COMMIT}","vcs":"git"}}}}',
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
            if "RUN uv pip install --no-deps" in content
            else "RUN pip check"
        )

        assert upstream_install < patch_copy < patch_run < pip_check, dockerfile.name
