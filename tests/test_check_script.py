"""The repository gate tools/check.sh and the pre-push hook that runs it.

Tests, ruff and gitleaks read an export of HEAD, never the checkout: there they
would see the artefact store and local files. The tests run in a throwaway venv
of the images' interpreter, installed from the locked CPU wheelhouse of the
store, so the app modules import the real torch. The store is verified without
network through ARTIFACT_STORE. The EXIT-trap case runs the gate's own cleanup
function on folders in tmp_path only.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "tools" / "check.sh"
HOOK = ROOT / ".githooks" / "pre-push"


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: these cases read the gate."""
    yield


def _code_lines(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]


def test_the_hook_and_the_gate_are_executable():
    assert os.access(HOOK, os.X_OK)
    assert os.access(CHECK, os.X_OK)


def test_the_hook_runs_the_gate():
    assert any("tools/check.sh" in line for line in _code_lines(HOOK))


def test_the_gate_runs_pytest_ruff_the_store_and_both_gitleaks_scans():
    code = "\n".join(_code_lines(CHECK))
    assert 'git -C "$ROOT" archive HEAD' in code
    assert re.search(r'cd "\$EXPORT" && ARTIFACT_STORE="\$STORE" .*\n?.*"\$VENV/bin/python" -m pytest', code)
    assert 'cd "$EXPORT" && ruff check' in code
    assert re.search(r"https_proxy=http://127\.0\.0\.1:9 .*\n?.*HF_HUB_OFFLINE=1", code)
    assert 'fetch.py" verify' in code
    assert re.search(r"gitleaks dir \. --redact", code)
    assert re.search(r"gitleaks git \. --redact", code)


def test_the_test_venv_installs_the_build_and_cpu_locks_from_the_store_only():
    """The packages the tests import are the CPU image's: its two locks with
    their hashes out of chatterbox-wheels-cpu, never an index."""

    code = "\n".join(_code_lines(CHECK)).replace("\\\n", " ")
    install = re.search(r"uv pip install[^\n]*", code)
    assert install, "the gate installs nothing into its venv"
    words = install.group(0).split()
    assert "--no-index" in words and "--require-hashes" in words
    assert words[words.index("--find-links") + 1] == '"$STORE/python/chatterbox-wheels-cpu"'
    locks = [words[i + 1] for i, word in enumerate(words) if word == "-r"]
    assert locks == ['"$EXPORT/docker/requirements-build.txt"', '"$EXPORT/docker/requirements-cpu.txt"']
    assert re.search(r'PY311="\$\(uv python find 3\.11\)"', code)
    assert '"$PY311" -m venv "$VENV"' in code


def _skip_filter() -> tuple[str, str]:
    text = CHECK.read_text(encoding="utf-8")
    allowed = re.search(r"(?m)^ALLOWED_SKIPS='([^']+)'$", text).group(1)
    line = next(line for line in _code_lines(CHECK) if line.startswith("unexpected="))
    return allowed, line


@pytest.mark.parametrize(
    "line, passes",
    [
        ("SKIPPED [301] tests/conftest.py:113: API not available at http://localhost:4123. Please start the server first.", True),
        ("SKIPPED [18] tests/conftest.py:215: need --runslow option to run", True),
        ("SKIPPED [1] tests/test_api.py:588: client /metrics contract not found at /x", False),
        ("SKIPPED [1] tests/test_x.py:3: could not import 'torch': No module named 'torch'", False),
        ("SKIPPED [1] tests/conftest.py:113: API not available at http://localhost:4123. Please start the server first. later", False),
    ],
)
def test_only_the_two_known_skip_kinds_pass_the_gate(tmp_path, line, passes):
    """A missing prerequisite must fail, never skip; the suite's live-server and
    slow tests are the two exceptions. Runs the gate's own filter line on a
    pytest -rs excerpt in tmp_path."""

    allowed, filter_line = _skip_filter()
    out = tmp_path / ".pytest.out"
    out.write_text(f"{line}\n1 passed\n", encoding="utf-8")
    script = f"ALLOWED_SKIPS='{allowed}'\nEXPORT='{tmp_path}'\n{filter_line}\nprintf '%s' \"$unexpected\"\n"
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True, timeout=30)
    assert (done.stdout == "") is passes, done.stdout


def test_the_gate_refuses_a_node_line_other_than_the_frontend_stage():
    code = "\n".join(_code_lines(CHECK))
    assert '[ "$NODE_MAJOR" = 24 ]' in code
    dockerfile = (ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"(?m)^FROM node:24-alpine@sha256:[0-9a-f]{64} AS builder$", dockerfile)


def test_gitleaks_dir_runs_only_inside_the_export():
    lines = [line for line in _code_lines(CHECK) if "gitleaks dir" in line]
    assert lines and all('cd "$EXPORT"' in line for line in lines)


def test_the_cleanup_deletes_only_its_own_export_and_venv(tmp_path):
    """What the EXIT trap removes when the run stops halfway: only folders that
    match the export and venv patterns under TMPDIR, never an empty or foreign path."""

    text = CHECK.read_text(encoding="utf-8")
    function = re.search(r"(?ms)^rm_own\(\) \{\n.*?^\}\n", text).group(0)
    foreign = tmp_path / "keep"
    foreign.mkdir()
    export = tmp_path / "tts-chatterbox-export.abcdefghij"
    venv = tmp_path / "tts-chatterbox-venv.abcdefghij"
    export.mkdir()
    venv.mkdir()
    for path in ("", str(foreign), str(export), str(venv)):
        script = f'TMPROOT="{tmp_path}"\n{function}rm_own "{path}"\n'
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr
    assert foreign.is_dir()
    assert not export.exists()
    assert not venv.exists()
