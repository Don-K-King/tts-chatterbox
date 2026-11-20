#!/usr/bin/env python3
"""Bake the exact Chatterbox Multilingual V3 snapshot from a local store folder.

The image build mounts the chatterbox-model context: the six files of
ResembleAI/chatterbox at MODEL_REVISION out of client's artefact store, fetched
once and sha256-verified there. This script never downloads; it copies the
files and re-checks the V3 weight before the image may ship it.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
from pathlib import Path

MODEL_REPO = "ResembleAI/chatterbox"
MODEL_REVISION = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"
MODEL_FILE = "t3_mtl23ls_v3.safetensors"
MODEL_SHA256 = "5abca8321ede76f8e61f1cc0d19aea6c946b28871017ce8726f8a69203f05953"
REQUIRED_FILES = (
    "ve.pt",
    "t3_mtl23ls_v3.safetensors",
    "s3gen.pt",
    "grapheme_mtl_merged_expanded_v1.json",
    "conds.pt",
    "Cangjie5_TC.json",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as model_file:
        for chunk in iter(lambda: model_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bake(model_dir: Path, source_dir: Path) -> None:
    missing = [name for name in REQUIRED_FILES if not (source_dir / name).is_file()]
    if missing:
        raise RuntimeError(
            f"The chatterbox-model context lacks {', '.join(missing)} - build through "
            "the build host's build script, which "
            f"passes {MODEL_REPO}@{MODEL_REVISION} from its artefact store"
        )

    model_dir.mkdir(parents=True, exist_ok=True)
    for name in REQUIRED_FILES:
        shutil.copyfile(source_dir / name, model_dir / name)

    # Hashed after the copy: the check covers the bytes the image ships.
    actual_sha256 = _sha256(model_dir / MODEL_FILE)
    if actual_sha256 != MODEL_SHA256:
        raise RuntimeError(
            f"SHA-256 mismatch for {MODEL_FILE}: expected {MODEL_SHA256}, "
            f"got {actual_sha256}"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--local-dir", required=True, type=Path)
    parser.add_argument("--revision", required=True, choices=[MODEL_REVISION])
    parser.add_argument("--expected-sha256", required=True, choices=[MODEL_SHA256])
    args = parser.parse_args()
    bake(args.local_dir, args.source_dir)


if __name__ == "__main__":
    main()
