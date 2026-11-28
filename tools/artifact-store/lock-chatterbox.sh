#!/usr/bin/env bash
# Recompiles this repository's locks and pins one file per locked package into
# the artefact store for each torch build: requirements-cpu.txt (torch +cpu)
# for the python:3.11-slim images (glibc 2.36), requirements-gpu.txt (torch
# +cu128) for the CUDA images on Ubuntu 22.04 (deadsnakes python3.11, glibc
# 2.35). Both images also install requirements-build.txt (pip, setuptools,
# wheel), the backend that builds chatterbox-tts from its source archive (item
# chatterbox-src). Needs uv, pip and the network. ARTIFACT_STORE names another
# store than ./artifact-store.
#
# Each lock is resolved for its image's one interpreter and platform, never
# --universal: over every Python >= 3.11 the unconditional numpy<2 of
# chatterbox-dependencies.txt held ml-dtypes at 0.4.1 for all of them (0.5 asks
# numpy >= 2.1 on 3.13), and onnx 1.19.0 then fails at `import chatterbox`
# (AttributeError float4_e2m1fn, measured) although pip check passed.
#
# The torch family comes from the PyTorch index, every other project from
# PyPI: uv resolves over both with unsafe-best-match (its default first-index
# strategy took requests 2.28.1, urllib3 1.26.13 and certifi 2022.12.7 from the
# PyTorch mirror - measured), pin-wheels then asks each index only for its own
# projects. triton belongs to the CUDA family: the index's triton 3.3.0 is
# PyTorch's own build, a different file than PyPI's (measured: sha256
# 3161a2bf... on PyPI matches none the lock took from the index). Extra
# arguments go to every `uv pip compile` (e.g. --upgrade); --upgrade also
# records today as both wheelhouses' resolve day.
#
# chatterbox-tts itself is item chatterbox-src, the GitHub archive of one
# commit, pinned by hand: a new commit changes the manifest item (revision,
# path, url, sha256, size of archive/<commit>.tar.gz), docker/chatterbox-upstream.txt
# (file name and --hash), the `test -f` archive path in all six Dockerfiles and
# UPSTREAM_COMMIT / UPSTREAM_ARCHIVE_SHA256 of scripts/patch_chatterbox_metadata.py;
# tests/test_artifact_store.py holds the five together.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."

TORCH_CPU="https://download.pytorch.org/whl/cpu"
TORCH_GPU="https://download.pytorch.org/whl/cu128"
PYTHON_VERSION="3.11"
CPU_GLIBC="2.36"
GPU_GLIBC="2.35"
UV_FLAGS=(--python-version "${PYTHON_VERSION}" --generate-hashes --quiet "$@")
TORCH_FLAGS=(--index-strategy unsafe-best-match)

# The day the six-month clock of tests/test_python_locks.py counts from: only a
# full --upgrade re-resolves every pin, so only it moves the recorded day.
RESOLVED=()
for arg in "$@"; do
    if [[ "${arg}" == "--upgrade" || "${arg}" == "-U" ]]; then
        RESOLVED=(--resolved "$(date +%F)")
    fi
done

# Compiled inside docker/ with relative paths, so the command each lock header
# records holds no checkout path.
(
    cd docker
    uv pip compile "${UV_FLAGS[@]}" --python-platform "x86_64-manylinux_${CPU_GLIBC/./_}" "${TORCH_FLAGS[@]}" \
        --extra-index-url "${TORCH_CPU}" requirements-cpu.in -o requirements-cpu.txt
    uv pip compile "${UV_FLAGS[@]}" --python-platform "x86_64-manylinux_${GPU_GLIBC/./_}" "${TORCH_FLAGS[@]}" \
        --extra-index-url "${TORCH_GPU}" requirements-gpu.in -o requirements-gpu.txt
    # Pure Python, read by both wheelhouses: resolved for the older glibc.
    uv pip compile "${UV_FLAGS[@]}" --python-platform "x86_64-manylinux_${GPU_GLIBC/./_}" \
        requirements-build.in -o requirements-build.txt
)

python3 tools/artifact-store/fetch.py pin-wheels \
    --name chatterbox-wheels-cpu --dir python/chatterbox-wheels-cpu \
    --target chatterbox-cpu --context chatterbox-wheels \
    --lock docker/requirements-build.txt \
    --lock docker/requirements-cpu.txt \
    --index-for "torch=${TORCH_CPU}" --index-for "torchvision=${TORCH_CPU}" --index-for "torchaudio=${TORCH_CPU}" \
    --python "${PYTHON_VERSION}" --glibc "${CPU_GLIBC}" "${RESOLVED[@]}"

python3 tools/artifact-store/fetch.py pin-wheels \
    --name chatterbox-wheels-gpu --dir python/chatterbox-wheels-gpu \
    --target chatterbox-gpu --context chatterbox-wheels \
    --lock docker/requirements-build.txt \
    --lock docker/requirements-gpu.txt \
    --index-for "torch=${TORCH_GPU}" --index-for "torchvision=${TORCH_GPU}" --index-for "torchaudio=${TORCH_GPU}" \
    --index-for "triton=${TORCH_GPU}" \
    --python "${PYTHON_VERSION}" --glibc "${GPU_GLIBC}" "${RESOLVED[@]}"
