"""The service contracts under contract/: what the build host's contract verb checks.

contract/ is the contract of the two model images (chatterbox-cpu,
chatterbox-gpu), contract/frontend/ the one of the admin frontend image. Per
folder http.json (routes with status and answer fields), health.json (health
route) and baked.json (what the image must carry); the model images add
metrics.txt (metric families). The build host judges a built image by these files.
These cases hold them to the real app, the Dockerfiles, the nginx template and
the store manifest of this commit, so a contract cannot promise what the image
does not answer or carry, and each http.md stays the rendering of its JSON.
The app is the real app.main driven in-process (torch and chatterbox stubbed
only where absent, the model never loaded), run with tmp_path as working
directory: what it writes (./voices of the error log) lands there.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CONTRACT = REPO / "contract"
FRONTEND_CONTRACT = CONTRACT / "frontend"
RENDER = REPO / "tools" / "render-contract.py"
MANIFEST = REPO / "tools" / "artifact-store" / "manifest.json"
# The Dockerfiles of the two model targets; chatterbox-gpu builds from Dockerfile.blackwell.
MODEL_DOCKERFILES = ("docker/Dockerfile.cpu", "docker/Dockerfile.blackwell")
FRONTEND_DOCKERFILE = REPO / "frontend" / "Dockerfile"
NGINX_TEMPLATE = REPO / "frontend" / "nginx.conf.template"
MODEL_DIR = "/opt/chatterbox-models/v3"


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: these cases need no server."""
    yield


def _json(folder: Path, name: str) -> dict:
    return json.loads((folder / name).read_text(encoding="utf-8"))


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    sys.path.insert(0, str(REPO / "tests"))
    try:
        from torchless_imports import stubbed_missing_model_dependencies
    finally:
        sys.path.remove(str(REPO / "tests"))
    monkeypatch.chdir(tmp_path)
    with stubbed_missing_model_dependencies():
        app_main = importlib.import_module("app.main")
    return TestClient(app_main.app)


def _answer_fields(response) -> set[str]:
    try:
        document = response.json()
    except ValueError:
        return set()
    return set(document) if isinstance(document, dict) else set()


# --- both folders ---------------------------------------------------------------


def test_every_contract_file_is_present():
    for name in ("http.json", "http.md", "health.json", "metrics.txt", "baked.json"):
        assert (CONTRACT / name).is_file(), f"contract/{name} is missing"
    for name in ("http.json", "http.md", "health.json", "baked.json"):
        assert (FRONTEND_CONTRACT / name).is_file(), f"contract/frontend/{name} is missing"


def test_http_md_is_the_rendering_of_the_json_files():
    done = subprocess.run(
        [sys.executable, "-I", str(RENDER), "--stdout"], capture_output=True, text=True, check=False, timeout=60
    )
    assert done.returncode == 0, done.stderr
    expected = (CONTRACT / "http.md").read_text(encoding="utf-8") + (FRONTEND_CONTRACT / "http.md").read_text(
        encoding="utf-8"
    )
    assert done.stdout == expected, "a contract http.md is stale - run python3 tools/render-contract.py"


# --- model images ----------------------------------------------------------------


def test_the_port_is_the_one_the_model_images_listen_on():
    port = _json(CONTRACT, "http.json")["port"]
    assert isinstance(port, int)
    for name in MODEL_DOCKERFILES:
        text = (REPO / name).read_text(encoding="utf-8")
        assert re.search(rf"(?m)^ENV PORT={port}$", text), name
        assert re.search(r"(?m)^EXPOSE \$\{PORT\}$", text), name


def test_every_route_answers_with_the_declared_status_and_fields(client):
    """Requested as the build host requests them: a JSON body where one is given."""

    routes = _json(CONTRACT, "http.json")["routes"]
    assert routes, "http.json lists no routes"
    for route in routes:
        response = client.request(route.get("method", "GET"), route["path"], json=route.get("body"))
        assert response.status_code == route.get("status", 200), (route, response.text[:200])
        fields = route.get("fields", [])
        if fields:
            assert set(fields) <= _answer_fields(response), (route, response.text[:200])


def test_the_health_route_answers_200_with_its_fields(client):
    health = _json(CONTRACT, "health.json")
    response = client.get(health["path"])
    assert response.status_code == 200
    assert set(health.get("fields", [])) <= _answer_fields(response)
    assert client.get(health["metrics_path"]).status_code == 200


def test_the_health_route_is_the_one_the_image_healthcheck_reads():
    path = _json(CONTRACT, "health.json")["path"]
    for name in MODEL_DOCKERFILES:
        text = (REPO / name).read_text(encoding="utf-8")
        assert f"curl -f http://localhost:${{PORT}}{path} " in text, name


def test_the_metrics_contract_names_its_families_on_type_lines():
    """The build host reads family names from `# TYPE` lines."""

    families = re.findall(r"(?m)^# TYPE (\S+) \S+$", (CONTRACT / "metrics.txt").read_text(encoding="utf-8"))
    assert len(families) == len(set(families)) >= 10


def _copied_files(dockerfile: Path, context: Path, workdir: str) -> dict[str, Path]:
    """Container path -> source file, for every plain `COPY <file>... <dest>` and
    every file below a `COPY <folder>/ <dest>/` of one Dockerfile."""

    copied: dict[str, Path] = {}
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts[:1] != ["COPY"] or any(p.startswith("--") for p in parts[1:]):
            continue
        *sources, dest = parts[1:]
        for source in sources:
            path = context / source
            target = dest if dest.startswith("/") else f"{workdir}/{dest.removeprefix('./')}"
            if path.is_file():
                copied[target.rstrip("/") + "/" + path.name if target.endswith("/") else target] = path
            elif path.is_dir():
                for file in path.rglob("*"):
                    if file.is_file():
                        copied[f"{target.rstrip('/')}/{file.relative_to(path)}"] = file
    return copied


def test_every_baked_entry_of_the_model_images_is_checkable_and_true_for_this_commit():
    """A file entry holds for both images: copied by each Dockerfile with that
    sha256, or a model file with the sha256 the store pins (both bake the six
    files into MODEL_DIR). A folder entry asks no more entries than each image
    puts there: the model files, the default voices without README.md (the
    root .dockerignore drops *.md), one model folder in the PKUSEG home."""

    entries = _json(CONTRACT, "baked.json")["entries"]
    assert entries, "baked.json lists nothing"
    copied = [_copied_files(REPO / name, REPO, "/app") for name in MODEL_DOCKERFILES]
    (model,) = [i for i in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"] if i["name"] == "chatterbox-v3"]
    pinned = {f"{MODEL_DIR}/{e['path']}": e["sha256"] for e in model["files"]}
    for entry in entries:
        path = entry["path"]
        assert path.startswith("/"), entry
        assert ("sha256" in entry) != ("min_count" in entry), entry
        if "min_count" in entry:
            minimum = entry["min_count"]
            assert isinstance(minimum, int) and minimum >= 1, entry
            if path == MODEL_DIR:
                assert minimum <= len(pinned), entry
            elif path == "/opt/pkuseg":
                assert minimum == 1, entry  # bake_pkuseg_model.py extracts one model folder there
            else:
                for files in copied:
                    below = [p for p, source in files.items()
                             if p.startswith(path + "/") and "/" not in p[len(path) + 1:] and source.suffix != ".md"]
                    assert minimum <= len(below), (path, sorted(below))
        elif path in pinned:
            assert entry["sha256"] == pinned[path], path
        else:
            for files in copied:
                assert path in files, f"{path}: not COPYed by every model Dockerfile"
                assert entry["sha256"] == hashlib.sha256(files[path].read_bytes()).hexdigest(), path
    paths = {entry["path"] for entry in entries}
    assert set(pinned) <= paths, "every baked model file is pinned in baked.json"
    assert {MODEL_DIR, "/opt/pkuseg", "/app/assets/default-voices"} <= paths


@pytest.mark.parametrize("name", MODEL_DOCKERFILES)
def test_the_baked_folders_are_the_ones_the_dockerfile_bakes_and_serves(name):
    text = (REPO / name).read_text(encoding="utf-8")
    assert f"--local-dir {MODEL_DIR}" in text
    assert re.search(rf"(?m)^ENV CHATTERBOX_MODEL_DIR={MODEL_DIR}$", text)
    assert re.search(r"(?m)^ENV PKUSEG_HOME=/opt/pkuseg$", text)
    assert re.search(r"(?m)^ARG BAKE_CHATTERBOX_MODEL=true$", text), "the model is baked by default"


# --- frontend image -------------------------------------------------------------


def test_the_frontend_port_is_the_one_nginx_listens_on():
    port = _json(FRONTEND_CONTRACT, "http.json")["port"]
    assert re.search(rf"(?m)^EXPOSE {port}$", FRONTEND_DOCKERFILE.read_text(encoding="utf-8"))
    assert re.search(rf"(?m)^\s*listen {port};$", NGINX_TEMPLATE.read_text(encoding="utf-8"))


def test_the_frontend_routes_are_served_by_nginx_alone():
    """Started alone (the contract run) the frontend has no chatterbox-tts beside
    it: every declared route must be one nginx answers itself - the bundle or a
    fixed return - never one of the proxied API locations."""

    template = NGINX_TEMPLATE.read_text(encoding="utf-8")
    proxied = re.findall(r"(?ms)location\s+(?:=\s+)?(\S+)\s*\{[^}]*proxy_pass", template)
    assert proxied, "the template proxies nothing - the parser is off"
    routes = [r["path"] for r in _json(FRONTEND_CONTRACT, "http.json")["routes"]]
    routes.append(_json(FRONTEND_CONTRACT, "health.json")["path"])
    for path in routes:
        assert not any(path.startswith(prefix) for prefix in proxied), (path, proxied)
    health = _json(FRONTEND_CONTRACT, "health.json")["path"]
    assert re.search(rf"(?ms)location {re.escape(health)} \{{[^}}]*return 200 ", template)


def test_every_baked_entry_of_the_frontend_is_checkable_and_true_for_this_commit():
    entries = _json(FRONTEND_CONTRACT, "baked.json")["entries"]
    assert entries
    copied = _copied_files(FRONTEND_DOCKERFILE, FRONTEND_DOCKERFILE.parent, "/app")
    for entry in entries:
        path = entry["path"]
        assert path.startswith("/"), entry
        assert ("sha256" in entry) != ("min_count" in entry), entry
        if "sha256" in entry:
            assert path in copied, f"{path}: not COPYed by frontend/Dockerfile"
            assert entry["sha256"] == hashlib.sha256(copied[path].read_bytes()).hexdigest(), path
    assert "/usr/share/nginx/html" in {entry["path"] for entry in entries}
    assert re.search(r"(?m)^COPY --from=builder /app/dist /usr/share/nginx/html$", FRONTEND_DOCKERFILE.read_text(
        encoding="utf-8"))


def test_the_frontend_carries_no_metrics_contract_until_it_serves_metrics():
    """nginx serves no /metrics; a metrics.txt here would promise families the
    image cannot answer (open decision: how the build host treats a service without
    metrics)."""

    assert not (FRONTEND_CONTRACT / "metrics.txt").exists()
    assert "/metrics" not in NGINX_TEMPLATE.read_text(encoding="utf-8")
