"""Pinned provenance and local loading boundary for Chatterbox Multilingual V3."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping, Optional, Type

DEFAULT_MODEL_DIR = Path("/opt/chatterbox-models/v3")
MODEL_FILE = "t3_mtl23ls_v3.safetensors"
MODEL_SHA256 = "5abca8321ede76f8e61f1cc0d19aea6c946b28871017ce8726f8a69203f05953"
REQUIRED_MODEL_FILES = (
    "ve.pt",
    MODEL_FILE,
    "s3gen.pt",
    "grapheme_mtl_merged_expanded_v1.json",
    "conds.pt",
    "Cangjie5_TC.json",
)
MODEL_PROVENANCE: Mapping[str, str] = {
    "family": "chatterbox",
    "variant": "multilingual-v3",
    "package_version": "0.1.7",
    "upstream_commit": "5de7a54aa4e5e2baadb0182dde554908b48b85c2",
    "model_revision": "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18",
    "model_file": MODEL_FILE,
    "model_sha256": MODEL_SHA256,
}


class ModelArtifactError(RuntimeError):
    """Raised when the baked V3 model is absent or does not match provenance."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as model_file:
        for chunk in iter(lambda: model_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_model_directory(model_dir: Path | str) -> Path:
    """Validate all required local files and the pinned V3 weight digest."""
    resolved_dir = Path(model_dir)
    missing = [
        filename
        for filename in REQUIRED_MODEL_FILES
        if not (resolved_dir / filename).is_file()
    ]
    if missing:
        raise ModelArtifactError(
            f"Chatterbox Multilingual V3 model directory {resolved_dir} is "
            f"missing required file(s): {', '.join(missing)}"
        )

    model_path = resolved_dir / MODEL_FILE
    actual_sha256 = _sha256(model_path)
    if actual_sha256 != MODEL_SHA256:
        raise ModelArtifactError(
            f"Chatterbox Multilingual V3 SHA-256 mismatch for {model_path}: "
            f"expected {MODEL_SHA256}, got {actual_sha256}"
        )

    return resolved_dir


def load_multilingual_model(
    model_dir: Path | str,
    device: Any,
    model_class: Optional[Type[Any]] = None,
) -> Any:
    """Load pinned multilingual V3 weights exclusively from local storage."""
    validated_dir = validate_model_directory(model_dir)
    if model_class is None:
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS

        model_class = ChatterboxMultilingualTTS

    return model_class.from_local(validated_dir, device, t3_model="v3")
