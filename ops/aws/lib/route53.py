from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from ops.aws.lib.firewall import FirewallValidationError, validate_public_ipv4

DEFAULT_REGION = "us-east-1"
DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_READ_TIMEOUT = 10
DEFAULT_MAX_ATTEMPTS = 3

STAGING_RECORD_NAME = "api-staging.groceries-app.com."
DEFAULT_TTL = 60
LIST_MAX_ITEMS = "100"

CONFLICTING_RECORD_TYPES = frozenset({"A", "AAAA", "CNAME"})
PLAIN_A_RECORD_KEYS = frozenset({"Name", "Type", "TTL", "ResourceRecords"})
HOSTED_ZONE_ID_PATTERN = re.compile(r"\AZ[A-Z0-9]+\Z")
CHANGE_ID_PATTERN = re.compile(r"\A/change/[A-Z0-9]+\Z")


class Route53Error(Exception):
    """Base error for Route 53 DNS operations."""


class Route53ApiError(Route53Error):
    """Indeterminate AWS API, permission, transport or malformed response error."""


class Route53ConflictError(Route53Error):
    """Ambiguous, unsupported or conflicting DNS record error."""


class Route53PropagationError(Route53Error):
    """DNS change propagation or resolver confirmation timeout."""


class RecordStatus(Enum):
    ABSENT = "absent"
    EXACT = "exact"
    AMBIGUOUS = "ambiguous"


class DeleteOutcome(Enum):
    DELETED = "deleted"
    ALREADY_ABSENT = "already_absent"
    OWNED_BY_OTHER = "owned_by_other"


@dataclass(frozen=True)
class PlainARecord:
    name: str
    ipv4: str
    ttl: int

    def to_resource_record_set(self) -> dict[str, Any]:
        return {
            "Name": self.name,
            "Type": "A",
            "TTL": self.ttl,
            "ResourceRecords": [{"Value": self.ipv4}],
        }


@dataclass(frozen=True)
class RecordLookupResult:
    status: RecordStatus
    record: PlainARecord | None = None
    reason: str | None = None
    raw_records: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class DeleteRecordResult:
    outcome: DeleteOutcome
    deleted_record: PlainARecord | None = None
    observed_record: PlainARecord | None = None


def make_route53_client(
    *,
    region_name: str = DEFAULT_REGION,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: int = DEFAULT_READ_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    session: boto3.session.Session | None = None,
) -> Any:
    config = Config(
        region_name=region_name,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        retries={"total_max_attempts": max_attempts, "mode": "standard"},
    )
    active_session = session if session is not None else boto3.session.Session()
    return active_session.client("route53", region_name=region_name, config=config)


def validate_hosted_zone_id(hosted_zone_id: str) -> str:
    if not isinstance(hosted_zone_id, str) or not HOSTED_ZONE_ID_PATTERN.match(hosted_zone_id):
        raise Route53Error("Hosted zone ID must match ^Z[A-Z0-9]+$.")
    return hosted_zone_id


def normalize_record_name(record_name: str) -> str:
    if not isinstance(record_name, str) or not record_name.strip():
        raise Route53Error("DNS record name must be a non-empty string.")
    normalized = record_name.strip().lower()
    if not normalized.endswith("."):
        normalized = f"{normalized}."
    return normalized


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _validate_ipv4(ipv4: str) -> str:
    try:
        return validate_public_ipv4(ipv4)
    except FirewallValidationError as exc:
        raise Route53Error("DNS A record target must be a routable public IPv4 address.") from exc


def _classify_matching_records(
    record_name: str,
    matching: list[dict[str, Any]],
) -> RecordLookupResult:
    if not matching:
        return RecordLookupResult(status=RecordStatus.ABSENT)

    if len(matching) > 1:
        return RecordLookupResult(
            status=RecordStatus.AMBIGUOUS,
            reason=f"Multiple conflicting DNS records exist for {record_name}.",
            raw_records=tuple(matching),
        )

    rrs = matching[0]
    record_type = rrs.get("Type")
    if record_type != "A":
        return RecordLookupResult(
            status=RecordStatus.AMBIGUOUS,
            reason=f"Conflicting {record_type} record exists for {record_name}.",
            raw_records=(rrs,),
        )

    if set(rrs.keys()) != PLAIN_A_RECORD_KEYS:
        return RecordLookupResult(
            status=RecordStatus.AMBIGUOUS,
            reason=f"Unsupported or routed DNS record exists for {record_name}.",
            raw_records=(rrs,),
        )

    ttl = rrs.get("TTL")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 0:
        return RecordLookupResult(
            status=RecordStatus.AMBIGUOUS,
            reason=f"DNS A record for {record_name} has an invalid TTL.",
            raw_records=(rrs,),
        )

    values = rrs.get("ResourceRecords")
    if (
        not isinstance(values, list)
        or len(values) != 1
        or not isinstance(values[0], Mapping)
        or set(values[0].keys()) != {"Value"}
        or not isinstance(values[0].get("Value"), str)
        or not values[0]["Value"]
    ):
        return RecordLookupResult(
            status=RecordStatus.AMBIGUOUS,
            reason=f"DNS A record for {record_name} does not contain a single plain value.",
            raw_records=(rrs,),
        )

    return RecordLookupResult(
        status=RecordStatus.EXACT,
        record=PlainARecord(name=rrs["Name"], ipv4=values[0]["Value"], ttl=ttl),
        raw_records=(rrs,),
    )


def read_exact_record(
    client: Any,
    hosted_zone_id: str,
    record_name: str = STAGING_RECORD_NAME,
    *,
    max_pages: int = 20,
) -> RecordLookupResult:
    zone_id = validate_hosted_zone_id(hosted_zone_id)
    target_name = normalize_record_name(record_name)

    matching: list[dict[str, Any]] = []
    start_name = target_name
    start_type: str | None = "A"
    start_identifier: str | None = None
    seen_cursors: set[tuple[str, str | None, str | None]] = set()

    for _ in range(max_pages):
        params: dict[str, Any] = {
            "HostedZoneId": zone_id,
            "StartRecordName": start_name,
            "MaxItems": LIST_MAX_ITEMS,
        }
        if start_type is not None:
            params["StartRecordType"] = start_type
        if start_identifier is not None:
            params["StartRecordIdentifier"] = start_identifier

        try:
            response = client.list_resource_record_sets(**params)
        except ClientError as exc:
            raise Route53ApiError(
                f"Route 53 list_resource_record_sets failed ({_error_code(exc) or 'ClientError'})."
            ) from exc
        except BotoCoreError as exc:
            raise Route53ApiError("Route 53 list_resource_record_sets transport failure.") from exc

        if not isinstance(response, Mapping) or not isinstance(response.get("ResourceRecordSets"), list):
            raise Route53ApiError("Route 53 list_resource_record_sets returned a malformed response.")

        passed_target = False
        for entry in response["ResourceRecordSets"]:
            if not isinstance(entry, Mapping):
                raise Route53ApiError("Route 53 returned a non-mapping resource record set.")
            name = entry.get("Name")
            record_type = entry.get("Type")
            if not isinstance(name, str) or not isinstance(record_type, str):
                raise Route53ApiError("Route 53 resource record set is missing Name or Type.")
            if name.lower() == target_name:
                if record_type in CONFLICTING_RECORD_TYPES:
                    matching.append(dict(entry))
            else:
                passed_target = True

        if not response.get("IsTruncated") or passed_target:
            return _classify_matching_records(target_name, matching)

        next_name = response.get("NextRecordName")
        next_type = response.get("NextRecordType")
        next_identifier = response.get("NextRecordIdentifier")
        if not isinstance(next_name, str) or next_name.lower() != target_name:
            return _classify_matching_records(target_name, matching)

        cursor = (
            next_name,
            next_type if isinstance(next_type, str) else None,
            next_identifier if isinstance(next_identifier, str) else None,
        )
        if cursor in seen_cursors:
            raise Route53ApiError("Route 53 list_resource_record_sets returned a repeating pagination cursor.")
        seen_cursors.add(cursor)
        start_name, start_type, start_identifier = cursor

    raise Route53ApiError(f"Route 53 list_resource_record_sets exceeded pagination limit ({max_pages} pages).")


def _change_record_set(
    client: Any,
    hosted_zone_id: str,
    action: str,
    record_set: Mapping[str, Any],
) -> Mapping[str, Any]:
    return client.change_resource_record_sets(
        HostedZoneId=hosted_zone_id,
        ChangeBatch={"Changes": [{"Action": action, "ResourceRecordSet": dict(record_set)}]},
    )


def create_a_record(
    client: Any,
    hosted_zone_id: str,
    ipv4: str,
    *,
    record_name: str = STAGING_RECORD_NAME,
    ttl: int = DEFAULT_TTL,
    confirm_attempts: int = 15,
    confirm_interval: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[PlainARecord, str | None]:
    """Create a plain A record only when absent, confirming exact ownership on readback."""
    if confirm_attempts < 1:
        raise ValueError("confirm_attempts must be at least 1.")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 0:
        raise Route53Error("DNS TTL must be a non-negative integer.")

    zone_id = validate_hosted_zone_id(hosted_zone_id)
    target_name = normalize_record_name(record_name)
    validated_ip = _validate_ipv4(ipv4)

    current = read_exact_record(client, zone_id, target_name)
    if current.status == RecordStatus.AMBIGUOUS:
        raise Route53ConflictError(current.reason or f"Ambiguous DNS state for {target_name}.")
    if current.status == RecordStatus.EXACT and current.record is not None:
        if current.record.ipv4 == validated_ip:
            return current.record, None
        raise Route53ConflictError(f"DNS record {target_name} already points to a different deployment.")

    desired = PlainARecord(name=target_name, ipv4=validated_ip, ttl=ttl)
    change_id: str | None = None
    create_error: Exception | None = None
    try:
        response = _change_record_set(client, zone_id, "CREATE", desired.to_resource_record_set())
    except ClientError as exc:
        code = _error_code(exc)
        if code in {"AccessDenied", "AccessDeniedException", "NoSuchHostedZone"}:
            raise Route53ApiError(f"Route 53 CREATE failed ({code}).") from exc
        create_error = exc
    except BotoCoreError as exc:
        create_error = exc
    else:
        change_info = response.get("ChangeInfo") if isinstance(response, Mapping) else None
        raw_id = change_info.get("Id") if isinstance(change_info, Mapping) else None
        if not isinstance(raw_id, str) or not CHANGE_ID_PATTERN.match(raw_id):
            raise Route53ApiError("Route 53 CREATE did not return a valid change ID.")
        change_id = raw_id

    for attempt in range(confirm_attempts):
        observed = read_exact_record(client, zone_id, target_name)
        if observed.status == RecordStatus.AMBIGUOUS:
            raise Route53ConflictError(observed.reason or f"Ambiguous DNS state for {target_name} after CREATE.")
        if observed.status == RecordStatus.EXACT and observed.record is not None:
            if observed.record.ipv4 == validated_ip:
                return observed.record, change_id
            raise Route53ConflictError(f"DNS record {target_name} now points to a different deployment.")
        if attempt + 1 < confirm_attempts:
            sleep(confirm_interval)

    if create_error is not None:
        raise Route53ApiError(
            f"Could not confirm DNS CREATE for {target_name} after failed response."
        ) from create_error
    raise Route53ApiError(f"Timed out confirming created DNS record for {target_name}.")


def delete_owned_a_record(
    client: Any,
    hosted_zone_id: str,
    expected_ipv4: str,
    *,
    record_name: str = STAGING_RECORD_NAME,
    revalidate: Callable[[], None] | None = None,
) -> DeleteRecordResult:
    """Delete only the exact owned plain A record (including TTL) without calling GetChange."""
    zone_id = validate_hosted_zone_id(hosted_zone_id)
    target_name = normalize_record_name(record_name)
    validated_ip = _validate_ipv4(expected_ipv4)

    current = read_exact_record(client, zone_id, target_name)
    if current.status == RecordStatus.ABSENT:
        return DeleteRecordResult(outcome=DeleteOutcome.ALREADY_ABSENT)
    if current.status == RecordStatus.AMBIGUOUS or current.record is None:
        raise Route53ConflictError(current.reason or f"Refusing DNS deletion on ambiguous state for {target_name}.")
    if current.record.ipv4 != validated_ip:
        return DeleteRecordResult(outcome=DeleteOutcome.OWNED_BY_OTHER, observed_record=current.record)

    if revalidate is not None:
        revalidate()

    try:
        _change_record_set(client, zone_id, "DELETE", current.record.to_resource_record_set())
    except (ClientError, BotoCoreError) as exc:
        after = read_exact_record(client, zone_id, target_name)
        if after.status == RecordStatus.ABSENT:
            return DeleteRecordResult(outcome=DeleteOutcome.ALREADY_ABSENT)
        if after.status == RecordStatus.AMBIGUOUS or after.record is None:
            raise Route53ConflictError(
                after.reason or f"Ambiguous DNS state for {target_name} after failed DELETE."
            ) from exc
        if after.record.ipv4 != validated_ip:
            return DeleteRecordResult(outcome=DeleteOutcome.OWNED_BY_OTHER, observed_record=after.record)
        raise Route53ApiError(f"Could not delete owned DNS record for {target_name}.") from exc

    return DeleteRecordResult(outcome=DeleteOutcome.DELETED, deleted_record=current.record)


def wait_for_propagation(
    client: Any,
    change_id: str | None,
    *,
    expected_ipv4: str,
    record_name: str = STAGING_RECORD_NAME,
    resolve_a: Callable[[str], Sequence[str]] | None = None,
    max_attempts: int = 40,
    poll_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Poll Route 53 GetChange and an optional resolver separately from create/delete."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1.")

    target_name = normalize_record_name(record_name)
    validated_ip = _validate_ipv4(expected_ipv4)
    if change_id is not None and (not isinstance(change_id, str) or not CHANGE_ID_PATTERN.match(change_id)):
        raise Route53Error("Invalid Route 53 change ID.")

    in_sync = change_id is None
    for attempt in range(max_attempts):
        if not in_sync and change_id is not None:
            try:
                response = client.get_change(Id=change_id)
            except ClientError as exc:
                raise Route53ApiError(
                    f"Route 53 get_change failed for {change_id} ({_error_code(exc) or 'ClientError'})."
                ) from exc
            except BotoCoreError as exc:
                raise Route53ApiError(f"Route 53 get_change transport failure for {change_id}.") from exc

            change_info = response.get("ChangeInfo") if isinstance(response, Mapping) else None
            status = change_info.get("Status") if isinstance(change_info, Mapping) else None
            if status == "INSYNC":
                in_sync = True
            elif status != "PENDING":
                raise Route53PropagationError(f"Unexpected Route 53 change status {status!r} for {change_id}.")

        if in_sync:
            if resolve_a is None:
                return
            answers = [str(item).strip() for item in resolve_a(target_name) if str(item).strip()]
            if answers == [validated_ip]:
                return

        if attempt + 1 < max_attempts:
            sleep(poll_interval)

    raise Route53PropagationError(f"Timed out waiting for DNS propagation of {target_name}.")
