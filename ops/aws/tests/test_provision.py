from __future__ import annotations

import base64
import io
import json
import struct
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from botocore.exceptions import EndpointConnectionError

from ops.aws import cli
from ops.aws.lib import firewall, lightsail, ssh
from ops.aws.staging import host, provision, proxy
from ops.aws.tests import support

RUN_ID = "51983795968-1"
INSTANCE_NAME = f"groceries-staging-{RUN_ID}"
ZONE_ID = "Z0123456789ABCDEF"
HOST_KEY_BUCKET = "groceries-staging-host-keys-test"
TLS_BUCKET = "groceries-staging-tls-test"
ROLE_ARN = "arn:aws:iam::123456789012:role/groceries-staging-deploy"
RUNNER_IP = "54.20.10.10"
OPERATOR_IP = "54.20.10.20"
HOST_IP = "52.20.10.5"
PRIVATE_IP = "172.26.1.10"
RELEASE_COMMIT = "a" * 40
RELEASE_SHA256 = "b" * 64
EXPIRY = "2026-12-27T12:00:00Z"

FAKE_PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "PRIVATE_KEY_SECRET_BODY\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)
FAKE_CERT_KEY = "ssh-rsa-cert-v01@openssh.com CERT_SECRET_BODY ubuntu@host\n"


def _make_ed25519_key(seed: int = 0x11) -> str:
    key_type = b"ssh-ed25519"
    wire = struct.pack(">I", len(key_type)) + key_type + struct.pack(">I", 32) + bytes([seed]) * 32
    return f"ssh-ed25519 {base64.b64encode(wire).decode('ascii')}"


VALID_HOST_KEY = _make_ed25519_key(0x11)


def _staging_instance(
    *,
    run_id: str = RUN_ID,
    state: str = "running",
    public_ip: str | None = HOST_IP,
    private_ip: str = PRIVATE_IP,
    expires_at: str = EXPIRY,
    arn: str = "arn:aws:lightsail:us-east-1:123456789012:Instance/inst-1",
    ssh_cidrs: list[str] | None = None,
) -> dict[str, Any]:
    ports = [
        {"fromPort": 22, "toPort": 22, "protocol": "tcp", "cidrs": ssh_cidrs or [f"{RUNNER_IP}/32"]},
        {"fromPort": 80, "toPort": 80, "protocol": "tcp", "cidrs": ["0.0.0.0/0"]},
        {"fromPort": 443, "toPort": 443, "protocol": "tcp", "cidrs": ["0.0.0.0/0"]},
    ]
    payload: dict[str, Any] = {
        "name": f"groceries-staging-{run_id}",
        "arn": arn,
        "createdAt": datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc),
        "blueprintId": "ubuntu_24_04",
        "bundleId": "micro_3_0",
        "isStaticIp": False,
        "state": {"code": 16 if state == "running" else 0, "name": state},
        "privateIpAddress": private_ip,
        "tags": [
            {"key": "groceries-environment", "value": "disposable-staging"},
            {"key": "groceries-run-id", "value": run_id},
            {"key": "groceries-expires-at", "value": expires_at},
        ],
        "hardware": {"disks": [{"name": "sys", "isSystemDisk": True}]},
        "networking": {"ports": ports},
    }
    if public_ip is not None:
        payload["publicIpAddress"] = public_ip
    return payload


def _op_response(op_id: str = "op-1") -> dict[str, Any]:
    return {"operations": [{"id": op_id, "status": "Started", "isTerminal": False}]}


def _single_op_response(op_id: str = "op-1") -> dict[str, Any]:
    return {"operation": {"id": op_id, "status": "Started", "isTerminal": False}}


def _op_done(op_id: str = "op-1", status: str = "Succeeded", is_terminal: bool = True) -> dict[str, Any]:
    return {"operation": {"id": op_id, "status": status, "isTerminal": is_terminal}}


def _access_details(ip: str = HOST_IP) -> dict[str, Any]:
    return {
        "accessDetails": {
            "instanceName": INSTANCE_NAME,
            "ipAddress": ip,
            "protocol": "ssh",
            "username": "ubuntu",
            "privateKey": FAKE_PRIVATE_KEY,
            "certKey": FAKE_CERT_KEY,
        }
    }


def _create_release_dir(base: Path) -> Path:
    release_dir = base / "release"
    release_dir.mkdir(parents=True, exist_ok=True)
    (release_dir / "release.tar.gz").write_bytes(b"fake-release-tarball")
    (release_dir / "COMMIT").write_text(f"{RELEASE_COMMIT}\n", encoding="utf-8")
    (release_dir / "release.tar.gz.sha256").write_text(f"{RELEASE_SHA256}  release.tar.gz\n", encoding="utf-8")
    return release_dir


def _absent_dns_response() -> dict[str, Any]:
    return {"ResourceRecordSets": [], "IsTruncated": False, "MaxItems": "100"}


def _occupied_dns_response(ipv4: str = "54.1.2.3") -> dict[str, Any]:
    return {
        "ResourceRecordSets": [
            {
                "Name": "api-staging.groceries-app.com.",
                "Type": "A",
                "TTL": 60,
                "ResourceRecords": [{"Value": ipv4}],
            }
        ],
        "IsTruncated": False,
        "MaxItems": "100",
    }


class TestStagingIdentity(support.OfflineTestCase):
    def test_identity_validates_settings_and_computes_utc_expiry(self) -> None:
        interactive = host.compute_staging_identity(
            role_arn=ROLE_ARN,
            hosted_zone_id=ZONE_ID,
            host_key_bucket=HOST_KEY_BUCKET,
            tls_bucket=TLS_BUCKET,
            github_run_id="51983795968",
            github_run_attempt="2",
            interactive=True,
            now=self.clock.now,
        )
        self.assertEqual(interactive.run_id, "51983795968-2")
        self.assertEqual(interactive.account_id, "123456789012")
        self.assertEqual(interactive.expiry, "2026-12-27T12:00:00Z")

        noninteractive = host.compute_staging_identity(
            role_arn=ROLE_ARN,
            hosted_zone_id=ZONE_ID,
            host_key_bucket=HOST_KEY_BUCKET,
            tls_bucket=TLS_BUCKET,
            github_run_id="51983795968",
            github_run_attempt="2",
            interactive=False,
            now=self.clock.now,
        )
        self.assertEqual(noninteractive.expiry, "2026-12-26T15:00:00Z")

    def test_identity_rejects_bad_role_zone_and_buckets(self) -> None:
        with self.assertRaises(host.StagingSettingsError):
            host.validate_staging_settings(
                role_arn="arn:aws:iam::123456789012:role/groceries-production-deploy",
                hosted_zone_id=ZONE_ID,
                host_key_bucket=HOST_KEY_BUCKET,
                tls_bucket=TLS_BUCKET,
            )
        with self.assertRaises(host.StagingSettingsError):
            host.validate_staging_settings(
                role_arn=ROLE_ARN,
                hosted_zone_id="not-a-zone",
                host_key_bucket=HOST_KEY_BUCKET,
                tls_bucket=TLS_BUCKET,
            )
        with self.assertRaises(host.StagingSettingsError):
            host.validate_staging_settings(
                role_arn=ROLE_ARN,
                hosted_zone_id=ZONE_ID,
                host_key_bucket="BAD_BUCKET",
                tls_bucket=TLS_BUCKET,
            )
        finalize_settings = host.validate_staging_settings(
            role_arn=ROLE_ARN,
            hosted_zone_id=ZONE_ID,
            require_buckets=False,
        )
        self.assertEqual(finalize_settings.account_id, "123456789012")

    def test_cli_staging_identity_writes_github_outputs(self) -> None:
        env = {
            "AWS_STAGING_ROLE_ARN": ROLE_ARN,
            "AWS_STAGING_HOSTED_ZONE_ID": ZONE_ID,
            "AWS_STAGING_HOST_KEY_BUCKET": HOST_KEY_BUCKET,
            "AWS_STAGING_TLS_BUCKET": TLS_BUCKET,
            "GITHUB_RUN_ID": "51983795968",
            "GITHUB_RUN_ATTEMPT": "1",
            "INTERACTIVE": "true",
            "GITHUB_OUTPUT": str(self.paths.github_output),
        }
        with mock.patch.dict("os.environ", env):
            code = cli.main(["staging", "identity", "--mode", "provision"], stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(code, cli.EXIT_OK)
        outputs = self.paths.read_github_outputs()
        self.assertEqual(outputs["account_id"], "123456789012")
        self.assertEqual(outputs["run_id"], RUN_ID)
        self.assertRegex(outputs["expiry"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_generate_enrollment_user_data_invokes_staging_host_key_helper(self) -> None:
        launch_path = self.paths.tmpdir / "launch.sh"
        seen: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
            seen.append(cmd)
            Path(cmd[4]).write_text("#!/bin/bash\n# enrolled\n", encoding="utf-8")
            return support.make_completed_process(cmd, 0)

        script_text = host.generate_enrollment_user_data(
            HOST_KEY_BUCKET,
            f"ssh-host-keys/{RUN_ID}/{'1' * 32}",
            launch_path,
            runner=fake_run,
        )
        self.assertIn("# enrolled", script_text)
        self.assertEqual(len(seen), 1)
        self.assertEqual(Path(seen[0][1]).name, "staging-host-key.py")
        self.assertEqual(seen[0][2], HOST_KEY_BUCKET)


class TestStagingProvisionPreflightAndFailures(support.OfflineTestCase):
    def _make_config(
        self,
        *,
        interactive: bool = True,
        local_ssh_ipv4: str = "",
        bundle: str = "micro_3_0",
    ) -> provision.ProvisionConfig:
        return provision.ProvisionConfig(
            run_id=RUN_ID,
            expires_at=EXPIRY,
            bundle=bundle,
            interactive=interactive,
            local_ssh_ipv4=local_ssh_ipv4,
            hosted_zone_id=ZONE_ID,
            host_key_bucket=HOST_KEY_BUCKET,
            tls_bucket=TLS_BUCKET,
            release_dir=_create_release_dir(self.paths.root),
            release_commit=RELEASE_COMMIT,
            release_sha256=RELEASE_SHA256,
            work_dir=self.paths.tmpdir / "provision-work",
            output_file=self.paths.github_output,
        )

    def test_refuses_occupied_hostname_before_allocation(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")

        r53_stub.add_response("list_resource_record_sets", _occupied_dns_response("54.1.2.3"))
        with ls_stub, r53_stub, s3_stub:
            result = provision.provision_staging(
                self._make_config(),
                lightsail_client=ls_client,
                route53_client=r53_client,
                s3_client=s3_client,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
            )

        self.assertFalse(result.host_ready)
        self.assertFalse(result.create_attempted)
        self.assertIn("54.1.2.3", result.provision_error)
        self.assertIn("blind rerun", result.provision_error)
        outputs = self.paths.read_github_outputs()
        self.assertEqual(outputs["create_attempted"], "false")
        self.assertEqual(outputs["host_ready"], "false")
        ls_stub.assert_no_pending_responses()

    def test_fails_closed_on_dns_lookup_error_before_allocation(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")

        r53_stub.add_client_error("list_resource_record_sets", service_error_code="AccessDenied")
        with ls_stub, r53_stub, s3_stub:
            result = provision.provision_staging(
                self._make_config(),
                lightsail_client=ls_client,
                route53_client=r53_client,
                s3_client=s3_client,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
            )

        self.assertFalse(result.host_ready)
        self.assertFalse(result.create_attempted)
        self.assertIn("DNS", result.provision_error)
        self.assertEqual(self.paths.read_github_outputs()["create_attempted"], "false")

    def test_rejects_invalid_local_ssh_ipv4_without_echoing_or_allocating(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")

        mask_stream = io.StringIO()
        with ls_stub, r53_stub, s3_stub:
            result = provision.provision_staging(
                self._make_config(local_ssh_ipv4="10.0.0.15"),
                lightsail_client=ls_client,
                route53_client=r53_client,
                s3_client=s3_client,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
                mask_stream=mask_stream,
            )

        self.assertFalse(result.host_ready)
        self.assertFalse(result.create_attempted)
        self.assertIn("::add-mask::10.0.0.15", mask_stream.getvalue())
        self.assertNotIn("10.0.0.15", result.provision_error)
        self.assertNotIn("10.0.0.15", self.paths.github_output.read_text(encoding="utf-8"))

    def test_lost_create_response_records_create_attempted_before_create_request(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")

        r53_stub.add_response("list_resource_record_sets", _absent_dns_response())
        observed_before_create: list[dict[str, str]] = []

        def fake_create(**_kwargs: Any) -> Any:
            observed_before_create.append(self.paths.read_github_outputs())
            raise EndpointConnectionError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with ls_stub, r53_stub, s3_stub, mock.patch.object(ls_client, "create_instances", side_effect=fake_create):
            result = provision.provision_staging(
                self._make_config(),
                lightsail_client=ls_client,
                route53_client=r53_client,
                s3_client=s3_client,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                user_data_generator=lambda _b, _k, _p: "#!/bin/bash\n",
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
            )

        self.assertEqual(observed_before_create, [{"create_attempted": "true"}])
        self.assertTrue(result.create_attempted)
        self.assertFalse(result.host_ready)
        outputs = self.paths.read_github_outputs()
        self.assertEqual(outputs["create_attempted"], "true")
        self.assertEqual(outputs["host_ready"], "false")
        self.assertEqual(outputs["ip"], "")
        self.assertTrue(outputs["provision_error"])


class TestEnrollmentGuards(support.OfflineTestCase):
    def _expected_ownership(self) -> lightsail.StagingOwnership:
        return lightsail.extract_staging_ownership(_staging_instance(), expected_run_id=RUN_ID)

    def test_missing_enrollment_object_times_out(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        s3_client, s3_stub = support.make_stubbed_client("s3")
        for _ in range(3):
            s3_stub.add_response("list_objects_v2", {"KeyCount": 0, "IsTruncated": False})

        with ls_stub, s3_stub:
            with self.assertRaises(host.HostEnrollmentError):
                host.enroll_host_key(
                    s3_client,
                    ls_client,
                    run_id=RUN_ID,
                    instance_name=INSTANCE_NAME,
                    expected_ownership=self._expected_ownership(),
                    bucket=HOST_KEY_BUCKET,
                    object_key=f"ssh-host-keys/{RUN_ID}/{'0' * 32}",
                    known_hosts_path=self.paths.known_hosts,
                    created_at=self.clock.now(),
                    timeout_seconds=6.0,
                    poll_interval=3.0,
                    now=self.clock.now,
                    monotonic=self.clock.monotonic,
                    sleep=self.clock.sleep,
                )
        self.assertFalse(self.paths.known_hosts.exists())

    def test_stale_enrollment_object_and_changed_host_identity_rejected(self) -> None:
        object_key = f"ssh-host-keys/{RUN_ID}/{'a' * 32}"
        # Case 1: Object LastModified predates creation window.
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        s3_client, s3_stub = support.make_stubbed_client("s3")
        stale_time = self.clock.now() - timedelta(minutes=30)
        s3_stub.add_response(
            "list_objects_v2",
            {
                "KeyCount": 1,
                "IsTruncated": False,
                "Contents": [{"Key": object_key, "Size": 80, "LastModified": stale_time}],
            },
        )
        with ls_stub, s3_stub:
            with self.assertRaises(host.HostEnrollmentError):
                host.enroll_host_key(
                    s3_client,
                    ls_client,
                    run_id=RUN_ID,
                    instance_name=INSTANCE_NAME,
                    expected_ownership=self._expected_ownership(),
                    bucket=HOST_KEY_BUCKET,
                    object_key=object_key,
                    known_hosts_path=self.paths.known_hosts,
                    created_at=self.clock.now(),
                    now=self.clock.now,
                    monotonic=self.clock.monotonic,
                    sleep=self.clock.sleep,
                )

        # Case 2: Host ARN changed during enrollment.
        ls_client2, ls_stub2 = support.make_stubbed_client("lightsail")
        s3_client2, s3_stub2 = support.make_stubbed_client("s3")
        s3_stub2.add_response(
            "list_objects_v2",
            {
                "KeyCount": 1,
                "IsTruncated": False,
                "Contents": [{"Key": object_key, "Size": 80, "LastModified": self.clock.now()}],
            },
        )
        s3_stub2.add_response("get_object", {"Body": io.BytesIO(f"{VALID_HOST_KEY} root@host\n".encode("utf-8"))})
        s3_stub2.assert_no_pending_responses  # reference check
        ls_stub2.add_response(
            "get_instance",
            {"instance": _staging_instance(arn="arn:aws:lightsail:us-east-1:123456789012:Instance/different")},
        )
        with ls_stub2, s3_stub2:
            with self.assertRaises(host.HostEnrollmentError):
                host.enroll_host_key(
                    s3_client2,
                    ls_client2,
                    run_id=RUN_ID,
                    instance_name=INSTANCE_NAME,
                    expected_ownership=self._expected_ownership(),
                    bucket=HOST_KEY_BUCKET,
                    object_key=object_key,
                    known_hosts_path=self.paths.known_hosts,
                    created_at=self.clock.now(),
                    now=self.clock.now,
                    monotonic=self.clock.monotonic,
                    sleep=self.clock.sleep,
                )
        self.assertFalse(self.paths.known_hosts.exists())

    def test_malformed_enrollment_objects_rejected(self) -> None:
        object_key = f"ssh-host-keys/{RUN_ID}/{'b' * 32}"
        # Oversized listing entry rejected before GetObject.
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        s3_client, s3_stub = support.make_stubbed_client("s3")
        s3_stub.add_response(
            "list_objects_v2",
            {
                "KeyCount": 1,
                "IsTruncated": False,
                "Contents": [{"Key": object_key, "Size": 1024, "LastModified": self.clock.now()}],
            },
        )
        with ls_stub, s3_stub:
            with self.assertRaises(host.HostEnrollmentError):
                host.enroll_host_key(
                    s3_client,
                    ls_client,
                    run_id=RUN_ID,
                    instance_name=INSTANCE_NAME,
                    expected_ownership=self._expected_ownership(),
                    bucket=HOST_KEY_BUCKET,
                    object_key=object_key,
                    known_hosts_path=self.paths.known_hosts,
                    created_at=self.clock.now(),
                    now=self.clock.now,
                    monotonic=self.clock.monotonic,
                    sleep=self.clock.sleep,
                )

        # Malformed key payloads rejected.
        bad_bodies = (
            b"",
            b"ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ== root@host\n",
            f"{VALID_HOST_KEY}\n{VALID_HOST_KEY}\n".encode("utf-8"),
            b"\xff\xfeinvalid-utf8",
        )
        for body in bad_bodies:
            with self.subTest(body=body):
                ls_c, ls_s = support.make_stubbed_client("lightsail")
                s3_c, s3_s = support.make_stubbed_client("s3")
                s3_s.add_response(
                    "list_objects_v2",
                    {
                        "KeyCount": 1,
                        "IsTruncated": False,
                        "Contents": [{"Key": object_key, "Size": max(len(body), 1), "LastModified": self.clock.now()}],
                    },
                )
                s3_s.add_response("get_object", {"Body": io.BytesIO(body)})
                with ls_s, s3_s:
                    with self.assertRaises(host.HostEnrollmentError):
                        host.enroll_host_key(
                            s3_c,
                            ls_c,
                            run_id=RUN_ID,
                            instance_name=INSTANCE_NAME,
                            expected_ownership=self._expected_ownership(),
                            bucket=HOST_KEY_BUCKET,
                            object_key=object_key,
                            known_hosts_path=self.paths.known_hosts,
                            created_at=self.clock.now(),
                            now=self.clock.now,
                            monotonic=self.clock.monotonic,
                            sleep=self.clock.sleep,
                        )
        self.assertFalse(self.paths.known_hosts.exists())


class TestStagingProvisionLifecycle(support.OfflineTestCase):
    def _stub_host_creation(
        self,
        ls_stub: Any,
        s3_stub: Any,
        *,
        object_key: str,
        bundle: str = "micro_3_0",
    ) -> None:
        ls_stub.add_response(
            "create_instances",
            _op_response("op-create"),
            {
                "instanceNames": [INSTANCE_NAME],
                "availabilityZone": "us-east-1a",
                "blueprintId": "ubuntu_24_04",
                "bundleId": bundle,
                "ipAddressType": "ipv4",
                "tags": [
                    {"key": "groceries-environment", "value": "disposable-staging"},
                    {"key": "groceries-run-id", "value": RUN_ID},
                    {"key": "groceries-expires-at", "value": EXPIRY},
                ],
                "userData": "#!/bin/bash\necho enroll\n",
            },
        )
        ls_stub.add_response("get_operation", _op_done("op-create"), {"operationId": "op-create"})
        ls_stub.add_response("get_instance", {"instance": _staging_instance(state="pending", public_ip=None)})
        ls_stub.add_response("get_instance", {"instance": _staging_instance(state="running", public_ip=HOST_IP)})
        ls_stub.add_response("put_instance_public_ports", _single_op_response("op-fw"))
        ls_stub.add_response("get_operation", _op_done("op-fw"), {"operationId": "op-fw"})
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        s3_stub.add_response(
            "list_objects_v2",
            {
                "KeyCount": 1,
                "IsTruncated": False,
                "Contents": [{"Key": object_key, "Size": 80, "LastModified": self.clock.now()}],
            },
        )
        s3_stub.add_response("get_object", {"Body": io.BytesIO(f"{VALID_HOST_KEY} root@host\n".encode("utf-8"))})
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})

    def _make_config(
        self,
        *,
        interactive: bool = True,
        local_ssh_ipv4: str = "",
        bundle: str = "micro_3_0",
    ) -> provision.ProvisionConfig:
        return provision.ProvisionConfig(
            run_id=RUN_ID,
            expires_at=EXPIRY,
            bundle=bundle,
            interactive=interactive,
            local_ssh_ipv4=local_ssh_ipv4,
            hosted_zone_id=ZONE_ID,
            host_key_bucket=HOST_KEY_BUCKET,
            tls_bucket=TLS_BUCKET,
            release_dir=_create_release_dir(self.paths.root),
            release_commit=RELEASE_COMMIT,
            release_sha256=RELEASE_SHA256,
            work_dir=self.paths.tmpdir / "provision-work",
            output_file=self.paths.github_output,
        )

    def test_broken_bootstrap_cleans_up_remote_dir_and_reports_error(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")
        token = "c" * 32
        object_key = f"ssh-host-keys/{RUN_ID}/{token}"

        r53_stub.add_response("list_resource_record_sets", _absent_dns_response())
        self._stub_host_creation(ls_stub, s3_stub, object_key=object_key)
        ls_stub.add_response("get_instance_access_details", _access_details())

        commands: list[str] = []

        def fake_ssh(cmd: list[str], **kwargs: Any) -> Any:
            remote_cmd = cmd[-1]
            commands.append(remote_cmd)
            if "mktemp -d /tmp/groceries-bootstrap." in remote_cmd:
                return support.make_completed_process(cmd, 0, stdout="/tmp/groceries-bootstrap.AbCd1234\n")
            if "install-release.sh" in remote_cmd:
                return support.make_completed_process(cmd, 1, stderr="install failed")
            return support.make_completed_process(cmd, 0)

        with ls_stub, r53_stub, s3_stub:
            result = provision.provision_staging(
                self._make_config(),
                lightsail_client=ls_client,
                route53_client=r53_client,
                s3_client=s3_client,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                user_data_generator=lambda _b, _k, _p: "#!/bin/bash\necho enroll\n",
                token_factory=lambda: token,
                ssh_runner=fake_ssh,
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
            )

        self.assertFalse(result.host_ready)
        self.assertTrue(result.create_attempted)
        self.assertEqual(result.ip, HOST_IP)
        self.assertEqual(result.ssh_host_key, VALID_HOST_KEY)
        self.assertIn("bootstrap", result.provision_error.lower())
        self.assertTrue(any("rm -rf -- /tmp/groceries-bootstrap.AbCd1234" in c for c in commands))
        self.assertFalse((self.paths.tmpdir / "provision-work").exists())

    def test_failed_https_publication_preserves_outputs(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")
        token = "d" * 32
        object_key = f"ssh-host-keys/{RUN_ID}/{token}"

        r53_stub.add_response("list_resource_record_sets", _absent_dns_response())
        self._stub_host_creation(ls_stub, s3_stub, object_key=object_key)
        ls_stub.add_response("get_instance_access_details", _access_details())
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})

        db_stdin: list[str] = []
        ordered_scripts: list[str] = []

        def fake_ssh(cmd: list[str], **kwargs: Any) -> Any:
            remote_cmd = cmd[-1]
            if "mktemp -d /tmp/groceries-bootstrap." in remote_cmd:
                return support.make_completed_process(cmd, 0, stdout="/tmp/groceries-bootstrap.AbCd1234\n")
            for name in ("bootstrap-host.sh", "install-release.sh", "staging-mail.sh", "prepare-staging-db.sh"):
                if f"/{name}" in remote_cmd and "chmod" not in remote_cmd and "cat >" not in remote_cmd:
                    ordered_scripts.append(name)
            if "prepare-staging-db.sh" in remote_cmd and "chmod" not in remote_cmd and "cat >" not in remote_cmd:
                db_stdin.append(kwargs.get("input", ""))
            return support.make_completed_process(cmd, 0)

        with ls_stub, r53_stub, s3_stub, mock.patch.object(
            proxy, "publish_staging_proxy", side_effect=proxy.ProxyError("TLS verification timed out")
        ):
            result = provision.provision_staging(
                self._make_config(),
                lightsail_client=ls_client,
                route53_client=r53_client,
                s3_client=s3_client,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                user_data_generator=lambda _b, _k, _p: "#!/bin/bash\necho enroll\n",
                token_factory=lambda: token,
                ssh_runner=fake_ssh,
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
            )

        self.assertEqual(
            ordered_scripts,
            ["bootstrap-host.sh", "install-release.sh", "staging-mail.sh", "prepare-staging-db.sh"],
        )
        self.assertEqual(len(db_stdin), 1)
        parsed_db_json = json.loads(db_stdin[0])
        self.assertEqual(parsed_db_json["instance"]["name"], INSTANCE_NAME)
        self.assertEqual(parsed_db_json["instance"]["privateIpAddress"], PRIVATE_IP)

        self.assertFalse(result.host_ready)
        self.assertTrue(result.create_attempted)
        self.assertEqual(result.ip, HOST_IP)
        self.assertEqual(result.ssh_host_key, VALID_HOST_KEY)
        self.assertIn("HTTPS publication failed", result.provision_error)
        outputs = self.paths.read_github_outputs()
        self.assertEqual(outputs["ip"], HOST_IP)
        self.assertEqual(outputs["ssh_host_key"], VALID_HOST_KEY)
        self.assertEqual(outputs["host_ready"], "false")

    def test_operator_firewall_timeout_fails_host_ready_and_noninteractive_skips_operator_ssh(self) -> None:
        # Case 1: Interactive + local_ssh_ipv4 + firewall timeout -> host_ready=false, local_ssh_configured=false
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")
        token = "e" * 32
        object_key = f"ssh-host-keys/{RUN_ID}/{token}"

        r53_stub.add_response("list_resource_record_sets", _absent_dns_response())
        self._stub_host_creation(ls_stub, s3_stub, object_key=object_key)
        ls_stub.add_response("get_instance_access_details", _access_details())
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})

        def fake_ssh(cmd: list[str], **_kwargs: Any) -> Any:
            if "mktemp -d /tmp/groceries-bootstrap." in cmd[-1]:
                return support.make_completed_process(cmd, 0, stdout="/tmp/groceries-bootstrap.AbCd1234\n")
            return support.make_completed_process(cmd, 0)

        with ls_stub, r53_stub, s3_stub, mock.patch.object(proxy, "publish_staging_proxy"), mock.patch.object(
            firewall, "replace_ssh_access", side_effect=firewall.FirewallOperationError("Timed out")
        ):
            result = provision.provision_staging(
                self._make_config(interactive=True, local_ssh_ipv4=OPERATOR_IP),
                lightsail_client=ls_client,
                route53_client=r53_client,
                s3_client=s3_client,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                user_data_generator=lambda _b, _k, _p: "#!/bin/bash\necho enroll\n",
                token_factory=lambda: token,
                ssh_runner=fake_ssh,
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
                mask_stream=io.StringIO(),
            )

        self.assertFalse(result.host_ready)
        self.assertFalse(result.local_ssh_configured)
        self.assertIn("local_ssh_ipv4", result.provision_error)
        self.assertNotIn(OPERATOR_IP, result.provision_error)

        # Case 2: Noninteractive with local_ssh_ipv4 supplied -> does NOT open operator SSH, still succeeds.
        ls_c2, ls_s2 = support.make_stubbed_client("lightsail")
        r53_c2, r53_s2 = support.make_stubbed_client("route53")
        s3_c2, s3_s2 = support.make_stubbed_client("s3")
        r53_s2.add_response("list_resource_record_sets", _absent_dns_response())
        self._stub_host_creation(ls_s2, s3_s2, object_key=object_key)
        ls_s2.add_response("get_instance_access_details", _access_details())
        ls_s2.add_response("get_instance", {"instance": _staging_instance()})

        with ls_s2, r53_s2, s3_s2, mock.patch.object(proxy, "publish_staging_proxy"), mock.patch.object(
            firewall, "replace_ssh_access"
        ) as replace_mock:
            result2 = provision.provision_staging(
                self._make_config(interactive=False, local_ssh_ipv4=OPERATOR_IP),
                lightsail_client=ls_c2,
                route53_client=r53_c2,
                s3_client=s3_c2,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                user_data_generator=lambda _b, _k, _p: "#!/bin/bash\necho enroll\n",
                token_factory=lambda: token,
                ssh_runner=fake_ssh,
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
                mask_stream=io.StringIO(),
            )

        replace_mock.assert_not_called()
        self.assertTrue(result2.host_ready)
        self.assertFalse(result2.local_ssh_configured)

    def test_interactive_with_local_ssh_succeeds_and_confirms_operator_firewall(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        s3_client, s3_stub = support.make_stubbed_client("s3")
        token = "f" * 32
        object_key = f"ssh-host-keys/{RUN_ID}/{token}"

        r53_stub.add_response("list_resource_record_sets", _absent_dns_response())
        self._stub_host_creation(ls_stub, s3_stub, object_key=object_key)
        ls_stub.add_response("get_instance_access_details", _access_details())
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        # Operator firewall replacement + operation poll + effective rule confirmation
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        ls_stub.add_response("put_instance_public_ports", _single_op_response("op-op-ssh"))
        ls_stub.add_response("get_operation", _op_done("op-op-ssh"), {"operationId": "op-op-ssh"})
        ls_stub.add_response("get_instance", {"instance": _staging_instance(ssh_cidrs=[f"{OPERATOR_IP}/32"])})

        def fake_ssh(cmd: list[str], **_kwargs: Any) -> Any:
            if "mktemp -d /tmp/groceries-bootstrap." in cmd[-1]:
                return support.make_completed_process(cmd, 0, stdout="/tmp/groceries-bootstrap.AbCd1234\n")
            return support.make_completed_process(cmd, 0)

        with ls_stub, r53_stub, s3_stub, mock.patch.object(proxy, "publish_staging_proxy"):
            result = provision.provision_staging(
                self._make_config(interactive=True, local_ssh_ipv4=OPERATOR_IP),
                lightsail_client=ls_client,
                route53_client=r53_client,
                s3_client=s3_client,
                resolve_runner_ipv4=lambda: RUNNER_IP,
                user_data_generator=lambda _b, _k, _p: "#!/bin/bash\necho enroll\n",
                token_factory=lambda: token,
                ssh_runner=fake_ssh,
                now=self.clock.now,
                monotonic=self.clock.monotonic,
                sleep=self.clock.sleep,
                mask_stream=io.StringIO(),
            )

        self.assertTrue(result.host_ready)
        self.assertTrue(result.create_attempted)
        self.assertTrue(result.local_ssh_configured)
        self.assertEqual(result.provision_error, "")
        outputs = self.paths.read_github_outputs()
        self.assertEqual(outputs["host_ready"], "true")
        self.assertEqual(outputs["local_ssh_configured"], "true")
        self.assertEqual(outputs["ip"], HOST_IP)
        self.assertEqual(outputs["ssh_host_key"], VALID_HOST_KEY)
        self.assertNotIn(OPERATOR_IP, self.paths.github_output.read_text(encoding="utf-8"))
        ls_stub.assert_no_pending_responses()
        r53_stub.assert_no_pending_responses()
        s3_stub.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
