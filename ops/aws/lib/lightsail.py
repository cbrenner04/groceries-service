from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

DEFAULT_REGION = "us-east-1"
DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_READ_TIMEOUT = 15
DEFAULT_MAX_ATTEMPTS = 3

STAGING_INSTANCE_PREFIX = "groceries-staging-"
STAGING_ENVIRONMENT_TAG = "disposable-staging"
PRODUCTION_ENVIRONMENT_TAG = "production"
TAG_ENVIRONMENT = "groceries-environment"
TAG_RUN_ID = "groceries-run-id"
TAG_EXPIRES_AT = "groceries-expires-at"

TERMINAL_SUCCESS_STATUSES = frozenset({"Succeeded", "Completed"})

GENERAL_RUN_ID_PATTERN = re.compile(r"\A[a-z0-9][a-z0-9-]{0,39}\Z")
GITHUB_RUN_ATTEMPT_PATTERN = re.compile(r"\A[1-9][0-9]{0,29}-[1-9][0-9]{0,8}\Z")
CANONICAL_UTC_PATTERN = re.compile(r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")


class LightsailError(Exception):
    """Base error for Lightsail operations."""


class LightsailApiError(LightsailError):
    """Indeterminate AWS API, authorization, transport or malformed response failure."""


class LightsailOperationError(LightsailError):
    """Lightsail operation polling error, timeout, missing ID or terminal failure."""


class LightsailOwnershipError(LightsailError):
    """Instance identity, ownership tag, attachment or expiry validation error."""


class InstanceLookupStatus(Enum):
    FOUND = "found"
    MISSING = "missing"


@dataclass(frozen=True)
class InstanceLookupResult:
    status: InstanceLookupStatus
    instance: dict[str, Any] | None = None


@dataclass(frozen=True)
class InstanceOwnership:
    name: str
    arn: str
    state: str
    blueprint_id: str | None
    bundle_id: str | None
    public_ip: str | None
    private_ip: str | None
    is_static_ip: bool
    has_data_disks: bool
    tags: dict[str, str]
    original_tags: tuple[tuple[str, str], ...]

    @property
    def environment(self) -> str | None:
        return self.tags.get(TAG_ENVIRONMENT)

    @property
    def run_id(self) -> str | None:
        return self.tags.get(TAG_RUN_ID)

    @property
    def expires_at_raw(self) -> str | None:
        return self.tags.get(TAG_EXPIRES_AT)


@dataclass(frozen=True)
class StagingOwnership:
    name: str
    arn: str
    run_id: str
    state: str
    public_ip: str | None
    private_ip: str | None
    expires_at: datetime
    expires_at_raw: str
    original_tags: tuple[tuple[str, str], ...]
    blueprint_id: str | None = None
    bundle_id: str | None = None

    def is_expired(self, now: datetime) -> bool:
        return self.expires_at <= _ensure_utc(now)


def make_lightsail_client(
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
    return active_session.client("lightsail", region_name=region_name, config=config)


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise LightsailOwnershipError("Reference clock timestamp must be timezone-aware UTC.")
    return value.astimezone(timezone.utc)


def validate_general_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not GENERAL_RUN_ID_PATTERN.match(run_id):
        raise LightsailOwnershipError("Invalid general staging run ID.")
    return run_id


def validate_github_run_attempt_id(run_id: str) -> str:
    if not isinstance(run_id, str) or len(run_id) > 40 or not GITHUB_RUN_ATTEMPT_PATTERN.match(run_id):
        raise LightsailOwnershipError("Invalid GitHub run-attempt ID.")
    return run_id


def validate_run_id(run_id: str, *, github_run_attempt: bool = False) -> str:
    if github_run_attempt:
        return validate_github_run_attempt_id(run_id)
    return validate_general_run_id(run_id)


def parse_utc_timestamp(raw: str) -> datetime:
    if not isinstance(raw, str) or not CANONICAL_UTC_PATTERN.match(raw):
        raise LightsailOwnershipError("Expiry timestamp must use canonical UTC format YYYY-MM-DDTHH:MM:SSZ.")
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise LightsailOwnershipError("Expiry timestamp is not a valid UTC calendar datetime.") from exc
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != raw:
        raise LightsailOwnershipError("Expiry timestamp is not canonical UTC.")
    return parsed


def parse_unique_tags(raw_tags: Any) -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    if raw_tags is None:
        return {}, ()
    if not isinstance(raw_tags, list):
        raise LightsailOwnershipError("Instance tags must be a list.")

    parsed: dict[str, str] = {}
    pairs: list[tuple[str, str]] = []
    for entry in raw_tags:
        if not isinstance(entry, Mapping):
            raise LightsailOwnershipError("Malformed Lightsail tag entry.")
        key = entry.get("key")
        value = entry.get("value")
        if not isinstance(key, str) or not key or not isinstance(value, str):
            raise LightsailOwnershipError("Lightsail tag key and value must be strings.")
        if key in parsed:
            raise LightsailOwnershipError(f"Ambiguous duplicate Lightsail tag key: {key!r}.")
        parsed[key] = value
        pairs.append((key, value))

    return parsed, tuple(sorted(pairs))


def _has_data_disks(instance: Mapping[str, Any]) -> bool:
    hardware = instance.get("hardware")
    if hardware is None:
        return False
    if not isinstance(hardware, Mapping):
        raise LightsailOwnershipError("Malformed Lightsail hardware metadata.")
    disks = hardware.get("disks")
    if disks is None:
        return False
    if not isinstance(disks, list):
        raise LightsailOwnershipError("Malformed Lightsail disk list.")
    for disk in disks:
        if not isinstance(disk, Mapping) or disk.get("isSystemDisk") is not True:
            return True
    return False


def extract_instance_ownership(instance: Mapping[str, Any]) -> InstanceOwnership:
    if not isinstance(instance, Mapping):
        raise LightsailOwnershipError("Lightsail instance payload must be a mapping.")

    name = instance.get("name")
    arn = instance.get("arn")
    if not isinstance(name, str) or not name:
        raise LightsailOwnershipError("Lightsail instance is missing a valid name.")
    if not isinstance(arn, str) or not arn:
        raise LightsailOwnershipError("Lightsail instance is missing a valid ARN.")

    state_obj = instance.get("state")
    state = state_obj.get("name") if isinstance(state_obj, Mapping) else None
    if not isinstance(state, str) or not state:
        raise LightsailOwnershipError("Lightsail instance is missing a valid state.")

    is_static_ip = instance.get("isStaticIp")
    if not isinstance(is_static_ip, bool):
        raise LightsailOwnershipError("Lightsail instance is missing a boolean isStaticIp field.")

    public_ip = instance.get("publicIpAddress")
    if public_ip is not None and not isinstance(public_ip, str):
        raise LightsailOwnershipError("Lightsail publicIpAddress must be a string.")
    private_ip = instance.get("privateIpAddress")
    if private_ip is not None and not isinstance(private_ip, str):
        raise LightsailOwnershipError("Lightsail privateIpAddress must be a string.")

    tags, original_tags = parse_unique_tags(instance.get("tags"))
    has_data_disks = _has_data_disks(instance)

    blueprint_id = instance.get("blueprintId")
    bundle_id = instance.get("bundleId")

    return InstanceOwnership(
        name=name,
        arn=arn,
        state=state,
        blueprint_id=blueprint_id if isinstance(blueprint_id, str) else None,
        bundle_id=bundle_id if isinstance(bundle_id, str) else None,
        public_ip=public_ip or None,
        private_ip=private_ip or None,
        is_static_ip=is_static_ip,
        has_data_disks=has_data_disks,
        tags=tags,
        original_tags=original_tags,
    )


def extract_staging_ownership(
    instance: Mapping[str, Any],
    *,
    expected_run_id: str | None = None,
    github_run_attempt: bool = False,
    require_running: bool = False,
    require_unexpired: bool = False,
    now: datetime | None = None,
) -> StagingOwnership:
    base = extract_instance_ownership(instance)

    if base.environment != STAGING_ENVIRONMENT_TAG:
        raise LightsailOwnershipError("Instance is not tagged as disposable-staging.")

    raw_run_id = base.run_id
    if not raw_run_id:
        raise LightsailOwnershipError("Instance is missing groceries-run-id tag.")
    run_id = validate_run_id(raw_run_id, github_run_attempt=github_run_attempt)

    if expected_run_id is not None:
        validated_expected = validate_run_id(expected_run_id, github_run_attempt=github_run_attempt)
        if run_id != validated_expected:
            raise LightsailOwnershipError("Instance run ID tag does not match expected run ID.")

    expected_name = f"{STAGING_INSTANCE_PREFIX}{run_id}"
    if base.name != expected_name:
        raise LightsailOwnershipError("Instance name does not match groceries-staging-<run_id>.")

    if base.is_static_ip:
        raise LightsailOwnershipError("Disposable staging instance must not have a static IP attached.")
    if base.has_data_disks:
        raise LightsailOwnershipError("Disposable staging instance must only have system disks.")

    expires_at_raw = base.expires_at_raw
    if not expires_at_raw:
        raise LightsailOwnershipError("Instance is missing groceries-expires-at tag.")
    expires_at = parse_utc_timestamp(expires_at_raw)

    if require_running and base.state != "running":
        raise LightsailOwnershipError(f"Expected running staging instance, got state {base.state!r}.")

    ownership = StagingOwnership(
        name=base.name,
        arn=base.arn,
        run_id=run_id,
        state=base.state,
        public_ip=base.public_ip,
        private_ip=base.private_ip,
        expires_at=expires_at,
        expires_at_raw=expires_at_raw,
        original_tags=base.original_tags,
        blueprint_id=base.blueprint_id,
        bundle_id=base.bundle_id,
    )

    if require_unexpired:
        reference = now if now is not None else datetime.now(timezone.utc)
        if ownership.is_expired(reference):
            raise LightsailOwnershipError("Disposable staging instance has expired.")

    return ownership


def confirm_staging_identity(
    expected: StagingOwnership,
    current_instance: Mapping[str, Any],
    *,
    github_run_attempt: bool = False,
    require_running: bool = False,
    require_unexpired: bool = False,
    now: datetime | None = None,
) -> StagingOwnership:
    current = extract_staging_ownership(
        current_instance,
        expected_run_id=expected.run_id,
        github_run_attempt=github_run_attempt,
        require_running=require_running,
        require_unexpired=require_unexpired,
        now=now,
    )
    if (
        current.arn != expected.arn
        or current.name != expected.name
        or current.public_ip != expected.public_ip
        or current.original_tags != expected.original_tags
        or current.expires_at_raw != expected.expires_at_raw
    ):
        raise LightsailOwnershipError(
            f"Stale Lightsail identity detected for {expected.name}: ARN, address or tags changed."
        )
    return current


def get_instance(client: Any, instance_name: str) -> InstanceLookupResult:
    try:
        response = client.get_instance(instanceName=instance_name)
    except ClientError as exc:
        if _error_code(exc) == "NotFoundException":
            return InstanceLookupResult(status=InstanceLookupStatus.MISSING, instance=None)
        raise LightsailApiError(
            f"Lightsail get_instance failed for {instance_name} ({_error_code(exc) or 'ClientError'})."
        ) from exc
    except BotoCoreError as exc:
        raise LightsailApiError(f"Lightsail get_instance transport failure for {instance_name}.") from exc

    if not isinstance(response, Mapping) or not isinstance(response.get("instance"), Mapping):
        raise LightsailApiError(f"Lightsail get_instance returned a malformed response for {instance_name}.")
    return InstanceLookupResult(status=InstanceLookupStatus.FOUND, instance=dict(response["instance"]))


def list_instances(client: Any, *, max_pages: int = 100) -> list[dict[str, Any]]:
    instances: list[dict[str, Any]] = []
    seen_tokens: set[str] = set()
    page_token: str | None = None

    for _ in range(max_pages):
        params: dict[str, Any] = {}
        if page_token is not None:
            params["pageToken"] = page_token
        try:
            response = client.get_instances(**params)
        except ClientError as exc:
            raise LightsailApiError(
                f"Lightsail get_instances failed ({_error_code(exc) or 'ClientError'})."
            ) from exc
        except BotoCoreError as exc:
            raise LightsailApiError("Lightsail get_instances transport failure.") from exc

        if not isinstance(response, Mapping) or not isinstance(response.get("instances"), list):
            raise LightsailApiError("Lightsail get_instances returned a malformed response.")

        for item in response["instances"]:
            if not isinstance(item, Mapping):
                raise LightsailApiError("Lightsail get_instances returned a non-mapping instance entry.")
            instances.append(dict(item))

        next_token = response.get("nextPageToken")
        if not next_token:
            return instances
        if not isinstance(next_token, str) or next_token in seen_tokens:
            raise LightsailApiError("Lightsail get_instances returned an invalid or repeating page token.")
        seen_tokens.add(next_token)
        page_token = next_token

    raise LightsailApiError(f"Lightsail get_instances exceeded pagination limit ({max_pages} pages).")


def extract_operation_ids(response: Mapping[str, Any]) -> list[str]:
    if not isinstance(response, Mapping):
        raise LightsailOperationError("Lightsail operation response must be a mapping.")

    raw_operations: Sequence[Any]
    if "operations" in response:
        ops = response["operations"]
        if not isinstance(ops, list) or not ops:
            raise LightsailOperationError("Lightsail response contained an empty or invalid operations list.")
        raw_operations = ops
    elif "operation" in response:
        op = response["operation"]
        if not isinstance(op, Mapping):
            raise LightsailOperationError("Lightsail response contained an invalid operation object.")
        raw_operations = (op,)
    else:
        raise LightsailOperationError("Lightsail response did not include operation or operations.")

    operation_ids: list[str] = []
    for entry in raw_operations:
        if not isinstance(entry, Mapping):
            raise LightsailOperationError("Lightsail operation entry must be a mapping.")
        op_id = entry.get("id")
        if not isinstance(op_id, str) or not op_id.strip():
            raise LightsailOperationError("Lightsail operation entry is missing a valid operation ID.")
        operation_ids.append(op_id)
    return operation_ids


def wait_for_operations(
    client: Any,
    response: Mapping[str, Any],
    *,
    max_attempts: int = 60,
    poll_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1.")

    operation_ids = extract_operation_ids(response)
    completed: list[dict[str, Any]] = []

    for op_id in operation_ids:
        finished: dict[str, Any] | None = None
        for attempt in range(max_attempts):
            try:
                result = client.get_operation(operationId=op_id)
            except ClientError as exc:
                raise LightsailApiError(
                    f"Lightsail get_operation failed for {op_id} ({_error_code(exc) or 'ClientError'})."
                ) from exc
            except BotoCoreError as exc:
                raise LightsailApiError(f"Lightsail get_operation transport failure for {op_id}.") from exc

            if not isinstance(result, Mapping) or not isinstance(result.get("operation"), Mapping):
                raise LightsailApiError(f"Lightsail get_operation returned a malformed response for {op_id}.")

            operation = dict(result["operation"])
            if operation.get("isTerminal") is True:
                status = operation.get("status")
                if status in TERMINAL_SUCCESS_STATUSES:
                    finished = operation
                    break
                error_code = operation.get("errorCode")
                detail = f" ({error_code})" if isinstance(error_code, str) and error_code else ""
                raise LightsailOperationError(
                    f"Lightsail operation {op_id} ended with status {status!r}{detail}."
                )

            if attempt + 1 < max_attempts:
                sleep(poll_interval)

        if finished is None:
            raise LightsailOperationError(f"Timed out waiting for Lightsail operation {op_id}.")
        completed.append(finished)

    return completed


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def serialize_instance_json(instance: Mapping[str, Any]) -> str:
    """Serialize a boto3 Lightsail instance dict as `{"instance": ...}` JSON for host programs."""
    return json.dumps({"instance": dict(instance)}, default=_json_default)
