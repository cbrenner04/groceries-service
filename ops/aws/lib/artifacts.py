from __future__ import annotations

import hashlib
import json
import re
import shutil
import stat
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from ops.aws.lib import github, lightsail


class ArtifactError(ValueError):
    """Invalid or mismatched GitHub Actions artifact."""


COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
ARTIFACT_ID_PATTERN = re.compile(r"[1-9][0-9]*")
CONNECTION_FILE = "staging-connection.json"
# Match the exclusive limit in staging/report.py and the local E2E reader.
MAX_CONNECTION_ARTIFACT_BYTES = 4096
RELEASE_FILES = ("release.tar.gz", "COMMIT", "release.tar.gz.sha256")


@dataclass(frozen=True)
class Release:
    run_id: str
    commit: str
    artifact_id: str
    sha256: str

    def __post_init__(self) -> None:
        lightsail.validate_github_run_attempt_id(self.run_id)
        if not (
            COMMIT_PATTERN.fullmatch(self.commit)
            and ARTIFACT_ID_PATTERN.fullmatch(self.artifact_id)
            and SHA256_PATTERN.fullmatch(self.sha256)
        ):
            raise ArtifactError("Invalid staging release commit, artifact ID or digest.")

    @property
    def run_number(self) -> str:
        return self.run_id.split("-")[0]

    @property
    def run_attempt(self) -> str:
        return self.run_id.split("-")[1]


def _check_zip_entries(archive: zipfile.ZipFile, expected: tuple[str, ...]) -> None:
    entries = archive.infolist()
    if sorted(info.orig_filename for info in entries) != sorted(expected) or any(
        info.is_dir() or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG) for info in entries
    ):
        raise ArtifactError("Artifact ZIP must contain exactly the expected regular files.")


def read_connection(repository: str, run_id: str) -> dict:
    run_number, _ = lightsail.validate_github_run_attempt_id(run_id).split("-")
    name = f"staging-connection-{run_id}"
    pages = github.read_actions_json(repository, f"runs/{run_number}/artifacts?per_page=100", paginate=True)
    if not isinstance(pages, list):
        raise ArtifactError("Invalid staging connection artifact listing.")
    matches = []
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("artifacts"), list):
            raise ArtifactError("Invalid staging connection artifact page.")
        for entry in page["artifacts"]:
            if not isinstance(entry, dict):
                raise ArtifactError("Invalid staging connection artifact entry.")
            if entry.get("name") == name:
                matches.append(entry)
    if len(matches) != 1 or matches[0].get("expired") is not False:
        raise ArtifactError("Expected one current retained staging connection artifact for the exact attempt.")
    artifact_id = str(matches[0].get("id"))
    if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
        raise ArtifactError("Invalid staging connection artifact ID.")

    with tempfile.TemporaryDirectory(prefix="groceries-connection-") as work:
        path = Path(work) / "connection.zip"
        github.download_actions_artifact(repository, artifact_id, path)
        try:
            with zipfile.ZipFile(path) as archive:
                _check_zip_entries(archive, (CONNECTION_FILE,))
                if archive.getinfo(CONNECTION_FILE).file_size >= MAX_CONNECTION_ARTIFACT_BYTES:
                    raise ArtifactError("Staging connection metadata must be smaller than 4096 bytes.")
                connection = json.loads(archive.read(CONNECTION_FILE))
        except ArtifactError:
            raise
        except (OSError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error, ValueError) as exc:
            raise ArtifactError("Could not read staging connection metadata.") from exc
    if not isinstance(connection, dict) or connection.get("run_id") != run_id:
        raise ArtifactError("Staging connection metadata does not match the requested attempt.")
    return connection


def verify_metadata(repository: str, release: Release) -> None:
    metadata = github.read_actions_json(repository, f"artifacts/{release.artifact_id}")
    run = metadata.get("workflow_run") if isinstance(metadata, dict) else None
    # workflow_run.head_sha is the dispatch revision. The name and COMMIT bind the built revision.
    if not (
        isinstance(run, dict)
        and str(run.get("id")) == release.run_number
        and str(metadata.get("id")) == release.artifact_id
        and metadata.get("expired") is False
        and metadata.get("name") == f"groceries-service-{release.commit}-{release.run_attempt}"
    ):
        raise ArtifactError("Release artifact is expired or does not match the selected run, attempt and commit.")


def extract_release(path: Path, destination: Path, release: Release) -> None:
    expected_text = {
        "COMMIT": f"{release.commit}\n".encode("ascii"),
        "release.tar.gz.sha256": f"{release.sha256}  release.tar.gz\n".encode("ascii"),
    }
    try:
        with zipfile.ZipFile(path) as archive:
            _check_zip_entries(archive, RELEASE_FILES)
            for name, expected in expected_text.items():
                if archive.getinfo(name).file_size != len(expected) or archive.read(name) != expected:
                    raise ArtifactError(f"Release artifact {name} mismatch.")
            destination.mkdir(mode=0o700)
            for name in RELEASE_FILES:
                with archive.open(name) as source, (destination / name).open("xb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
        with (destination / "release.tar.gz").open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != release.sha256:
                raise ArtifactError("Downloaded release.tar.gz SHA-256 mismatch.")
    except (OSError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        raise ArtifactError("Could not extract the selected release artifact.") from exc


def download_release(repository: str, release: Release, work: Path) -> Path:
    verify_metadata(repository, release)
    path = work / "release.zip"
    destination = work / "release"
    github.download_actions_artifact(repository, release.artifact_id, path)
    extract_release(path, destination, release)
    path.unlink()
    return destination
