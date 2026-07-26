#!/usr/bin/env python3
"""Align pinned Chatterbox wheel metadata with the Docker Torch 2.7 boundary."""

from __future__ import annotations

import argparse
from importlib import metadata as importlib_metadata
import json
from pathlib import Path
from typing import Any

UPSTREAM_URL = "https://github.com/resemble-ai/chatterbox.git"
UPSTREAM_COMMIT = "5de7a54aa4e5e2baadb0182dde554908b48b85c2"
REQUIREMENT_REWRITES = {
    'Requires-Dist: torch==2.6.0; python_version < "3.14"': (
        'Requires-Dist: torch==2.7.0; python_version < "3.14"'
    ),
    'Requires-Dist: torchaudio==2.6.0; python_version < "3.14"': (
        'Requires-Dist: torchaudio==2.7.0; python_version < "3.14"'
    ),
}


class MetadataPatchError(RuntimeError):
    """Raised when installed provenance or metadata differs from expectations."""


def _read_direct_url(path: Path) -> dict[str, Any]:
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MetadataPatchError(
            f"Cannot read valid direct_url.json at {path}"
        ) from exc
    if not isinstance(content, dict):
        raise MetadataPatchError(f"direct_url.json at {path} is not an object")
    return content


def _validate_direct_url(direct_url: dict[str, Any], path: Path) -> None:
    vcs_info = direct_url.get("vcs_info")
    if not isinstance(vcs_info, dict):
        raise MetadataPatchError(f"Missing VCS provenance in {path}")
    if direct_url.get("url") != UPSTREAM_URL:
        raise MetadataPatchError(
            f"Unexpected Chatterbox Git URL in {path}: {direct_url.get('url')!r}"
        )
    if vcs_info.get("vcs") != "git":
        raise MetadataPatchError(
            f"Unexpected Chatterbox VCS in {path}: {vcs_info.get('vcs')!r}"
        )
    if vcs_info.get("commit_id") != UPSTREAM_COMMIT:
        raise MetadataPatchError(
            f"Unexpected Chatterbox commit in {path}: " f"{vcs_info.get('commit_id')!r}"
        )
    if vcs_info.get("requested_revision") != UPSTREAM_COMMIT:
        raise MetadataPatchError(
            f"Unexpected requested Chatterbox revision in {path}: "
            f"{vcs_info.get('requested_revision')!r}"
        )


def patch_distribution_metadata(dist_info_dir: Path | str) -> Path:
    """Rewrite exactly two validated dependency lines in installed METADATA."""
    dist_info = Path(dist_info_dir)
    metadata_path = dist_info / "METADATA"
    direct_url_path = dist_info / "direct_url.json"

    direct_url = _read_direct_url(direct_url_path)
    _validate_direct_url(direct_url, direct_url_path)

    try:
        metadata = metadata_path.read_bytes()
    except OSError as exc:
        raise MetadataPatchError(
            f"Cannot read Chatterbox METADATA at {metadata_path}"
        ) from exc

    for original, replacement in REQUIREMENT_REWRITES.items():
        original_bytes = original.encode()
        replacement_bytes = replacement.encode()
        if metadata.splitlines().count(original_bytes) != 1:
            raise MetadataPatchError(
                f"Chatterbox METADATA must contain exactly one expected line: {original}"
            )
        if replacement_bytes in metadata.splitlines():
            raise MetadataPatchError(
                f"Chatterbox METADATA is already or unexpectedly patched: {replacement}"
            )

    patched_metadata = metadata
    for original, replacement in REQUIREMENT_REWRITES.items():
        patched_metadata = patched_metadata.replace(
            original.encode(),
            replacement.encode(),
        )

    try:
        metadata_path.write_bytes(patched_metadata)
    except OSError as exc:
        raise MetadataPatchError(
            f"Cannot write Chatterbox METADATA at {metadata_path}"
        ) from exc
    return metadata_path


def _installed_dist_info() -> Path:
    distribution = importlib_metadata.distribution("chatterbox-tts")
    dist_info = getattr(distribution, "_path", None)
    if not isinstance(dist_info, Path) or not dist_info.name.endswith(".dist-info"):
        raise MetadataPatchError("Cannot locate installed chatterbox-tts .dist-info")
    return dist_info


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist-info-dir", type=Path)
    args = parser.parse_args()
    metadata_path = patch_distribution_metadata(
        args.dist_info_dir or _installed_dist_info()
    )
    print(f"Patched Docker Torch requirements in {metadata_path}")


if __name__ == "__main__":
    main()
