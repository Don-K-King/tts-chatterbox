"""Protected bundled voices: never deleted, renamed, replaced or re-labelled.

Which voices are protected, and their sha256, comes from the voice manifest a
deployment supplies (``VOICES_MANIFEST_FILE``): a JSON list of
``{"file": "<name>.wav", "sha256": "<64 hex>", "protected": true|false}``, the
voice name being the file name without its extension. Unset or empty: no
protected voice. Set but unreadable or malformed: ``VoiceManifestError`` at
startup.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional

from app.config import Config

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.wav$")


class VoiceManifestError(ValueError):
    """The voice manifest is unreadable or not of the documented shape."""


def parse_voice_manifest(data: Any) -> Mapping[str, str]:
    """Protected voice name -> sha256, from the decoded JSON of a manifest."""

    if not isinstance(data, list):
        raise VoiceManifestError("the voice manifest must hold one JSON list")
    protected: dict[str, str] = {}
    seen: set[str] = set()
    for entry in data:
        if not isinstance(entry, dict) or set(entry) != {"file", "sha256", "protected"}:
            raise VoiceManifestError(f"expected exactly file, sha256 and protected: {entry!r}")
        name, digest, flag = entry["file"], entry["sha256"], entry["protected"]
        if not isinstance(name, str) or not _FILE.match(name):
            raise VoiceManifestError(f"file must be a plain <name>.wav: {name!r}")
        if name in seen:
            raise VoiceManifestError(f"{name}: listed twice")
        seen.add(name)
        if not isinstance(digest, str) or not _SHA256.match(digest):
            raise VoiceManifestError(f"{name}: sha256 must be 64 lower-case hex")
        if not isinstance(flag, bool):
            raise VoiceManifestError(f"{name}: protected must be true or false")
        if flag:
            protected[name[: -len(".wav")]] = digest
    return MappingProxyType(protected)


def load_voice_manifest(path: Optional[str]) -> Mapping[str, str]:
    """The protected voices of the manifest at ``path``; none for an unset path."""

    if not path:
        return MappingProxyType({})
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise VoiceManifestError(f"cannot read the voice manifest {path}: {exc}") from exc
    return parse_voice_manifest(data)


_loaded: Optional[tuple[str, Mapping[str, str]]] = None


def protected_voices() -> Mapping[str, str]:
    """Protected voice name -> sha256 of ``Config.VOICES_MANIFEST_FILE``, read once per path."""

    global _loaded
    path = Config.VOICES_MANIFEST_FILE or ""
    if _loaded is None or _loaded[0] != path:
        _loaded = (path, load_voice_manifest(path))
    return _loaded[1]


class ProtectedVoiceError(RuntimeError):
    """Raised when a mutation targets a protected bundled voice."""

    def __init__(self, voice_name: str) -> None:
        self.voice_name = voice_name
        super().__init__(f"Protected voice '{voice_name}' cannot be modified")


class ProtectedVoiceValidationError(RuntimeError):
    """Raised when protected runtime voice files are absent or changed."""

    def __init__(
        self,
        *,
        missing: tuple[str, ...],
        changed: tuple[str, ...],
    ) -> None:
        self.missing = missing
        self.changed = changed
        problems = []
        if missing:
            problems.append(f"missing: {', '.join(missing)}")
        if changed:
            problems.append(f"changed: {', '.join(changed)}")
        super().__init__(
            "Protected voice validation failed (" + "; ".join(problems) + ")"
        )


def is_protected_voice(voice_name: str) -> bool:
    """Return whether ``voice_name`` identifies a protected bundled voice."""

    return voice_name in protected_voices()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as voice_file:
        for chunk in iter(lambda: voice_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_protected_voices(voice_dir: str | Path) -> None:
    """Validate protected WAV existence and hashes without changing the directory."""

    directory = Path(voice_dir)
    missing = []
    changed = []

    for voice_name, expected_hash in protected_voices().items():
        voice_path = directory / f"{voice_name}.wav"
        if not voice_path.is_file():
            missing.append(voice_name)
        elif _sha256(voice_path) != expected_hash:
            changed.append(voice_name)

    if missing or changed:
        raise ProtectedVoiceValidationError(
            missing=tuple(missing),
            changed=tuple(changed),
        )
