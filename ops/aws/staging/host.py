from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from ops.aws import cli
from ops.aws.lib import firewall, lightsail, route53, ssh

AWS_DIR = Path(__file__).resolve().parents[1]
STAGING_HOST_KEY_SCRIPT = AWS_DIR / "staging-host-key.py"

STAGING_ROLE_ARN_PATTERN = re.compile(r"\Aarn:aws:iam::([0-9]{12}):role/groceries-staging-deploy\Z")
BUCKET_NAME_PATTERN = re.compile(r"\A[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]\Z")
ALLOWED_BUNDLES = frozenset({"micro_3_0", "nano_3_0"})

STAGING_AVAILABILITY_ZONE = "us-east-1a"
STAGING_BLUEPRINT_ID = "ubuntu_24_04"
STAGING_API_URL = "https://api-staging.groceries-app.com"
STAGING_FRONTEND_URL = "https://staging.groceries-app.com"

ENROLLMENT_PREFIX = "ssh-host-keys"
HOST_KEY_MAX_SIZE = 512
STALE_ENROLLMENT_SKEW = timedelta(minutes=5)


class StagingHostError(Exception):
    """Base error for staging host settings, creation, enrollment and deletion."""


class StagingSettingsError(StagingHostError):
    """Invalid staging environment role, account, zone or bucket configuration."""


class HostCreationError(StagingHostError):
    """Failure creating or starting a disposable staging Lightsail instance."""

    def __init__(self, message: str, *, ip: str | None = None) -> None:
        super().__init__(message)
        self.ip = ip


class HostEnrollmentError(StagingHostError):
    """Failure enrolling or confirming a disposable host Ed25519 SSH key."""

    def __init__(self, message: str, *, ip: str | None = None) -> None:
        super().__init__(message)
        self.ip = ip


class HostDeletionError(StagingHostError):
    """Failure confirming ownership or deleting a disposable staging host."""


class HostDeleteOutcome(Enum):
    DELETED = "deleted"
    ALREADY_ABSENT = "already_absent"


@dataclass(frozen=True)
class StagingSettings:
    role_arn: str
    account_id: str
    hosted_zone_id: str
    host_key_bucket: str | None = None
    tls_bucket: str | None = None


@dataclass(frozen=True)
class StagingIdentity:
    run_id: str
    expiry: str
    account_id: str


@dataclass(frozen=True)
class CreatedStagingHost:
    run_id: str
    instance_name: str
    instance_id: str
    ip: str
    private_ip: str | None
    expiry: str
    host_key: str
    ownership: lightsail.StagingOwnership


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def make_s3_client(
    *,
    region_name: str = lightsail.DEFAULT_REGION,
    connect_timeout: int = 5,
    read_timeout: int = 10,
    max_attempts: int = 3,
    session: boto3.session.Session | None = None,
) -> Any:
    config = Config(
        region_name=region_name,
        signature_version="s3v4",
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        retries={"total_max_attempts": max_attempts, "mode": "standard"},
    )
    active_session = session if session is not None else boto3.session.Session()
    return active_session.client("s3", region_name=region_name, config=config)


def instance_name_for_run(run_id: str, *, github_run_attempt: bool = False) -> str:
    validated = lightsail.validate_run_id(run_id, github_run_attempt=github_run_attempt)
    return f"{lightsail.STAGING_INSTANCE_PREFIX}{validated}"


def database_name_for_run(run_id: str, *, github_run_attempt: bool = False) -> str:
    validated = lightsail.validate_run_id(run_id, github_run_attempt=github_run_attempt)
    return f"groceries_staging_{validated.replace('-', '_')}"


def validate_bucket_name(bucket: str | None, label: str = "S3 bucket") -> str:
    if not isinstance(bucket, str) or not BUCKET_NAME_PATTERN.match(bucket):
        raise StagingSettingsError(f"Set {label} to a valid S3 bucket name.")
    return bucket


def validate_staging_settings(
    *,
    role_arn: str,
    hosted_zone_id: str,
    host_key_bucket: str | None = None,
    tls_bucket: str | None = None,
    require_buckets: bool = True,
) -> StagingSettings:
    if not isinstance(role_arn, str):
        raise StagingSettingsError("Set AWS_STAGING_ROLE_ARN to the staging deployment role.")
    match = STAGING_ROLE_ARN_PATTERN.match(role_arn)
    if not match:
        raise StagingSettingsError("Set AWS_STAGING_ROLE_ARN to the staging deployment role.")
    account_id = match.group(1)

    try:
        validated_zone = route53.validate_hosted_zone_id(hosted_zone_id)
    except route53.Route53Error as exc:
        raise StagingSettingsError("Set AWS_STAGING_HOSTED_ZONE_ID on the staging environment.") from exc

    validated_key_bucket: str | None = None
    validated_tls_bucket: str | None = None
    if require_buckets:
        validated_key_bucket = validate_bucket_name(host_key_bucket, "AWS_STAGING_HOST_KEY_BUCKET")
        validated_tls_bucket = validate_bucket_name(tls_bucket, "AWS_STAGING_TLS_BUCKET")

    return StagingSettings(
        role_arn=role_arn,
        account_id=account_id,
        hosted_zone_id=validated_zone,
        host_key_bucket=validated_key_bucket,
        tls_bucket=validated_tls_bucket,
    )


def compute_staging_identity(
    *,
    role_arn: str,
    hosted_zone_id: str,
    github_run_id: str,
    github_run_attempt: str,
    interactive: bool,
    host_key_bucket: str | None = None,
    tls_bucket: str | None = None,
    now: Callable[[], datetime] = _utc_now,
) -> StagingIdentity:
    settings = validate_staging_settings(
        role_arn=role_arn,
        hosted_zone_id=hosted_zone_id,
        host_key_bucket=host_key_bucket,
        tls_bucket=tls_bucket,
        require_buckets=True,
    )
    run_id = f"{github_run_id}-{github_run_attempt}"
    try:
        lightsail.validate_github_run_attempt_id(run_id)
    except lightsail.LightsailOwnershipError as exc:
        raise StagingSettingsError("Invalid GitHub run ID or attempt for staging run identity.") from exc

    current = now().astimezone(timezone.utc)
    hours = 24 if interactive else 3
    expiry = (current + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return StagingIdentity(run_id=run_id, expiry=expiry, account_id=settings.account_id)


def generate_enrollment_user_data(
    bucket: str,
    object_key: str,
    output_path: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    script_path: Path = STAGING_HOST_KEY_SCRIPT,
) -> str:
    if not script_path.is_file():
        raise HostCreationError("Missing staging-host-key.py enrollment helper.")
    cmd = [sys.executable, str(script_path), bucket, object_key, str(output_path)]
    try:
        result = runner(cmd, shell=False, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise HostCreationError(f"Could not run staging-host-key.py: {exc}") from exc
    if result.returncode != 0:
        raise HostCreationError("staging-host-key.py failed to generate launch user-data.")
    if not output_path.is_file():
        raise HostCreationError("staging-host-key.py did not write launch user-data.")
    return output_path.read_text(encoding="utf-8")


def _parse_enrolled_public_key(payload: bytes) -> str:
    if not payload or len(payload) > HOST_KEY_MAX_SIZE:
        raise HostEnrollmentError("Enrolled SSH host key payload is empty or exceeds size limit.")
    try:
        decoded = payload.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise HostEnrollmentError("Enrolled SSH host key is not valid UTF-8.") from exc

    stripped = decoded.rstrip("\r\n")
    if "\n" in stripped or "\r" in stripped or "\x00" in stripped:
        raise HostEnrollmentError("Enrolled SSH host key must be a single line.")

    parts = stripped.split()
    if len(parts) < 2 or len(parts) > 3:
        raise HostEnrollmentError("Enrolled SSH host key has an unexpected token count.")
    candidate = f"{parts[0]} {parts[1]}"
    try:
        return ssh.validate_ed25519_host_key(candidate)
    except ssh.SshValidationError as exc:
        raise HostEnrollmentError("Enrolled SSH host key failed strict Ed25519 validation.") from exc


def _write_known_hosts_exclusive(known_hosts_path: Path, ip: str, host_key: str) -> None:
    try:
        fd = os.open(known_hosts_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        raise HostEnrollmentError("Could not create private known_hosts pin file.") from exc
    try:
        os.chmod(fd, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        handle.write(f"{ip} {host_key}\n")


def enroll_host_key(
    s3_client: Any,
    lightsail_client: Any,
    *,
    run_id: str,
    instance_name: str,
    expected_ownership: lightsail.StagingOwnership,
    bucket: str,
    object_key: str,
    known_hosts_path: Path,
    created_at: datetime,
    timeout_seconds: float = 300.0,
    poll_interval: float = 3.0,
    now: Callable[[], datetime] = _utc_now,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    ip = expected_ownership.public_ip
    if not ip:
        raise HostEnrollmentError("Cannot enroll SSH host key without an allocated public IPv4.")

    deadline = monotonic() + timeout_seconds
    created_utc = created_at.astimezone(timezone.utc)

    while True:
        try:
            listing = s3_client.list_objects_v2(Bucket=bucket, Prefix=object_key, MaxKeys=1)
        except (ClientError, BotoCoreError) as exc:
            raise HostEnrollmentError(f"Failed listing SSH enrollment object for run {run_id}.", ip=ip) from exc

        if not isinstance(listing, Mapping):
            raise HostEnrollmentError(f"Malformed SSH enrollment listing for run {run_id}.", ip=ip)

        contents = listing.get("Contents") or []
        key_count = listing.get("KeyCount", len(contents))
        is_truncated = listing.get("IsTruncated", False)

        if contents:
            if len(contents) != 1 or is_truncated or key_count != 1:
                raise HostEnrollmentError(f"Unexpected SSH enrollment objects for run {run_id}.", ip=ip)
            entry = contents[0]
            if not isinstance(entry, Mapping) or entry.get("Key") != object_key:
                raise HostEnrollmentError(f"Unexpected SSH enrollment object key for run {run_id}.", ip=ip)
            size = entry.get("Size")
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0 or size > HOST_KEY_MAX_SIZE:
                raise HostEnrollmentError(f"Invalid SSH enrollment object size for run {run_id}.", ip=ip)
            last_modified = entry.get("LastModified")
            if isinstance(last_modified, datetime):
                lm_utc = (
                    last_modified.replace(tzinfo=timezone.utc)
                    if last_modified.tzinfo is None
                    else last_modified.astimezone(timezone.utc)
                )
                if lm_utc < created_utc - STALE_ENROLLMENT_SKEW:
                    raise HostEnrollmentError(f"Stale SSH enrollment object for run {run_id}.", ip=ip)

            try:
                obj = s3_client.get_object(Bucket=bucket, Key=object_key)
                body = obj["Body"].read(HOST_KEY_MAX_SIZE + 1)
            except (ClientError, BotoCoreError, KeyError, AttributeError, OSError) as exc:
                raise HostEnrollmentError(f"Could not read SSH enrollment object for run {run_id}.", ip=ip) from exc

            try:
                host_key = _parse_enrolled_public_key(body)
            except HostEnrollmentError as exc:
                raise HostEnrollmentError(str(exc), ip=ip) from exc

            try:
                current = lightsail.get_instance(lightsail_client, instance_name)
                if current.status != lightsail.InstanceLookupStatus.FOUND or current.instance is None:
                    raise HostEnrollmentError(f"Staging host {instance_name} disappeared during enrollment.", ip=ip)
                lightsail.confirm_staging_identity(
                    expected_ownership,
                    current.instance,
                    require_running=True,
                    require_unexpired=True,
                    now=now(),
                )
            except lightsail.LightsailError as exc:
                raise HostEnrollmentError(
                    f"Host identity or expiry changed during SSH enrollment for run {run_id}.",
                    ip=ip,
                ) from exc

            _write_known_hosts_exclusive(known_hosts_path, ip, host_key)
            return host_key

        if key_count != 0 or is_truncated:
            raise HostEnrollmentError(f"Unexpected SSH enrollment listing state for run {run_id}.", ip=ip)

        if monotonic() >= deadline:
            break
        sleep(poll_interval)

    raise HostEnrollmentError(f"Timed out waiting for SSH host-key enrollment for run {run_id}.", ip=ip)


def create_staging_host(
    lightsail_client: Any,
    s3_client: Any,
    *,
    run_id: str,
    expiry: str,
    runner_ipv4: str,
    bundle: str,
    host_key_bucket: str,
    known_hosts_path: Path,
    before_create: Callable[[], None] | None = None,
    on_ip_allocated: Callable[[str], None] | None = None,
    user_data_generator: Callable[[str, str, Path], str] | None = None,
    token_factory: Callable[[], str] = lambda: secrets.token_hex(16),
    now: Callable[[], datetime] = _utc_now,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    running_max_attempts: int = 60,
    enrollment_timeout: float = 300.0,
    poll_interval: float = 3.0,
) -> CreatedStagingHost:
    try:
        validated_run_id = lightsail.validate_run_id(run_id, github_run_attempt=False)
        parsed_expiry = lightsail.parse_utc_timestamp(expiry)
    except lightsail.LightsailOwnershipError as exc:
        raise HostCreationError(str(exc)) from exc

    created_at = now().astimezone(timezone.utc)
    if parsed_expiry <= created_at:
        raise HostCreationError("Expiry must be a future UTC timestamp.")

    if bundle not in ALLOWED_BUNDLES:
        raise HostCreationError(f"Unsupported staging bundle {bundle!r}.")

    try:
        runner_cidr = firewall.public_ipv4_cidr(runner_ipv4)
    except firewall.FirewallValidationError as exc:
        raise HostCreationError("Runner SSH ingress requires a routable public IPv4 address.") from exc

    validated_bucket = validate_bucket_name(host_key_bucket, "AWS_STAGING_HOST_KEY_BUCKET")

    if (
        known_hosts_path.exists()
        or known_hosts_path.is_symlink()
        or not known_hosts_path.parent.is_dir()
    ):
        raise HostCreationError("known_hosts path must be an unused path in an existing directory.")

    instance_name = instance_name_for_run(validated_run_id)
    object_key = f"{ENROLLMENT_PREFIX}/{validated_run_id}/{token_factory()}"
    generator = user_data_generator if user_data_generator is not None else generate_enrollment_user_data

    with tempfile.TemporaryDirectory(prefix="groceries-enroll-") as enroll_dir:
        os.chmod(enroll_dir, 0o700)
        user_data = generator(validated_bucket, object_key, Path(enroll_dir) / "launch.sh")

    if before_create is not None:
        before_create()

    tags = [
        {"key": lightsail.TAG_ENVIRONMENT, "value": lightsail.STAGING_ENVIRONMENT_TAG},
        {"key": lightsail.TAG_RUN_ID, "value": validated_run_id},
        {"key": lightsail.TAG_EXPIRES_AT, "value": expiry},
    ]
    try:
        create_response = lightsail_client.create_instances(
            instanceNames=[instance_name],
            availabilityZone=STAGING_AVAILABILITY_ZONE,
            blueprintId=STAGING_BLUEPRINT_ID,
            bundleId=bundle,
            ipAddressType="ipv4",
            tags=tags,
            userData=user_data,
        )
    except (ClientError, BotoCoreError) as exc:
        raise HostCreationError(f"Create request failed for run {validated_run_id}.") from exc

    try:
        lightsail.wait_for_operations(
            lightsail_client,
            create_response,
            poll_interval=poll_interval,
            sleep=sleep,
        )
    except lightsail.LightsailError as exc:
        raise HostCreationError(f"Create operation did not succeed for run {validated_run_id}.") from exc

    ownership: lightsail.StagingOwnership | None = None
    for attempt in range(running_max_attempts):
        try:
            lookup = lightsail.get_instance(lightsail_client, instance_name)
        except lightsail.LightsailError as exc:
            raise HostCreationError(f"Failed to look up run {validated_run_id}.") from exc

        if lookup.status == lightsail.InstanceLookupStatus.FOUND and lookup.instance is not None:
            candidate_state = (lookup.instance.get("state") or {}).get("name")
            candidate_ip = lookup.instance.get("publicIpAddress")
            if candidate_state == "running" and isinstance(candidate_ip, str) and candidate_ip:
                try:
                    firewall.validate_public_ipv4(candidate_ip)
                    ownership = lightsail.extract_staging_ownership(
                        lookup.instance,
                        expected_run_id=validated_run_id,
                        require_running=True,
                        require_unexpired=True,
                        now=now(),
                    )
                    break
                except (firewall.FirewallValidationError, lightsail.LightsailOwnershipError) as exc:
                    raise HostCreationError(
                        f"Created host failed ownership checks for run {validated_run_id}."
                    ) from exc

        if attempt + 1 < running_max_attempts:
            sleep(poll_interval)

    if ownership is None or not ownership.public_ip:
        raise HostCreationError(f"Timed out waiting for run {validated_run_id} to start.")

    ip = ownership.public_ip
    if on_ip_allocated is not None:
        on_ip_allocated(ip)

    desired_rules = (
        firewall.FirewallRule(from_port=22, to_port=22, protocol="tcp", cidrs=(runner_cidr,)),
        firewall.FirewallRule(from_port=80, to_port=80, protocol="tcp", cidrs=(firewall.PUBLIC_IPV4_ANY_CIDR,)),
        firewall.FirewallRule(from_port=443, to_port=443, protocol="tcp", cidrs=(firewall.PUBLIC_IPV4_ANY_CIDR,)),
    )
    try:
        firewall.apply_firewall_rules(
            lightsail_client,
            instance_name,
            desired_rules,
            operation_poll_interval=poll_interval,
            verify_poll_interval=poll_interval,
            sleep=sleep,
        )
    except firewall.FirewallError as exc:
        raise HostCreationError(f"Firewall update failed for run {validated_run_id}.", ip=ip) from exc

    host_key = enroll_host_key(
        s3_client,
        lightsail_client,
        run_id=validated_run_id,
        instance_name=instance_name,
        expected_ownership=ownership,
        bucket=validated_bucket,
        object_key=object_key,
        known_hosts_path=known_hosts_path,
        created_at=created_at,
        timeout_seconds=enrollment_timeout,
        poll_interval=poll_interval,
        now=now,
        monotonic=monotonic,
        sleep=sleep,
    )

    instance_id = ownership.arn.rsplit("/", 1)[-1]
    return CreatedStagingHost(
        run_id=validated_run_id,
        instance_name=instance_name,
        instance_id=instance_id,
        ip=ip,
        private_ip=ownership.private_ip,
        expiry=expiry,
        host_key=host_key,
        ownership=ownership,
    )


def revalidate_staging_host(
    lightsail_client: Any, expected: lightsail.StagingOwnership,
) -> None:
    current = lightsail.get_instance(lightsail_client, expected.name)
    if current.instance is None:
        raise lightsail.LightsailOwnershipError(f"Staging host {expected.name} disappeared before the operation.")
    lightsail.confirm_staging_identity(expected, current.instance)


def delete_staging_host(
    lightsail_client: Any,
    run_id: str,
    *,
    github_run_attempt: bool = True,
    expected: lightsail.StagingOwnership | None = None,
    expected_ip: str | None = None,
    max_attempts: int = 60,
    poll_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
) -> HostDeleteOutcome:
    try:
        instance_name = instance_name_for_run(run_id, github_run_attempt=github_run_attempt)
        lookup = lightsail.get_instance(lightsail_client, instance_name)
    except lightsail.LightsailError as exc:
        raise HostDeletionError(f"Could not look up Lightsail host for run {run_id}: {exc}") from exc

    if lookup.status == lightsail.InstanceLookupStatus.MISSING or lookup.instance is None:
        return HostDeleteOutcome.ALREADY_ABSENT

    try:
        if expected is None:
            current = lightsail.extract_staging_ownership(
                lookup.instance, expected_run_id=run_id, github_run_attempt=github_run_attempt,
            )
        else:
            if expected.name != instance_name:
                raise lightsail.LightsailOwnershipError("Deletion target does not match the expected host name.")
            current = lightsail.confirm_staging_identity(expected, lookup.instance)
        if expected_ip is not None and current.public_ip != expected_ip:
            raise lightsail.LightsailOwnershipError("Host public IPv4 no longer matches the expected address.")
    except lightsail.LightsailOwnershipError as exc:
        raise HostDeletionError(
            f"Refusing to delete {instance_name}: {exc}"
        ) from exc

    try:
        response = lightsail_client.delete_instance(instanceName=instance_name)
    except ClientError as exc:
        if str(exc.response.get("Error", {}).get("Code", "")) == "NotFoundException":
            return HostDeleteOutcome.ALREADY_ABSENT
        raise HostDeletionError(f"Lightsail delete_instance failed for run {run_id}.") from exc
    except BotoCoreError as exc:
        raise HostDeletionError(f"Lightsail delete_instance transport failure for run {run_id}.") from exc

    try:
        lightsail.wait_for_operations(
            lightsail_client,
            response,
            max_attempts=max_attempts,
            poll_interval=poll_interval,
            sleep=sleep,
        )
    except lightsail.LightsailError as exc:
        raise HostDeletionError(f"Lightsail deletion operation failed for run {run_id}.") from exc

    for attempt in range(max_attempts):
        try:
            check = lightsail.get_instance(lightsail_client, instance_name)
        except lightsail.LightsailError as exc:
            raise HostDeletionError(f"Failed to verify deletion of run {run_id}.") from exc
        if check.status == lightsail.InstanceLookupStatus.MISSING:
            return HostDeleteOutcome.DELETED
        if attempt + 1 < max_attempts:
            sleep(poll_interval)

    raise HostDeletionError(f"Timed out waiting for deletion of run {run_id}.")


def handle_host_create(args: argparse.Namespace) -> int:
    try:
        run_id = lightsail.validate_general_run_id(args.run_id)
    except lightsail.LightsailOwnershipError as exc:
        raise cli.ValidationError(str(exc)) from exc

    ip, separator, prefix = args.ssh_ipv4_cidr.partition("/")
    if not separator or prefix != "32":
        raise cli.CliError("SSH ingress requires a single IPv4 /32.")
    bucket = os.environ.get("AWS_STAGING_HOST_KEY_BUCKET", "")
    pin = os.environ.get("STAGING_KNOWN_HOSTS_FILE", "")
    if not pin:
        raise cli.CliError("Set STAGING_KNOWN_HOSTS_FILE to an unused path.")
    known_hosts_path = args.cwd / pin

    def announce_creation() -> None:
        print(f"Provisioning Lightsail run {run_id}, expiring at {args.expires_at}", file=sys.stderr)

    try:
        result = create_staging_host(
            lightsail.make_lightsail_client(), make_s3_client(), run_id=run_id, expiry=args.expires_at,
            runner_ipv4=ip, bundle=args.bundle, host_key_bucket=bucket, known_hosts_path=known_hosts_path,
            before_create=announce_creation,
        )
    except (StagingHostError, OSError) as exc:
        raise cli.CliError(str(exc), secrets=(ip,)) from exc
    print(json.dumps({"instance_id": result.instance_id, "ip": result.ip, "expiry": result.expiry, "run_id": run_id}))
    return cli.EXIT_OK


def handle_host_delete(args: argparse.Namespace) -> int:
    try:
        run_id = lightsail.validate_general_run_id(args.run_id)
    except lightsail.LightsailOwnershipError as exc:
        raise cli.ValidationError(str(exc)) from exc
    try:
        delete_staging_host(lightsail.make_lightsail_client(), run_id, github_run_attempt=False)
    except HostDeletionError as exc:
        raise cli.CliError(str(exc)) from exc
    return cli.EXIT_OK
