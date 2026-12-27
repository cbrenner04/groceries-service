from __future__ import annotations

import base64
import stat
import struct
import subprocess
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from botocore.exceptions import EndpointConnectionError

from ops.aws.lib import ssh
from ops.aws.tests import support

INSTANCE_NAME = "groceries-staging-51983795968-1"
HOST_IP = "52.20.10.5"
FAKE_PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "SUPER_SECRET_PRIVATE_KEY_BODY\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)
FAKE_CERT_KEY = "ssh-rsa-cert-v01@openssh.com SUPER_SECRET_CERT_MATERIAL ubuntu@host\n"


def _make_ed25519_host_key(seed_byte: int = 0x11) -> str:
    key_type = b"ssh-ed25519"
    wire = struct.pack(">I", len(key_type)) + key_type + struct.pack(">I", 32) + bytes([seed_byte]) * 32
    return f"ssh-ed25519 {base64.b64encode(wire).decode('ascii')}"


VALID_HOST_KEY = _make_ed25519_host_key(0x11)
OTHER_HOST_KEY = _make_ed25519_host_key(0x22)


def _access_details(
    *,
    instance_name: str = INSTANCE_NAME,
    ip_address: str = HOST_IP,
    protocol: str = "ssh",
    username: str = "ubuntu",
    private_key: str = FAKE_PRIVATE_KEY,
    cert_key: str = FAKE_CERT_KEY,
) -> dict[str, Any]:
    return {
        "accessDetails": {
            "instanceName": instance_name,
            "ipAddress": ip_address,
            "protocol": protocol,
            "username": username,
            "privateKey": private_key,
            "certKey": cert_key,
        }
    }


class TestSshPinsAndAccessDetails(support.OfflineTestCase):
    def test_validate_ed25519_host_key_and_known_hosts_pin(self) -> None:
        self.assertEqual(ssh.validate_ed25519_host_key(VALID_HOST_KEY), VALID_HOST_KEY)

        bad_keys = (
            "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ==",
            "ecdsa-sha2-nistp256 AAAAE2VjZHNh",
            "ssh-ed25519 not-valid-base64!!!",
            f"{VALID_HOST_KEY} extra-comment",
            f"{VALID_HOST_KEY}\n",
            "",
        )
        for bad_key in bad_keys:
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(ssh.SshValidationError):
                    ssh.validate_ed25519_host_key(bad_key)

        self.paths.known_hosts.write_text(f"{HOST_IP} {VALID_HOST_KEY}\n", encoding="utf-8")
        self.assertEqual(ssh.read_known_hosts_pin(self.paths.known_hosts, HOST_IP), VALID_HOST_KEY)

        # Mismatched IP in known_hosts fails closed.
        self.paths.known_hosts.write_text(f"8.8.8.8 {VALID_HOST_KEY}\n", encoding="utf-8")
        with self.assertRaises(ssh.SshValidationError):
            ssh.read_known_hosts_pin(self.paths.known_hosts, HOST_IP)

        # Wildcard or conflicting pins fail closed.
        self.paths.known_hosts.write_text(f"* {VALID_HOST_KEY}\n", encoding="utf-8")
        with self.assertRaises(ssh.SshValidationError):
            ssh.read_known_hosts_pin(self.paths.known_hosts, HOST_IP)

        self.paths.known_hosts.write_text(
            f"{HOST_IP} {VALID_HOST_KEY}\n{HOST_IP} {OTHER_HOST_KEY}\n",
            encoding="utf-8",
        )
        with self.assertRaises(ssh.SshValidationError):
            ssh.read_known_hosts_pin(self.paths.known_hosts, HOST_IP)

    def test_fetch_ssh_access_details_verifies_fields_and_redacts_secrets(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance_access_details",
            _access_details(),
            {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )
        with stubber:
            details = ssh.fetch_ssh_access_details(
                client,
                instance_name=INSTANCE_NAME,
                expected_ip=HOST_IP,
                expected_username="ubuntu",
            )
        self.assertEqual(details.username, "ubuntu")
        self.assertEqual(details.ip_address, HOST_IP)
        self.assertNotIn("SUPER_SECRET_PRIVATE_KEY_BODY", repr(details))
        self.assertNotIn("SUPER_SECRET_CERT_MATERIAL", repr(details))
        stubber.assert_no_pending_responses()

        mismatches = (
            ("wrong_instance", _access_details(instance_name="groceries-production")),
            ("wrong_ip", _access_details(ip_address="8.8.8.8")),
            ("wrong_protocol", _access_details(protocol="rdp")),
            ("bad_username", _access_details(username="root;id")),
            ("empty_key", _access_details(private_key="")),
            ("empty_cert", _access_details(cert_key="")),
        )
        for label, response in mismatches:
            with self.subTest(label=label):
                bad_client, bad_stubber = support.make_stubbed_client("lightsail")
                bad_stubber.add_response(
                    "get_instance_access_details",
                    response,
                    {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
                )
                with bad_stubber:
                    with self.assertRaises(ssh.SshAccessError) as ctx:
                        ssh.fetch_ssh_access_details(
                            bad_client,
                            instance_name=INSTANCE_NAME,
                            expected_ip=HOST_IP,
                        )
                self.assertNotIn("SUPER_SECRET_PRIVATE_KEY_BODY", str(ctx.exception))
                self.assertNotIn("SUPER_SECRET_CERT_MATERIAL", str(ctx.exception))
                bad_stubber.assert_no_pending_responses()

        # Wrong expected username.
        user_client, user_stubber = support.make_stubbed_client("lightsail")
        user_stubber.add_response(
            "get_instance_access_details",
            _access_details(username="admin"),
            {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )
        with user_stubber:
            with self.assertRaises(ssh.SshAccessError):
                ssh.fetch_ssh_access_details(
                    user_client,
                    instance_name=INSTANCE_NAME,
                    expected_ip=HOST_IP,
                    expected_username="ubuntu",
                )
        user_stubber.assert_no_pending_responses()

        # AccessDenied and transport failure.
        denied_client, denied_stubber = support.make_stubbed_client("lightsail")
        denied_stubber.add_client_error(
            "get_instance_access_details",
            service_error_code="AccessDeniedException",
            service_message="Denied",
            http_status_code=403,
            expected_params={"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )
        with denied_stubber:
            with self.assertRaises(ssh.SshAccessError):
                ssh.fetch_ssh_access_details(denied_client, instance_name=INSTANCE_NAME, expected_ip=HOST_IP)
        denied_stubber.assert_no_pending_responses()

        class BrokenClient:
            def get_instance_access_details(self, **_kwargs: Any) -> dict[str, Any]:
                raise EndpointConnectionError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with self.assertRaises(ssh.SshAccessError):
            ssh.fetch_ssh_access_details(BrokenClient(), instance_name=INSTANCE_NAME, expected_ip=HOST_IP)


class TestSshSessionLifecycleAndCommands(support.OfflineTestCase):
    def test_open_ssh_session_writes_private_files_builds_strict_ed25519_args_and_cleans_up(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance_access_details",
            _access_details(),
            {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )
        recorded_calls: list[tuple[list[str], dict[str, Any]]] = []

        def fake_runner(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            recorded_calls.append((list(args), dict(kwargs)))
            return support.make_completed_process(args, returncode=0, stdout="ok\n")

        temp_root = self.paths.tmpdir / "ssh-parent"
        temp_root.mkdir()
        session_dir: Path | None = None

        with stubber:
            with ssh.open_ssh_session(
                client,
                instance_name=INSTANCE_NAME,
                expected_ip=HOST_IP,
                host_key=VALID_HOST_KEY,
                temp_parent=temp_root,
                runner=fake_runner,
            ) as session:
                session_dir = session.temp_dir
                self.assertEqual(stat.S_IMODE(session_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((session_dir / "key").stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((session_dir / "key-cert.pub").stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((session_dir / "known_hosts").stat().st_mode), 0o600)
                self.assertEqual(
                    (session_dir / "known_hosts").read_text(encoding="utf-8"),
                    f"{HOST_IP} {VALID_HOST_KEY}\n",
                )

                result = session.run(["sudo", "-n", "echo", "hello world; uname"])
                self.assertEqual(result.stdout, "ok\n")

        assert session_dir is not None
        self.assertFalse(session_dir.exists())
        self.assertEqual(list(temp_root.iterdir()), [])
        stubber.assert_no_pending_responses()

        self.assertEqual(len(recorded_calls), 1)
        cmd, kwargs = recorded_calls[0]
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("-T", cmd)
        self.assertIn("-F", cmd)
        self.assertIn("/dev/null", cmd)
        self.assertIn("IdentitiesOnly=yes", cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertIn("HostKeyAlgorithms=ssh-ed25519", cmd)
        self.assertIn("GlobalKnownHostsFile=/dev/null", cmd)
        self.assertIn("ConnectTimeout=15", cmd)
        self.assertIn("ServerAliveInterval=10", cmd)
        self.assertIn("ServerAliveCountMax=3", cmd)
        self.assertIn(f"ubuntu@{HOST_IP}", cmd)
        # Remote arguments are shell-quoted and never expose private key material.
        self.assertEqual(cmd[-1], "sudo -n echo 'hello world; uname'")
        self.assertNotIn("SUPER_SECRET_PRIVATE_KEY_BODY", " ".join(cmd))
        self.assertNotIn("SUPER_SECRET_CERT_MATERIAL", " ".join(cmd))

    def test_failed_ssh_setup_and_body_exception_leave_no_private_temp_files(self) -> None:
        temp_root = self.paths.tmpdir / "cleanup-parent"
        temp_root.mkdir()

        # Case 1: Invalid pin fails before AWS call and creates no files.
        unused_client, unused_stubber = support.make_stubbed_client("lightsail")
        with unused_stubber:
            with self.assertRaises(ssh.SshValidationError):
                with ssh.open_ssh_session(
                    unused_client,
                    instance_name=INSTANCE_NAME,
                    expected_ip=HOST_IP,
                    host_key="ssh-rsa AAAAB3NzaC1yc2E=",
                    temp_parent=temp_root,
                ):
                    pass
        self.assertEqual(list(temp_root.iterdir()), [])
        unused_stubber.assert_no_pending_responses()

        # Case 2: Write failure mid-setup removes already-written private key file.
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance_access_details",
            _access_details(),
            {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )
        real_write = ssh._write_private_file
        call_count = 0

        def fail_second_write(path: Path, content: str) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError("simulated disk full")
            real_write(path, content)

        with stubber, mock.patch.object(ssh, "_write_private_file", side_effect=fail_second_write):
            with self.assertRaises(OSError):
                with ssh.open_ssh_session(
                    client,
                    instance_name=INSTANCE_NAME,
                    expected_ip=HOST_IP,
                    host_key=VALID_HOST_KEY,
                    temp_parent=temp_root,
                ):
                    pass
        self.assertEqual(list(temp_root.iterdir()), [])
        stubber.assert_no_pending_responses()

        # Case 3: Host key mismatch error during command cleans up temp files and redacts secrets.
        client2, stubber2 = support.make_stubbed_client("lightsail")
        stubber2.add_response(
            "get_instance_access_details",
            _access_details(),
            {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )

        def pin_mismatch_runner(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return support.make_completed_process(
                args,
                returncode=255,
                stderr=(
                    "Host key verification failed.\n"
                    f"leaked {FAKE_PRIVATE_KEY} and runtime-secret-token"
                ),
            )

        with stubber2:
            with self.assertRaises(ssh.SshCommandError) as ctx:
                with ssh.open_ssh_session(
                    client2,
                    instance_name=INSTANCE_NAME,
                    expected_ip=HOST_IP,
                    host_key=VALID_HOST_KEY,
                    temp_parent=temp_root,
                    runner=pin_mismatch_runner,
                ) as session:
                    session.run(["true"], secrets=("runtime-secret-token",))

        self.assertEqual(list(temp_root.iterdir()), [])
        self.assertIn("Host key verification failed.", str(ctx.exception))
        self.assertNotIn("SUPER_SECRET_PRIVATE_KEY_BODY", str(ctx.exception))
        self.assertNotIn("runtime-secret-token", str(ctx.exception))
        stubber2.assert_no_pending_responses()

    def test_remote_path_validation_upload_and_removal(self) -> None:
        self.assertEqual(
            ssh.validate_remote_dir("/run/groceries-deploy.Ab12Cd34"),
            "/run/groceries-deploy.Ab12Cd34",
        )
        self.assertEqual(
            ssh.validate_remote_dir("/tmp/groceries-bootstrap.12345678"),
            "/tmp/groceries-bootstrap.12345678",
        )

        bad_dirs = (
            "/",
            "/etc",
            "/run/other.12345678",
            "/run/groceries-deploy.12345678/../etc",
            "run/groceries-deploy.12345678",
            "/run/groceries-deploy.1234;rm -rf /",
            "/run/groceries-deploy.1234\n",
            "/run/groceries-deploy.1234\x00",
        )
        for bad_dir in bad_dirs:
            with self.subTest(bad_dir=bad_dir):
                with self.assertRaises(ssh.SshValidationError):
                    ssh.validate_remote_dir(bad_dir)

        for bad_name in ("", ".", "..", "a/b", "file;id", "space name"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ssh.SshValidationError):
                    ssh.validate_remote_filename(bad_name)

        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance_access_details",
            _access_details(),
            {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )
        local_payload = self.paths.root / "release.tar.gz"
        local_payload.write_bytes(b"SECRET_BINARY_ARCHIVE_BYTES")
        recorded: list[tuple[list[str], bytes | str | None]] = []

        def fake_runner(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            recorded.append((list(args), kwargs.get("input")))
            if "mktemp" in args[-1]:
                return support.make_completed_process(args, returncode=0, stdout="/run/groceries-deploy.Ab12Cd34\n")
            return subprocess.CompletedProcess(list(args), 0, stdout=b"", stderr=b"")

        with stubber:
            with ssh.open_ssh_session(
                client,
                instance_name=INSTANCE_NAME,
                expected_ip=HOST_IP,
                host_key=VALID_HOST_KEY,
                runner=fake_runner,
            ) as session:
                remote_dir = session.make_remote_temp_dir("/run/groceries-deploy.XXXXXXXX")
                self.assertEqual(remote_dir, "/run/groceries-deploy.Ab12Cd34")

                uploaded = session.upload_file(local_payload, remote_dir, "release.tar.gz")
                self.assertEqual(uploaded, "/run/groceries-deploy.Ab12Cd34/release.tar.gz")

                # Invalid remote paths fail BEFORE invoking subprocess.
                calls_before = len(recorded)
                with self.assertRaises(ssh.SshValidationError):
                    session.upload_file(local_payload, "/etc", "passwd")
                with self.assertRaises(ssh.SshValidationError):
                    session.remove_remote_dir("/")
                with self.assertRaises(ssh.SshValidationError):
                    session.remove_remote_dir("/etc/groceries")
                self.assertEqual(len(recorded), calls_before)

                session.remove_remote_dir(remote_dir)

        self.assertEqual(len(recorded), 3)
        # Upload streams bytes via stdin, never in command text.
        upload_cmd, upload_input = recorded[1]
        self.assertEqual(upload_input, b"SECRET_BINARY_ARCHIVE_BYTES")
        self.assertNotIn("SECRET_BINARY_ARCHIVE_BYTES", " ".join(upload_cmd))
        self.assertIn("/run/groceries-deploy.Ab12Cd34/release.tar.gz", upload_cmd[-1])
        # Removal quotes the validated directory.
        remove_cmd, _ = recorded[2]
        self.assertEqual(remove_cmd[-1], "sudo -n rm -rf -- /run/groceries-deploy.Ab12Cd34")
        stubber.assert_no_pending_responses()

    def test_make_remote_temp_dir_rejects_unexpected_output(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance_access_details",
            _access_details(),
            {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )

        def bad_mktemp_runner(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return support.make_completed_process(args, returncode=0, stdout="/etc/groceries\n")

        with stubber:
            with ssh.open_ssh_session(
                client,
                instance_name=INSTANCE_NAME,
                expected_ip=HOST_IP,
                host_key=VALID_HOST_KEY,
                runner=bad_mktemp_runner,
            ) as session:
                with self.assertRaises(ssh.SshValidationError):
                    session.make_remote_temp_dir("/run/groceries-deploy.XXXXXXXX")
        stubber.assert_no_pending_responses()

    def test_open_ssh_session_supports_known_hosts_path_and_handles_command_timeout(self) -> None:
        self.paths.known_hosts.write_text(f"{HOST_IP} {VALID_HOST_KEY}\n", encoding="utf-8")

        # Providing neither or both host_key and known_hosts_path fails before AWS calls.
        unused_client, unused_stubber = support.make_stubbed_client("lightsail")
        with unused_stubber:
            with self.assertRaises(ssh.SshValidationError):
                with ssh.open_ssh_session(unused_client, instance_name=INSTANCE_NAME, expected_ip=HOST_IP):
                    pass
            with self.assertRaises(ssh.SshValidationError):
                with ssh.open_ssh_session(
                    unused_client,
                    instance_name=INSTANCE_NAME,
                    expected_ip=HOST_IP,
                    host_key=VALID_HOST_KEY,
                    known_hosts_path=self.paths.known_hosts,
                ):
                    pass
        unused_stubber.assert_no_pending_responses()

        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance_access_details",
            _access_details(),
            {"instanceName": INSTANCE_NAME, "protocol": "ssh"},
        )

        def timeout_runner(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd=args, timeout=5)

        temp_root = self.paths.tmpdir / "kh-parent"
        temp_root.mkdir()
        with stubber:
            with self.assertRaises(ssh.SshCommandError):
                with ssh.open_ssh_session(
                    client,
                    instance_name=INSTANCE_NAME,
                    expected_ip=HOST_IP,
                    known_hosts_path=self.paths.known_hosts,
                    temp_parent=temp_root,
                    runner=timeout_runner,
                ) as session:
                    session.run(["sleep", "30"], timeout=5)
        self.assertEqual(list(temp_root.iterdir()), [])
        stubber.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
