#!/usr/bin/env python3
"""Bake the exact Chatterbox Multilingual V3 snapshot into a local directory."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path

from huggingface_hub import snapshot_download

MODEL_REVISION = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"
MODEL_FILE = "t3_mtl23ls_v3.safetensors"
MODEL_SHA256 = "5abca8321ede76f8e61f1cc0d19aea6c946b28871017ce8726f8a69203f05953"
ALLOW_PATTERNS = [
    "ve.pt",
    "t3_mtl23ls_v3.safetensors",
    "s3gen.pt",
    "grapheme_mtl_merged_expanded_v1.json",
    "conds.pt",
    "Cangjie5_TC.json",
]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as model_file:
        for chunk in iter(lambda: model_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bake(model_dir: Path) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    snapshot_download(
        repo_id="ResembleAI/chatterbox",
        revision="5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18",
        local_dir=model_dir,
        allow_patterns=ALLOW_PATTERNS,
        token=os.getenv("HF_TOKEN"),
    )

    missing = [name for name in ALLOW_PATTERNS if not (model_dir / name).is_file()]
    if missing:
        raise RuntimeError(
            f"Downloaded Chatterbox snapshot is missing: {', '.join(missing)}"
        )

    actual_sha256 = _sha256(model_dir / MODEL_FILE)
    if actual_sha256 != MODEL_SHA256:
        raise RuntimeError(
            f"SHA-256 mismatch for {MODEL_FILE}: expected {MODEL_SHA256}, "
            f"got {actual_sha256}"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-dir", required=True, type=Path)
    parser.add_argument("--revision", required=True, choices=[MODEL_REVISION])
    parser.add_argument("--expected-sha256", required=True, choices=[MODEL_SHA256])
    args = parser.parse_args()
    bake(args.local_dir)


if __name__ == "__main__":
    main()
