"""compose.example.yml: the one-service example a reader copies to start the service.

One service on an internal network: no host port (the voice library routes
upload, rename and delete voices without authentication), a locally built
image, the healthcheck on the route contract/health.json names, a volume per
directory the service writes, and only variables the image reads - a misspelt
name is silently ignored by the service and would leave the reader on a
default. The tests read files and write nothing.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "compose.example.yml"
HEALTH = ROOT / "contract" / "health.json"
READERS = [*sorted((ROOT / "app").rglob("*.py")), ROOT / "main.py"]
DOCKERFILES = [ROOT / "docker" / "Dockerfile.blackwell", ROOT / "docker" / "Dockerfile.cpu"]
READ = re.compile(r"""os\.(?:getenv|environ\.get)\(\s*['"]([A-Z][A-Z0-9_]*)['"]|os\.environ\[\s*['"]([A-Z][A-Z0-9_]*)['"]""")
ENV_LINE = re.compile(r"^ENV\s+([A-Z][A-Z0-9_]*)=(\S*)", re.MULTILINE)


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _service() -> dict:
    services = _compose()["services"]
    assert len(services) == 1, sorted(services)
    return next(iter(services.values()))


def _dockerfile_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for path in DOCKERFILES:
        env.update(ENV_LINE.findall(path.read_text(encoding="utf-8")))
    return env


def _variables_the_image_reads() -> set[str]:
    """Every name the service code reads, plus the names the Dockerfiles set
    for the runtime (offline switches) and the two the NVIDIA runtime reads."""

    names: set[str] = set()
    for path in READERS:
        names |= {a or b for a, b in READ.findall(path.read_text(encoding="utf-8"))}
    return names | set(_dockerfile_env()) | {"NVIDIA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES"}


def _mount_targets() -> dict[str, str]:
    """Container path -> volume name of every named-volume mount."""

    targets = {}
    for entry in _service()["volumes"]:
        source, target = entry.split(":")[:2]
        targets[target] = source
    return targets


def test_the_example_runs_exactly_one_service():
    assert len(_compose()["services"]) == 1


def test_the_service_publishes_no_host_port():
    service = _service()
    assert "ports" not in service
    assert "network_mode" not in service


def test_the_network_is_internal():
    networks = _compose()["networks"]
    assert _service()["networks"] == list(networks)
    assert all(spec.get("internal") is True for spec in networks.values())


def test_the_image_is_a_local_build_without_a_registry_host():
    image = _service()["image"]
    first = image.split("/", 1)[0]
    assert "/" not in image or not re.search(r"[.:]", first), image
    assert re.fullmatch(r"chatterbox-(cpu|gpu):local", image), image


def test_the_healthcheck_reads_the_contract_route():
    path = json.loads(HEALTH.read_text(encoding="utf-8"))["path"]
    test = " ".join(_service()["healthcheck"]["test"])
    assert re.search(rf"http://(127\.0\.0\.1|localhost):4123{re.escape(path)}(\s|$)", test), (path, test)


def test_every_variable_is_one_the_image_reads():
    environment = _service()["environment"]
    assert isinstance(environment, dict)
    assert sorted(set(environment) - _variables_the_image_reads()) == []


def test_the_reader_list_finds_the_known_names():
    """Guards the helper above: an empty or broken scan would pass any name."""

    names = _variables_the_image_reads()
    assert {"DEVICE", "VOICE_LIBRARY_DIR", "VOICE_ALIASES_FILE", "VOICES_MANIFEST_FILE", "HF_HUB_OFFLINE"} <= names
    assert "VOICE_LIBARY_DIR" not in names


def test_every_directory_the_service_writes_is_a_named_volume():
    """The voice library, the long-text jobs and the model cache outlive the container."""

    env = {**_dockerfile_env(), **_service()["environment"]}
    targets = _mount_targets()
    for key in ("VOICE_LIBRARY_DIR", "LONG_TEXT_DATA_DIR", "MODEL_CACHE_DIR"):
        assert env[key] in targets, key
    assert set(targets.values()) == set(_compose()["volumes"])


def test_the_container_gains_no_privileges():
    assert "no-new-privileges:true" in _service().get("security_opt", [])
