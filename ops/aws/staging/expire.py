from __future__ import annotations

import argparse
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ops.aws import cli
from ops.aws.lib import firewall, github, lightsail, route53
from ops.aws.staging import host

CLEANUP_ROLE = re.compile(r"arn:aws:iam::([0-9]{12}):role/groceries-staging-cleanup")


@dataclass(frozen=True)
class ExpiryResult:
    cleaned: tuple[str, ...]
    failed: tuple[str, ...]


def expire_runs(
    lightsail_client: Any,
    route53_client: Any,
    zone_id: str,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
) -> ExpiryResult:
    cleaned: list[str] = []
    failed: list[str] = []
    for instance in lightsail.list_instances(lightsail_client):
        try:
            tags, _ = lightsail.parse_unique_tags(instance.get("tags"))
            if tags.get(lightsail.TAG_ENVIRONMENT) != lightsail.STAGING_ENVIRONMENT_TAG:
                continue
            run_id = lightsail.validate_general_run_id(tags.get(lightsail.TAG_RUN_ID, ""))
            if instance.get("name") != host.instance_name_for_run(run_id):
                continue
            deadline = lightsail.parse_utc_timestamp(tags.get(lightsail.TAG_EXPIRES_AT, ""))
        except lightsail.LightsailOwnershipError:
            continue
        if deadline > now():
            continue

        try:
            candidate = lightsail.extract_staging_ownership(instance, expected_run_id=run_id)

            def revalidate() -> None:
                host.revalidate_staging_host(lightsail_client, candidate)
                if not candidate.is_expired(now()):
                    raise lightsail.LightsailOwnershipError("Staging candidate is no longer expired.")

            if candidate.public_ip:
                ip = firewall.validate_public_ipv4(candidate.public_ip)
                route53.delete_owned_a_record(route53_client, zone_id, ip, revalidate=revalidate)
            host.delete_staging_host(
                lightsail_client, candidate.run_id, github_run_attempt=False, expected=candidate, sleep=sleep,
            )
        except (host.HostDeletionError, lightsail.LightsailError, firewall.FirewallError, route53.Route53Error):
            failed.append(run_id)
        else:
            cleaned.append(run_id)
    return ExpiryResult(tuple(cleaned), tuple(failed))


def _cleanup_zone() -> str:
    try:
        return route53.validate_hosted_zone_id(os.environ.get("AWS_STAGING_HOSTED_ZONE_ID", ""))
    except route53.Route53Error as exc:
        raise cli.ValidationError("Set AWS_STAGING_HOSTED_ZONE_ID to the hosted zone authorized for cleanup.") from exc


def handle_validate_cleanup(_args: argparse.Namespace) -> int:
    role = CLEANUP_ROLE.fullmatch(os.environ.get("AWS_STAGING_ROLE_ARN", ""))
    if role is None:
        raise cli.ValidationError("Set AWS_STAGING_ROLE_ARN to the staging cleanup role.")
    _cleanup_zone()
    github.write_outputs({"account_id": role.group(1)})
    return cli.EXIT_OK


def handle_expire(_args: argparse.Namespace) -> int:
    zone_id = _cleanup_zone()
    try:
        result = expire_runs(lightsail.make_lightsail_client(), route53.make_route53_client(), zone_id)
    except lightsail.LightsailError as exc:
        raise cli.CliError(f"Could not list staging hosts. The next scheduled pass will retry. {exc}") from exc

    for run_id in result.cleaned:
        print(f"Cleaned up expired staging run {run_id}.")
    for run_id in result.failed:
        github.emit_error(f"Cleanup failed for staging run {run_id}. The next scheduled pass will retry.")
    return cli.EXIT_ERROR if result.failed else cli.EXIT_OK
