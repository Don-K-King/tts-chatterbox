"""Voice-name aliases a deployment supplies as one JSON file (``VOICE_ALIASES_FILE``).

The file maps a requested voice name to exactly one of
``{"voice": "<library voice>"}`` (resolve to that voice) or
``{"language": "<code>"}`` (synthesise with the default voice prompt in that
language when the library has no voice of that name). ``VOICE_ALIASES_FILE``
unset or empty: no aliases. Set but unreadable or malformed: ``VoiceAliasError``
at startup - a deployment that ships the file never runs silently without it.
Standard library only, so the file can be checked outside the service.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional

KINDS = ("voice", "language")
# The characters the voice library refuses in a voice name or alias.
_INVALID_NAME = re.compile(r'[/\\:*?"<>|]')
_LANGUAGE = re.compile(r"^[a-z]{2,3}$")


class VoiceAliasError(ValueError):
    """The alias file is unreadable or not of the documented shape."""


@dataclass(frozen=True)
class VoiceAliases:
    """``voices``: alias -> library voice; ``languages``: name -> fallback language."""

    voices: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    languages: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def names(self) -> frozenset[str]:
        return frozenset(self.voices) | frozenset(self.languages)


def _name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise VoiceAliasError(f"{what} must be a non-empty string without surrounding spaces: {value!r}")
    if _INVALID_NAME.search(value):
        raise VoiceAliasError(f"{what} contains a character a voice name cannot hold: {value!r}")
    return value


def parse_voice_aliases(data: Any) -> VoiceAliases:
    """Validate the decoded JSON of an alias file."""

    if not isinstance(data, dict):
        raise VoiceAliasError("the alias file must hold one JSON object")
    voices: dict[str, str] = {}
    languages: dict[str, str] = {}
    for name, entry in data.items():
        _name(name, "alias name")
        if not isinstance(entry, dict) or len(entry) != 1 or next(iter(entry)) not in KINDS:
            raise VoiceAliasError(f"{name!r}: expected exactly one of {list(KINDS)}, got {entry!r}")
        ((kind, value),) = entry.items()
        if kind == "voice":
            target = _name(value, f"{name!r}: voice")
            if target == name:
                raise VoiceAliasError(f"{name!r}: an alias cannot name itself")
            voices[name] = target
        else:
            if not isinstance(value, str) or not _LANGUAGE.match(value):
                raise VoiceAliasError(f"{name!r}: language must be a lower-case ISO 639 code, got {value!r}")
            languages[name] = value
    chained = sorted(alias for alias, target in voices.items() if target in voices)
    if chained:
        raise VoiceAliasError(f"an alias must name a voice, not another alias: {chained}")
    return VoiceAliases(MappingProxyType(voices), MappingProxyType(languages))


def load_voice_aliases(path: Optional[str]) -> VoiceAliases:
    """The aliases of ``path``; none for an unset or empty path."""

    if not path:
        return VoiceAliases()
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise VoiceAliasError(f"cannot read the alias file {path}: {exc}") from exc
    return parse_voice_aliases(data)


_loaded: Optional[tuple[str, VoiceAliases]] = None


def get_voice_aliases(path: Optional[str]) -> VoiceAliases:
    """The aliases of ``path`` (the caller passes ``Config.VOICE_ALIASES_FILE``),
    read once per path. The module imports no service code, so it loads alone."""

    global _loaded
    path = path or ""
    if _loaded is None or _loaded[0] != path:
        _loaded = (path, load_voice_aliases(path))
    return _loaded[1]
