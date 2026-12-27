"""Validate and extract a cached staging Caddy TLS tar.gz archive safely."""

from __future__ import annotations

import sys
import tarfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath


class TlsArchiveError(ValueError):
    """Raised when a staging TLS archive fails safety or integrity validation."""


def _validate_member(member: tarfile.TarInfo, destination_root: Path) -> None:
    name = member.name
    if not name or "\x00" in name or "\\" in name:
        raise TlsArchiveError("The staging TLS archive contains an invalid entry name.")

    if member.issym() or member.islnk() or not (member.isreg() or member.isdir()):
        raise TlsArchiveError("The staging TLS archive contains a link or nonregular payload.")

    if member.size < 0:
        raise TlsArchiveError("The staging TLS archive contains an entry with negative size.")

    posix_path = PurePosixPath(name)
    if posix_path.is_absolute() or ".." in posix_path.parts:
        raise TlsArchiveError("The staging TLS archive contains an unsafe path.")

    resolved_target = (destination_root / Path(*posix_path.parts)).resolve()
    try:
        resolved_target.relative_to(destination_root)
    except ValueError as exc:
        raise TlsArchiveError("The staging TLS archive escapes the destination directory.") from exc


def extract_tls_archive(archive_path: Path | str, destination: Path | str) -> list[str]:
    archive = Path(archive_path)
    dest_dir = Path(destination)
    if not archive.is_file():
        raise TlsArchiveError("The staging TLS archive file does not exist.")
    if not dest_dir.is_dir():
        raise TlsArchiveError("The staging TLS extraction destination must be an existing directory.")

    destination_root = dest_dir.resolve()
    try:
        with tarfile.open(archive, "r:gz") as source:
            members = source.getmembers()
            if not members or not any(member.isreg() for member in members):
                raise TlsArchiveError("The staging TLS archive has no regular files.")
            for member in members:
                _validate_member(member, destination_root)
            source.extractall(destination_root, members=members, filter="data")
            return [member.name for member in members if member.isreg()]
    except TlsArchiveError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise TlsArchiveError(f"Could not read the staging TLS archive: {exc}") from exc


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        sys.stderr.write("Usage: restore_tls.py ARCHIVE DESTINATION\n")
        return 2
    try:
        extract_tls_archive(args[0], args[1])
    except TlsArchiveError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
