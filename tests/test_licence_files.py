"""LICENSE, NOTICE.md and UPSTREAM.md: present, exact and in step with the pins.

The repository is a fork of travisvn/chatterbox-tts-api and keeps its licence:
`LICENSE` is the upstream file at the fork point, unchanged (LICENSE_SHA256,
byte for byte). That file is the GNU AGPL v3 text with the leading indents and
the double spaces after a full stop removed; SPDX's text of AGPL-3.0-only
(identical to AGPL-3.0-or-later) differs from it only in whitespace and in
three `http://` links the upstream file writes as `https://` (measured against
spdx/license-list-data tag v3.29.0, commit
31ba1a50e5397e00a304dbadc76531740e89ee48, raw sha256 SPDX_AGPL3_RAW_SHA256,
and against https://www.gnu.org/licenses/agpl-3.0.txt). So the licence is
checked twice: the bytes against the fork point, and the words against SPDX
(whitespace runs collapsed, `http://` read as `https://`). Both are
checksums, not keyword searches: a shortened or edited text would pass a
keyword test, and a pushed licence cannot be taken back.

A file under a licence of its own (the Inter font beside its OFL.txt; the OFL
forbids distributing the font under any other licence) is exempt from the
AGPL sentence of NOTICE.md only if NOTICE.md names it: every tracked licence
file outside the root must appear there by its path.

The default voices are deployment data, never part of this repository; no
tracked file names a voice file of that library or carries a provenance
remark about it (the remark is kept outside the repository). The tracked set
is `git ls-files` in a checkout and the tree itself in an export of HEAD
(tools/check.sh), which holds exactly the tracked files. Stdlib only; the
tests read files and write nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LICENSE = ROOT / "LICENSE"
NOTICE = ROOT / "NOTICE.md"
UPSTREAM = ROOT / "UPSTREAM.md"
MANIFEST = ROOT / "tools" / "artifact-store" / "manifest.json"
CHATTERBOX_PIN = ROOT / "docker" / "chatterbox-upstream.txt"
SEED_VOICES = ROOT / "assets" / "default-voices" / "voices.json"

LICENSE_SHA256 = "db52e3daad9260a1cc638efaf3f6b7a6bdead236365586a60078a9a287613037"
SPDX_AGPL3_RAW_SHA256 = "d8a6cc31abc16b6748c7a21f21611f5a1ec33f67d22ca23d7da1c19b95496bee"
SPDX_AGPL3_WORDS_SHA256 = "2cd0fb7883a3b3553dedbb0bad171646d46f51e2642951aae7c59cb5cec86c46"
UPSTREAM_FORK_COMMIT = "1fe29fe325dfac9413a4a8e99b323f8a32e2df4e"
UPSTREAM_AUTHOR = "Travis Van Nimwegen"
HOLDER = "the tts-chatterbox authors"

COMMIT = re.compile(r"`([0-9a-f]{40})`")
# A licence text by its file name: LICENSE, LICENCE.md, LICENSE-MIT.txt, COPYING,
# COPYING.LESSER, OFL.txt - never a source file that merely starts with the word.
LICENCE_FILE_NAME = re.compile(r"(?i)^(licen[cs]e|copying|ofl)([-.][\w.-]*)?$")
CODE_SUFFIXES = (".py", ".js", ".jsx", ".ts", ".tsx", ".json", ".sh", ".yml", ".yaml")
KNOWN_OWN_LICENCE_FILE = "frontend/src/assets/fonts/inter/OFL.txt"
# Spelt in pieces so that this file is no hit of the check it implements.
PROVENANCE_REMARK = re.compile("ungekl" + "(ä|ae)rt|provenance" + " unclear", re.IGNORECASE)


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: this gate needs no server."""
    yield


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _words(data: bytes) -> bytes:
    """The licence as SPDX matches it: whitespace runs are one space, and a
    link's scheme is no difference."""

    text = data.decode("utf-8").replace("http://", "https://")
    return " ".join(text.split()).encode("utf-8")


def _tracked_files() -> list[Path]:
    if (ROOT / ".git").exists():
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True
        ).stdout.decode("utf-8")
        return [ROOT / name for name in out.split("\0") if name]
    return [Path(d) / f for d, _, files in os.walk(ROOT) for f in files]


def _model_items() -> list[dict]:
    items = json.loads(MANIFEST.read_text(encoding="utf-8"))["items"]
    return [i for i in items if i["source"].startswith(("https://huggingface.co/", "https://github.com/"))]


def _seed_voice_names() -> list[str]:
    data = json.loads(SEED_VOICES.read_text(encoding="utf-8"))
    voices = data["voices"] if isinstance(data, dict) and "voices" in data else data
    names = list(voices) if isinstance(voices, dict) else [v["name"] for v in voices]
    assert names, "assets/default-voices/voices.json lists no voice"
    return names


@pytest.mark.parametrize("path", [LICENSE, NOTICE, UPSTREAM], ids=lambda p: p.name)
def test_the_three_files_are_there(path):
    assert path.is_file()


def test_the_licence_is_the_upstream_file_of_the_fork_point():
    assert _sha256(LICENSE.read_bytes()) == LICENSE_SHA256


def test_the_licence_is_the_spdx_agpl3_text_word_for_word():
    assert _sha256(_words(LICENSE.read_bytes())) == SPDX_AGPL3_WORDS_SHA256


BYTE_MUTATIONS = [
    lambda b: b.replace(b"WITHOUT", b"WITH", 1),
    lambda b: b.rsplit(b"\n\n", 1)[0] + b"\n",
    lambda b: b.replace(b"\n", b"\r\n"),
    lambda b: b.rstrip(b"\n"),
    lambda b: b"SPDX-License-Identifier: MIT\n\n" + b,
    lambda b: b + b"\n",
]
BYTE_MUTATION_IDS = ["edited", "shortened", "crlf", "no-final-newline", "header-added", "trailing-line"]
WORD_MUTATIONS = BYTE_MUTATIONS[:2] + [BYTE_MUTATIONS[4], lambda b: b.replace(b"Affero", b"Lesser", 1)]
WORD_MUTATION_IDS = ["edited", "shortened", "header-added", "other-licence"]


@pytest.mark.parametrize("mutate", BYTE_MUTATIONS, ids=BYTE_MUTATION_IDS)
def test_the_byte_checksum_refuses_a_changed_file(mutate):
    data = LICENSE.read_bytes()
    assert mutate(data) != data
    assert _sha256(mutate(data)) != LICENSE_SHA256


@pytest.mark.parametrize("mutate", WORD_MUTATIONS, ids=WORD_MUTATION_IDS)
def test_the_word_checksum_refuses_a_changed_text(mutate):
    assert _sha256(_words(mutate(LICENSE.read_bytes()))) != SPDX_AGPL3_WORDS_SHA256


def test_the_word_form_changes_only_whitespace_and_link_schemes():
    """Guards _words: it must not drop words, so LICENSE keeps its word count
    and the http/https map is the only replacement."""

    data = LICENSE.read_bytes()
    assert len(_words(data).split()) == len(data.split())
    assert _words(b"see  <http://fsf.org/>\n") == b"see <https://fsf.org/>"


def test_no_second_licence_file_competes_with_licence():
    root = sorted(
        p.name for p in ROOT.iterdir() if re.match(r"(?i)^(licen[cs]e|copying)(\.|$)", p.name) and p.is_file()
    )
    assert root == ["LICENSE"]
    assert not (ROOT / "LICENSES").exists()


def _is_licence_file(name: str) -> bool:
    return bool(LICENCE_FILE_NAME.match(name)) and not name.lower().endswith(CODE_SUFFIXES)


def _licence_files_outside_the_root() -> list[str]:
    return sorted(
        p.relative_to(ROOT).as_posix() for p in _tracked_files() if p.parent != ROOT and _is_licence_file(p.name)
    )


@pytest.mark.parametrize(
    "name, hit",
    [
        ("OFL.txt", True),
        ("LICENSE", True),
        ("Licence.md", True),
        ("LICENSE-MIT.txt", True),
        ("COPYING", True),
        ("COPYING.LESSER", True),
        ("license.py", False),
        ("licenses.json", False),
        ("test_licence_files.py", False),
        ("NOTICE.md", False),
    ],
)
def test_the_licence_file_pattern(name, hit):
    assert _is_licence_file(name) is hit


def test_every_licence_file_outside_the_root_is_named_in_the_notice():
    """NOTICE.md claims the AGPL for every file it does not list as under its
    own licence; a vendored font or library with its own licence text must be
    listed by the path of that text."""

    found = _licence_files_outside_the_root()
    assert KNOWN_OWN_LICENCE_FILE in found, "the walk no longer sees the Inter licence"
    text = NOTICE.read_text(encoding="utf-8")
    assert [path for path in found if f"`{path}`" not in text] == []


def test_the_notice_names_holder_licence_and_upstream_author():
    text = NOTICE.read_text(encoding="utf-8")
    for needle in (HOLDER, "GNU Affero General Public License", "version 3", "`LICENSE`", UPSTREAM_AUTHOR, "`UPSTREAM.md`"):
        assert needle in text, needle


def test_the_notice_names_every_upstream_model_and_source_with_its_pinned_revision():
    """A re-pin in the manifest must reach the notice in the same change."""

    text = NOTICE.read_text(encoding="utf-8")
    items = _model_items()
    missing = [
        f"{i['source']}@{i['revision']}"
        for i in items
        if re.sub(r"^https://(huggingface\.co|github\.com)/", "", i["source"]).split("/releases/")[0] not in text
        or i["revision"] not in text
    ]
    assert len(items) == 3 and missing == []


def test_the_notice_carries_no_provenance_remark_and_no_voice_file():
    text = NOTICE.read_text(encoding="utf-8")
    assert PROVENANCE_REMARK.search(text) is None
    assert re.search(r"provenance|herkunft", text, re.IGNORECASE) is None
    assert re.search(r"\.wav\b|_pat\b", text) is None
    assert [name for name in _seed_voice_names() if re.search(rf"\b{re.escape(name)}\b", text)] == []


def test_no_tracked_file_is_a_default_voice():
    assert [p for p in _tracked_files() if re.search(r"_pat\.wav$", p.name)] == []


def test_no_tracked_file_carries_a_provenance_remark():
    hits = []
    for path in _tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        if PROVENANCE_REMARK.search(text):
            hits.append(str(path.relative_to(ROOT)))
    assert hits == []


@pytest.mark.parametrize(
    "text, hit",
    [("Herkunft ungekl" + "ärt", True), ("Herkunft ungekl" + "aert", True), ("PROVENANCE " + "UNCLEAR", True), ("unklar", False)],
)
def test_the_remark_pattern_finds_both_spellings(text, hit):
    assert bool(PROVENANCE_REMARK.search(text)) is hit


def test_upstream_names_the_fork_point_and_a_full_commit_per_upstream():
    commits = COMMIT.findall(UPSTREAM.read_text(encoding="utf-8"))
    assert UPSTREAM_FORK_COMMIT in commits
    assert len(set(commits)) >= 2


def test_upstream_names_the_chatterbox_commit_the_images_pin():
    """UPSTREAM.md and docker/chatterbox-upstream.txt move together."""

    pinned = re.search(r"chatterbox-([0-9a-f]{40})\.tar\.gz", CHATTERBOX_PIN.read_text(encoding="utf-8"))
    assert pinned, "docker/chatterbox-upstream.txt pins no chatterbox commit"
    assert f"`{pinned[1]}`" in UPSTREAM.read_text(encoding="utf-8")
