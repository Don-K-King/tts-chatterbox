"""Protected bundled voices and Client voice-name compatibility rules."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Final

PROTECTED_VOICE_HASHES: Final[dict[str, str]] = {
    "ar_pat": "2f37af9bea1502a5eb6af9e7cd9497d7feec4101c42a7a974e4a8e3f2e5da9f8",
    "da_pat": "8e9e317cc49c1ff27d3a33fea1e100c5f274b31463c5293b1133d6e3a15a6220",
    "de_pat1": "65d9a67c65cd2b4ed4b492c48453c1376e1c4d1111bd6cf4dcce767ecff0a580",
    "el_pat": "c8d0ea459d896f354ec89aa514491f7ae670e1d97a0a3a234739b955c1c54f40",
    "es_pat": "0941c016e3df99a2f44091ba3d0855bebe8968b95a111e03084b2dea76dfbf62",
    "fi_pat": "4fd33906ae685b8127e6330a47e6dc4af007fac6b238bedb501fb5b666b15364",
    "fr_pat": "ddc05a0a3c8f7a10e80496b4d9461f6b6295fa27c4ab0815acfd25347ffbd487",
    "he_pat": "232924a9e4844fe7d1278650032215c22baaf6bddd4bc33aa8031418f23f310a",
    "hi_pat": "f2a1d18739bb17c188820756b7868ba60aee87efe1950dd8b93ca9a881bdf492",
    "it_pat": "d62a9de89fcb901e45d8d0a9e2525494156bb9b064d34140e65dd40af7c1951d",
    "ja_pat": "62f70c286aba8b9a0112fc066c146c00a454c514d632fdcefc4101cc37c9a8e7",
    "nl_pat": "87adeef80ab9ef2c8bbe8207750edd530890ba558b4ef418ee7b36e1cd2cd007",
    "no_pat": "b052408ab10fd3e4ee04e5db61eabce5f889c181801de60d4f4b17f7fc136cf3",
    "pl_pat": "f8eb4f1797534b89fb360510b739b9039e3622ab8855084979873bab3c67d747",
    "pt_pat": "08418dc0a51b38e9bd74b8bd19ad92c2258bc53feb94d85171a5450e11a5354a",
    "ru_pat": "f84cf7110b1724f7de8381efb7bd81ae7178033936817ee4a6b3efa59c50b400",
    "tr_pat": "8b36c483c8631161963ad07fbcf069c2be186e1e3003f85798b341c36c1c4676",
}

COMPATIBILITY_VOICE_ALIASES: Final[dict[str, str]] = {"de_pat": "de_pat1"}
CLIENT_MAPPER_FALLBACK_LANGUAGES: Final[dict[str, str]] = {
    "en_pat": "en",
    "ko_pat": "ko",
    "ms_pat": "ms",
    "sv_pat": "sv",
}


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

    return voice_name in PROTECTED_VOICE_HASHES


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

    for voice_name, expected_hash in PROTECTED_VOICE_HASHES.items():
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
