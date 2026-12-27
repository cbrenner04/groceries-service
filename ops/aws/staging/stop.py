from __future__ import annotations

import argparse
import os
import time
from collections.abc import Callable
from typing import Any

from ops.aws import cli
from ops.aws.lib import firewall, github, lightsail, route53
from ops.aws.staging import authorize, host


def stop_run(
    lightsail_client: Any,
    route53_client: Any,
    run_id: str,
    zone_id: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> host.HostDeleteOutcome:
    instance_name = host.instance_name_for_run(run_id, github_run_attempt=True)
    lookup = lightsail.get_instance(lightsail_client, instance_name)
    if lookup.instance is None:
        return host.HostDeleteOutcome.ALREADY_ABSENT

    expected = lightsail.extract_staging_ownership(lookup.instance, expected_run_id=run_id, github_run_attempt=True)
    ip = firewall.validate_public_ipv4(expected.public_ip or "")
    result = route53.delete_owned_a_record(
        route53_client, zone_id, ip, revalidate=lambda: host.revalidate_staging_host(lightsail_client, expected),
    )
    if result.outcome == route53.DeleteOutcome.OWNED_BY_OTHER or (
        result.outcome == route53.DeleteOutcome.DELETED
        and route53.read_exact_record(route53_client, zone_id).status != route53.RecordStatus.ABSENT
    ):
        raise route53.Route53ConflictError("Staging DNS is still present. Refusing to delete the host. Retry stop.")

    return host.delete_staging_host(lightsail_client, run_id, expected=expected, sleep=sleep)


def handle_stop(args: argparse.Namespace) -> int:
    try:
        if args.run_id is None:
            request = authorize.read_management_request("stop")
            run_id, zone_id = request.run_id, request.settings.hosted_zone_id
        else:
            run_id = lightsail.validate_github_run_attempt_id(args.run_id)
            zone_id = route53.validate_hosted_zone_id(os.environ.get("AWS_STAGING_HOSTED_ZONE_ID", ""))
    except (github.GitHubOutputError, host.StagingHostError, lightsail.LightsailError, route53.Route53Error) as exc:
        raise cli.ValidationError(str(exc)) from exc

    try:
        outcome = stop_run(lightsail.make_lightsail_client(), route53.make_route53_client(), run_id, zone_id)
    except (host.HostDeletionError, lightsail.LightsailError, firewall.FirewallError, route53.Route53Error) as exc:
        raise cli.CliError(f"Could not stop staging run {run_id}. Retry stop. {exc}") from exc
    if outcome == host.HostDeleteOutcome.ALREADY_ABSENT:
        print(f"Staging host for run {run_id} is already absent.")
    else:
        print(f"Stopped staging run {run_id} and confirmed DNS removal.")
    return cli.EXIT_OK
