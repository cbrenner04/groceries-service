import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import BytesIO, StringIO
import json
from unittest import mock

from ops.aws.backup import storage
from support import AWS_DIR, OfflineTestCase


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.calls = []
        self.corrupt_archive_readback = False
        self.reject_manifest_head = False
        self.hide_new_manifest = False

    def put_object(self, *, Bucket, Key, Body, **options):
        data = Body if isinstance(Body, bytes) else Body.read()
        self.calls.append(("put", Key))
        assert Key not in self.objects
        assert options["ChecksumAlgorithm"] == "SHA256"
        assert options["ChecksumSHA256"] == base64.b64encode(hashlib.sha256(data).digest()).decode()
        self.objects[Key] = (data, options["ServerSideEncryption"])

    def head_object(self, *, Bucket, Key, ChecksumMode):
        self.calls.append(("head", Key))
        assert ChecksumMode == "ENABLED"
        data, encryption = self.objects[Key]
        if self.reject_manifest_head and Key.endswith(".verified.json"):
            encryption = None
        return {
            "ServerSideEncryption": encryption,
            "ContentLength": len(data),
            "ChecksumSHA256": base64.b64encode(hashlib.sha256(data).digest()).decode(),
        }

    def get_object(self, *, Bucket, Key):
        self.calls.append(("get", Key))
        data, _ = self.objects[Key]
        if self.corrupt_archive_readback and Key.endswith(".dump"):
            data = b"x" * len(data)
        return {"Body": BytesIO(data)}

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix):
        self.calls.append(("list", Prefix))
        for key in sorted(self.objects):
            if key.startswith(Prefix) and not (self.hide_new_manifest and key.endswith("aaaaaaaa.verified.json")):
                yield {"Contents": [{"Key": key}]}

    def delete_object(self, *, Bucket, Key):
        self.calls.append(("delete", Key))
        del self.objects[Key]


class BackupTest(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.s3 = FakeS3()
        self.dump = self.paths.root / "sample.dump"
        self.dump.write_bytes(b"synthetic dump")
        for patch in (
            mock.patch.object(storage, "s3_client", return_value=self.s3),
            mock.patch.object(storage, "utc_now", self.clock.now),
            mock.patch.object(storage.secrets, "token_hex", return_value="aaaaaaaa"),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)

    def seed(self, stamp, **overrides):
        key = f"quarterly/{stamp}.dump"
        data = b"synthetic historical copy"
        manifest = {
            "version": 1,
            "mode": "quarterly",
            "environment": "staging",
            "created_at": stamp,
            "archive_key": key,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "quarter": storage.quarter_of(storage.parse_utc(stamp)),
        }
        manifest.update(overrides)
        self.s3.objects[key] = (data, "AES256")
        self.s3.objects[key.replace(".dump", ".verified.json")] = (json.dumps(manifest).encode(), "AES256")

    def upload(self, mode="quarterly", label="", stamp=""):
        return self.action("upload", "synthetic-bucket", "staging", mode, str(self.dump), "7", label, stamp)

    def action(self, *args):
        with mock.patch.object(storage.sys, "argv", ["storage.py", *args]):
            return storage.main()

    def test_scheduled_rollover_and_existing_copy(self):
        self.clock.sleep((storage.parse_utc("2027-01-01T03:00:00Z") - self.clock.now()).total_seconds())
        self.seed("2026-10-01T03:00:00Z")
        args = ("plan-scheduled", "synthetic-bucket", "staging")
        self.assertEqual(self.action(*args), 20)
        self.seed("2027-01-01T03:00:00Z")
        self.assertEqual(self.action(*args), 0)
        self.clock.sleep(86400)
        self.assertEqual(self.action(*args), 0)
        self.assertFalse(any(call in {"put", "delete"} for call, _ in self.s3.calls))

    def test_check_rejects_missing_invalid_and_stale_copies(self):
        args = ("check", "synthetic-bucket", "staging")
        self.assertEqual(self.action(*args), 1)
        self.seed("2026-12-25T03:00:00Z", sha256="invalid")
        self.seed("2026-12-24T03:00:00Z", environment="production")
        self.seed("2026-12-23T03:00:00Z", size_bytes=2)
        self.s3.objects["quarterly/incomplete.verified.json"] = (b'{"version": 1}', "AES256")
        self.s3.objects["quarterly/broken.verified.json"] = (b"bad json", "AES256")
        self.assertEqual(self.action(*args), 1)
        self.assertEqual(self.action("plan-scheduled", *args[1:]), 1)
        self.seed("2026-09-01T03:00:00Z", quarter="2026-Q4")
        self.assertEqual(self.action(*args), 1)
        self.seed("2026-12-26T12:05:00Z")
        self.assertEqual(self.action(*args), 0)
        self.seed("2026-12-26T12:05:01Z")
        self.assertEqual(self.action(*args), 1)
        self.assertFalse(any(call in {"put", "delete"} for call, _ in self.s3.calls))

    def test_new_verified_quarter_rotates_only_oldest_pair_and_preserves_manual(self):
        for month in ("01", "04", "07", "10"):
            self.seed(f"2026-{month}-01T03:00:00Z")
        self.assertEqual(self.upload("manual", "sample"), 0)
        self.assertFalse(any(call == "delete" or key == "quarterly/" for call, key in self.s3.calls))
        self.assertEqual(self.upload(stamp="2027-01-01T03:00:00Z"), 0)
        deleted = [key for call, key in self.s3.calls if call == "delete"]
        self.assertEqual(deleted, [
            "quarterly/2026-01-01T03:00:00Z.verified.json", "quarterly/2026-01-01T03:00:00Z.dump",
        ])
        archive = "quarterly/20270101T030000Z-aaaaaaaa.dump"
        manifest = archive.replace(".dump", ".verified.json")
        self.assertEqual(self.s3.calls[-3:], [("head", archive), *[("delete", key) for key in deleted]])
        self.assertLess(self.s3.calls.index(("get", archive)), self.s3.calls.index(("put", manifest)))
        self.assertLess(self.s3.calls.index(("head", manifest)), self.s3.calls.index(("list", "quarterly/")))
        self.assertEqual(len(self.s3.objects), 10)
        metadata = json.loads(self.s3.objects[manifest][0])
        self.assertEqual((metadata["quarter"], metadata["toc_entries"], metadata["pg_dump_format"]),
                         ("2027-Q1", 7, "custom"))
        manual = json.loads(self.s3.objects["manual/20261226T120000Z-sample-aaaaaaaa.verified.json"][0])
        self.assertEqual(manual["label"], "sample")
        self.assertNotIn("quarter", manual)

    def test_failed_verification_never_rotates(self):
        for flag in ("corrupt_archive_readback", "reject_manifest_head", "hide_new_manifest"):
            with self.subTest(flag=flag):
                self.s3.objects.clear()
                self.s3.calls.clear()
                for month in ("01", "04", "07", "10"):
                    self.seed(f"2026-{month}-01T03:00:00Z")
                with mock.patch.object(self.s3, flag, True):
                    self.assertEqual(self.upload(), 1)
                self.assertFalse(any(call == "delete" for call, _ in self.s3.calls))
                if flag != "hide_new_manifest":
                    self.assertNotIn(("list", "quarterly/"), self.s3.calls)
                if flag == "corrupt_archive_readback":
                    self.assertEqual([call for call, _ in self.s3.calls], ["put", "head", "get"])

    def test_wrapper_refuses_production_timestamp_and_validates_staging_timestamp(self):
        (self.paths.root / "aws").touch()
        for environment, database, message in (
            ("production", "groceries", "permitted only in staging"),
            ("staging", "groceries_staging_test", "Timestamp must match"),
        ):
            with self.subTest(environment=environment):
                result = self.run_allowed_command(
                    [
                        "bash", "-c", 'PATH="$EMPTY_PATH"; source "$1" quarterly --timestamp invalid',
                        "backup", AWS_DIR / "backup-db.sh",
                    ],
                    extra_env={
                        "EMPTY_PATH": str(self.paths.root),
                        "CREDENTIALS_DIRECTORY": str(self.paths.root),
                        "DATABASE_URL": f"postgresql:///{database}?host=/var/run/postgresql",
                        "BACKUP_BUCKET": "synthetic-bucket",
                        "BACKUP_ENVIRONMENT": environment,
                    },
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(message, result.stderr)
