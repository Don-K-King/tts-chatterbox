#!/usr/bin/env bash
# Pins every npm package of frontend/package-lock.json into the artefact store
# as item chatterbox-frontend-npm: one registry tarball per locked URL, checked
# against the lock's sha512 integrity, recorded with url, sha256, size and that
# integrity; the item's revision is the sha256 of the lock. frontend/Dockerfile
# mounts the folder as the named context chatterbox-frontend-npm and runs
# `npm ci --offline` against a cache built from it, so the image build never
# asks the registry. Every platform's optional binaries (esbuild, rollup,
# tailwind oxide) are pinned, not only the image's musl ones: the lock names
# them all, and the gate compares the item with the whole lock.
#
#   lock-chatterbox-frontend.sh            pin the committed lock
#   lock-chatterbox-frontend.sh --relock   first re-resolve the lock from
#                                          package.json (npm, network), then pin
#
# Needs python3 and the network; --relock also npm (node 24, the line of the
# node:24-alpine build stage). ARTIFACT_STORE names another store than
# ./artifact-store.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."

case "${1:-}" in
    "") ;;
    --relock)
        (cd frontend && npm install --package-lock-only --ignore-scripts --no-audit --no-fund)
        ;;
    *)
        echo "usage: lock-chatterbox-frontend.sh [--relock]" >&2
        exit 64
        ;;
esac

python3 tools/artifact-store/fetch.py pin-npm \
    --name chatterbox-frontend-npm --dir npm/chatterbox-frontend \
    --target chatterbox-frontend --context chatterbox-frontend-npm \
    --lock frontend/package-lock.json
