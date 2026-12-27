from __future__ import annotations

import base64
import io
import struct
import tarfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ops.aws.host import restore_tls
from ops.aws.staging import proxy
from ops.aws.tests import support

RUN_ID = "51983795968-1"
INSTANCE_NAME = f"groceries-staging-{RUN_ID}"
ZONE_ID = "Z0123456789ABCDEF"
TLS_BUCKET = "groceries-staging-tls-test"
HOST_IP = "52.20.10.5"
EXPIRY = "2026-12-27T12:00:00Z"


def _make_ed25519_key(seed: int = 0x11) -> str:
    key_type = b"ssh-ed25519"
    wire = struct.pack(">I", len(key_type)) + key_type + struct.pack(">I", 32) + bytes([seed]) * 32
    return f"ssh-ed25519 {base64.b64encode(wire).decode('ascii')}"


VALID_HOST_KEY = _make_ed25519_key(0x11)
FAKE_PRIVATE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nSECRET\n-----END OPENSSH PRIVATE KEY-----\n"
FAKE_CERT_KEY = "ssh-rsa-cert-v01@openssh.com CERT ubuntu@host\n"


def _staging_instance() -> dict[str, Any]:
    return {
        "name": INSTANCE_NAME,
        "arn": "arn:aws:lightsail:us-east-1:123456789012:Instance/inst-1",
        "createdAt": datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc),
        "blueprintId": "ubuntu_24_04",
        "bundleId": "micro_3_0",
        "isStaticIp": False,
        "publicIpAddress": HOST_IP,
        "privateIpAddress": "172.26.1.10",
        "state": {"code": 16, "name": "running"},
        "tags": [
            {"key": "groceries-environment", "value": "disposable-staging"},
            {"key": "groceries-run-id", "value": RUN_ID},
            {"key": "groceries-expires-at", "value": EXPIRY},
        ],
        "hardware": {"disks": [{"name": "sys", "isSystemDisk": True}]},
    }


def _access_details() -> dict[str, Any]:
    return {
        "accessDetails": {
            "instanceName": INSTANCE_NAME,
            "ipAddress": HOST_IP,
            "protocol": "ssh",
            "username": "ubuntu",
            "privateKey": FAKE_PRIVATE_KEY,
            "certKey": FAKE_CERT_KEY,
        }
    }


def _make_tar_gz(path: Path, entries: list[tuple[tarfile.TarInfo, bytes]]) -> Path:
    with tarfile.open(path, "w:gz") as archive:
        for info, data in entries:
            if info.isreg():
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                archive.addfile(info)
    return path


def _make_valid_tar_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("certificates/cert.pem")
        payload = b"synthetic-cert-data"
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _passing_prober(expected_ip: str = HOST_IP):
    calls: list[tuple[str, str]] = []

    def probe(
        method: str,
        url: str,
        *,
        resolve_host_port_ip: tuple[str, int, str] | None = None,
        ipv4_only: bool = False,
        request_headers: dict[str, str] | None = None,
    ) -> proxy.HttpProbeResult:
        calls.append((method, url))
        if method == "OPTIONS":
            return proxy.HttpProbeResult(
                status_code=204,
                headers=(
                    ("Access-Control-Allow-Origin", proxy.STAGING_ORIGIN),
                    ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                    (
                        "Access-Control-Allow-Headers",
                        "access-token, expiry, token-type, uid, client, content-type",
                    ),
                ),
            )
        if url.startswith("http://"):
            return proxy.HttpProbeResult(status_code=308, redirect_url=proxy.STAGING_URL)
        if ipv4_only:
            return proxy.HttpProbeResult(
                status_code=401,
                remote_ip=expected_ip,
                headers=(
                    ("Access-Control-Allow-Origin", proxy.STAGING_ORIGIN),
                    ("Access-Control-Expose-Headers", "access-token, expiry, token-type, uid, client"),
                ),
            )
        return proxy.HttpProbeResult(status_code=401)

    return probe, calls


class TestRestoreTlsArchiveSafety(support.OfflineTestCase):
    def test_accepts_valid_archive(self) -> None:
        archive = _make_tar_gz(
            self.paths.tmpdir / "valid.tar.gz",
            [
                (tarfile.TarInfo("acme"), b""),
                (tarfile.TarInfo("acme/account.json"), b'{"ok":true}'),
            ],
        )
        # Mark first entry as directory explicitly.
        dir_info = tarfile.TarInfo("acme")
        dir_info.type = tarfile.DIRTYPE
        file_info = tarfile.TarInfo("acme/account.json")
        file_info.type = tarfile.REGTYPE
        _make_tar_gz(archive, [(dir_info, b""), (file_info, b'{"ok":true}')])

        dest = self.paths.tmpdir / "dest"
        dest.mkdir()
        extracted = restore_tls.extract_tls_archive(archive, dest)
        self.assertIn("acme/account.json", extracted)
        self.assertEqual((dest / "acme" / "account.json").read_text(encoding="utf-8"), '{"ok":true}')

    def test_rejects_empty_and_directory_only_archives(self) -> None:
        empty = _make_tar_gz(self.paths.tmpdir / "empty.tar.gz", [])
        dest = self.paths.tmpdir / "dest-empty"
        dest.mkdir()
        with self.assertRaises(restore_tls.TlsArchiveError):
            restore_tls.extract_tls_archive(empty, dest)

        dir_info = tarfile.TarInfo("onlydir")
        dir_info.type = tarfile.DIRTYPE
        dir_only = _make_tar_gz(self.paths.tmpdir / "dir-only.tar.gz", [(dir_info, b"")])
        with self.assertRaises(restore_tls.TlsArchiveError):
            restore_tls.extract_tls_archive(dir_only, dest)

    def test_rejects_traversal_absolute_links_and_nonregular_entries(self) -> None:
        cases: list[tuple[str, tarfile.TarInfo, bytes]] = []

        traversal = tarfile.TarInfo("../escape.txt")
        traversal.type = tarfile.REGTYPE
        cases.append(("traversal", traversal, b"bad"))

        nested_traversal = tarfile.TarInfo("a/../../escape.txt")
        nested_traversal.type = tarfile.REGTYPE
        cases.append(("nested_traversal", nested_traversal, b"bad"))

        absolute = tarfile.TarInfo("/etc/passwd")
        absolute.type = tarfile.REGTYPE
        cases.append(("absolute", absolute, b"bad"))

        symlink = tarfile.TarInfo("link")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "/etc/shadow"
        cases.append(("symlink", symlink, b""))

        hardlink = tarfile.TarInfo("hardlink")
        hardlink.type = tarfile.LNKTYPE
        hardlink.linkname = "acme/account.json"
        cases.append(("hardlink", hardlink, b""))

        fifo = tarfile.TarInfo("pipe")
        fifo.type = tarfile.FIFOTYPE
        cases.append(("fifo", fifo, b""))

        valid_file = tarfile.TarInfo("ok.txt")
        valid_file.type = tarfile.REGTYPE

        for label, bad_info, bad_data in cases:
            with self.subTest(case=label):
                archive = _make_tar_gz(
                    self.paths.tmpdir / f"{label}.tar.gz",
                    [(valid_file, b"ok"), (bad_info, bad_data)],
                )
                dest = self.paths.tmpdir / f"dest-{label}"
                dest.mkdir()
                with self.assertRaises(restore_tls.TlsArchiveError):
                    restore_tls.extract_tls_archive(archive, dest)
                self.assertEqual(list(dest.iterdir()), [])


class TestConfigureProxyHostScript(support.OfflineTestCase):
    def test_configure_proxy_syntax_and_restart_on_collect_failure(self) -> None:
        script_path = support.AWS_DIR / "host" / "configure-proxy.sh"
        syntax = self.run_bash_syntax_check(script_path)
        self.assertEqual(syntax.returncode, 0, msg=syntax.stderr)

        # Simulate collection failure with stubbed systemctl & failing tar to prove Caddy restarts.
        fake_bin = self.paths.tmpdir / "fake-bin"
        fake_bin.mkdir()
        log_file = self.paths.tmpdir / "systemctl.log"
        systemctl_stub = fake_bin / "systemctl"
        systemctl_stub.write_text(
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(log_file)!r}\n",
            encoding="utf-8",
        )
        systemctl_stub.chmod(0o755)

        tar_stub = fake_bin / "tar"
        tar_stub.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        tar_stub.chmod(0o755)

        staging_dir = self.paths.tmpdir / "staging-dir"
        staging_dir.mkdir()
        result = self.run_allowed_command(
            [
                "bash",
                "-c",
                'PATH="$1:$PATH" bash "$2" collect "$3"',
                "_",
                str(fake_bin),
                str(script_path),
                str(staging_dir),
            ],
        )
        self.assertNotEqual(result.returncode, 0)
        lines = log_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ["stop caddy.service", "start caddy.service"])


class TestProxyCoordination(support.OfflineTestCase):
    def test_publish_with_absent_tls_archive_uses_if_none_match_and_verifies_twice(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")

        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        s3_stub.add_response("list_objects_v2", {"KeyCount": 0, "IsTruncated": False})
        ls_stub.add_response("get_instance_access_details", _access_details())

        # Route 53 publish: absent -> CREATE -> confirm -> GetChange INSYNC
        r53_stub.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [], "IsTruncated": False, "MaxItems": "100"},
        )
        r53_stub.add_response(
            "change_resource_record_sets",
            {"ChangeInfo": {"Id": "/change/C123", "Status": "PENDING", "SubmittedAt": self.clock.now()}},
        )
        r53_stub.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [
                    {
                        "Name": "api-staging.groceries-app.com.",
                        "Type": "A",
                        "TTL": 60,
                        "ResourceRecords": [{"Value": HOST_IP}],
                    }
                ],
                "IsTruncated": False,
                "MaxItems": "100",
            },
        )
        r53_stub.add_response(
            "get_change",
            {"ChangeInfo": {"Id": "/change/C123", "Status": "INSYNC", "SubmittedAt": self.clock.now()}},
            {"Id": "/change/C123"},
        )

        collected_bytes = _make_valid_tar_bytes()
        s3_stub.add_response(
            "put_object",
            {"ETag": '"new-etag"'},
            {
                "Bucket": TLS_BUCKET,
                "Key": proxy.TLS_OBJECT_KEY,
                "Body": collected_bytes,
                "ServerSideEncryption": "AES256",
                "IfNoneMatch": "*",
            },
        )

        ssh_commands: list[str] = []

        def fake_ssh(cmd: list[str], **kwargs: Any) -> Any:
            remote_cmd = cmd[-1]
            ssh_commands.append(remote_cmd)
            if "mktemp -d /run/groceries-staging-caddy." in remote_cmd:
                return support.make_completed_process(cmd, 0, stdout="/run/groceries-staging-caddy.XyZ12345\n")
            if "cat /run/groceries-staging-caddy.XyZ12345/caddy-data.tar.gz" in remote_cmd:
                return support.make_completed_process(cmd, 0, stdout=collected_bytes)  # type: ignore[arg-type]
            return support.make_completed_process(cmd, 0)

        prober, probe_calls = _passing_prober()

        with ls_stub, r53_stub, s3_stub:
            proxy.publish_staging_proxy(
                ls_client,
                r53_client,
                s3_client,
                run_id=RUN_ID,
                ip=HOST_IP,
                host_key=VALID_HOST_KEY,
                hosted_zone_id=ZONE_ID,
                tls_bucket=TLS_BUCKET,
                resolve_a=lambda _name: [HOST_IP],
                prober=prober,
                ssh_runner=fake_ssh,
                now=self.clock.now,
                sleep=self.clock.sleep,
                temp_parent=self.paths.tmpdir,
            )

        # Explicit host files shipped (Caddyfile, configure-proxy.sh, restore_tls.py), no restore.tar.gz.
        uploads = [c for c in ssh_commands if "cat > " in c]
        self.assertTrue(any("Caddyfile" in u for u in uploads))
        self.assertTrue(any("configure-proxy.sh" in u for u in uploads))
        self.assertTrue(any("restore_tls.py" in u for u in uploads))
        self.assertFalse(any("restore.tar.gz" in u for u in uploads))
        # Remote temp dir cleaned up.
        self.assertTrue(any("rm -rf -- /run/groceries-staging-caddy.XyZ12345" in c for c in ssh_commands))
        # HTTPS/CORS verified both BEFORE and AFTER saving TLS state (4 probes x 2 = 8 calls).
        self.assertEqual(len(probe_calls), 8)
        ls_stub.assert_no_pending_responses()
        r53_stub.assert_no_pending_responses()
        s3_stub.assert_no_pending_responses()

    def test_etag_conflict_on_conditional_put_fails_closed(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")

        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        s3_stub.add_response(
            "list_objects_v2",
            {"KeyCount": 1, "IsTruncated": False, "Contents": [{"Key": proxy.TLS_OBJECT_KEY, "Size": 100}]},
        )
        s3_stub.add_response(
            "get_object",
            {"ETag": '"etag-v1"', "Body": io.BytesIO(_make_valid_tar_bytes())},
        )
        ls_stub.add_response("get_instance_access_details", _access_details())

        # Route 53 already matches IP (idempotent readback).
        existing_rrs = {
            "ResourceRecordSets": [
                {
                    "Name": "api-staging.groceries-app.com.",
                    "Type": "A",
                    "TTL": 60,
                    "ResourceRecords": [{"Value": HOST_IP}],
                }
            ],
            "IsTruncated": False,
            "MaxItems": "100",
        }
        r53_stub.add_response("list_resource_record_sets", existing_rrs)

        collected_bytes = _make_valid_tar_bytes()
        s3_stub.add_client_error(
            "put_object",
            service_error_code="PreconditionFailed",
            http_status_code=412,
            expected_params={
                "Bucket": TLS_BUCKET,
                "Key": proxy.TLS_OBJECT_KEY,
                "Body": collected_bytes,
                "ServerSideEncryption": "AES256",
                "IfMatch": '"etag-v1"',
            },
        )

        ssh_commands: list[str] = []

        def fake_ssh(cmd: list[str], **_kwargs: Any) -> Any:
            remote_cmd = cmd[-1]
            ssh_commands.append(remote_cmd)
            if "mktemp -d /run/groceries-staging-caddy." in remote_cmd:
                return support.make_completed_process(cmd, 0, stdout="/run/groceries-staging-caddy.Ab12Cd34\n")
            if "cat /run/groceries-staging-caddy.Ab12Cd34/caddy-data.tar.gz" in remote_cmd:
                return support.make_completed_process(cmd, 0, stdout=collected_bytes)  # type: ignore[arg-type]
            return support.make_completed_process(cmd, 0)

        prober, _ = _passing_prober()

        with ls_stub, r53_stub, s3_stub:
            with self.assertRaises(proxy.ProxyError):
                proxy.publish_staging_proxy(
                    ls_client,
                    r53_client,
                    s3_client,
                    run_id=RUN_ID,
                    ip=HOST_IP,
                    host_key=VALID_HOST_KEY,
                    hosted_zone_id=ZONE_ID,
                    tls_bucket=TLS_BUCKET,
                    resolve_a=lambda _name: [HOST_IP],
                    prober=prober,
                    ssh_runner=fake_ssh,
                    now=self.clock.now,
                    sleep=self.clock.sleep,
                    temp_parent=self.paths.tmpdir,
                )

        self.assertTrue(any("restore.tar.gz" in c for c in ssh_commands))
        self.assertTrue(any("rm -rf -- /run/groceries-staging-caddy.Ab12Cd34" in c for c in ssh_commands))
        s3_stub.assert_no_pending_responses()

    def test_collection_failure_restarts_caddy_and_cleans_remote_dir(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")

        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        s3_stub.add_response("list_objects_v2", {"KeyCount": 0, "IsTruncated": False})
        ls_stub.add_response("get_instance_access_details", _access_details())
        r53_stub.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [
                    {
                        "Name": "api-staging.groceries-app.com.",
                        "Type": "A",
                        "TTL": 60,
                        "ResourceRecords": [{"Value": HOST_IP}],
                    }
                ],
                "IsTruncated": False,
                "MaxItems": "100",
            },
        )

        ssh_commands: list[str] = []

        def fake_ssh(cmd: list[str], **_kwargs: Any) -> Any:
            remote_cmd = cmd[-1]
            ssh_commands.append(remote_cmd)
            if "mktemp -d /run/groceries-staging-caddy." in remote_cmd:
                return support.make_completed_process(cmd, 0, stdout="/run/groceries-staging-caddy.Zz99Yy88\n")
            if "configure-proxy.sh collect" in remote_cmd:
                return support.make_completed_process(cmd, 1, stderr="tar failed")
            return support.make_completed_process(cmd, 0)

        prober, _ = _passing_prober()

        with ls_stub, r53_stub, s3_stub:
            with self.assertRaises(proxy.ProxyError):
                proxy.publish_staging_proxy(
                    ls_client,
                    r53_client,
                    s3_client,
                    run_id=RUN_ID,
                    ip=HOST_IP,
                    host_key=VALID_HOST_KEY,
                    hosted_zone_id=ZONE_ID,
                    tls_bucket=TLS_BUCKET,
                    resolve_a=lambda _name: [HOST_IP],
                    prober=prober,
                    ssh_runner=fake_ssh,
                    now=self.clock.now,
                    sleep=self.clock.sleep,
                    temp_parent=self.paths.tmpdir,
                )

        # Caddy start was invoked both initially AND after collection failure.
        start_calls = [c for c in ssh_commands if "configure-proxy.sh start" in c]
        self.assertEqual(len(start_calls), 2)
        self.assertTrue(any("rm -rf -- /run/groceries-staging-caddy.Zz99Yy88" in c for c in ssh_commands))
        s3_stub.assert_no_pending_responses()

    def test_verify_https_and_cors_rejects_missing_header_or_preflight(self) -> None:
        def bad_cors_prober(method: str, url: str, **kwargs: Any) -> proxy.HttpProbeResult:
            if url.startswith("http://"):
                return proxy.HttpProbeResult(status_code=308, redirect_url=proxy.STAGING_URL)
            if kwargs.get("ipv4_only"):
                return proxy.HttpProbeResult(
                    status_code=401,
                    remote_ip=HOST_IP,
                    headers=(
                        ("Access-Control-Allow-Origin", proxy.STAGING_ORIGIN),
                        ("Access-Control-Expose-Headers", "access-token, expiry"),
                    ),
                )
            return proxy.HttpProbeResult(status_code=401)

        with self.assertRaises(proxy.ProxyError) as ctx:
            proxy.verify_https_and_cors(
                HOST_IP,
                run_id=RUN_ID,
                prober=bad_cors_prober,
                max_attempts=2,
                sleep=self.clock.sleep,
            )
        self.assertIn("token-type", str(ctx.exception))

    def test_default_http_probe_builds_pinned_curl_command_without_insecure_flag(self) -> None:
        seen_cmd: list[str] = []

        def fake_curl(cmd: list[str], **_kwargs: Any) -> Any:
            seen_cmd.extend(cmd)
            header_idx = cmd.index("--dump-header") + 1
            Path(cmd[header_idx]).write_text(
                "HTTP/2 401\r\nAccess-Control-Allow-Origin: https://staging.groceries-app.com\r\n",
                encoding="utf-8",
            )
            return support.make_completed_process(cmd, 0, stdout=f"401\t\t{HOST_IP}")

        result = proxy.default_http_probe(
            "GET",
            proxy.STAGING_URL,
            resolve_host_port_ip=(proxy.STAGING_HOST, 443, HOST_IP),
            ipv4_only=True,
            request_headers={"Origin": proxy.STAGING_ORIGIN},
            runner=fake_curl,
        )
        self.assertEqual(result.status_code, 401)
        self.assertEqual(result.remote_ip, HOST_IP)
        self.assertIn("--resolve", seen_cmd)
        self.assertIn(f"{proxy.STAGING_HOST}:443:{HOST_IP}", seen_cmd)
        self.assertIn("--ipv4", seen_cmd)
        self.assertNotIn("-k", seen_cmd)
        self.assertNotIn("--insecure", seen_cmd)
        self.assertTrue(
            proxy.response_has_header_token(result.headers, "Access-Control-Allow-Origin", proxy.STAGING_ORIGIN)
        )


if __name__ == "__main__":
    unittest.main()
