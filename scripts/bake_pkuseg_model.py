#!/usr/bin/env python3
"""Bake the pinned spaCy PKUSEG model into an offline Docker image.

The archive comes from a local file - in the image build, the pkuseg-model
context out of client's artefact store, which fetched it once and verified it.
This script never downloads; it re-checks size and SHA-256 before trusting it.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
from importlib import metadata as importlib_metadata
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import stat
import zipfile

EXPECTED_DISTRIBUTION = "spacy-pkuseg"
EXPECTED_VERSION = "1.0.1"
# Provenance only: explosion/spacy-pkuseg release v0.0.26, asset spacy_ontonotes.zip.
MODEL_RELEASE = "spacy-pkuseg v0.0.26 spacy_ontonotes.zip"
MODEL_SHA256 = "b216e7f92de7ae285aeab8feba2faa8ea8216e5995ff6fb3d391cc8356db1bfe"
MODEL_SIZE = 34_567_143
DEFAULT_HOME = Path("/opt/pkuseg")
ARCHIVE_NAME = "spacy_ontonotes.zip"
MODEL_DIRECTORY_NAME = "spacy_ontonotes"
REQUIRED_MODEL_FILES = (
    "features.msgpack",
    "weights.npz",
)
COPY_CHUNK_SIZE = 1024 * 1024


class PkusegBakeError(RuntimeError):
    """Raised when the installed package or model artifact is not trusted."""


def _canonicalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _validate_installed_distribution() -> None:
    matches = []
    for distribution in importlib_metadata.distributions():
        name = distribution.metadata.get("Name")
        if name and _canonicalize_name(str(name)) == EXPECTED_DISTRIBUTION:
            matches.append(distribution)
    if len(matches) != 1:
        raise PkusegBakeError(
            f"Expected exactly one installed {EXPECTED_DISTRIBUTION} distribution, "
            f"found {len(matches)}"
        )
    if str(matches[0].version) != EXPECTED_VERSION:
        raise PkusegBakeError(
            f"Unexpected installed {EXPECTED_DISTRIBUTION} version: "
            f"{matches[0].version!r}"
        )


def _ensure_real_directory(path: Path) -> None:
    try:
        path.mkdir(parents=True, mode=0o755, exist_ok=True)
    except OSError as exc:
        raise PkusegBakeError(f"Cannot create PKUSEG home: {path}") from exc
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        raise PkusegBakeError(f"Cannot inspect PKUSEG home: {path}") from exc
    if not stat.S_ISDIR(mode):
        raise PkusegBakeError(f"PKUSEG home must be a real directory: {path}")


def _open_regular_readonly(path: Path, label: str) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise PkusegBakeError(f"{label} must be a regular file: {path}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PkusegBakeError(f"{label} must be a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _hash_and_size_fd(fd: int, path: Path, label: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        while chunk := os.read(fd, COPY_CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError as exc:
        raise PkusegBakeError(f"Cannot read {label}: {path}") from exc
    return digest.hexdigest(), size


def _validate_archive_digest(digest: str, size: int) -> None:
    if size != MODEL_SIZE:
        raise PkusegBakeError(
            f"PKUSEG model size mismatch: expected {MODEL_SIZE}, got {size}"
        )
    if digest != MODEL_SHA256:
        raise PkusegBakeError(
            f"PKUSEG model SHA-256 mismatch: expected {MODEL_SHA256}, got {digest}"
        )


@contextmanager
def _open_validated_archive(path: Path):
    fd = _open_regular_readonly(path, "PKUSEG model archive")
    try:
        digest, size = _hash_and_size_fd(fd, path, "PKUSEG model archive")
        _validate_archive_digest(digest, size)
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            try:
                with zipfile.ZipFile(stream, "r") as archive:
                    yield archive
            except zipfile.BadZipFile as exc:
                raise PkusegBakeError(
                    f"Cannot parse PKUSEG ZIP archive: {path}"
                ) from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _validate_archive_file(path: Path) -> None:
    with _open_validated_archive(path):
        pass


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
        raise PkusegBakeError(f"Cannot open directory for fsync: {path}") from exc
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise PkusegBakeError(f"Cannot fsync non-directory path: {path}")
        os.fsync(fd)
    except OSError as exc:
        raise PkusegBakeError(f"Cannot fsync directory: {path}") from exc
    finally:
        os.close(fd)


def _copy_archive(source: Path, path: Path) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    temp_path = path.parent / (f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    try:
        fd = os.open(temp_path, flags, 0o644)
    except OSError as exc:
        raise PkusegBakeError(
            f"Cannot create exclusive PKUSEG copy temp: {temp_path}"
        ) from exc

    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "wb") as output:
            fd = -1
            source_fd = _open_regular_readonly(source, "PKUSEG source archive")
            with os.fdopen(source_fd, "rb") as source_file:
                while chunk := source_file.read(COPY_CHUNK_SIZE):
                    size += len(chunk)
                    if size > MODEL_SIZE:
                        raise PkusegBakeError(
                            f"PKUSEG source archive exceeds expected size {MODEL_SIZE}"
                        )
                    digest.update(chunk)
                    output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if size != MODEL_SIZE:
            raise PkusegBakeError(
                f"PKUSEG model size mismatch: expected {MODEL_SIZE}, got {size}"
            )
        copied_hash = digest.hexdigest()
        if copied_hash != MODEL_SHA256:
            raise PkusegBakeError(
                f"PKUSEG model SHA-256 mismatch: expected {MODEL_SHA256}, "
                f"got {copied_hash}"
            )
        os.replace(temp_path, path)
        _fsync_directory(path.parent)
    except BaseException as exc:
        if fd >= 0:
            os.close(fd)
        temp_path.unlink(missing_ok=True)
        if isinstance(exc, PkusegBakeError):
            raise
        raise PkusegBakeError(f"Cannot copy PKUSEG model from {source}") from exc


def _safe_member_parts(member: zipfile.ZipInfo) -> tuple[str, ...]:
    name = member.filename
    path = PurePosixPath(name)
    if (
        not name
        or "\\" in name
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or (path.parts and ":" in path.parts[0])
    ):
        raise PkusegBakeError(f"Unsafe ZIP member path: {name!r}")

    mode = (member.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    if member.is_dir():
        if file_type not in {0, stat.S_IFDIR}:
            raise PkusegBakeError(f"ZIP directory member has unsafe type: {name!r}")
    elif file_type not in {0, stat.S_IFREG}:
        raise PkusegBakeError(f"ZIP member is not a regular file: {name!r}")
    if member.flag_bits & 0x1:
        raise PkusegBakeError(f"Encrypted ZIP member is not supported: {name!r}")
    return path.parts


def _validated_zip_members(
    archive: zipfile.ZipFile,
) -> list[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    members = []
    names = set()
    for member in archive.infolist():
        parts = _safe_member_parts(member)
        normalized_name = "/".join(parts)
        if normalized_name in names:
            raise PkusegBakeError(f"Duplicate ZIP member: {member.filename!r}")
        names.add(normalized_name)
        members.append((member, parts))

    by_name = {member.filename.rstrip("/"): member for member, _ in members}
    for required_name in REQUIRED_MODEL_FILES:
        required_member = by_name.get(required_name)
        if required_member is None or required_member.is_dir():
            raise PkusegBakeError(
                f"Required PKUSEG ZIP member is missing: {required_name}"
            )
        if required_member.file_size <= 0:
            raise PkusegBakeError(
                f"Required PKUSEG ZIP member is empty: {required_name}"
            )
    return members


def _validate_extracted_model(model_dir: Path) -> set[str]:
    try:
        mode = model_dir.lstat().st_mode
    except OSError as exc:
        raise PkusegBakeError(
            f"Cannot inspect extracted PKUSEG model: {model_dir}"
        ) from exc
    if not stat.S_ISDIR(mode):
        raise PkusegBakeError(
            f"Extracted PKUSEG model must be a real directory: {model_dir}"
        )

    regular_files = set()
    for root, directories, files in os.walk(model_dir, followlinks=False):
        root_path = Path(root)
        for directory in directories:
            path = root_path / directory
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise PkusegBakeError(
                    f"Extracted PKUSEG member is not a real directory: {path}"
                )
        for filename in files:
            path = root_path / filename
            if not stat.S_ISREG(path.lstat().st_mode):
                raise PkusegBakeError(
                    f"Extracted PKUSEG member is not a regular file: {path}"
                )
            regular_files.add(path.relative_to(model_dir).as_posix())

    for filename in ("features.msgpack", "weights.npz"):
        path = model_dir / filename
        try:
            file_stat = path.lstat()
        except OSError as exc:
            raise PkusegBakeError(
                f"Required PKUSEG model file is missing: {path}"
            ) from exc
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size <= 0:
            raise PkusegBakeError(
                f"Required PKUSEG model file must be nonempty and regular: {path}"
            )
    return regular_files


def _member_sha256(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> str:
    digest = hashlib.sha256()
    with archive.open(member, "r") as source:
        while chunk := source.read(COPY_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_extracted_members_against_archive(
    archive: zipfile.ZipFile,
    model_dir: Path,
) -> None:
    members = _validated_zip_members(archive)
    expected_files = {
        "/".join(parts): member for member, parts in members if not member.is_dir()
    }
    actual_files = _validate_extracted_model(model_dir)
    if actual_files != set(expected_files):
        raise PkusegBakeError(
            "Extracted PKUSEG regular-file set differs from the trusted ZIP"
        )

    opened_members: list[tuple[Path, int, os.stat_result]] = []
    try:
        for relative_path, member in expected_files.items():
            extracted_path = model_dir.joinpath(*PurePosixPath(relative_path).parts)
            fd = _open_regular_readonly(
                extracted_path,
                "Extracted PKUSEG member",
            )
            try:
                before = os.fstat(fd)
            except OSError as exc:
                os.close(fd)
                raise PkusegBakeError(
                    f"Cannot inspect extracted PKUSEG member: {extracted_path}"
                ) from exc
            opened_members.append((extracted_path, fd, before))
            try:
                extracted_hash, extracted_size = _hash_and_size_fd(
                    fd,
                    extracted_path,
                    "extracted PKUSEG member",
                )
                after = os.fstat(fd)
            except OSError as exc:
                raise PkusegBakeError(
                    f"Cannot validate extracted PKUSEG member: {extracted_path}"
                ) from exc
            identity_before = (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            identity_after = (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            )
            if identity_before != identity_after:
                raise PkusegBakeError(
                    "Extracted PKUSEG member changed during validation: "
                    f"{extracted_path}"
                )
            expected_hash = _member_sha256(archive, member)
            if extracted_size != member.file_size or extracted_hash != expected_hash:
                raise PkusegBakeError(
                    "Extracted PKUSEG member content/SHA-256 mismatch: "
                    f"{extracted_path}"
                )

        # Keep every descriptor open until all members have been checked, then
        # confirm that each path still resolves to the same regular inode.
        for extracted_path, fd, before in opened_members:
            try:
                final_fd = os.fstat(fd)
                final_path = extracted_path.lstat()
            except OSError as exc:
                raise PkusegBakeError(
                    f"Cannot revalidate extracted PKUSEG member: {extracted_path}"
                ) from exc
            identity_before = (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            identity_final = (
                final_fd.st_dev,
                final_fd.st_ino,
                final_fd.st_size,
                final_fd.st_mtime_ns,
                final_fd.st_ctime_ns,
            )
            if (
                identity_before != identity_final
                or final_path.st_dev != before.st_dev
                or final_path.st_ino != before.st_ino
                or not stat.S_ISREG(final_path.st_mode)
            ):
                raise PkusegBakeError(
                    "Extracted PKUSEG member changed during validation: "
                    f"{extracted_path}"
                )
    finally:
        for _, fd, _ in opened_members:
            os.close(fd)


def _write_zip_member(
    archive: zipfile.ZipFile,
    member: zipfile.ZipInfo,
    destination: Path,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(destination, flags, 0o600)
    except OSError as exc:
        raise PkusegBakeError(
            f"Cannot create extracted PKUSEG member: {destination}"
        ) from exc
    try:
        with os.fdopen(fd, "wb") as output:
            fd = -1
            with archive.open(member, "r") as source:
                while chunk := source.read(COPY_CHUNK_SIZE):
                    output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        destination.unlink(missing_ok=True)
        raise


def _extract_archive(
    archive: zipfile.ZipFile,
    archive_path: Path,
    home: Path,
    model_dir: Path,
) -> None:
    staging_root = home / (
        f".{MODEL_DIRECTORY_NAME}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    )
    try:
        staging_root.mkdir(mode=0o700)
        members = _validated_zip_members(archive)
        for member, parts in members:
            destination = staging_root.joinpath(*parts)
            if member.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                _write_zip_member(archive, member, destination)
        _validate_extracted_model(staging_root)
        os.replace(staging_root, model_dir)
        _fsync_directory(home)
    except (OSError, zipfile.BadZipFile) as exc:
        raise PkusegBakeError(
            f"Cannot safely extract PKUSEG ZIP archive: {archive_path}"
        ) from exc
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def bake_pkuseg_model(
    home: Path | str = DEFAULT_HOME,
    archive_source: Path | str | None = None,
) -> Path:
    """Validate the pinned package and bake its model for offline startup.

    ``archive_source`` is copied into ``home`` when ``home`` holds no archive yet.
    """
    _validate_installed_distribution()
    home_path = Path(home)
    _ensure_real_directory(home_path)
    archive_path = home_path / ARCHIVE_NAME
    model_dir = home_path / MODEL_DIRECTORY_NAME

    try:
        archive_path.lstat()
    except FileNotFoundError:
        if archive_source is None:
            raise PkusegBakeError(
                f"No {ARCHIVE_NAME} in {home_path} and no --archive given: the image "
                "build passes it as the pkuseg-model context from the build host's artefact "
                "store"
            ) from None
        _copy_archive(Path(archive_source), archive_path)
    except OSError as exc:
        raise PkusegBakeError(f"Cannot inspect PKUSEG archive: {archive_path}") from exc
    with _open_validated_archive(archive_path) as archive:
        try:
            model_dir.lstat()
        except FileNotFoundError:
            _extract_archive(archive, archive_path, home_path, model_dir)
        except OSError as exc:
            raise PkusegBakeError(
                f"Cannot inspect extracted PKUSEG model: {model_dir}"
            ) from exc
        _validate_extracted_members_against_archive(archive, model_dir)
    return model_dir


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, default=DEFAULT_HOME)
    parser.add_argument("--archive", type=Path, default=None)
    args = parser.parse_args()
    model_dir = bake_pkuseg_model(args.home, args.archive)
    print(f"Baked offline PKUSEG model in {model_dir}")


if __name__ == "__main__":
    main()
