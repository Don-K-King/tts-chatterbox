#!/usr/bin/env bash
# Repository gate, run by .githooks/pre-push and by CI: pytest and ruff on an export of HEAD,
# the artefact store verified without network, then gitleaks over that export and
# over the history. The export keeps the tests away from the checkout's ignored
# files (the store); the store is read through ARTIFACT_STORE only, the history
# (the default voices' commit) through SOURCE_CHECKOUT - this checkout, unless the
# caller names another one, e.g. a checkout of the full history after a
# one-commit import.
# The tests run in a throwaway venv of python 3.11 (both images' interpreter)
# holding the build and CPU locks installed out of the store with their hashes,
# so the app modules import the real torch; pytest comes from the hash lock
# requirements-test.txt out of the uv cache (offline). npm (node 24, the line of
# the frontend's node:24-alpine stage) runs the offline frontend install.
# A skip fails the gate unless it is one of the suite's two known kinds: a test
# that needs the live server on :4123, or one marked slow (--runslow).
# The store never leaves the build host, so a GitHub runner has none: there
# (MODE=index) the venv takes the same hash locks from the package index (torch
# from the PyTorch CPU index), the tests marked `store` - they read the store
# itself or the history its default voices come from, which a clone
# does not hold - are deselected and the store verify is skipped; anywhere else
# a missing store stops the gate.
# Never `gitleaks dir .` in the checkout - that ignores .gitignore and would read
# the store.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMPROOT="$(cd "${TMPDIR:-/tmp}" && pwd -P)"
PYTHON="${PYTHON:-python3}"
STORE="$ROOT/artifact-store"
EXPORT=""
VENV=""
# The only skip reasons the gate lets through (pytest -rs text, after "file:line: ").
ALLOWED_SKIPS='API not available at http://localhost:4123\. Please start the server first\.|need --runslow option to run'
# Upstream service code the images copy (a lint fix there changes the image) and
# the upstream tests that already carry findings; everything else is linted.
RUFF_EXCLUDE=(app main.py start.py setup.py tests/conftest.py tests/run_tests.py
  tests/test_api.py tests/test_memory.py tests/test_regression.py
  tests/test_sse_streaming.py tests/test_status.py tests/test_streaming_frontend.py
  tests/test_summary.py tests/test_voice_library.py tests/test_voice_upload.py)

rm_own() {
  [ -n "${1:-}" ] || return 0
  case "$1" in
    "$TMPROOT"/tts-chatterbox-export.??????????|"$TMPROOT"/tts-chatterbox-venv.??????????) rm -rf -- "$1" ;;
    *) echo "refusing to delete unexpected path: $1" >&2 ;;
  esac
}
trap 'rm_own "$EXPORT"; rm_own "$VENV"' EXIT

store_mode() {
  if [ -d "$STORE" ]; then
    echo store
  elif [ "${GITHUB_ACTIONS:-}" = true ]; then
    echo index
  else
    echo "artefact store missing: $STORE (README, section \"Build\", says how to fill it)" >&2
    return 2
  fi
}

for tool in git ruff gitleaks uv "$PYTHON"; do
  command -v "$tool" >/dev/null || { echo "$tool not installed" >&2; exit 2; }
done

MODE="$(store_mode)"

# npm only runs in the offline frontend install, a `store` test.
if [ "$MODE" = store ]; then
  for tool in npm node; do
    command -v "$tool" >/dev/null || { echo "$tool not installed" >&2; exit 2; }
  done
  NODE_MAJOR="$(node --version | sed -E 's/^v([0-9]+)\..*/\1/')"
  [ "$NODE_MAJOR" = 24 ] || { echo "node $(node --version) on PATH, the frontend stage runs node 24" >&2; exit 2; }
fi

EXPORT="$(mktemp -d "$TMPROOT/tts-chatterbox-export.XXXXXXXXXX")"
git -C "$ROOT" archive HEAD | tar -x -C "$EXPORT"
echo "== export of $(git -C "$ROOT" rev-parse --short=12 HEAD)"

echo "== test venv (python 3.11, build + CPU lock from the $MODE)"
VENV="$(mktemp -d "$TMPROOT/tts-chatterbox-venv.XXXXXXXXXX")"
export UV_NO_CONFIG=1
if [ "$MODE" = store ]; then export UV_OFFLINE=1; fi
PY311="$(uv python find 3.11)" || { echo "python 3.11 missing: uv python install 3.11" >&2; exit 2; }
# The stdlib venv brings pip through ensurepip without network; fetch.py's
# pin-wheels cases import pip, and `uv venv --seed` would download it.
"$PY311" -m venv "$VENV"
if [ "$MODE" = store ]; then
  VIRTUAL_ENV="$VENV" uv pip install --quiet --no-index --require-hashes \
    --find-links "$STORE/python/chatterbox-wheels-cpu" \
    -r "$EXPORT/docker/requirements-build.txt" -r "$EXPORT/docker/requirements-cpu.txt"
else
  # The indexes the CPU lock was compiled against (its header).
  VIRTUAL_ENV="$VENV" uv pip install --quiet --require-hashes \
    --index-url https://pypi.org/simple --extra-index-url https://download.pytorch.org/whl/cpu \
    --index-strategy unsafe-best-match \
    -r "$EXPORT/docker/requirements-build.txt" -r "$EXPORT/docker/requirements-cpu.txt"
fi
VIRTUAL_ENV="$VENV" uv pip install --quiet --require-hashes -r "$EXPORT/requirements-test.txt" || {
  if [ "$MODE" = store ]; then
    echo "the test lock is not in the uv cache: run once with network:" \
      "uv pip install --python 3.11 --require-hashes --target \"\$(mktemp -d)\" -r requirements-test.txt" >&2
  fi
  exit 2
}

echo "== pytest"
SELECT=()
if [ "$MODE" = index ]; then SELECT=(-m "not store"); fi
# addopts of pyproject.toml ask for pytest-cov, which writes reports into the tree.
(cd "$EXPORT" && ARTIFACT_STORE="$STORE" SOURCE_CHECKOUT="${SOURCE_CHECKOUT:-$ROOT}" PYTHONDONTWRITEBYTECODE=1 \
  "$VENV/bin/python" -m pytest -q -rs -p no:cacheprovider \
  -o "addopts=--strict-markers --strict-config" "${SELECT[@]}" tests) | tee "$EXPORT/.pytest.out"
unexpected="$(grep -E '^SKIPPED ' "$EXPORT/.pytest.out" | grep -vE "^SKIPPED \[[0-9]+\] [^ ]+:[0-9]+: ($ALLOWED_SKIPS)$" || true)"
if [ -n "$unexpected" ]; then
  printf 'check: a test skipped for a reason the gate does not allow:\n%s\n' "$unexpected" >&2
  exit 1
fi

echo "== ruff"
EXCLUDES=()
for path in "${RUFF_EXCLUDE[@]}"; do EXCLUDES+=(--extend-exclude "$path"); done
(cd "$EXPORT" && ruff check --no-cache "${EXCLUDES[@]}" .)

echo "== artefact store, offline"
if [ "$MODE" = store ]; then
  env ARTIFACT_STORE="$STORE" https_proxy=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 \
    HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 HF_HUB_OFFLINE=1 \
    PYTHONDONTWRITEBYTECODE=1 "$PYTHON" -I "$EXPORT/tools/artifact-store/fetch.py" verify
else
  echo "no artefact store on a CI runner: verify skipped"
fi

echo "== gitleaks: export of HEAD"
# gitleaks dir resolves its path against the working directory: run it from inside.
(cd "$EXPORT" && gitleaks dir . --redact --no-banner --exit-code 1 --log-level warn)

echo "== gitleaks: history"
(cd "$ROOT" && gitleaks git . --redact --no-banner --exit-code 1 --log-level warn)

echo "check: ok"
