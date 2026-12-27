from __future__ import annotations

import ipaddress
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ops.aws.lib import lightsail

WEB_PORTS = (80, 443)
SSH_PORT = 22
PUBLIC_IPV4_ANY_CIDR = "0.0.0.0/0"


class FirewallError(Exception):
    """Base error for Lightsail firewall validation and mutation."""


class FirewallValidationError(FirewallError):
    """Invalid IPv4 address or unexpected Lightsail firewall rule layout."""


class FirewallOperationError(FirewallError):
    """Lightsail firewall update, operation polling or effective-rule confirmation failure."""


class FirewallRestoreError(FirewallError):
    """Failure restoring temporary Lightsail firewall rules."""

    def __init__(self, message: str, *, original_error: BaseException | None = None) -> None:
        super().__init__(message)
        self.original_error = original_error


@dataclass(frozen=True)
class FirewallRule:
    from_port: int
    to_port: int
    protocol: str
    cidrs: tuple[str, ...] = ()
    ipv6_cidrs: tuple[str, ...] = ()
    cidr_list_aliases: tuple[str, ...] = ()

    def to_port_info(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "fromPort": self.from_port,
            "toPort": self.to_port,
            "protocol": self.protocol,
        }
        if self.cidrs:
            entry["cidrs"] = list(self.cidrs)
        if self.ipv6_cidrs:
            entry["ipv6Cidrs"] = list(self.ipv6_cidrs)
        if self.cidr_list_aliases:
            entry["cidrListAliases"] = list(self.cidr_list_aliases)
        return entry


def validate_public_ipv4(raw_ip: str) -> str:
    """Validate a single canonical routable public IPv4 address without echoing it in errors."""
    if not isinstance(raw_ip, str) or not raw_ip:
        raise FirewallValidationError("Expected a single routable public IPv4 address.")
    try:
        address = ipaddress.IPv4Address(raw_ip)
    except ValueError as exc:
        raise FirewallValidationError("Expected a single routable public IPv4 address.") from exc
    if str(address) != raw_ip or not address.is_global or address.is_multicast or address.is_reserved:
        raise FirewallValidationError("Expected a single routable public IPv4 address.")
    return raw_ip


def public_ipv4_cidr(raw_ip: str) -> str:
    return f"{validate_public_ipv4(raw_ip)}/32"


def _is_valid_host_ipv4_cidr(raw_cidr: str) -> bool:
    if not isinstance(raw_cidr, str) or raw_cidr == PUBLIC_IPV4_ANY_CIDR or not raw_cidr.endswith("/32"):
        return False
    ip_part = raw_cidr[:-3]
    try:
        address = ipaddress.IPv4Address(ip_part)
    except ValueError:
        return False
    return str(address) == ip_part and not address.is_unspecified


def _normalize_str_sequence(raw: Any, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise FirewallValidationError(f"Firewall rule field {field_name!r} must be a list of strings.")
    return tuple(sorted(raw))


def normalize_firewall_rules(
    instance_or_ports: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> tuple[FirewallRule, ...]:
    raw_ports: Any
    if isinstance(instance_or_ports, Mapping):
        networking = instance_or_ports.get("networking")
        if not isinstance(networking, Mapping):
            raise FirewallValidationError("Lightsail instance is missing networking metadata.")
        raw_ports = networking.get("ports")
    else:
        raw_ports = instance_or_ports

    if not isinstance(raw_ports, Sequence) or isinstance(raw_ports, (str, bytes)):
        raise FirewallValidationError("Lightsail firewall ports must be a list.")

    normalized: list[FirewallRule] = []
    for entry in raw_ports:
        if not isinstance(entry, Mapping):
            raise FirewallValidationError("Lightsail firewall port entry must be a mapping.")
        from_port = entry.get("fromPort")
        to_port = entry.get("toPort")
        protocol = entry.get("protocol")
        if (
            isinstance(from_port, bool)
            or not isinstance(from_port, int)
            or isinstance(to_port, bool)
            or not isinstance(to_port, int)
            or not isinstance(protocol, str)
            or not protocol
        ):
            raise FirewallValidationError("Lightsail firewall rule has invalid port or protocol fields.")
        normalized.append(
            FirewallRule(
                from_port=from_port,
                to_port=to_port,
                protocol=protocol,
                cidrs=_normalize_str_sequence(entry.get("cidrs"), "cidrs"),
                ipv6_cidrs=_normalize_str_sequence(entry.get("ipv6Cidrs"), "ipv6Cidrs"),
                cidr_list_aliases=_normalize_str_sequence(entry.get("cidrListAliases"), "cidrListAliases"),
            )
        )

    normalized.sort(key=lambda rule: (rule.from_port, rule.to_port, rule.protocol))
    return tuple(normalized)


def _validate_base_layout(
    rules: Sequence[FirewallRule],
    *,
    require_existing_ssh: bool,
    forbid_ipv6_and_aliases: bool,
    strict_web_cidrs: bool,
) -> tuple[FirewallRule | None, list[FirewallRule]]:
    if not rules:
        raise FirewallValidationError("Unexpected empty Lightsail firewall rule layout.")

    for rule in rules:
        if rule.protocol != "tcp" or rule.from_port != rule.to_port:
            raise FirewallValidationError("Refusing unexpected non-TCP or port-range Lightsail firewall rule.")
        if forbid_ipv6_and_aliases and (rule.ipv6_cidrs or rule.cidr_list_aliases):
            raise FirewallValidationError("Refusing unexpected IPv6 or alias Lightsail firewall rule.")

    ports = [rule.from_port for rule in rules]
    allowed_layouts = ([SSH_PORT, *WEB_PORTS],) if require_existing_ssh else ([*WEB_PORTS], [SSH_PORT, *WEB_PORTS])
    if ports not in allowed_layouts:
        raise FirewallValidationError("Refusing unexpected Lightsail firewall port layout.")

    ssh_rule: FirewallRule | None = None
    web_rules: list[FirewallRule] = []
    for rule in rules:
        if rule.from_port == SSH_PORT:
            ssh_rule = rule
        else:
            if strict_web_cidrs:
                if rule.cidrs != (PUBLIC_IPV4_ANY_CIDR,):
                    raise FirewallValidationError("Refusing unexpected web port CIDRs on Lightsail firewall.")
            elif PUBLIC_IPV4_ANY_CIDR not in rule.cidrs:
                raise FirewallValidationError("Refusing web port rule without public IPv4 ingress.")
            web_rules.append(rule)

    if require_existing_ssh:
        if ssh_rule is None or not ssh_rule.cidrs or not all(_is_valid_host_ipv4_cidr(c) for c in ssh_rule.cidrs):
            raise FirewallValidationError("Refusing unexpected existing SSH rule on Lightsail firewall.")

    return ssh_rule, web_rules


def plan_replace_ssh_access(
    current_rules: Sequence[FirewallRule],
    operator_ipv4: str,
) -> tuple[FirewallRule, ...]:
    """Replace port 22 access with a single operator /32 while preserving web rules."""
    cidr = public_ipv4_cidr(operator_ipv4)
    _, web_rules = _validate_base_layout(
        current_rules,
        require_existing_ssh=False,
        forbid_ipv6_and_aliases=False,
        strict_web_cidrs=False,
    )
    desired = [
        FirewallRule(from_port=SSH_PORT, to_port=SSH_PORT, protocol="tcp", cidrs=(cidr,)),
        *web_rules,
    ]
    desired.sort(key=lambda rule: (rule.from_port, rule.to_port, rule.protocol))
    return tuple(desired)


def plan_add_temporary_ssh_access(
    current_rules: Sequence[FirewallRule],
    runner_ipv4: str,
    *,
    require_existing_ssh: bool = False,
    strict_web_rules: bool = True,
) -> tuple[FirewallRule, ...]:
    """Append temporary runner /32 to port 22 while preserving existing SSH and web rules."""
    runner_cidr = public_ipv4_cidr(runner_ipv4)
    ssh_rule, web_rules = _validate_base_layout(
        current_rules,
        require_existing_ssh=require_existing_ssh,
        forbid_ipv6_and_aliases=True,
        strict_web_cidrs=strict_web_rules,
    )
    existing_ssh_cidrs = ssh_rule.cidrs if ssh_rule is not None else ()
    merged_ssh_cidrs = tuple(sorted({*existing_ssh_cidrs, runner_cidr}))
    desired = [
        FirewallRule(from_port=SSH_PORT, to_port=SSH_PORT, protocol="tcp", cidrs=merged_ssh_cidrs),
        *web_rules,
    ]
    desired.sort(key=lambda rule: (rule.from_port, rule.to_port, rule.protocol))
    return tuple(desired)


def _put_public_ports(client: Any, instance_name: str, rules: Sequence[FirewallRule]) -> Mapping[str, Any]:
    port_infos = [rule.to_port_info() for rule in rules]
    try:
        response = client.put_instance_public_ports(instanceName=instance_name, portInfos=port_infos)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", "ClientError"))
        raise FirewallOperationError(f"Lightsail firewall update failed for {instance_name} ({code}).") from exc
    except BotoCoreError as exc:
        raise FirewallOperationError(f"Lightsail firewall update transport failure for {instance_name}.") from exc
    if not isinstance(response, Mapping):
        raise FirewallOperationError(f"Lightsail firewall update returned a malformed response for {instance_name}.")
    return response


def _wait_and_confirm_rules(
    client: Any,
    instance_name: str,
    response: Mapping[str, Any],
    desired_rules: tuple[FirewallRule, ...],
    *,
    operation_max_attempts: int = 60,
    operation_poll_interval: float = 3.0,
    verify_max_attempts: int = 20,
    verify_poll_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    confirm_instance: Callable[[Mapping[str, Any]], None] | None = None,
) -> tuple[FirewallRule, ...]:
    if verify_max_attempts < 1:
        raise ValueError("verify_max_attempts must be at least 1.")

    try:
        lightsail.wait_for_operations(
            client,
            response,
            max_attempts=operation_max_attempts,
            poll_interval=operation_poll_interval,
            sleep=sleep,
        )
    except lightsail.LightsailError as exc:
        raise FirewallOperationError(
            f"Lightsail firewall operation did not succeed for {instance_name}."
        ) from exc

    for attempt in range(verify_max_attempts):
        try:
            lookup = lightsail.get_instance(client, instance_name)
        except lightsail.LightsailError as exc:
            raise FirewallOperationError(
                f"Could not read effective firewall rules for {instance_name}."
            ) from exc

        if lookup.status != lightsail.InstanceLookupStatus.FOUND or lookup.instance is None:
            raise FirewallOperationError(f"Instance {instance_name} disappeared before firewall verification.")

        if confirm_instance is not None:
            confirm_instance(lookup.instance)

        effective = normalize_firewall_rules(lookup.instance)
        if effective == desired_rules:
            return effective

        if attempt + 1 < verify_max_attempts:
            sleep(verify_poll_interval)

    raise FirewallOperationError(f"Timed out confirming effective firewall rules for {instance_name}.")


def apply_firewall_rules(
    client: Any,
    instance_name: str,
    desired_rules: Sequence[FirewallRule],
    *,
    operation_max_attempts: int = 60,
    operation_poll_interval: float = 3.0,
    verify_max_attempts: int = 20,
    verify_poll_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    confirm_instance: Callable[[Mapping[str, Any]], None] | None = None,
) -> tuple[FirewallRule, ...]:
    target = tuple(sorted(desired_rules, key=lambda rule: (rule.from_port, rule.to_port, rule.protocol)))
    response = _put_public_ports(client, instance_name, target)
    return _wait_and_confirm_rules(
        client,
        instance_name,
        response,
        target,
        operation_max_attempts=operation_max_attempts,
        operation_poll_interval=operation_poll_interval,
        verify_max_attempts=verify_max_attempts,
        verify_poll_interval=verify_poll_interval,
        sleep=sleep,
        confirm_instance=confirm_instance,
    )


def replace_ssh_access(
    client: Any,
    instance_name: str,
    current_rules: Sequence[FirewallRule],
    operator_ipv4: str,
    *,
    operation_max_attempts: int = 60,
    operation_poll_interval: float = 3.0,
    verify_max_attempts: int = 20,
    verify_poll_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    confirm_instance: Callable[[Mapping[str, Any]], None] | None = None,
) -> tuple[tuple[FirewallRule, ...], bool]:
    """Replace port 22 with one operator /32, skipping writes when already identical."""
    normalized_current = tuple(sorted(current_rules, key=lambda rule: (rule.from_port, rule.to_port, rule.protocol)))
    desired = plan_replace_ssh_access(normalized_current, operator_ipv4)
    if normalized_current == desired:
        return desired, False

    confirmed = apply_firewall_rules(
        client,
        instance_name,
        desired,
        operation_max_attempts=operation_max_attempts,
        operation_poll_interval=operation_poll_interval,
        verify_max_attempts=verify_max_attempts,
        verify_poll_interval=verify_poll_interval,
        sleep=sleep,
        confirm_instance=confirm_instance,
    )
    return confirmed, True


@dataclass(frozen=True)
class _TargetIdentity:
    name: str
    arn: str
    public_ip: str | None
    tags: tuple[tuple[str, str], ...]


def _capture_target_identity(instance: Mapping[str, Any], expected_name: str) -> _TargetIdentity:
    name = instance.get("name")
    arn = instance.get("arn")
    if name != expected_name or not isinstance(arn, str) or not arn:
        raise FirewallOperationError(f"Lightsail instance {expected_name} returned invalid identity metadata.")
    public_ip = instance.get("publicIpAddress")
    if public_ip is not None and not isinstance(public_ip, str):
        raise FirewallOperationError(f"Lightsail instance {expected_name} returned an invalid publicIpAddress.")
    try:
        _, tags = lightsail.parse_unique_tags(instance.get("tags"))
    except lightsail.LightsailError as exc:
        raise FirewallOperationError(f"Lightsail instance {expected_name} returned invalid tags.") from exc
    return _TargetIdentity(name=expected_name, arn=arn, public_ip=public_ip or None, tags=tags)


def _read_verified_target(
    client: Any,
    instance_name: str,
    *,
    expected_identity: _TargetIdentity | None = None,
    confirm_instance: Callable[[Mapping[str, Any]], None] | None = None,
) -> tuple[_TargetIdentity, tuple[FirewallRule, ...]]:
    try:
        lookup = lightsail.get_instance(client, instance_name)
    except lightsail.LightsailError as exc:
        raise FirewallOperationError(f"Could not read Lightsail instance {instance_name}.") from exc

    if lookup.status != lightsail.InstanceLookupStatus.FOUND or lookup.instance is None:
        raise FirewallOperationError(f"Instance {instance_name} was not found.")

    if confirm_instance is not None:
        confirm_instance(lookup.instance)

    identity = _capture_target_identity(lookup.instance, instance_name)
    if expected_identity is not None and identity != expected_identity:
        raise FirewallOperationError(
            f"Lightsail target identity changed for {instance_name}; refusing to mutate a replacement host."
        )
    return identity, normalize_firewall_rules(lookup.instance)


def _make_target_verifier(
    instance_name: str,
    expected_identity: _TargetIdentity,
    confirm_instance: Callable[[Mapping[str, Any]], None] | None,
) -> Callable[[Mapping[str, Any]], None]:
    def verify_target(instance: Mapping[str, Any]) -> None:
        if confirm_instance is not None:
            confirm_instance(instance)
        if _capture_target_identity(instance, instance_name) != expected_identity:
            raise FirewallOperationError(
                f"Lightsail target identity changed for {instance_name}; refusing to mutate a replacement host."
            )

    return verify_target


def _restore_or_recover_temporary_ssh(
    client: Any,
    instance_name: str,
    *,
    expected_identity: _TargetIdentity,
    original: tuple[FirewallRule, ...],
    updated: tuple[FirewallRule, ...],
    open_confirmed: bool,
    active_error: BaseException | None,
    operation_max_attempts: int,
    operation_poll_interval: float,
    verify_max_attempts: int,
    verify_poll_interval: float,
    recovery_max_attempts: int,
    recovery_poll_interval: float,
    sleep: Callable[[float], None],
    confirm_instance: Callable[[Mapping[str, Any]], None] | None,
) -> None:
    verify_target = _make_target_verifier(instance_name, expected_identity, confirm_instance)

    def restore_original() -> None:
        apply_firewall_rules(
            client,
            instance_name,
            original,
            operation_max_attempts=operation_max_attempts,
            operation_poll_interval=operation_poll_interval,
            verify_max_attempts=verify_max_attempts,
            verify_poll_interval=verify_poll_interval,
            sleep=sleep,
            confirm_instance=verify_target,
        )

    try:
        if open_confirmed:
            _, effective = _read_verified_target(
                client,
                instance_name,
                expected_identity=expected_identity,
                confirm_instance=confirm_instance,
            )
            if effective == original:
                return
            if effective == updated:
                restore_original()
                return
            raise FirewallRestoreError(
                f"Unexpected concurrent firewall rule changes on {instance_name}; "
                "refusing to overwrite rules. Operator must verify ingress.",
                original_error=active_error,
            )

        for attempt in range(recovery_max_attempts):
            _, effective = _read_verified_target(
                client,
                instance_name,
                expected_identity=expected_identity,
                confirm_instance=confirm_instance,
            )
            if effective == updated:
                restore_original()
                return
            if effective == original:
                if attempt + 1 < recovery_max_attempts:
                    sleep(recovery_poll_interval)
                continue
            raise FirewallRestoreError(
                f"Unexpected concurrent firewall rule changes on {instance_name}; "
                "refusing to overwrite rules. Operator must verify ingress.",
                original_error=active_error,
            )
    except FirewallRestoreError:
        raise
    except Exception as restore_exc:
        raise FirewallRestoreError(
            f"Failed to restore Lightsail firewall rules on {instance_name}; operator must verify ingress.",
            original_error=active_error,
        ) from restore_exc


@contextmanager
def temporary_ssh_access(
    client: Any,
    instance_name: str,
    current_rules: Sequence[FirewallRule],
    runner_ipv4: str,
    *,
    require_existing_ssh: bool = False,
    strict_web_rules: bool = True,
    operation_max_attempts: int = 60,
    operation_poll_interval: float = 3.0,
    verify_max_attempts: int = 20,
    verify_poll_interval: float = 3.0,
    recovery_max_attempts: int = 3,
    recovery_poll_interval: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    confirm_instance: Callable[[Mapping[str, Any]], None] | None = None,
) -> Iterator[tuple[FirewallRule, ...]]:
    """Temporarily add runner /32 ingress and always restore original rules on exit."""
    if recovery_max_attempts < 2:
        raise ValueError("recovery_max_attempts must be at least 2.")

    original = tuple(sorted(current_rules, key=lambda rule: (rule.from_port, rule.to_port, rule.protocol)))
    updated = plan_add_temporary_ssh_access(
        original,
        runner_ipv4,
        require_existing_ssh=require_existing_ssh,
        strict_web_rules=strict_web_rules,
    )
    if updated == original:
        yield original
        return

    expected_identity, live_rules = _read_verified_target(
        client,
        instance_name,
        confirm_instance=confirm_instance,
    )
    if live_rules != original:
        raise FirewallOperationError(
            f"Firewall rules on {instance_name} changed before temporary SSH access update."
        )

    verify_target = _make_target_verifier(instance_name, expected_identity, confirm_instance)

    change_attempted = False
    open_confirmed = False
    active_error: BaseException | None = None
    try:
        change_attempted = True
        response = _put_public_ports(client, instance_name, updated)
        active_rules = _wait_and_confirm_rules(
            client,
            instance_name,
            response,
            updated,
            operation_max_attempts=operation_max_attempts,
            operation_poll_interval=operation_poll_interval,
            verify_max_attempts=verify_max_attempts,
            verify_poll_interval=verify_poll_interval,
            sleep=sleep,
            confirm_instance=verify_target,
        )
        open_confirmed = True
        yield active_rules
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        if change_attempted:
            _restore_or_recover_temporary_ssh(
                client,
                instance_name,
                expected_identity=expected_identity,
                original=original,
                updated=updated,
                open_confirmed=open_confirmed,
                active_error=active_error,
                operation_max_attempts=operation_max_attempts,
                operation_poll_interval=operation_poll_interval,
                verify_max_attempts=verify_max_attempts,
                verify_poll_interval=verify_poll_interval,
                recovery_max_attempts=recovery_max_attempts,
                recovery_poll_interval=(
                    verify_poll_interval if recovery_poll_interval is None else recovery_poll_interval
                ),
                sleep=sleep,
                confirm_instance=confirm_instance,
            )
