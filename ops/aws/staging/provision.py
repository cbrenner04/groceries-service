from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from ops.aws import cli
from ops.aws.lib import firewall, github, lightsail, route53, ssh
from ops.aws.staging import host, proxy

_COMMIT_PATTERN = re.compile(r"\A[0-9a-f]{40}\Z")
_SHA256_PATTERN = re.compile(r"\A[0-9a-f]{64}\Z")
_RELEASE_FILES = ("release.tar.gz", "COMMIT", "release.tar.gz.sha256")
_BOOTSTRAP_FILES = (
    "bootstrap-host.sh",
    "install-release.sh",
    "prepare-staging-db.sh",
    "staging-mail.sh",
    "groceries.service",
)
_EXECUTABLE_HOST_SCRIPTS = (
    "bootstrap-host.sh",
    "install-release.sh",
    "prepare-staging-db.sh",
    "staging-mail.sh",
)


@dataclass(frozen=True)
class ProvisionConfig:
    run_id: str
    expires_at: str
    bundle: str
    interactive: bool
    local_ssh_ipv4: str
    hosted_zone_id: str
    host_key_bucket: str
    tls_bucket: str
    release_dir: Path
    release_commit: str
    release_sha256: str
    work_dir: Path | None = None
    output_file: Path | None = None
    ops_aws_dir: Path = host.AWS_DIR


@dataclass(frozen=True)
class ProvisionResult:
    host_ready: bool
    create_attempted: bool
    provision_error: str
    ip: str
    ssh_host_key: str
    local_ssh_configured: bool


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _create_owned_work_dir(parent_dir: Path | None) -> Path:
    if parent_dir is not None:
        parent_dir.mkdir(parents=True, exist_ok=True)
        owned = Path(tempfile.mkdtemp(prefix="groceries-staging-provision-", dir=str(parent_dir)))
    else:
        owned = Path(tempfile.mkdtemp(prefix="groceries-staging-provision-"))
    os.chmod(owned, 0o700)
    return owned


def default_resolve_runner_ipv4() -> str:
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=10) as response:
            raw = response.read(64).decode("utf-8", errors="strict").strip()
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
        raise RuntimeError("Could not resolve the runner public IPv4.") from exc
    return raw


def _check_unoccupied_hostname(route53_client: Any, hosted_zone_id: str) -> None:
    try:
        lookup = route53.read_exact_record(route53_client, hosted_zone_id)
    except route53.Route53Error as exc:
        raise RuntimeError("Could not read api-staging DNS before provisioning.") from exc

    if lookup.status == route53.RecordStatus.ABSENT:
        return
    if lookup.status == route53.RecordStatus.AMBIGUOUS or lookup.record is None:
        detail = lookup.reason or "Multiple or unsupported records exist."
        raise RuntimeError(
            f"api-staging DNS is ambiguous ({detail}). "
            "Clear the record or wait for scheduled cleanup before redeploying."
        )

    dns_ip = lookup.record.ipv4
    try:
        firewall.validate_public_ipv4(dns_ip)
    except firewall.FirewallValidationError as exc:
        raise RuntimeError(
            f"api-staging DNS points at {dns_ip}, which is not a public IPv4 address. "
            "Clear the record or wait for scheduled cleanup before redeploying."
        ) from exc

    raise RuntimeError(
        f"api-staging DNS already points at {dns_ip}. Use that host, wait for expiry cleanup, or remove the record "
        "before redeploying. A blind rerun cannot replace the shared hostname."
    )


def _bootstrap_and_prepare_db(
    lightsail_client: Any,
    session: ssh.SshSession,
    *,
    created: host.CreatedStagingHost,
    config: ProvisionConfig,
    now: Callable[[], datetime],
) -> None:
    db_name = host.database_name_for_run(config.run_id, github_run_attempt=True)
    remote_dir = session.make_remote_temp_dir("/tmp/groceries-bootstrap.XXXXXXXX", sudo=False)
    try:
        for filename in _RELEASE_FILES:
            session.upload_file(config.release_dir / filename, remote_dir, filename, sudo=False)
        for filename in _BOOTSTRAP_FILES:
            session.upload_file(config.ops_aws_dir / filename, remote_dir, filename, sudo=False)

        chmod_targets = [f"{remote_dir}/{name}" for name in _EXECUTABLE_HOST_SCRIPTS]
        session.run(["sudo", "-n", "chmod", "0755", *chmod_targets])
        session.run(["sudo", "-n", f"{remote_dir}/bootstrap-host.sh", db_name])
        session.run(
            [
                "sudo",
                "-n",
                f"{remote_dir}/install-release.sh",
                remote_dir,
                config.release_commit,
                config.release_sha256,
            ]
        )
        session.run(["sudo", "-n", f"{remote_dir}/staging-mail.sh"])

        try:
            fresh = lightsail.get_instance(lightsail_client, created.instance_name)
            if fresh.status != lightsail.InstanceLookupStatus.FOUND or fresh.instance is None:
                raise RuntimeError(f"Staging database preparation failed for run {config.run_id}.")
            lightsail.confirm_staging_identity(
                created.ownership,
                fresh.instance,
                require_running=True,
                require_unexpired=True,
                now=now(),
            )
            instance_json = lightsail.serialize_instance_json(fresh.instance)
        except lightsail.LightsailError as exc:
            raise RuntimeError(f"Staging database preparation failed for run {config.run_id}.") from exc

        try:
            session.run(
                ["sudo", "-n", f"{remote_dir}/prepare-staging-db.sh", config.run_id, config.release_commit],
                input_text=instance_json,
            )
        except ssh.SshError as exc:
            raise RuntimeError(f"Staging database preparation failed for run {config.run_id}.") from exc
    except ssh.SshError as exc:
        raise RuntimeError(f"Host bootstrap or release install failed for run {config.run_id}.") from exc
    finally:
        try:
            session.remove_remote_dir(remote_dir, sudo=True, check=False)
        except ssh.SshError:
            pass


def provision_staging(
    config: ProvisionConfig,
    *,
    lightsail_client: Any,
    route53_client: Any,
    s3_client: Any,
    resolve_runner_ipv4: Callable[[], str] = default_resolve_runner_ipv4,
    user_data_generator: Callable[[str, str, Path], str] | None = None,
    token_factory: Callable[[], str] = lambda: secrets.token_hex(16),
    ssh_runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    resolve_a: Callable[[str], Sequence[str]] | None = None,
    http_prober: Callable[..., proxy.HttpProbeResult] = proxy.default_http_probe,
    now: Callable[[], datetime] = _utc_now,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    mask_stream: TextIO | None = None,
) -> ProvisionResult:
    masked_secrets: list[str] = []
    operator_ip = config.local_ssh_ipv4.strip()
    if operator_ip:
        github.emit_mask(operator_ip, stream=mask_stream)
        masked_secrets.append(operator_ip)

    host_ready = False
    create_attempted = False
    create_output_written = False
    provision_error = ""
    ip = ""
    ssh_host_key = ""
    local_ssh_configured = False
    owned_work_dir: Path | None = None

    def mark_create_attempted() -> None:
        nonlocal create_attempted, create_output_written
        create_attempted = True
        github.write_outputs({"create_attempted": "true"}, config.output_file, secrets=masked_secrets)
        create_output_written = True

    def record_ip(allocated_ip: str) -> None:
        nonlocal ip
        ip = allocated_ip

    try:
        owned_work_dir = _create_owned_work_dir(config.work_dir)
        try:
            lightsail.validate_github_run_attempt_id(config.run_id)
            parsed_expiry = lightsail.parse_utc_timestamp(config.expires_at)
            if parsed_expiry <= now().astimezone(timezone.utc):
                raise ValueError("Expiry must be a future UTC timestamp.")
            if config.bundle not in host.ALLOWED_BUNDLES:
                raise ValueError(f"Unsupported staging bundle {config.bundle!r}.")
            route53.validate_hosted_zone_id(config.hosted_zone_id)
            host.validate_bucket_name(config.host_key_bucket, "AWS_STAGING_HOST_KEY_BUCKET")
            host.validate_bucket_name(config.tls_bucket, "AWS_STAGING_TLS_BUCKET")
            if not _COMMIT_PATTERN.match(config.release_commit):
                raise ValueError("Invalid release commit SHA.")
            if not _SHA256_PATTERN.match(config.release_sha256):
                raise ValueError("Invalid release SHA-256 digest.")
            for filename in _RELEASE_FILES:
                if not (config.release_dir / filename).is_file():
                    raise ValueError(f"Missing release artifact file: {filename}")
        except (ValueError, lightsail.LightsailError, route53.Route53Error, host.StagingHostError) as exc:
            raise RuntimeError(str(exc)) from exc

        if operator_ip:
            try:
                firewall.validate_public_ipv4(operator_ip)
            except firewall.FirewallValidationError as exc:
                raise RuntimeError("local_ssh_ipv4 must be a routable public IPv4 address.") from exc

        _check_unoccupied_hostname(route53_client, config.hosted_zone_id)

        runner_ip = resolve_runner_ipv4().strip()
        try:
            firewall.validate_public_ipv4(runner_ip)
        except firewall.FirewallValidationError as exc:
            raise RuntimeError("The runner public IPv4 is not a routable address.") from exc

        known_hosts_path = owned_work_dir / "known-hosts"
        try:
            created = host.create_staging_host(
                lightsail_client,
                s3_client,
                run_id=config.run_id,
                expiry=config.expires_at,
                runner_ipv4=runner_ip,
                bundle=config.bundle,
                host_key_bucket=config.host_key_bucket,
                known_hosts_path=known_hosts_path,
                before_create=mark_create_attempted,
                on_ip_allocated=record_ip,
                user_data_generator=user_data_generator,
                token_factory=token_factory,
                now=now,
                monotonic=monotonic,
                sleep=sleep,
            )
        except host.StagingHostError as exc:
            if getattr(exc, "ip", None):
                ip = str(getattr(exc, "ip"))
            raise RuntimeError(f"Host creation failed for run {config.run_id}: {exc}") from exc

        ip = created.ip
        ssh_host_key = created.host_key

        with ssh.open_ssh_session(
            lightsail_client,
            instance_name=created.instance_name,
            expected_ip=ip,
            host_key=ssh_host_key,
            temp_parent=owned_work_dir,
            runner=ssh_runner,
        ) as session:
            _bootstrap_and_prepare_db(lightsail_client, session, created=created, config=config, now=now)

        try:
            proxy.publish_staging_proxy(
                lightsail_client,
                route53_client,
                s3_client,
                run_id=config.run_id,
                ip=ip,
                host_key=ssh_host_key,
                hosted_zone_id=config.hosted_zone_id,
                tls_bucket=config.tls_bucket,
                ops_aws_dir=config.ops_aws_dir,
                resolve_a=resolve_a,
                prober=http_prober,
                ssh_runner=ssh_runner,
                now=now,
                sleep=sleep,
                temp_parent=owned_work_dir,
            )
        except proxy.ProxyError as exc:
            raise RuntimeError(f"HTTPS publication failed for run {config.run_id}.") from exc

        if config.interactive and operator_ip:
            try:
                fresh = lightsail.get_instance(lightsail_client, created.instance_name)
                if fresh.status != lightsail.InstanceLookupStatus.FOUND or fresh.instance is None:
                    raise firewall.FirewallOperationError("Staging host missing before operator SSH update.")
                lightsail.confirm_staging_identity(
                    created.ownership,
                    fresh.instance,
                    require_running=True,
                    require_unexpired=True,
                    now=now(),
                )
                current_rules = firewall.normalize_firewall_rules(fresh.instance)
                firewall.replace_ssh_access(
                    lightsail_client,
                    created.instance_name,
                    current_rules,
                    operator_ip,
                    sleep=sleep,
                    confirm_instance=lambda inst: lightsail.confirm_staging_identity(
                        created.ownership,
                        inst,
                        require_running=True,
                        require_unexpired=True,
                        now=now(),
                    ),
                )
            except (firewall.FirewallError, lightsail.LightsailError) as exc:
                raise RuntimeError(f"Opening port 22 to local_ssh_ipv4 failed for run {config.run_id}.") from exc
            local_ssh_configured = True

        host_ready = True
        provision_error = ""
    except Exception as exc:
        provision_error = github.sanitize_single_line(str(exc), secrets=masked_secrets)
    finally:
        cleanup_error = ""
        if owned_work_dir is not None and owned_work_dir.exists():
            try:
                shutil.rmtree(owned_work_dir)
            except OSError as exc:
                cleanup_error = github.sanitize_single_line(
                    f"Temporary work directory cleanup failed: {exc}",
                    secrets=masked_secrets,
                )
        if cleanup_error:
            host_ready = False
            provision_error = f"{provision_error}; {cleanup_error}" if provision_error else cleanup_error

        outputs: dict[str, str] = {
            "host_ready": "true" if host_ready else "false",
            "provision_error": provision_error,
            "ip": ip,
            "ssh_host_key": ssh_host_key,
            "local_ssh_configured": "true" if local_ssh_configured else "false",
        }
        if not create_output_written:
            outputs["create_attempted"] = "true" if create_attempted else "false"
        github.write_outputs(outputs, config.output_file, secrets=masked_secrets)

    return ProvisionResult(
        host_ready=host_ready,
        create_attempted=create_attempted,
        provision_error=provision_error,
        ip=ip,
        ssh_host_key=ssh_host_key,
        local_ssh_configured=local_ssh_configured,
    )


def handle_identity(args: argparse.Namespace) -> int:
    role_arn = args.role_arn if args.role_arn is not None else os.environ.get("AWS_STAGING_ROLE_ARN", "")
    hosted_zone_id = (
        args.hosted_zone_id if args.hosted_zone_id is not None else os.environ.get("AWS_STAGING_HOSTED_ZONE_ID", "")
    )
    output_file = cli.resolve_path(args.output_file, cwd=args.cwd) if args.output_file else None

    try:
        if args.mode == "finalize":
            settings = host.validate_staging_settings(
                role_arn=role_arn,
                hosted_zone_id=hosted_zone_id,
                require_buckets=False,
            )
            github.write_outputs({"account_id": settings.account_id}, output_file)
            return cli.EXIT_OK

        host_key_bucket = (
            args.host_key_bucket
            if args.host_key_bucket is not None
            else os.environ.get("AWS_STAGING_HOST_KEY_BUCKET", "")
        )
        tls_bucket = args.tls_bucket if args.tls_bucket is not None else os.environ.get("AWS_STAGING_TLS_BUCKET", "")
        run_id_num = args.github_run_id if args.github_run_id is not None else os.environ.get("GITHUB_RUN_ID", "")
        run_attempt = (
            args.github_run_attempt
            if args.github_run_attempt is not None
            else os.environ.get("GITHUB_RUN_ATTEMPT", "")
        )
        interactive_raw = args.interactive if args.interactive is not None else os.environ.get("INTERACTIVE", "true")
        interactive = github.parse_bool(interactive_raw, default=True)

        identity = host.compute_staging_identity(
            role_arn=role_arn,
            hosted_zone_id=hosted_zone_id,
            host_key_bucket=host_key_bucket,
            tls_bucket=tls_bucket,
            github_run_id=run_id_num,
            github_run_attempt=run_attempt,
            interactive=interactive,
        )
        github.write_outputs(
            {
                "account_id": identity.account_id,
                "run_id": identity.run_id,
                "expiry": identity.expiry,
            },
            output_file,
        )
        print(f"Recorded staging run {identity.run_id} expiring at {identity.expiry}")
        return cli.EXIT_OK
    except (host.StagingSettingsError, github.GitHubOutputError) as exc:
        github.emit_error(str(exc))
        raise cli.ValidationError(str(exc)) from exc


def handle_provision(args: argparse.Namespace) -> int:
    def opt(arg_val: str | None, env_name: str, default: str = "") -> str:
        return arg_val if arg_val is not None else os.environ.get(env_name, default)

    release_dir_raw = opt(args.release_dir, "RELEASE_DIR")
    if not release_dir_raw:
        runner_temp = os.environ.get("RUNNER_TEMP", "")
        release_dir_raw = str(Path(runner_temp) / "release") if runner_temp else ""

    work_dir_raw = opt(args.work_dir, "STAGING_WORK_DIR")
    if not work_dir_raw and os.environ.get("RUNNER_TEMP"):
        work_dir_raw = str(Path(os.environ["RUNNER_TEMP"]) / "staging-provision")

    try:
        interactive = github.parse_bool(opt(args.interactive, "INTERACTIVE", "true"), default=True)
    except github.GitHubOutputError as exc:
        raise cli.ValidationError(str(exc)) from exc

    config = ProvisionConfig(
        run_id=opt(args.run_id, "RUN_ID"),
        expires_at=opt(args.expires_at, "EXPIRES_AT"),
        bundle=opt(args.bundle, "BUNDLE", "micro_3_0"),
        interactive=interactive,
        local_ssh_ipv4=opt(args.local_ssh_ipv4, "LOCAL_SSH_IPV4"),
        hosted_zone_id=opt(args.hosted_zone_id, "AWS_STAGING_HOSTED_ZONE_ID"),
        host_key_bucket=opt(args.host_key_bucket, "AWS_STAGING_HOST_KEY_BUCKET"),
        tls_bucket=opt(args.tls_bucket, "AWS_STAGING_TLS_BUCKET"),
        release_dir=cli.resolve_path(release_dir_raw, cwd=args.cwd),
        release_commit=opt(args.release_commit, "RELEASE_COMMIT"),
        release_sha256=opt(args.release_sha256, "RELEASE_SHA256"),
        work_dir=cli.resolve_path(work_dir_raw, cwd=args.cwd) if work_dir_raw else None,
        output_file=cli.resolve_path(args.output_file, cwd=args.cwd) if args.output_file else None,
    )

    result = provision_staging(
        config,
        lightsail_client=lightsail.make_lightsail_client(),
        route53_client=route53.make_route53_client(),
        s3_client=host.make_s3_client(),
    )
    if not result.host_ready:
        raise cli.CliError(result.provision_error or f"Provisioning failed for run {config.run_id}.")
    return cli.EXIT_OK
