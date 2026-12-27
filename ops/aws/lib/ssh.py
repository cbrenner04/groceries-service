from __future__ import annotations

import base64
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ops.aws import cli
from ops.aws.lib.firewall import FirewallValidationError, validate_public_ipv4

DEFAULT_CONNECT_TIMEOUT = 15
DEFAULT_SERVER_ALIVE_INTERVAL = 10
DEFAULT_SERVER_ALIVE_COUNT_MAX = 3
DEFAULT_ALLOWED_REMOTE_PREFIXES = ("/run/groceries-", "/tmp/groceries-")

_USERNAME_PATTERN = re.compile(r"\A[a-z_][a-z0-9_-]*\Z")
_ED25519_HOST_KEY_PATTERN = re.compile(r"\Assh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}\Z")
_ED25519_WIRE_PREFIX = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
_ED25519_WIRE_LENGTH = 51
_REMOTE_PATH_CHARS = re.compile(r"\A/[A-Za-z0-9._/-]+\Z")
_REMOTE_FILENAME_PATTERN = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_REMOTE_TEMP_TEMPLATE_PATTERN = re.compile(r"\A(/[A-Za-z0-9._/-]+)\.(X{6,16})\Z")


class SshError(Exception):
    """Base error for pinned SSH access and remote command execution."""


class SshValidationError(SshError):
    """Invalid host key pin, known_hosts file, IP address or remote path."""


class SshAccessError(SshError):
    """Lightsail SSH access detail retrieval or verification failure."""


class SshCommandError(SshError):
    """Remote SSH command failure with sanitized diagnostics."""

    def __init__(self, message: str, *, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


@dataclass(frozen=True)
class SshAccessDetails:
    instance_name: str
    ip_address: str
    username: str
    private_key: str
    cert_key: str

    def __repr__(self) -> str:
        return (
            f"SshAccessDetails(instance_name={self.instance_name!r}, "
            f"ip_address={self.ip_address!r}, username={self.username!r}, "
            "private_key='[REDACTED]', cert_key='[REDACTED]')"
        )


def _validate_ip(raw_ip: str) -> str:
    try:
        return validate_public_ipv4(raw_ip)
    except FirewallValidationError as exc:
        raise SshValidationError("SSH target IP must be a routable public IPv4 address.") from exc


def validate_ed25519_host_key(raw_key: str) -> str:
    if not isinstance(raw_key, str) or not _ED25519_HOST_KEY_PATTERN.match(raw_key):
        raise SshValidationError("Host key must be a strict single-line ssh-ed25519 public key.")
    _, key_data = raw_key.split(" ", 1)
    try:
        wire = base64.b64decode(key_data, validate=True)
    except ValueError as exc:
        raise SshValidationError("Host key contains invalid base64 data.") from exc
    if len(wire) != _ED25519_WIRE_LENGTH or not wire.startswith(_ED25519_WIRE_PREFIX):
        raise SshValidationError("Host key does not match the OpenSSH Ed25519 wire format.")
    return raw_key


def read_known_hosts_pin(known_hosts_path: Path, expected_ip: str) -> str:
    ip = _validate_ip(expected_ip)
    if not known_hosts_path.is_file():
        raise SshValidationError("known_hosts pin file does not exist.")

    matches: list[str] = []
    for raw_line in known_hosts_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3:
            raise SshValidationError("Malformed entry in known_hosts pin file.")
        host_field = parts[0]
        if host_field == "*" or host_field.startswith("@") or host_field.startswith("|"):
            raise SshValidationError("Wildcard, marker or hashed entries are not allowed in known_hosts.")
        hosts = host_field.split(",")
        if ip in hosts:
            if len(parts) != 3:
                raise SshValidationError("Unexpected extra fields in pinned known_hosts entry.")
            matches.append(validate_ed25519_host_key(f"{parts[1]} {parts[2]}"))

    if not matches:
        raise SshValidationError("No Ed25519 host key pin found for target IP.")
    if len(set(matches)) != 1:
        raise SshValidationError("Conflicting Ed25519 host key pins found for target IP.")
    return matches[0]


def validate_remote_filename(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or not _REMOTE_FILENAME_PATTERN.match(name)
    ):
        raise SshValidationError("Invalid remote filename.")
    return name


def validate_remote_path(
    path: str,
    *,
    allowed_prefixes: Sequence[str] = DEFAULT_ALLOWED_REMOTE_PREFIXES,
) -> str:
    if (
        not isinstance(path, str)
        or not path
        or "\x00" in path
        or "//" in path
        or path == "/"
        or path.endswith("/")
        or not _REMOTE_PATH_CHARS.match(path)
    ):
        raise SshValidationError("Invalid remote path.")
    parsed = PurePosixPath(path)
    if not parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts[1:]):
        raise SshValidationError("Remote path must be a normalized absolute POSIX path without traversal.")
    if allowed_prefixes and not any(path.startswith(prefix) and len(path) > len(prefix) for prefix in allowed_prefixes):
        raise SshValidationError("Remote path is outside allowed temporary directories.")
    return path


def validate_remote_dir(
    path: str,
    *,
    allowed_prefixes: Sequence[str] = DEFAULT_ALLOWED_REMOTE_PREFIXES,
) -> str:
    return validate_remote_path(path, allowed_prefixes=allowed_prefixes)


def fetch_ssh_access_details(
    client: Any,
    *,
    instance_name: str,
    expected_ip: str,
    expected_username: str | None = None,
) -> SshAccessDetails:
    ip = _validate_ip(expected_ip)
    try:
        response = client.get_instance_access_details(instanceName=instance_name, protocol="ssh")
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", "ClientError"))
        raise SshAccessError(f"Lightsail get_instance_access_details failed for {instance_name} ({code}).") from exc
    except BotoCoreError as exc:
        raise SshAccessError(f"Lightsail get_instance_access_details transport failure for {instance_name}.") from exc

    details = response.get("accessDetails") if isinstance(response, Mapping) else None
    if not isinstance(details, Mapping):
        raise SshAccessError(f"Lightsail access details missing for {instance_name}.")

    if details.get("instanceName") != instance_name:
        raise SshAccessError("SSH access details instanceName does not match target instance.")
    if details.get("ipAddress") != ip:
        raise SshAccessError("SSH access details ipAddress does not match target IP.")
    if details.get("protocol") != "ssh":
        raise SshAccessError("SSH access details protocol is not 'ssh'.")

    username = details.get("username")
    if not isinstance(username, str) or not _USERNAME_PATTERN.match(username):
        raise SshAccessError("SSH access details returned an invalid username.")
    if expected_username is not None and username != expected_username:
        raise SshAccessError("SSH access details username does not match expected user.")

    private_key = details.get("privateKey")
    cert_key = details.get("certKey")
    if not isinstance(private_key, str) or not private_key.strip():
        raise SshAccessError("SSH access details did not include a private key.")
    if not isinstance(cert_key, str) or not cert_key.strip():
        raise SshAccessError("SSH access details did not include a certificate key.")

    return SshAccessDetails(
        instance_name=instance_name,
        ip_address=ip,
        username=username,
        private_key=private_key,
        cert_key=cert_key,
    )


def _write_private_file(path: Path, content: str) -> None:
    payload = content if content.endswith("\n") else f"{content}\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.chmod(fd, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        handle.write(payload)


def _decode_stream(data: str | bytes | None) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data or ""


class SshSession:
    """Pinned Ed25519 SSH session backed by private temporary key and certificate files."""

    def __init__(
        self,
        *,
        details: SshAccessDetails,
        host_key: str,
        temp_dir: Path,
        key_path: Path,
        cert_path: Path,
        known_hosts_path: Path,
        connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
        server_alive_interval: int = DEFAULT_SERVER_ALIVE_INTERVAL,
        server_alive_count_max: int = DEFAULT_SERVER_ALIVE_COUNT_MAX,
        runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    ) -> None:
        self.instance_name = details.instance_name
        self.ip_address = details.ip_address
        self.username = details.username
        self.host_key = host_key
        self.temp_dir = temp_dir
        self._key_path = key_path
        self._cert_path = cert_path
        self._known_hosts_path = known_hosts_path
        self._connect_timeout = connect_timeout
        self._server_alive_interval = server_alive_interval
        self._server_alive_count_max = server_alive_count_max
        self._runner = runner
        self._secrets = (details.private_key, details.private_key.strip(), details.cert_key, details.cert_key.strip())
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir)

    def _ensure_open(self) -> None:
        if self._closed:
            raise SshError("SSH session has already been closed.")

    def _sanitize(self, text: str, extra_secrets: Iterable[str] = ()) -> str:
        return cli.sanitize_text(text, secrets=(*self._secrets, *extra_secrets))

    def build_ssh_command(self, remote_command: str | Sequence[str]) -> list[str]:
        self._ensure_open()
        if isinstance(remote_command, str):
            command_text = remote_command
        else:
            if not remote_command:
                raise SshValidationError("Remote command must not be empty.")
            command_text = " ".join(shlex.quote(str(arg)) for arg in remote_command)

        return [
            "ssh",
            "-T",
            "-F",
            "/dev/null",
            "-i",
            str(self._key_path),
            "-o",
            f"CertificateFile={self._cert_path}",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={self._known_hosts_path}",
            "-o",
            "HostKeyAlgorithms=ssh-ed25519",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            f"ConnectTimeout={self._connect_timeout}",
            "-o",
            f"ServerAliveInterval={self._server_alive_interval}",
            "-o",
            f"ServerAliveCountMax={self._server_alive_count_max}",
            f"{self.username}@{self.ip_address}",
            command_text,
        ]

    def run(
        self,
        remote_command: str | Sequence[str],
        *,
        input_bytes: bytes | None = None,
        input_text: str | None = None,
        timeout: float | None = None,
        check: bool = True,
        secrets: Iterable[str] = (),
    ) -> subprocess.CompletedProcess[Any]:
        if input_bytes is not None and input_text is not None:
            raise SshValidationError("Specify at most one of input_bytes or input_text.")

        cmd = self.build_ssh_command(remote_command)
        binary_mode = input_bytes is not None
        kwargs: dict[str, Any] = {
            "shell": False,
            "capture_output": True,
            "text": not binary_mode,
        }
        if binary_mode:
            kwargs["input"] = input_bytes
        elif input_text is not None:
            kwargs["input"] = input_text
        if timeout is not None:
            kwargs["timeout"] = timeout

        try:
            result = self._runner(cmd, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise SshCommandError(
                f"SSH command timed out against {self.instance_name}."
            ) from exc
        except OSError as exc:
            raise SshCommandError(
                f"SSH process execution failed against {self.instance_name}: "
                f"{self._sanitize(str(exc), secrets)}"
            ) from exc

        if check and result.returncode != 0:
            detail = self._sanitize(_decode_stream(result.stderr).strip(), secrets)
            suffix = f": {detail}" if detail else ""
            raise SshCommandError(
                f"SSH command failed with exit code {result.returncode} on {self.instance_name}{suffix}",
                returncode=result.returncode,
            )
        return result

    def make_remote_temp_dir(
        self,
        template: str,
        *,
        sudo: bool = True,
        allowed_prefixes: Sequence[str] = DEFAULT_ALLOWED_REMOTE_PREFIXES,
        timeout: float | None = None,
    ) -> str:
        match = _REMOTE_TEMP_TEMPLATE_PATTERN.match(template)
        if not match:
            raise SshValidationError("Invalid remote mktemp template.")
        base_prefix, xs = match.group(1), match.group(2)
        validate_remote_dir(f"{base_prefix}.{'A' * len(xs)}", allowed_prefixes=allowed_prefixes)

        command = ["sudo", "-n", "mktemp", "-d", template] if sudo else ["mktemp", "-d", template]
        result = self.run(command, timeout=timeout, check=True)
        created = _decode_stream(result.stdout).strip()
        expected_pattern = re.compile(rf"\A{re.escape(base_prefix)}\.[A-Za-z0-9]{{{len(xs)}}}\Z")
        if not expected_pattern.match(created):
            raise SshValidationError("Remote host returned an unexpected temporary directory path.")
        return validate_remote_dir(created, allowed_prefixes=allowed_prefixes)

    def upload_file(
        self,
        local_path: Path,
        remote_dir: str,
        remote_name: str,
        *,
        sudo: bool = True,
        allowed_prefixes: Sequence[str] = DEFAULT_ALLOWED_REMOTE_PREFIXES,
        timeout: float | None = None,
    ) -> str:
        if not local_path.is_file():
            raise SshValidationError("Local file to upload does not exist.")
        validated_dir = validate_remote_dir(remote_dir, allowed_prefixes=allowed_prefixes)
        validated_name = validate_remote_filename(remote_name)
        remote_path = validate_remote_path(f"{validated_dir}/{validated_name}", allowed_prefixes=allowed_prefixes)

        payload = local_path.read_bytes()
        remote_args = ["bash", "-c", 'umask 077; cat > "$1"', "--", remote_path]
        if sudo:
            remote_args = ["sudo", "-n", *remote_args]
        self.run(remote_args, input_bytes=payload, timeout=timeout, check=True)
        return remote_path

    def remove_remote_dir(
        self,
        remote_dir: str,
        *,
        sudo: bool = True,
        allowed_prefixes: Sequence[str] = DEFAULT_ALLOWED_REMOTE_PREFIXES,
        check: bool = True,
        timeout: float | None = None,
    ) -> None:
        validated_dir = validate_remote_dir(remote_dir, allowed_prefixes=allowed_prefixes)
        command = ["sudo", "-n", "rm", "-rf", "--", validated_dir] if sudo else ["rm", "-rf", "--", validated_dir]
        self.run(command, timeout=timeout, check=check)


@contextmanager
def open_ssh_session(
    client: Any,
    *,
    instance_name: str,
    expected_ip: str,
    host_key: str | None = None,
    known_hosts_path: Path | None = None,
    expected_username: str | None = None,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
    server_alive_interval: int = DEFAULT_SERVER_ALIVE_INTERVAL,
    server_alive_count_max: int = DEFAULT_SERVER_ALIVE_COUNT_MAX,
    temp_parent: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> Iterator[SshSession]:
    """Verify SSH pin & Lightsail access details, write private temp files, and always clean up."""
    if (host_key is None) == (known_hosts_path is None):
        raise SshValidationError("Provide exactly one of host_key or known_hosts_path.")

    ip = _validate_ip(expected_ip)
    pinned_key = (
        validate_ed25519_host_key(host_key)
        if host_key is not None
        else read_known_hosts_pin(known_hosts_path, ip)  # type: ignore[arg-type]
    )

    details = fetch_ssh_access_details(
        client,
        instance_name=instance_name,
        expected_ip=ip,
        expected_username=expected_username,
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="groceries-ssh-", dir=str(temp_parent) if temp_parent else None))
    session: SshSession | None = None
    try:
        os.chmod(temp_dir, 0o700)
        key_path = temp_dir / "key"
        cert_path = temp_dir / "key-cert.pub"
        pinned_known_hosts = temp_dir / "known_hosts"
        _write_private_file(key_path, details.private_key)
        _write_private_file(cert_path, details.cert_key)
        _write_private_file(pinned_known_hosts, f"{ip} {pinned_key}")
        session = SshSession(
            details=details,
            host_key=pinned_key,
            temp_dir=temp_dir,
            key_path=key_path,
            cert_path=cert_path,
            known_hosts_path=pinned_known_hosts,
            connect_timeout=connect_timeout,
            server_alive_interval=server_alive_interval,
            server_alive_count_max=server_alive_count_max,
            runner=runner,
        )
    except BaseException:
        if temp_dir.exists():
            shutil.rmtree(temp_dir)
        raise

    try:
        yield session
    finally:
        session.close()
