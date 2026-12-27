from __future__ import annotations

import argparse
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ops.aws import cli
from ops.aws.lib import firewall, github, lightsail, route53
from ops.aws.staging import host


@dataclass(frozen=True)
class TeardownResult:
    ok: bool
    notes: tuple[str, ...]

    @property
    def note(self) -> str:
        return "; ".join(self.notes)


def _record_result(ok: bool, notes: list[str], output_file: Path | None) -> TeardownResult:
    cleaned_notes = tuple(github.sanitize_single_line(item) for item in notes if item)
    result = TeardownResult(ok=ok, notes=cleaned_notes)
    github.write_outputs(
        {
            "teardown_ok": "true" if ok else "false",
            "teardown_note": result.note,
        },
        output_file,
    )
    return result


def teardown_staging_run(
    lightsail_client: Any,
    route53_client: Any,
    *,
    run_id: str,
    hosted_zone_id: str,
    staging_ipv4: str = "",
    output_file: Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> TeardownResult:
    notes: list[str] = []

    try:
        validated_run_id = lightsail.validate_github_run_attempt_id(run_id)
        validated_zone = route53.validate_hosted_zone_id(hosted_zone_id)
        instance_name = host.instance_name_for_run(validated_run_id, github_run_attempt=True)
    except (lightsail.LightsailError, route53.Route53Error) as exc:
        notes.append(f"Invalid teardown parameters: {exc}")
        return _record_result(False, notes, output_file)

    ownership: lightsail.StagingOwnership | None = None
    ip: str | None = staging_ipv4.strip() or None
    if ip is not None:
        try:
            ip = firewall.validate_public_ipv4(ip)
        except firewall.FirewallValidationError:
            notes.append("Provided staging IPv4 is invalid; refusing teardown.")
            return _record_result(False, notes, output_file)

    if ip is None:
        try:
            lookup = lightsail.get_instance(lightsail_client, instance_name)
        except lightsail.LightsailError:
            notes.append("Could not resolve the staging host IPv4 before teardown.")
            return _record_result(False, notes, output_file)

        if lookup.status == lightsail.InstanceLookupStatus.MISSING or lookup.instance is None:
            notes.append(f"No Lightsail host remains for run {validated_run_id}.")
        else:
            try:
                ownership = lightsail.extract_staging_ownership(
                    lookup.instance,
                    expected_run_id=validated_run_id,
                    github_run_attempt=True,
                    require_running=False,
                    require_unexpired=False,
                )
            except lightsail.LightsailOwnershipError as exc:
                notes.append(f"Refusing teardown on unknown host ownership: {exc}")
                return _record_result(False, notes, output_file)

            if ownership.public_ip:
                try:
                    ip = firewall.validate_public_ipv4(ownership.public_ip)
                except firewall.FirewallValidationError:
                    notes.append("Recovered Lightsail host IPv4 is not a public IPv4 address.")
                    return _record_result(False, notes, output_file)
                notes.append(f"Resolved host IPv4 {ip} from Lightsail for teardown.")
            else:
                notes.append(f"Lightsail host for run {validated_run_id} has no public IPv4 address.")

    try:
        dns_lookup = route53.read_exact_record(route53_client, validated_zone)
    except route53.Route53Error:
        notes.append("Could not read the staging DNS record before teardown.")
        return _record_result(False, notes, output_file)

    if dns_lookup.status == route53.RecordStatus.AMBIGUOUS:
        detail = dns_lookup.reason or "Multiple or unsupported DNS records exist."
        notes.append(f"Staging DNS record is ambiguous ({detail}); refusing teardown.")
        return _record_result(False, notes, output_file)

    if dns_lookup.status == route53.RecordStatus.ABSENT:
        notes.append("Staging DNS record absent.")
    elif dns_lookup.record is not None:
        dns_ip = dns_lookup.record.ipv4
        if ip is None:
            notes.append(f"Staging DNS points at {dns_ip} but the host IPv4 for this run is unknown.")
            return _record_result(False, notes, output_file)
        if dns_ip == ip:
            expected_ip = ip

            def revalidate_host() -> None:
                nonlocal ownership
                if ownership is not None:
                    host.revalidate_staging_host(lightsail_client, ownership)
                    return
                current = lightsail.get_instance(lightsail_client, instance_name)
                if current.instance is None:
                    raise lightsail.LightsailOwnershipError(
                        f"Cannot confirm DNS ownership because host {instance_name} is absent."
                    )
                ownership = lightsail.extract_staging_ownership(
                    current.instance, expected_run_id=validated_run_id, github_run_attempt=True,
                )
                if ownership.public_ip != expected_ip:
                    raise lightsail.LightsailOwnershipError(
                        f"Host {instance_name} public IPv4 no longer matches DNS target."
                    )

            try:
                delete_res = route53.delete_owned_a_record(
                    route53_client,
                    validated_zone,
                    expected_ip,
                    revalidate=revalidate_host,
                )
            except (route53.Route53Error, lightsail.LightsailError):
                notes.append(f"Failed to remove staging DNS still pointing at {expected_ip}.")
                return _record_result(False, notes, output_file)

            if delete_res.outcome == route53.DeleteOutcome.DELETED:
                notes.append(f"Removed staging DNS record for {expected_ip}.")

            try:
                after_lookup = route53.read_exact_record(route53_client, validated_zone)
            except route53.Route53Error:
                notes.append("Could not confirm staging DNS removal.")
                return _record_result(False, notes, output_file)

            if after_lookup.status == route53.RecordStatus.AMBIGUOUS:
                notes.append("Staging DNS record is ambiguous after removal.")
                return _record_result(False, notes, output_file)
            if after_lookup.status == route53.RecordStatus.EXACT and after_lookup.record is not None:
                if after_lookup.record.ipv4 == expected_ip:
                    notes.append(f"Staging DNS still points at {expected_ip} after removal.")
                    return _record_result(False, notes, output_file)
                notes.append(f"Staging DNS now points at {after_lookup.record.ipv4}.")
            else:
                notes.append("Confirmed staging DNS record is absent.")
        else:
            notes.append(f"Staging DNS points at {dns_ip}; leaving the record in place.")

    try:
        outcome = host.delete_staging_host(
            lightsail_client,
            validated_run_id,
            github_run_attempt=True,
            expected=ownership,
            expected_ip=ip,
            sleep=sleep,
        )
    except host.HostDeletionError as exc:
        notes.append(f"Failed to delete Lightsail host for run {validated_run_id}: {exc}")
        return _record_result(False, notes, output_file)

    if outcome == host.HostDeleteOutcome.DELETED:
        notes.append(f"Deleted Lightsail host for run {validated_run_id}.")
    else:
        notes.append(f"Lightsail host for run {validated_run_id} was already absent.")

    return _record_result(True, notes, output_file)


def handle_teardown(args: argparse.Namespace) -> int:
    run_id = args.run_id if args.run_id is not None else os.environ.get("RUN_ID", "")
    hosted_zone_id = (
        args.hosted_zone_id if args.hosted_zone_id is not None else os.environ.get("AWS_STAGING_HOSTED_ZONE_ID", "")
    )
    staging_ipv4 = args.staging_ipv4 if args.staging_ipv4 is not None else os.environ.get("STAGING_IPV4", "")
    output_file = cli.resolve_path(args.output_file, cwd=args.cwd) if args.output_file else None

    result = teardown_staging_run(
        lightsail.make_lightsail_client(),
        route53.make_route53_client(),
        run_id=run_id,
        hosted_zone_id=hosted_zone_id,
        staging_ipv4=staging_ipv4,
        output_file=output_file,
    )
    if not result.ok:
        raise cli.CliError(result.note or f"Teardown failed for run {run_id}.")
    return cli.EXIT_OK
