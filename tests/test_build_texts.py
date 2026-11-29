"""Build texts name the named build context they lack, not who fills it.

The images are built from named contexts (tools/artifact-store/fetch.py lists
them per target); which build system passes them is the deployment's business.
A failing build therefore names the context, and no Dockerfile, bake script or
compose file names another repository's build script or network. Reads files
and calls the bake functions on empty folders below tmp_path; writes nothing
outside it and deletes nothing.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODEL_DOCKERFILES = ("docker/Dockerfile.cpu", "docker/Dockerfile.blackwell")
CONTEXT = re.compile(r"\b(chatterbox-(model|wheels|src|default-voices|voice-aliases|voices-manifest)|pkuseg-model)\b")
# Who fills a context: a script, a store manifest or a deployment tree.
FILLER = re.compile(r"\.sh\b|\.py\b|manifest\.json|docker[-]deployment/|build[-]and[-]push")
BUILD_FILES = (
    *MODEL_DOCKERFILES,
    "docker/chatterbox-upstream.txt",
    "docker/docker-compose.blackwell.yml",
    "docker/docker-compose.cpu.yml",
    "scripts/bake_chatterbox_v3.py",
    "scripts/bake_pkuseg_model.py",
    "scripts/patch_chatterbox_metadata.py",
)


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name", MODEL_DOCKERFILES)
def test_every_build_error_names_its_context_and_not_who_fills_it(name):
    errors = [line for line in (REPO / name).read_text(encoding="utf-8").splitlines() if "ERROR" in line]
    assert errors, f"{name}: no build error text found"
    for line in errors:
        assert CONTEXT.search(line), line
        assert not FILLER.search(line), line


@pytest.mark.parametrize("name", BUILD_FILES)
def test_no_build_file_names_another_repositorys_build_script(name):
    text = (REPO / name).read_text(encoding="utf-8")
    assert not re.search(r"docker[-]deployment/|build[-]and[-]push", text), name


@pytest.mark.parametrize("name", ("docker/docker-compose.blackwell.yml", "docker/docker-compose.cpu.yml"))
def test_compose_networks_carry_no_product_prefix(name):
    """A compose network is named for the service, not for one deployment's stack."""

    text = (REPO / name).read_text(encoding="utf-8")
    assert not re.search(r"(?m)^\s+[a-z0-9]+-live-translate:", text), name


def test_the_model_bake_error_names_the_context_only(tmp_path):
    baker = _load("bake_chatterbox_v3_texts", "scripts/bake_chatterbox_v3.py")
    source = tmp_path / "context"
    source.mkdir()
    with pytest.raises(RuntimeError) as raised:
        baker.bake(tmp_path / "model", source)
    message = str(raised.value)
    assert "chatterbox-model" in message
    assert not FILLER.search(message), message


def test_the_pkuseg_bake_error_names_the_context_only(tmp_path, monkeypatch):
    baker = _load("bake_pkuseg_model_texts", "scripts/bake_pkuseg_model.py")
    # The package check needs spacy-pkuseg installed; this case is about the archive text only.
    monkeypatch.setattr(baker, "_validate_installed_distribution", lambda: None)
    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(baker.PkusegBakeError) as raised:
        baker.bake_pkuseg_model(home, None)
    message = str(raised.value)
    assert "pkuseg-model" in message
    assert not FILLER.search(message), message
