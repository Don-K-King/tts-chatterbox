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
    # The export has no .git; the default-voice case reads the history of the checkout,
    # or of the checkout the caller names.
    assert re.search(r'cd "\$EXPORT" && [^\n]*SOURCE_CHECKOUT="\$\{SOURCE_CHECKOUT:-\$ROOT\}"', code)
    assert 'cd "$EXPORT" && ruff check' in code
    assert re.search(r"https_proxy=http://127\.0\.0\.1:9 .*\n?.*HF_HUB_OFFLINE=1", code)
    assert 'fetch.py" verify' in code
    assert re.search(r"gitleaks dir \. --redact", code)
    assert re.search(r"gitleaks git \. --redact", code)


LOCK_ARGS = ['"$EXPORT/docker/requirements-build.txt"', '"$EXPORT/docker/requirements-cpu.txt"']


def _lock_installs() -> list[list[str]]:
    code = "\n".join(_code_lines(CHECK)).replace("\\\n", " ")
    installs = [m.group(0).split() for m in re.finditer(r"uv pip install[^\n]*", code)]
    return [words for words in installs if "-r" in words and words[words.index("-r") + 1] == LOCK_ARGS[0]]


def test_the_test_venv_installs_the_build_and_cpu_locks_from_the_store_or_the_index():
    """The packages the tests import are the CPU image's: its two locks with
    their hashes, out of chatterbox-wheels-cpu - or, on a CI runner without a
    store, from the indexes the CPU lock was compiled against."""

    store, index = _lock_installs()
    for words in (store, index):
        assert "--require-hashes" in words
        assert [words[i + 1] for i, word in enumerate(words) if word == "-r"] == LOCK_ARGS
    assert "--no-index" in store
    assert store[store.index("--find-links") + 1] == '"$STORE/python/chatterbox-wheels-cpu"'
    assert "--no-index" not in index and "--find-links" not in index
    assert index[index.index("--index-url") + 1] == "https://pypi.org/simple"
    assert index[index.index("--extra-index-url") + 1] == "https://download.pytorch.org/whl/cpu"
    assert index[index.index("--index-strategy") + 1] == "unsafe-best-match"
    code = "\n".join(_code_lines(CHECK))
    assert re.search(r'if \[ "\$MODE" = store \]; then\n\s*VIRTUAL_ENV="\$VENV" uv pip install --quiet --no-index', code)
    assert re.search(r'PY311="\$\(uv python find 3\.11\)"', code)
    assert '"$PY311" -m venv "$VENV"' in code


def test_the_index_header_of_the_cpu_lock_matches_the_index_install():
    """The index install asks the indexes uv compiled the CPU lock with."""

    header = (ROOT / "docker" / "requirements-cpu.txt").read_text(encoding="utf-8").splitlines()[1]
    assert "--index-strategy unsafe-best-match" in header
    intent = (ROOT / "docker" / "requirements-cpu.in").read_text(encoding="utf-8")
    assert "PyTorch CPU index" in intent and "torch==2.7.0+cpu" in intent


def test_the_test_lock_installs_with_its_hashes():
    code = "\n".join(_code_lines(CHECK))
    assert 'uv pip install --quiet --require-hashes -r "$EXPORT/requirements-test.txt"' in code


def _function(name: str) -> str:
    text = CHECK.read_text(encoding="utf-8")
    return re.search(rf"(?ms)^{name}\(\) \{{\n.*?^\}}\n", text).group(0)


def _store_mode(store: Path, github_actions: str | None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
    if github_actions is not None:
        env["GITHUB_ACTIONS"] = github_actions
    script = f'set -euo pipefail\nSTORE="{store}"\n{_function("store_mode")}MODE="$(store_mode)"\necho "$MODE"\n'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, check=False, timeout=30)


def test_a_present_store_is_used_everywhere(tmp_path):
    store = tmp_path / "artifact-store"
    store.mkdir()
    for value in (None, "true"):
        done = _store_mode(store, value)
        assert (done.returncode, done.stdout) == (0, "store\n"), (value, done.stderr)


def test_a_missing_store_stops_the_gate_outside_ci(tmp_path):
    for value in (None, "", "false", "1"):
        done = _store_mode(tmp_path / "absent", value)
        assert done.returncode == 2, (value, done.stdout, done.stderr)
        assert done.stdout == ""
        assert "artefact store missing" in done.stderr


def test_only_a_github_runner_without_a_store_installs_from_the_index(tmp_path):
    done = _store_mode(tmp_path / "absent", "true")
    assert (done.returncode, done.stdout) == (0, "index\n"), done.stderr


def test_the_store_mode_is_decided_before_any_work():
    code = "\n".join(_code_lines(CHECK))
    assert code.index('MODE="$(store_mode)"') < code.index('EXPORT="$(mktemp')


def test_the_store_tests_are_deselected_only_in_index_mode():
    code = "\n".join(_code_lines(CHECK))
    assert 'if [ "$MODE" = index ]; then SELECT=(-m "not store"); fi' in code
    assert code.count('-m "not store"') == 1
    assert '"${SELECT[@]}" tests' in code


def test_the_store_marker_is_registered_and_marks_the_store_readers():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^  "store: ', pyproject, re.MULTILINE)
    mark = re.compile(r"(?m)^@pytest\.mark\.store$|marks=pytest\.mark\.store\b")
    marked = sorted(p.name for p in (ROOT / "tests").glob("test_*.py") if mark.search(p.read_text(encoding="utf-8")))
    assert marked == ["test_default_voices_store.py", "test_frontend_npm_store.py", "test_python_locks.py",
                      "test_runaway_guard.py"]


def test_the_verify_is_skipped_only_in_index_mode():
    code = "\n".join(_code_lines(CHECK)).replace("\\\n", " ")
    block = re.search(r'(?ms)^echo "== artefact store, offline"\n(.*?)^echo "== gitleaks', code).group(1)
    assert block.lstrip().startswith('if [ "$MODE" = store ]; then')
    assert block.index('fetch.py" verify') < block.index("verify skipped")


def test_node_is_required_only_with_a_store():
    """npm runs only in the offline frontend install, a store test."""

    code = "\n".join(_code_lines(CHECK))
    block = re.search(r'(?ms)^if \[ "\$MODE" = store \]; then\n  for tool in npm node; do\n.*?^fi\n', code)
    assert block and '[ "$NODE_MAJOR" = 24 ]' in block.group(0)
    assert re.search(r'^for tool in git ruff gitleaks uv "\$PYTHON"; do$', code, re.MULTILINE)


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
        ("SKIPPED [1] tests/test_api.py:588: /metrics contract not found at /x", False),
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
