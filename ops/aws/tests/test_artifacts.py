from __future__ import annotations

import hashlib
import json
import warnings
import zipfile
from unittest import mock

from ops.aws.lib import artifacts, github
from ops.aws.tests.support import OfflineTestCase, make_completed_process

RUN = "123-2"
COMMIT = "a" * 40
PAYLOAD = b"synthetic release"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
RELEASE = artifacts.Release(RUN, COMMIT, "456", DIGEST)
REPOSITORY = "owner/repo"


class ArtifactTest(OfflineTestCase):
    def zip(self, path, entries):
        with warnings.catch_warnings(), zipfile.ZipFile(path, "w") as archive:
            warnings.simplefilter("ignore", UserWarning)
            for name, value in entries:
                archive.writestr(name, value)

    def test_checks_all_pages_and_downloads_exact_connection_by_id(self):
        entry = {"name": "staging-connection-123-2", "id": 42, "expired": False}
        pages = [{"artifacts": [{"name": "other"}]}, {"artifacts": [entry]}]
        connection = {"run_id": RUN, "service_commit": COMMIT, "release_artifact_id": "456", "release_sha256": DIGEST}
        with (
            mock.patch.object(github, "read_actions_json", return_value=pages) as read,
            mock.patch.object(
                github, "download_actions_artifact",
                side_effect=lambda repo, artifact_id, path: self.zip(
                    path, [("staging-connection.json", json.dumps(connection))]
                ),
            ) as download,
        ):
            self.assertEqual(artifacts.read_connection(REPOSITORY, RUN), connection)
        read.assert_called_once_with(REPOSITORY, "runs/123/artifacts?per_page=100", paginate=True)
        self.assertEqual(download.call_args.args[:2], (REPOSITORY, "42"))

    def test_rejects_missing_expired_and_duplicate_connections_before_download(self):
        entry = {"name": "staging-connection-123-2", "id": 42, "expired": False}
        for entries in ([], [dict(entry, expired=True)], [entry, entry]):
            with (
                self.subTest(entries=entries),
                mock.patch.object(github, "read_actions_json", return_value=[{"artifacts": entries}]),
                mock.patch.object(github, "download_actions_artifact") as download,
                self.assertRaises(artifacts.ArtifactError),
            ):
                artifacts.read_connection(REPOSITORY, RUN)
            download.assert_not_called()

    def test_rejects_unexpected_connection_zip_contents(self):
        entries = [{"name": "staging-connection-123-2", "id": 42, "expired": False}]
        with (
            mock.patch.object(github, "read_actions_json", return_value=[{"artifacts": entries}]),
            mock.patch.object(
                github, "download_actions_artifact",
                side_effect=lambda repo, artifact_id, path: self.zip(
                    path, [("staging-connection.json", "{}"), ("extra", "")]
                ),
            ),
            self.assertRaises(artifacts.ArtifactError),
        ):
            artifacts.read_connection(REPOSITORY, RUN)

    def test_connection_zip_respects_the_staging_report_byte_limit(self):
        entries = [{"name": "staging-connection-123-2", "id": 42, "expired": False}]
        connection = {"run_id": RUN}
        payload = json.dumps(connection).encode()
        for size in (4095, 4096, 4097):
            with (
                self.subTest(size=size),
                mock.patch.object(github, "read_actions_json", return_value=[{"artifacts": entries}]),
                mock.patch.object(
                    github, "download_actions_artifact",
                    side_effect=lambda repo, artifact_id, path: self.zip(
                        path, [("staging-connection.json", payload.ljust(size))]
                    ),
                ),
            ):
                if size < 4096:
                    self.assertEqual(artifacts.read_connection(REPOSITORY, RUN), connection)
                else:
                    with self.assertRaisesRegex(artifacts.ArtifactError, "4096"):
                        artifacts.read_connection(REPOSITORY, RUN)

    def test_rejects_substituted_metadata(self):
        valid = {"id": 456, "expired": False, "workflow_run": {"id": 123}, "name": f"groceries-service-{COMMIT}-2"}
        for change in (
            {"id": 457}, {"expired": True}, {"workflow_run": {"id": 122}},
            {"name": f"groceries-service-{'b' * 40}-2"}, {"name": f"groceries-service-{COMMIT}-1"},
        ):
            with (
                self.subTest(change=change),
                mock.patch.object(github, "read_actions_json", return_value=valid | change),
                self.assertRaises(artifacts.ArtifactError),
            ):
                artifacts.verify_metadata(REPOSITORY, RELEASE)

    def test_extracts_only_verified_files(self):
        entries = [
            ("COMMIT", COMMIT + "\n"),
            ("release.tar.gz", PAYLOAD),
            ("release.tar.gz.sha256", f"{DIGEST}  release.tar.gz\n"),
        ]
        archive = self.paths.root / "release.zip"
        destination = self.paths.root / "release"
        for bad in (
            entries + [("README", "")], entries + [("../COMMIT", "")], entries + [entries[0]],
            [("COMMIT", "b" * 40 + "\n"), *entries[1:]],
            [*entries[:2], ("release.tar.gz.sha256", f"{DIGEST} release.tar.gz\n")],
            [entries[0], ("release.tar.gz", b"different"), entries[2]],
        ):
            with self.subTest(entries=bad):
                self.zip(archive, bad)
                with self.assertRaises(artifacts.ArtifactError):
                    artifacts.extract_release(archive, destination, RELEASE)
                if destination.exists():
                    for path in destination.iterdir():
                        path.unlink()
                    destination.rmdir()
        self.zip(archive, entries)
        artifacts.extract_release(archive, destination, RELEASE)
        self.assertEqual({path.name for path in destination.iterdir()}, {name for name, _ in entries})

    def test_staging_attempt_checks_branch_and_attempt(self):
        valid = {
            "id": 123, "run_attempt": 2, "path": ".github/workflows/run-staging.yml",
            "head_branch": "master", "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
        }
        for change in ({"head_branch": "feature"}, {"run_attempt": 1}, {"conclusion": "failure"}):
            with (
                self.subTest(change=change),
                mock.patch.object(
                    github.subprocess, "run",
                    return_value=make_completed_process(["gh"], stdout=json.dumps(valid | change)),
                ),
                self.assertRaises(github.GitHubOutputError),
            ):
                github.require_successful_staging_attempt(REPOSITORY, "master", "123", "2")

    def test_confirmation_is_required_and_source_host_is_irrelevant(self):
        env = {"GITHUB_REPOSITORY": REPOSITORY, "DEFAULT_BRANCH": "master", "STAGING_RUN_ID": RUN}
        with (
            mock.patch.dict("os.environ", env),
            mock.patch.object(github, "require_successful_staging_attempt") as attempt,
            mock.patch.object(artifacts, "read_connection", return_value={
                "run_id": RUN, "service_commit": COMMIT, "release_artifact_id": "456", "release_sha256": DIGEST,
                "expiry": "2000-01-01T00:00:00Z",
            }),
            mock.patch.object(artifacts, "verify_metadata") as verify,
        ):
            result = self.run_selection()
            self.assertEqual(result, 2)
            attempt.assert_not_called()
            with mock.patch.dict("os.environ", {"CONFIRM_LOCAL_E2E": "true"}):
                self.assertEqual(self.run_selection(), 0)
            attempt.assert_called_once_with(REPOSITORY, "master", "123", "2")
            verify.assert_called_once_with(REPOSITORY, RELEASE)

    def run_selection(self):
        from ops.aws import cli

        return cli.main(["release", "select", "--target", "production"])
