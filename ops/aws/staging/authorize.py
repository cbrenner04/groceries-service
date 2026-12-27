from __future__ import annotations

import argparse
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ops.aws import cli
from ops.aws.lib import firewall, github, lightsail, route53
from ops.aws.staging import host


@dataclass(frozen=True)
class ManagementRequest:
    action: str
    run_id: str
    settings: host.StagingSettings
    operator_ipv4: str = field(repr=False)


def read_management_request(
    action: str | None = None, run_id: str | None = None, operator_ipv4: str | None = None,
) -> ManagementRequest:
    if run_id is None:
        inputs = github.read_dispatch_inputs(os.environ.get("GITHUB_EVENT_PATH", ""))
        if action is not None and inputs.get("action") != action:
            raise github.GitHubOutputError("Dispatch action does not match the staging command.")
        action = inputs.get("action", "")
        run_id = inputs.get("run_id", "")
        operator_ipv4 = inputs.get("operator_ipv4", "")

    ip = operator_ipv4 or ""
    if action == "authorize":
        ip = firewall.validate_public_ipv4(ip)
        if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("GITHUB_EVENT_PATH"):
            github.emit_mask(ip)
    elif action != "stop":
        raise github.GitHubOutputError("Select authorize or stop.")
    elif ip:
        raise github.GitHubOutputError("Clear the operator IPv4 when stopping staging.")

    validated_run = lightsail.validate_github_run_attempt_id(run_id)
    settings = host.validate_staging_settings(
        role_arn=os.environ.get("AWS_STAGING_ROLE_ARN", ""),
        hosted_zone_id=os.environ.get("AWS_STAGING_HOSTED_ZONE_ID", ""),
        require_buckets=False,
    )
    if action == "authorize":
        run, attempt = validated_run.split("-")
        github.require_successful_staging_attempt(
            os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("DEFAULT_BRANCH", ""), run, attempt,
        )
    return ManagementRequest(action, validated_run, settings, ip)


def handle_validate_request(_args: argparse.Namespace) -> int:
    try:
        request = read_management_request()
        github.write_outputs({"run_id": request.run_id, "account_id": request.settings.account_id})
    except (github.GitHubOutputError, firewall.FirewallError, lightsail.LightsailError, host.StagingHostError) as exc:
        raise cli.ValidationError(str(exc)) from exc
    return cli.EXIT_OK


def authorize_run(
    lightsail_client: Any,
    route53_client: Any,
    run_id: str,
    zone_id: str,
    operator_ipv4: str,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    operator_ip = firewall.validate_public_ipv4(operator_ipv4)
    instance_name = host.instance_name_for_run(run_id, github_run_attempt=True)
    lookup = lightsail.get_instance(lightsail_client, instance_name)
    if lookup.instance is None:
        raise lightsail.LightsailOwnershipError("No active staging host exists for this run.")
    expected = lightsail.extract_staging_ownership(
        lookup.instance, expected_run_id=run_id, require_running=True, require_unexpired=True, now=now(),
    )
    host_ip = firewall.validate_public_ipv4(expected.public_ip or "")

    def confirm_dns() -> None:
        dns = route53.read_exact_record(route53_client, zone_id)
        if dns.status != route53.RecordStatus.EXACT or dns.record is None or dns.record.ipv4 != host_ip:
            raise route53.Route53ConflictError("Could not confirm that staging DNS points only to this run.")

    def confirm_identity(instance: Mapping[str, Any]) -> None:
        lightsail.confirm_staging_identity(expected, instance, require_running=True, require_unexpired=True, now=now())

    original = firewall.normalize_firewall_rules(lookup.instance)
    desired = firewall.plan_replace_ssh_access(original, operator_ip)
    confirm_dns()
    current = lightsail.get_instance(lightsail_client, instance_name)
    if current.instance is None:
        raise lightsail.LightsailOwnershipError("Staging host disappeared before authorization.")
    confirm_identity(current.instance)
    if firewall.normalize_firewall_rules(current.instance) != original:
        raise firewall.FirewallOperationError("The staging firewall changed. Retry authorization.")
    if original == desired:
        return False

    def confirm_ingress(instance: Mapping[str, Any]) -> None:
        confirm_identity(instance)
        confirm_dns()

    firewall.apply_firewall_rules(
        lightsail_client, instance_name, desired, confirm_instance=confirm_ingress, sleep=sleep,
    )
    return True


def handle_authorize(args: argparse.Namespace) -> int:
    if (args.run_id is None) != (args.operator_ipv4 is None):
        raise cli.ValidationError("Authorize requires both RUN_ID and IPV4 when supplied as arguments.")
    try:
        request = read_management_request("authorize", args.run_id, args.operator_ipv4)
    except (github.GitHubOutputError, firewall.FirewallError, lightsail.LightsailError, host.StagingHostError) as exc:
        raise cli.ValidationError(str(exc)) from exc

    try:
        changed = authorize_run(
            lightsail.make_lightsail_client(), route53.make_route53_client(),
            request.run_id, request.settings.hosted_zone_id, request.operator_ipv4,
        )
    except (firewall.FirewallError, lightsail.LightsailError, route53.Route53Error) as exc:
        raise cli.CliError(str(exc), secrets=(request.operator_ipv4,)) from exc
    if changed:
        print(f"Verified SSH access for staging run {request.run_id}.")
    else:
        print(f"SSH access for staging run {request.run_id} is already authorized.")
    return cli.EXIT_OK
