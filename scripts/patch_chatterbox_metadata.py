#!/usr/bin/env python3
"""Align pinned Chatterbox wheel metadata with the Docker Torch 2.7 boundary.

Advisory locks close cooperative in-place mutation races during the Docker build.
Portable multi-file atomicity is not possible: if SIGKILL or power loss interrupts
the Docker ``RUN`` instruction between replacements, Docker layer semantics ensure
that the incomplete filesystem state is not committed into an image layer.
"""

from __future__ import annotations

import argparse
import base64
from collections import Counter
from contextlib import contextmanager
import csv
from email import policy
from email.parser import BytesParser
import fcntl
import hashlib
from importlib import metadata as importlib_metadata
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any, NamedTuple

from packaging.requirements import InvalidRequirement, Requirement

UPSTREAM_COMMIT = "5de7a54aa4e5e2baadb0182dde554908b48b85c2"
# The images install chatterbox-tts from this source archive of the commit
# (client's artefact-store item chatterbox-src, mounted as a build context) via
# docker/chatterbox-upstream.txt, never from GitHub.
UPSTREAM_ARCHIVE_URL = f"file:///store/chatterbox-src/chatterbox-{UPSTREAM_COMMIT}.tar.gz"
UPSTREAM_ARCHIVE_SHA256 = "003f8c85dcfeb2d91b3a6f97f43b74703d15131e987dfabb7f3d9aee7c0da2cf"
EXPECTED_NAME = "chatterbox-tts"
EXPECTED_VERSION = "0.1.7"
EXPECTED_METADATA_VERSION = "2.4"
EXPECTED_DIST_INFO_NAME = "chatterbox_tts-0.1.7.dist-info"
REQUIREMENT_REWRITES = {
    'Requires-Dist: torch==2.6.0; python_version < "3.14"': (
        'Requires-Dist: torch==2.7.0; python_version < "3.14"'
    ),
    'Requires-Dist: torchaudio==2.6.0; python_version < "3.14"': (
        'Requires-Dist: torchaudio==2.7.0; python_version < "3.14"'
    ),
}
ALLOWED_TORCH_REQUIREMENTS = frozenset(REQUIREMENT_REWRITES) | {
    'Requires-Dist: torch>=2.9.0; python_version >= "3.14"',
    'Requires-Dist: torchaudio>=2.9.0; python_version >= "3.14"',
}
REQUIRES_DIST_PATTERN = re.compile(
    rb"^[ \t]*requires-dist[ \t]*:[ \t]*(?P<name>[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)


class MetadataPatchError(RuntimeError):
    """Raised when installed provenance or metadata differs from expectations."""


class _RegularFileSnapshot(NamedTuple):
    content: bytes
    device: int
    inode: int


class _LockedRegularFile(NamedTuple):
    path: Path
    label: str
    fd: int
    snapshot: _RegularFileSnapshot


def _canonicalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _require_directory(path: Path, label: str) -> None:
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        raise MetadataPatchError(f"Cannot inspect {label} at {path}") from exc
    if not stat.S_ISDIR(mode):
        raise MetadataPatchError(f"{label} must be a real directory: {path}")


def _regular_file_flags(*, writable: bool) -> int:
    flags = os.O_RDWR if writable else os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return flags


def _open_regular_file(path: Path, label: str, *, writable: bool) -> int:
    try:
        fd = os.open(path, _regular_file_flags(writable=writable))
    except OSError as exc:
        raise MetadataPatchError(f"{label} must be a regular file: {path}") from exc
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise MetadataPatchError(f"{label} must be a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_fd_content(fd: int, path: Path, label: str) -> bytes:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        while chunk := os.read(fd, 1024 * 1024):
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise MetadataPatchError(f"Cannot read {label} at {path}") from exc


def _snapshot_regular_fd(fd: int, path: Path, label: str) -> _RegularFileSnapshot:
    file_stat = os.fstat(fd)
    if not stat.S_ISREG(file_stat.st_mode):
        raise MetadataPatchError(f"{label} must be a regular file: {path}")
    return _RegularFileSnapshot(
        _read_fd_content(fd, path, label),
        file_stat.st_dev,
        file_stat.st_ino,
    )


def _read_regular_file(path: Path, label: str) -> _RegularFileSnapshot:
    fd = _open_regular_file(path, label, writable=False)
    try:
        return _snapshot_regular_fd(fd, path, label)
    finally:
        os.close(fd)


@contextmanager
def _locked_regular_files(
    files: tuple[tuple[Path, str, bool], ...],
):
    locked_files = []
    try:
        for path, label, writable in sorted(files, key=lambda item: item[0].name):
            fd = _open_regular_file(path, label, writable=writable)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                snapshot = _snapshot_regular_fd(fd, path, label)
            except BaseException:
                os.close(fd)
                raise
            locked_files.append(_LockedRegularFile(path, label, fd, snapshot))
        yield {locked_file.path: locked_file for locked_file in locked_files}
    finally:
        for locked_file in reversed(locked_files):
            try:
                fcntl.flock(locked_file.fd, fcntl.LOCK_UN)
            finally:
                os.close(locked_file.fd)


def _require_snapshot_content_unchanged(locked_file: _LockedRegularFile) -> None:
    current_content = _read_fd_content(
        locked_file.fd,
        locked_file.path,
        locked_file.label,
    )
    if current_content != locked_file.snapshot.content:
        raise MetadataPatchError(
            f"{locked_file.label} changed in place after validation at "
            f"{locked_file.path}"
        )


def _fsync_regular_file(path: Path, label: str) -> None:
    fd = _open_regular_file(path, label, writable=True)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise MetadataPatchError(f"Cannot open directory for fsync: {path}") from exc
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise MetadataPatchError(f"Cannot fsync non-directory path: {path}")
        os.fsync(fd)
    except OSError as exc:
        raise MetadataPatchError(f"Cannot fsync directory: {path}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _require_unchanged_regular_file(
    path: Path,
    label: str,
    snapshot: _RegularFileSnapshot,
) -> None:
    try:
        current_stat = path.lstat()
    except OSError as exc:
        raise MetadataPatchError(f"{label} changed after validation at {path}") from exc
    if (
        not stat.S_ISREG(current_stat.st_mode)
        or current_stat.st_dev != snapshot.device
        or current_stat.st_ino != snapshot.inode
    ):
        raise MetadataPatchError(
            f"{label} changed or is no longer a regular file at {path}"
        )


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    content: dict[str, Any] = {}
    for key, value in pairs:
        if key in content:
            raise MetadataPatchError(f"Duplicate key in direct_url.json: {key!r}")
        content[key] = value
    return content


def _read_direct_url(path: Path, raw_content: bytes) -> dict[str, Any]:
    try:
        content = json.loads(
            raw_content.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MetadataPatchError(
            f"Cannot parse valid direct_url.json at {path}"
        ) from exc
    if not isinstance(content, dict):
        raise MetadataPatchError(f"direct_url.json at {path} is not an object")
    return content


def _validate_direct_url(direct_url: dict[str, Any], path: Path) -> None:
    """Provenance is the pinned source archive. pip records its sha256 under
    archive_info; uv records an empty archive_info (measured, uv 0.13.5) - its
    --require-hashes install has checked the same sha256 by then."""
    if set(direct_url) != {"url", "archive_info"}:
        raise MetadataPatchError(
            f"Unexpected top-level direct_url.json keys in {path}: "
            f"{sorted(direct_url)}"
        )
    if direct_url.get("url") != UPSTREAM_ARCHIVE_URL:
        raise MetadataPatchError(
            f"Unexpected Chatterbox archive URL in {path}: {direct_url.get('url')!r}"
        )
    archive_info = direct_url.get("archive_info")
    if not isinstance(archive_info, dict):
        raise MetadataPatchError(f"Missing archive provenance in {path}")
    if not set(archive_info) <= {"hash", "hashes"}:
        raise MetadataPatchError(
            f"Unexpected archive_info keys in {path}: {sorted(archive_info)}"
        )
    if "hash" in archive_info and archive_info["hash"] != f"sha256={UPSTREAM_ARCHIVE_SHA256}":
        raise MetadataPatchError(
            f"Unexpected Chatterbox archive hash in {path}: {archive_info['hash']!r}"
        )
    if "hashes" in archive_info and archive_info["hashes"] != {"sha256": UPSTREAM_ARCHIVE_SHA256}:
        raise MetadataPatchError(
            f"Unexpected Chatterbox archive hashes in {path}: {archive_info['hashes']!r}"
        )


def _requirement_key(requirement: Requirement) -> tuple[Any, ...]:
    return (
        _canonicalize_name(requirement.name),
        tuple(sorted(requirement.extras)),
        str(requirement.specifier),
        requirement.url,
        str(requirement.marker) if requirement.marker is not None else None,
    )


def _validate_core_metadata(metadata: bytes, path: Path) -> None:
    message = BytesParser(policy=policy.default).parsebytes(metadata)
    header_defects = [
        defect
        for _, header in message.items()
        for defect in getattr(header, "defects", ())
    ]
    if message.defects or header_defects:
        raise MetadataPatchError(
            f"Core METADATA parser defect in {path}: "
            f"{[*message.defects, *header_defects]!r}"
        )

    metadata_versions = message.get_all("Metadata-Version", [])
    names = message.get_all("Name", [])
    versions = message.get_all("Version", [])
    if (
        len(metadata_versions) != 1
        or str(metadata_versions[0]) != EXPECTED_METADATA_VERSION
    ):
        raise MetadataPatchError(
            f"Unexpected Metadata-Version header in METADATA at {path}"
        )
    if len(names) != 1 or _canonicalize_name(str(names[0])) != EXPECTED_NAME:
        raise MetadataPatchError(f"Unexpected Name header in METADATA at {path}")
    if len(versions) != 1 or str(versions[0]) != EXPECTED_VERSION:
        raise MetadataPatchError(f"Unexpected Version header in METADATA at {path}")

    target_requirements = []
    for raw_requirement in message.get_all("Requires-Dist", []):
        try:
            requirement = Requirement(str(raw_requirement))
        except InvalidRequirement as exc:
            raise MetadataPatchError(
                f"Invalid PEP 508 requirement in METADATA at {path}: "
                f"{raw_requirement!r}"
            ) from exc
        if _canonicalize_name(requirement.name) in {"torch", "torchaudio"}:
            target_requirements.append(_requirement_key(requirement))

    expected_requirements = Counter(
        _requirement_key(Requirement(line.removeprefix("Requires-Dist: ")))
        for line in ALLOWED_TORCH_REQUIREMENTS
    )
    if Counter(target_requirements) != expected_requirements:
        raise MetadataPatchError(
            f"Unexpected semantic torch/torchaudio requirement set in METADATA at {path}"
        )


def _patch_metadata_bytes(metadata: bytes, path: Path) -> bytes:
    _validate_core_metadata(metadata, path)
    metadata_lines = metadata.splitlines(keepends=True)
    line_contents = [line.rstrip(b"\r\n") for line in metadata_lines]

    for original, replacement in REQUIREMENT_REWRITES.items():
        original_bytes = original.encode()
        replacement_bytes = replacement.encode()
        if line_contents.count(original_bytes) != 1:
            raise MetadataPatchError(
                f"Chatterbox METADATA must contain exactly one expected line: {original}"
            )
        if metadata.count(original_bytes) != 1:
            raise MetadataPatchError(
                f"Chatterbox METADATA contains embedded source bytes: {original}"
            )
        if replacement_bytes in line_contents:
            raise MetadataPatchError(
                f"Chatterbox METADATA is already or unexpectedly patched: {replacement}"
            )

    allowed_requirements = {
        requirement.encode() for requirement in ALLOWED_TORCH_REQUIREMENTS
    }
    for line in line_contents:
        match = REQUIRES_DIST_PATTERN.match(line)
        if match is None:
            continue
        distribution_name = _canonicalize_name(match.group("name").decode("ascii"))
        if (
            distribution_name in {"torch", "torchaudio"}
            and line not in allowed_requirements
        ):
            raise MetadataPatchError(
                "Unexpected Chatterbox torch/torchaudio requirement in METADATA: "
                f"{line!r}"
            )

    rewrite_bytes = {
        original.encode(): replacement.encode()
        for original, replacement in REQUIREMENT_REWRITES.items()
    }
    patched_lines = []
    for line, content in zip(metadata_lines, line_contents):
        line_ending = line[len(content) :]
        patched_lines.append(rewrite_bytes.get(content, content) + line_ending)
    return b"".join(patched_lines)


def _record_hash(content: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest())
    return f"sha256={digest.rstrip(b'=').decode('ascii')}"


def _record_line_ending(record: bytes) -> str:
    endings = set()
    for line in record.splitlines(keepends=True):
        if line.endswith(b"\r\n"):
            endings.add("\r\n")
        elif line.endswith(b"\n"):
            endings.add("\n")
    if len(endings) > 1:
        raise MetadataPatchError("RECORD contains mixed line endings")
    return next(iter(endings), "\n")


def _validated_record_rows(
    record: bytes,
    dist_info: Path,
    metadata_content: bytes,
    direct_url_content: bytes,
) -> tuple[list[list[str]], int]:
    try:
        record_text = record.decode("utf-8")
        rows = list(
            csv.reader(
                io.StringIO(record_text, newline=""),
                strict=True,
            )
        )
    except (UnicodeDecodeError, csv.Error) as exc:
        raise MetadataPatchError(
            f"Cannot parse RECORD at {dist_info / 'RECORD'}"
        ) from exc
    if not rows or any(len(row) != 3 or not row[0] for row in rows):
        raise MetadataPatchError(f"Invalid RECORD schema at {dist_info / 'RECORD'}")

    paths = [row[0] for row in rows]
    if len(paths) != len(set(paths)):
        raise MetadataPatchError(f"Duplicate paths in RECORD at {dist_info / 'RECORD'}")

    metadata_record_path = f"{dist_info.name}/METADATA"
    direct_url_record_path = f"{dist_info.name}/direct_url.json"
    record_record_path = f"{dist_info.name}/RECORD"
    required_paths = {
        metadata_record_path,
        direct_url_record_path,
        record_record_path,
    }
    if not required_paths.issubset(paths):
        raise MetadataPatchError(
            f"Required dist-info files missing from RECORD at {dist_info / 'RECORD'}"
        )

    metadata_index = paths.index(metadata_record_path)
    metadata_row = rows[metadata_index]
    expected_metadata_row = [
        metadata_record_path,
        _record_hash(metadata_content),
        str(len(metadata_content)),
    ]
    if metadata_row != expected_metadata_row:
        raise MetadataPatchError(
            f"METADATA entry is inconsistent in RECORD at {dist_info / 'RECORD'}"
        )

    direct_url_row = rows[paths.index(direct_url_record_path)]
    expected_direct_url_row = [
        direct_url_record_path,
        _record_hash(direct_url_content),
        str(len(direct_url_content)),
    ]
    if direct_url_row != expected_direct_url_row:
        raise MetadataPatchError(
            f"direct_url.json entry is inconsistent in RECORD at "
            f"{dist_info / 'RECORD'}"
        )

    record_row = rows[paths.index(record_record_path)]
    if record_row[1:] != ["", ""]:
        raise MetadataPatchError(
            f"RECORD self-entry must be unhashed at {dist_info / 'RECORD'}"
        )
    return rows, metadata_index


def _patch_record_bytes(
    record: bytes,
    dist_info: Path,
    original_metadata: bytes,
    patched_metadata: bytes,
    direct_url_content: bytes,
) -> bytes:
    rows, metadata_index = _validated_record_rows(
        record,
        dist_info,
        original_metadata,
        direct_url_content,
    )
    metadata_record_path = f"{dist_info.name}/METADATA"
    rows[metadata_index] = [
        metadata_record_path,
        _record_hash(patched_metadata),
        str(len(patched_metadata)),
    ]
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator=_record_line_ending(record))
    writer.writerows(rows)
    return output.getvalue().encode("utf-8")


def _stage_regular_temp(target: Path, content: bytes) -> Path:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    temp_path = target.parent / (
        f".{target.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    )
    try:
        fd = os.open(temp_path, flags, 0o600)
    except OSError as exc:
        raise MetadataPatchError(
            f"Cannot create exclusive temporary file for {target}"
        ) from exc

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MetadataPatchError(
                f"Temporary file for {target} is not a regular file"
            )
        os.fchmod(fd, stat.S_IMODE(target.lstat().st_mode))
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException as exc:
        if fd >= 0:
            os.close(fd)
        temp_path.unlink(missing_ok=True)
        if isinstance(exc, MetadataPatchError):
            raise
        raise MetadataPatchError(
            f"Cannot write and fsync temporary file for {target}"
        ) from exc
    return temp_path


def _restore_original(target: Path, content: bytes) -> None:
    temp_path = _stage_regular_temp(target, content)
    try:
        os.replace(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)


def _fsync_metadata_state(metadata_path: Path, record_path: Path) -> None:
    _fsync_regular_file(metadata_path, "METADATA")
    _fsync_regular_file(record_path, "RECORD")
    _fsync_directory(metadata_path.parent)


def _rollback_metadata_state(
    metadata_path: Path,
    original_metadata: bytes,
    record_path: Path,
    original_record: bytes,
) -> list[str]:
    rollback_errors = []
    for target, content in (
        (metadata_path, original_metadata),
        (record_path, original_record),
    ):
        try:
            _restore_original(target, content)
        except BaseException as rollback_exc:
            rollback_errors.append(f"{target}: {rollback_exc!r}")
    try:
        _fsync_metadata_state(metadata_path, record_path)
    except BaseException as rollback_exc:
        rollback_errors.append(f"rollback fsync: {rollback_exc!r}")
    return rollback_errors


def _validate_committed_state(
    dist_info: Path,
    metadata_path: Path,
    patched_metadata: bytes,
    record_path: Path,
    patched_record: bytes,
    direct_url_file: _LockedRegularFile,
) -> None:
    _require_unchanged_regular_file(
        direct_url_file.path,
        direct_url_file.label,
        direct_url_file.snapshot,
    )
    _require_snapshot_content_unchanged(direct_url_file)
    committed_metadata = _read_regular_file(metadata_path, "committed METADATA").content
    committed_record = _read_regular_file(record_path, "committed RECORD").content
    if committed_metadata != patched_metadata:
        raise MetadataPatchError("Committed METADATA bytes differ from staged bytes")
    if committed_record != patched_record:
        raise MetadataPatchError("Committed RECORD bytes differ from staged bytes")
    _validated_record_rows(
        committed_record,
        dist_info,
        committed_metadata,
        direct_url_file.snapshot.content,
    )


def _commit_metadata_and_record(
    dist_info: Path,
    metadata_path: Path,
    patched_metadata: bytes,
    original_metadata: bytes,
    record_path: Path,
    patched_record: bytes,
    original_record: bytes,
    locked_inputs: tuple[_LockedRegularFile, ...],
    direct_url_file: _LockedRegularFile,
) -> None:
    metadata_temp = None
    record_temp = None
    try:
        metadata_temp = _stage_regular_temp(metadata_path, patched_metadata)
        record_temp = _stage_regular_temp(record_path, patched_record)
        for locked_file in locked_inputs:
            _require_unchanged_regular_file(
                locked_file.path,
                locked_file.label,
                locked_file.snapshot,
            )
            _require_snapshot_content_unchanged(locked_file)
    except BaseException:
        if metadata_temp is not None:
            metadata_temp.unlink(missing_ok=True)
        if record_temp is not None:
            record_temp.unlink(missing_ok=True)
        raise

    try:
        os.replace(metadata_temp, metadata_path)
        metadata_temp = None
        os.replace(record_temp, record_path)
        record_temp = None
        _validate_committed_state(
            dist_info,
            metadata_path,
            patched_metadata,
            record_path,
            patched_record,
            direct_url_file,
        )
        _fsync_metadata_state(metadata_path, record_path)
    except BaseException as exc:
        if metadata_temp is not None:
            metadata_temp.unlink(missing_ok=True)
        if record_temp is not None:
            record_temp.unlink(missing_ok=True)
        rollback_errors = _rollback_metadata_state(
            metadata_path,
            original_metadata,
            record_path,
            original_record,
        )
        if rollback_errors:
            raise MetadataPatchError(
                "Atomic metadata commit failed and rollback was incomplete: "
                + "; ".join(rollback_errors)
            ) from exc
        if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
            raise
        raise MetadataPatchError(
            f"Atomic metadata commit failed ({exc}); "
            "rollback restored original files"
        ) from exc


def patch_distribution_metadata(dist_info_dir: Path | str) -> Path:
    """Validate provenance, then atomically patch METADATA and RECORD."""
    dist_info = Path(dist_info_dir)
    _require_directory(dist_info, "chatterbox-tts dist-info")
    if dist_info.name != EXPECTED_DIST_INFO_NAME:
        raise MetadataPatchError(f"Unexpected dist-info directory: {dist_info}")

    metadata_path = dist_info / "METADATA"
    direct_url_path = dist_info / "direct_url.json"
    record_path = dist_info / "RECORD"
    with _locked_regular_files(
        (
            (metadata_path, "METADATA", True),
            (record_path, "RECORD", True),
            (direct_url_path, "direct_url.json", False),
        )
    ) as locked_files:
        metadata_file = locked_files[metadata_path]
        record_file = locked_files[record_path]
        direct_url_file = locked_files[direct_url_path]
        metadata = metadata_file.snapshot.content
        direct_url_content = direct_url_file.snapshot.content
        record = record_file.snapshot.content

        direct_url = _read_direct_url(direct_url_path, direct_url_content)
        _validate_direct_url(direct_url, direct_url_path)
        patched_metadata = _patch_metadata_bytes(metadata, metadata_path)
        patched_record = _patch_record_bytes(
            record,
            dist_info,
            metadata,
            patched_metadata,
            direct_url_content,
        )
        _commit_metadata_and_record(
            dist_info,
            metadata_path,
            patched_metadata,
            metadata,
            record_path,
            patched_record,
            record,
            tuple(locked_files.values()),
            direct_url_file,
        )
    return metadata_path


def _installed_dist_info() -> Path:
    matches = []
    for distribution in importlib_metadata.distributions():
        name = distribution.metadata.get("Name")
        if name and _canonicalize_name(str(name)) == EXPECTED_NAME:
            matches.append(distribution)
    if len(matches) != 1:
        raise MetadataPatchError(
            f"Expected exactly one installed {EXPECTED_NAME} distribution, "
            f"found {len(matches)}"
        )

    distribution = matches[0]
    if str(distribution.version) != EXPECTED_VERSION:
        raise MetadataPatchError(
            f"Unexpected installed chatterbox-tts version: {distribution.version!r}"
        )
    raw_dist_info = getattr(distribution, "_path", None)
    try:
        dist_info = Path(raw_dist_info)
    except TypeError as exc:
        raise MetadataPatchError(
            "Cannot locate installed chatterbox-tts dist-info"
        ) from exc
    _require_directory(dist_info, "installed chatterbox-tts dist-info")
    if dist_info.name != EXPECTED_DIST_INFO_NAME:
        raise MetadataPatchError(f"Unexpected installed dist-info path: {dist_info}")

    files = list(distribution.files or [])
    expected_relative_paths = {
        f"{dist_info.name}/METADATA",
        f"{dist_info.name}/direct_url.json",
        f"{dist_info.name}/RECORD",
    }
    listed_paths = [str(file).replace("\\", "/") for file in files]
    if any(listed_paths.count(path) != 1 for path in expected_relative_paths):
        raise MetadataPatchError(
            "Installed chatterbox-tts files do not contain exactly one "
            "METADATA, direct_url.json, and RECORD"
        )
    for expected_path in expected_relative_paths:
        file_entry = files[listed_paths.index(expected_path)]
        located_path = Path(distribution.locate_file(file_entry))
        if located_path != dist_info.parent / expected_path:
            raise MetadataPatchError(
                f"Installed chatterbox-tts file has unexpected location: {located_path}"
            )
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
