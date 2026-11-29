#!/usr/bin/env python3
"""Bake the deployment's default voices into the image, each checked against the voice manifest.

The voice manifest (the JSON list app/core/voice_protection.py reads) names
every default voice file with its sha256. This copies exactly those files
from the build context folder into the seed folder of the image and stops the
build when one is missing or differs; a file of the folder the manifest does
not name stays out. Standard library only: it runs in the image build.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

SHA256 = re.compile(r"^[0-9a-f]{64}$")
FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.wav$")


class BakeError(RuntimeError):
    """A voice the manifest names cannot be baked as pinned."""


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_entries(manifest: Path) -> list[tuple[str, str]]:
    """(file, sha256) of every manifest entry, the shape checked."""

    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise BakeError(f"cannot read the voice manifest {manifest}: {exc}") from exc
    if not isinstance(data, list):
        raise BakeError("the voice manifest must hold one JSON list")
    entries: list[tuple[str, str]] = []
    for entry in data:
        if not isinstance(entry, dict) or set(entry) != {"file", "sha256", "protected"}:
            raise BakeError(f"expected exactly file, sha256 and protected: {entry!r}")
        name, digest = entry["file"], entry["sha256"]
        if not isinstance(name, str) or not FILE.match(name):
            raise BakeError(f"file must be a plain <name>.wav: {name!r}")
        if not isinstance(digest, str) or not SHA256.match(digest):
            raise BakeError(f"{name}: sha256 must be 64 lower-case hex")
        if name in {n for n, _ in entries}:
            raise BakeError(f"{name}: listed twice")
        entries.append((name, digest))
    return entries


def bake(source: Path, manifest: Path, target: Path) -> list[str]:
    """Copy and verify every manifest voice; return the file names baked."""

    entries = manifest_entries(manifest)
    problems = []
    for name, digest in entries:
        path = source / name
        if not path.is_file():
            problems.append(f"{name}: not in {source}")
        elif sha256_of(path) != digest:
            problems.append(f"{name}: sha256 differs from the voice manifest")
    if problems:
        raise BakeError(
            "the build context chatterbox-default-voices does not hold the manifest's voices:\n  "
            + "\n  ".join(problems)
        )
    target.mkdir(parents=True, exist_ok=True)
    for name, digest in entries:
        destination = target / name
        shutil.copyfile(source / name, destination)
        if sha256_of(destination) != digest:
            raise BakeError(f"{name}: changed while copying")
    return [name for name, _ in entries]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, required=True, help="folder of the voice files")
    parser.add_argument("--manifest", type=Path, required=True, help="the voice manifest (JSON list)")
    parser.add_argument("--target", type=Path, required=True, help="the image's seed folder")
    args = parser.parse_args(argv)
    try:
        baked = bake(args.source, args.manifest, args.target)
    except BakeError as exc:
        print(f"[default-voices] ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"[default-voices] baked {len(baked)} voice(s) into {args.target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
