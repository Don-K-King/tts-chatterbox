#!/usr/bin/env python3
"""Bake the pinned spaCy PKUSEG model into an offline Docker image."""

from __future__ import annotations

import argparse
import hashlib
from importlib import metadata as importlib_metadata
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import stat
from urllib import request as urllib_request
import zipfile

EXPECTED_DISTRIBUTION = "spacy-pkuseg"
EXPECTED_VERSION = "1.0.1"
MODEL_URL = (
    "https://github.com/explosion/spacy-pkuseg/releases/download/"
    "v0.0.26/spacy_ontonotes.zip"
)
MODEL_SHA256 = "b216e7f92de7ae285aeab8feba2faa8ea8216e5995ff6fb3d391cc8356db1bfe"
MODEL_SIZE = 34_567_143
DEFAULT_HOME = Path("/opt/pkuseg")
ARCHIVE_NAME = "spacy_ontonotes.zip"
MODEL_DIRECTORY_NAME = "spacy_ontonotes"
REQUIRED_MODEL_FILES = (
    "features.msgpack",
    "weights.npz",
)
DOWNLOAD_TIMEOUT_SECONDS = 120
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


def _hash_and_size(path: Path) -> tuple[str, int]:
    fd = _open_regular_readonly(path, "PKUSEG model archive")
    digest = hashlib.sha256()
    size = 0
    try:
        while chunk := os.read(fd, COPY_CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
    except OSError as exc:
        raise PkusegBakeError(f"Cannot read PKUSEG model archive: {path}") from exc
    finally:
        os.close(fd)
    return digest.hexdigest(), size


def _validate_archive_file(path: Path) -> None:
    digest, size = _hash_and_size(path)
    if size != MODEL_SIZE:
        raise PkusegBakeError(
            f"PKUSEG model size mismatch: expected {MODEL_SIZE}, got {size}"
        )
    if digest != MODEL_SHA256:
        raise PkusegBakeError(
            f"PKUSEG model SHA-256 mismatch: expected {MODEL_SHA256}, got {digest}"
        )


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


def _download_archive(path: Path) -> None:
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
            f"Cannot create exclusive PKUSEG download temp: {temp_path}"
        ) from exc

    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "wb") as output:
            fd = -1
            with urllib_request.urlopen(
                MODEL_URL,
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
            ) as response:
                while chunk := response.read(COPY_CHUNK_SIZE):
                    size += len(chunk)
                    if size > MODEL_SIZE:
                        raise PkusegBakeError(
                            f"PKUSEG download exceeds expected size {MODEL_SIZE}"
                        )
                    digest.update(chunk)
                    output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if size != MODEL_SIZE:
            raise PkusegBakeError(
                f"PKUSEG model size mismatch: expected {MODEL_SIZE}, got {size}"
            )
        downloaded_hash = digest.hexdigest()
        if downloaded_hash != MODEL_SHA256:
            raise PkusegBakeError(
                f"PKUSEG model SHA-256 mismatch: expected {MODEL_SHA256}, "
                f"got {downloaded_hash}"
            )
        os.replace(temp_path, path)
        _fsync_directory(path.parent)
    except BaseException as exc:
        if fd >= 0:
            os.close(fd)
        temp_path.unlink(missing_ok=True)
        if isinstance(exc, PkusegBakeError):
            raise
        raise PkusegBakeError(f"Cannot download PKUSEG model from {MODEL_URL}") from exc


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


def _validate_extracted_model(model_dir: Path) -> None:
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


def _extract_archive(archive_path: Path, home: Path, model_dir: Path) -> None:
    staging_root = home / (
        f".{MODEL_DIRECTORY_NAME}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    )
    try:
        staging_root.mkdir(mode=0o700)
        with zipfile.ZipFile(archive_path, "r") as archive:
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


def bake_pkuseg_model(home: Path | str = DEFAULT_HOME) -> Path:
    """Validate the pinned package and bake its model for offline startup."""
    _validate_installed_distribution()
    home_path = Path(home)
    _ensure_real_directory(home_path)
    archive_path = home_path / ARCHIVE_NAME
    model_dir = home_path / MODEL_DIRECTORY_NAME

    try:
        archive_path.lstat()
    except FileNotFoundError:
        _download_archive(archive_path)
    except OSError as exc:
        raise PkusegBakeError(f"Cannot inspect PKUSEG archive: {archive_path}") from exc
    _validate_archive_file(archive_path)

    try:
        model_dir.lstat()
    except FileNotFoundError:
        _extract_archive(archive_path, home_path, model_dir)
    except OSError as exc:
        raise PkusegBakeError(
            f"Cannot inspect extracted PKUSEG model: {model_dir}"
        ) from exc
    _validate_extracted_model(model_dir)
    return model_dir


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, default=DEFAULT_HOME)
    args = parser.parse_args()
    model_dir = bake_pkuseg_model(args.home)
    print(f"Baked offline PKUSEG model in {model_dir}")


if __name__ == "__main__":
    main()
