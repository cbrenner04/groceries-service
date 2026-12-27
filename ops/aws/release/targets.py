from __future__ import annotations

import argparse
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ops.aws import cli
from ops.aws.lib import artifacts, firewall, github, lightsail, ssh

REHEARSAL = "disposable-rehearsal"
PRODUCTION = "production"


@dataclass(frozen=True)
class TargetConfig:
    name: str
    account_id: str
    rehearsal_run_id: str = ""
    force_failure: bool = False
    ip: str = ""
    host_key: str = ""

    @property
    def production(self) -> bool:
        return not self.rehearsal_run_id


@dataclass(frozen=True)
class DeployTarget:
    config: TargetConfig
    ip: str
    host_key: str
    rules: tuple[firewall.FirewallRule, ...]
    confirm_instance: Callable[[Mapping[str, Any]], None]
    expires_at: datetime | None = None

    @property
    def force_failure(self) -> bool:
        return not self.config.production and self.config.force_failure

    def require_unexpired(self, now: datetime) -> None:
        if self.expires_at is not None and now >= self.expires_at:
            raise cli.CliError("Rehearsal target has expired.")


def read_rehearsal_options(target: str) -> tuple[str, bool]:
    run_id = os.environ.get("REHEARSAL_RUN_ID", "")
    try:
        force_failure = github.parse_bool(os.environ.get("REHEARSAL_FORCE_FAILURE"))
        if target == PRODUCTION:
            if run_id or force_failure:
                raise cli.ValidationError("Rehearsal inputs cannot be set when targeting production.")
        elif target == REHEARSAL:
            lightsail.validate_github_run_attempt_id(run_id)
        else:
            raise cli.ValidationError("Invalid release deployment target.")
    except (github.GitHubOutputError, lightsail.LightsailError) as exc:
        raise cli.ValidationError(
            "Rehearsal requires a valid run-attempt ID and boolean forced failure setting."
        ) from exc
    return run_id, force_failure


def read_target_config(target: str) -> TargetConfig:
    run_id, force_failure = read_rehearsal_options(target)
    role_env, role_name = (
        ("AWS_PRODUCTION_ROLE_ARN", "groceries-production-deploy") if target == PRODUCTION
        else ("AWS_STAGING_ROLE_ARN", "groceries-staging-deploy")
    )
    role = re.fullmatch(rf"arn:aws:iam::([0-9]{{12}}):role/{role_name}", os.environ.get(role_env, ""))
    if role is None:
        raise cli.ValidationError(f"Set {role_env} to the {role_name} role.")
    account = role[1]
    if target == REHEARSAL:
        return TargetConfig(f"groceries-staging-{run_id}", account, run_id, force_failure)

    name = os.environ.get("AWS_PRODUCTION_INSTANCE_NAME", "")
    if not re.fullmatch(r"groceries-production(-[a-z0-9-]+)?", name):
        raise cli.ValidationError("Set AWS_PRODUCTION_INSTANCE_NAME to the production host name.")
    try:
        ip = firewall.validate_public_ipv4(os.environ.get("AWS_PRODUCTION_STATIC_IP", ""))
        pin = ssh.validate_ed25519_host_key(os.environ.get("AWS_PRODUCTION_SSH_HOST_KEY", ""))
    except (firewall.FirewallError, ssh.SshError) as exc:
        raise cli.ValidationError("Configure the production static IPv4 and pinned Ed25519 SSH host key.") from exc
    return TargetConfig(name, account, ip=ip, host_key=pin)


def resolve_target(
    client: Any,
    config: TargetConfig,
    repository: str,
    branch: str,
    runner_ipv4: str,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> DeployTarget:
    expiry = None
    if config.production:
        if config.force_failure:
            raise cli.ValidationError("Rehearsal fault injection is forbidden on production.")
        ip = firewall.validate_public_ipv4(config.ip)
        pin = ssh.validate_ed25519_host_key(config.host_key)
    else:
        number, attempt = lightsail.validate_github_run_attempt_id(config.rehearsal_run_id).split("-")
        github.require_successful_staging_attempt(repository, branch, number, attempt)
        connection = artifacts.read_connection(repository, config.rehearsal_run_id)
        ip = firewall.validate_public_ipv4(connection.get("ipv4"))
        pin = ssh.validate_ed25519_host_key(connection.get("ssh_host_key"))
        expiry = lightsail.parse_utc_timestamp(connection.get("expiry"))

    lookup = lightsail.get_instance(client, config.name)
    if lookup.instance is None:
        raise cli.CliError("Deployment target is missing.")
    instance = lookup.instance
    expected = lightsail.extract_instance_ownership(instance)

    def confirm(current: Mapping[str, Any]) -> None:
        live = lightsail.extract_instance_ownership(current)
        arn_prefix = f"arn:aws:lightsail:us-east-1:{config.account_id}:Instance/"
        if (
            live.name != config.name or live.public_ip != ip or live.state != "running"
            or not live.arn.startswith(arn_prefix) or live.arn != expected.arn
            or live.original_tags != expected.original_tags
        ):
            raise cli.CliError("Live deployment target does not match the expected account, address or identity.")
        if config.production:
            if (
                not live.is_static_ip or live.environment != PRODUCTION or live.blueprint_id != "ubuntu_24_04"
                or live.bundle_id != "micro_3_0"
                or "groceries-run-id" in live.tags or "groceries-expires-at" in live.tags
            ):
                raise cli.CliError("Live host does not match the production target requirements.")
        else:
            ownership = lightsail.extract_staging_ownership(
                current, expected_run_id=config.rehearsal_run_id, github_run_attempt=True, require_running=True,
            )
            if ownership.expires_at != expiry:
                raise cli.CliError("Rehearsal expiry does not match the retained connection record.")

    confirm(instance)
    rules = firewall.normalize_firewall_rules(instance)
    firewall.plan_add_temporary_ssh_access(rules, runner_ipv4, require_existing_ssh=config.production)
    verified = DeployTarget(config, ip, pin, rules, confirm, expiry)
    verified.require_unexpired(now())
    return verified


def handle_validate_target(args: argparse.Namespace) -> int:
    config = read_target_config(args.target)
    cli.write_github_outputs({"account_id": config.account_id})
    return cli.EXIT_OK
