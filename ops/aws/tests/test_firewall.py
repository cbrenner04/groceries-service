from __future__ import annotations

import unittest
from typing import Any
from unittest import mock

from botocore.exceptions import ReadTimeoutError

from ops.aws.lib import firewall
from ops.aws.tests import support

INSTANCE_NAME = "groceries-staging-51983795968-1"
INSTANCE_ARN = "arn:aws:lightsail:us-east-1:123456789012:Instance/inst-1"
REPLACEMENT_ARN = "arn:aws:lightsail:us-east-1:123456789012:Instance/inst-replacement"
OPERATOR_IP = "1.1.1.1"
SECOND_OPERATOR_IP = "8.8.8.8"
RUNNER_IP = "52.20.10.5"


def _port(
    port: int,
    cidrs: list[str],
    *,
    protocol: str = "tcp",
    to_port: int | None = None,
    ipv6_cidrs: list[str] | None = None,
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "fromPort": port,
        "toPort": port if to_port is None else to_port,
        "protocol": protocol,
        "cidrs": cidrs,
    }
    if ipv6_cidrs is not None:
        entry["ipv6Cidrs"] = ipv6_cidrs
    if aliases is not None:
        entry["cidrListAliases"] = aliases
    return entry


def _instance_with_ports(
    ports: list[dict[str, Any]],
    *,
    arn: str = INSTANCE_ARN,
    public_ip: str | None = None,
    tags: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    instance: dict[str, Any] = {
        "name": INSTANCE_NAME,
        "arn": arn,
        "networking": {"ports": ports},
    }
    if public_ip is not None:
        instance["publicIpAddress"] = public_ip
    if tags is not None:
        instance["tags"] = tags
    return instance


class TestPublicIpv4AndRulePlanning(support.OfflineTestCase):
    def test_validate_public_ipv4_accepts_routable_and_rejects_invalid_with_redaction(self) -> None:
        self.assertEqual(firewall.validate_public_ipv4(OPERATOR_IP), OPERATOR_IP)
        self.assertEqual(firewall.public_ipv4_cidr(RUNNER_IP), f"{RUNNER_IP}/32")

        invalid_ips = (
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "127.0.0.1",
            "169.254.1.1",
            "100.64.0.1",
            "224.0.0.1",
            "240.0.0.1",
            "0.0.0.0",
            "255.255.255.255",
            "192.0.2.10",
            "198.51.100.10",
            "203.0.113.10",
            "2001:db8::1",
            "1.1.1.1/32",
            " 1.1.1.1",
            "01.1.1.1",
            "",
            "not-an-ip",
        )
        for bad in invalid_ips:
            with self.subTest(bad=bad):
                with self.assertRaises(firewall.FirewallValidationError) as ctx:
                    firewall.validate_public_ipv4(bad)
                if bad:
                    self.assertNotIn(bad, str(ctx.exception))

    def test_normalize_firewall_rules_sorts_rules_and_cidrs(self) -> None:
        raw_instance = _instance_with_ports(
            [
                _port(443, ["0.0.0.0/0"]),
                _port(22, [f"{SECOND_OPERATOR_IP}/32", f"{OPERATOR_IP}/32"]),
                _port(80, ["0.0.0.0/0"]),
            ]
        )
        normalized = firewall.normalize_firewall_rules(raw_instance)
        self.assertEqual([rule.from_port for rule in normalized], [22, 80, 443])
        self.assertEqual(normalized[0].cidrs, (f"{OPERATOR_IP}/32", f"{SECOND_OPERATOR_IP}/32"))

    def test_plan_replace_ssh_access_replaces_ssh_and_preserves_web_ports(self) -> None:
        current = firewall.normalize_firewall_rules(
            [
                _port(22, [f"{RUNNER_IP}/32"], ipv6_cidrs=["::/0"]),
                _port(80, ["0.0.0.0/0"], ipv6_cidrs=["::/0"]),
                _port(443, ["0.0.0.0/0"], ipv6_cidrs=["::/0"]),
            ]
        )
        desired = firewall.plan_replace_ssh_access(current, OPERATOR_IP)
        self.assertEqual(
            desired,
            (
                firewall.FirewallRule(from_port=22, to_port=22, protocol="tcp", cidrs=(f"{OPERATOR_IP}/32",)),
                firewall.FirewallRule(
                    from_port=80, to_port=80, protocol="tcp", cidrs=("0.0.0.0/0",), ipv6_cidrs=("::/0",)
                ),
                firewall.FirewallRule(
                    from_port=443, to_port=443, protocol="tcp", cidrs=("0.0.0.0/0",), ipv6_cidrs=("::/0",)
                ),
            ),
        )

        # Also works when port 22 is initially absent.
        web_only = firewall.normalize_firewall_rules([_port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])])
        desired_from_web_only = firewall.plan_replace_ssh_access(web_only, OPERATOR_IP)
        self.assertEqual([r.from_port for r in desired_from_web_only], [22, 80, 443])
        self.assertEqual(desired_from_web_only[0].cidrs, (f"{OPERATOR_IP}/32",))

    def test_plan_add_temporary_ssh_access_preserves_operator_and_enforces_production_strictness(self) -> None:
        prod_current = firewall.normalize_firewall_rules(
            [
                _port(22, [f"{OPERATOR_IP}/32"]),
                _port(80, ["0.0.0.0/0"]),
                _port(443, ["0.0.0.0/0"]),
            ]
        )
        updated = firewall.plan_add_temporary_ssh_access(prod_current, RUNNER_IP, require_existing_ssh=True)
        self.assertEqual(updated[0].cidrs, (f"{OPERATOR_IP}/32", f"{RUNNER_IP}/32"))
        self.assertEqual(updated[1].cidrs, ("0.0.0.0/0",))
        self.assertEqual(updated[2].cidrs, ("0.0.0.0/0",))

        # Rehearsal allows [80, 443] without port 22, while production rejects it.
        web_only = firewall.normalize_firewall_rules([_port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])])
        rehearsal_updated = firewall.plan_add_temporary_ssh_access(web_only, RUNNER_IP, require_existing_ssh=False)
        self.assertEqual(rehearsal_updated[0].cidrs, (f"{RUNNER_IP}/32",))
        with self.assertRaises(firewall.FirewallValidationError):
            firewall.plan_add_temporary_ssh_access(web_only, RUNNER_IP, require_existing_ssh=True)

        # Production rejects 0.0.0.0/0 or /24 on port 22.
        for bad_ssh in (["0.0.0.0/0"], ["1.1.1.0/24"], []):
            bad_rules = firewall.normalize_firewall_rules(
                [_port(22, bad_ssh), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
            )
            with self.subTest(bad_ssh=bad_ssh):
                with self.assertRaises(firewall.FirewallValidationError):
                    firewall.plan_add_temporary_ssh_access(bad_rules, RUNNER_IP, require_existing_ssh=True)

    def test_unexpected_port_layouts_are_rejected(self) -> None:
        unexpected_layouts = (
            [
                _port(22, [f"{OPERATOR_IP}/32"]),
                _port(80, ["0.0.0.0/0"]),
                _port(443, ["0.0.0.0/0"]),
                _port(5432, ["0.0.0.0/0"]),
            ],
            [_port(22, [f"{OPERATOR_IP}/32"], to_port=23), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])],
            [_port(22, [f"{OPERATOR_IP}/32"], protocol="udp"), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])],
            [_port(80, ["0.0.0.0/0"])],
            [_port(80, ["1.1.1.1/32"]), _port(443, ["0.0.0.0/0"])],
        )
        for layout in unexpected_layouts:
            rules = firewall.normalize_firewall_rules(layout)
            with self.subTest(layout=layout):
                with self.assertRaises(firewall.FirewallValidationError):
                    firewall.plan_replace_ssh_access(rules, OPERATOR_IP)
                with self.assertRaises(firewall.FirewallValidationError):
                    firewall.plan_add_temporary_ssh_access(rules, RUNNER_IP)

        # Temporary access also rejects IPv6 CIDRs and aliases on web ports.
        ipv6_web = firewall.normalize_firewall_rules(
            [_port(80, ["0.0.0.0/0"], ipv6_cidrs=["::/0"]), _port(443, ["0.0.0.0/0"])]
        )
        with self.assertRaises(firewall.FirewallValidationError):
            firewall.plan_add_temporary_ssh_access(ipv6_web, RUNNER_IP)

        alias_web = firewall.normalize_firewall_rules(
            [_port(80, ["0.0.0.0/0"], aliases=["lightsail-connect"]), _port(443, ["0.0.0.0/0"])]
        )
        with self.assertRaises(firewall.FirewallValidationError):
            firewall.plan_add_temporary_ssh_access(alias_web, RUNNER_IP)


class TestFirewallMutationsAndRestoration(support.OfflineTestCase):
    def test_replace_ssh_access_skips_write_when_already_matching(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        current = firewall.normalize_firewall_rules(
            [_port(22, [f"{OPERATOR_IP}/32"]), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        )
        with stubber:
            effective, changed = firewall.replace_ssh_access(client, INSTANCE_NAME, current, OPERATOR_IP)
        self.assertFalse(changed)
        self.assertEqual(effective, current)
        stubber.assert_no_pending_responses()

    def test_replace_ssh_access_waits_for_operation_and_confirms_effective_rules(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        current = firewall.normalize_firewall_rules(
            [_port(22, [f"{RUNNER_IP}/32"]), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        )
        expected_port_infos = [
            {"fromPort": 22, "toPort": 22, "protocol": "tcp", "cidrs": [f"{OPERATOR_IP}/32"]},
            {"fromPort": 80, "toPort": 80, "protocol": "tcp", "cidrs": ["0.0.0.0/0"]},
            {"fromPort": 443, "toPort": 443, "protocol": "tcp", "cidrs": ["0.0.0.0/0"]},
        ]
        stubber.add_response(
            "put_instance_public_ports",
            {"operation": {"id": "op-fw-1", "status": "Started"}},
            {"instanceName": INSTANCE_NAME, "portInfos": expected_port_infos},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-fw-1", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-fw-1"},
        )
        # First read still shows stale runner CIDR; second read shows effective operator CIDR.
        stale_ports = [_port(22, [f"{RUNNER_IP}/32"]), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(stale_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(expected_port_infos)},
            {"instanceName": INSTANCE_NAME},
        )

        with stubber:
            effective, changed = firewall.replace_ssh_access(
                client,
                INSTANCE_NAME,
                current,
                OPERATOR_IP,
                verify_max_attempts=3,
                verify_poll_interval=2.0,
                sleep=self.clock.sleep,
            )

        self.assertTrue(changed)
        self.assertEqual(effective[0].cidrs, (f"{OPERATOR_IP}/32",))
        self.assertEqual(self.clock.sleeps, [2.0])
        stubber.assert_no_pending_responses()

    def test_temporary_ssh_access_restores_on_success_and_on_body_exception(self) -> None:
        original_ports = [_port(22, [f"{OPERATOR_IP}/32"]), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        updated_ports = [
            _port(22, [f"{OPERATOR_IP}/32", f"{RUNNER_IP}/32"]),
            _port(80, ["0.0.0.0/0"]),
            _port(443, ["0.0.0.0/0"]),
        ]
        original_rules = firewall.normalize_firewall_rules(original_ports)

        for should_fail in (False, True):
            with self.subTest(should_fail=should_fail):
                client, stubber = support.make_stubbed_client("lightsail")
                # Pre-mutation identity & rule capture
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                # Open
                stubber.add_response(
                    "put_instance_public_ports",
                    {"operation": {"id": "op-open", "status": "Started"}},
                    {"instanceName": INSTANCE_NAME, "portInfos": updated_ports},
                )
                stubber.add_response(
                    "get_operation",
                    {"operation": {"id": "op-open", "status": "Succeeded", "isTerminal": True}},
                    {"operationId": "op-open"},
                )
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(updated_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                # Pre-restore revalidation + Restore
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(updated_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                stubber.add_response(
                    "put_instance_public_ports",
                    {"operation": {"id": "op-restore", "status": "Started"}},
                    {"instanceName": INSTANCE_NAME, "portInfos": original_ports},
                )
                stubber.add_response(
                    "get_operation",
                    {"operation": {"id": "op-restore", "status": "Completed", "isTerminal": True}},
                    {"operationId": "op-restore"},
                )
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )

                with stubber:
                    if should_fail:
                        with self.assertRaisesRegex(RuntimeError, "ssh setup failed"):
                            with firewall.temporary_ssh_access(
                                client,
                                INSTANCE_NAME,
                                original_rules,
                                RUNNER_IP,
                                require_existing_ssh=True,
                                sleep=self.clock.sleep,
                            ) as active_rules:
                                self.assertEqual(active_rules[0].cidrs, (f"{OPERATOR_IP}/32", f"{RUNNER_IP}/32"))
                                raise RuntimeError("ssh setup failed")
                    else:
                        with firewall.temporary_ssh_access(
                            client,
                            INSTANCE_NAME,
                            original_rules,
                            RUNNER_IP,
                            require_existing_ssh=True,
                            sleep=self.clock.sleep,
                        ) as active_rules:
                            self.assertEqual(active_rules[0].cidrs, (f"{OPERATOR_IP}/32", f"{RUNNER_IP}/32"))
                stubber.assert_no_pending_responses()

    def test_temporary_ssh_access_surfaces_restoration_failure_even_when_deploy_succeeded(self) -> None:
        original_ports = [_port(22, [f"{OPERATOR_IP}/32"]), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        updated_ports = [
            _port(22, [f"{OPERATOR_IP}/32", f"{RUNNER_IP}/32"]),
            _port(80, ["0.0.0.0/0"]),
            _port(443, ["0.0.0.0/0"]),
        ]
        original_rules = firewall.normalize_firewall_rules(original_ports)

        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "put_instance_public_ports",
            {"operation": {"id": "op-open", "status": "Started"}},
            {"instanceName": INSTANCE_NAME, "portInfos": updated_ports},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-open", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-open"},
        )
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(updated_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(updated_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_client_error(
            "put_instance_public_ports",
            service_error_code="ServiceException",
            service_message=f"Restore failed for {OPERATOR_IP} / {RUNNER_IP}",
            http_status_code=500,
            expected_params={"instanceName": INSTANCE_NAME, "portInfos": original_ports},
        )

        deploy_completed = False
        with stubber:
            with self.assertRaises(firewall.FirewallRestoreError) as ctx:
                with firewall.temporary_ssh_access(
                    client,
                    INSTANCE_NAME,
                    original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    sleep=self.clock.sleep,
                ):
                    deploy_completed = True

        self.assertTrue(deploy_completed)
        self.assertIsNone(ctx.exception.original_error)
        self.assertIn("verify ingress", str(ctx.exception).lower())
        self.assertNotIn(OPERATOR_IP, str(ctx.exception))
        self.assertNotIn(RUNNER_IP, str(ctx.exception))
        stubber.assert_no_pending_responses()

    def test_temporary_ssh_access_preserves_original_error_when_restore_also_fails(self) -> None:
        original_ports = [_port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        updated_ports = [_port(22, [f"{RUNNER_IP}/32"]), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        original_rules = firewall.normalize_firewall_rules(original_ports)

        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "put_instance_public_ports",
            {"operation": {"id": "op-open", "status": "Started"}},
            {"instanceName": INSTANCE_NAME, "portInfos": updated_ports},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-open", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-open"},
        )
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(updated_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(updated_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "put_instance_public_ports",
            {"operation": {"id": "op-restore", "status": "Started"}},
            {"instanceName": INSTANCE_NAME, "portInfos": original_ports},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-restore", "status": "Failed", "isTerminal": True}},
            {"operationId": "op-restore"},
        )

        body_error = RuntimeError("activation failed")
        with stubber:
            with self.assertRaises(firewall.FirewallRestoreError) as ctx:
                with firewall.temporary_ssh_access(
                    client,
                    INSTANCE_NAME,
                    original_rules,
                    RUNNER_IP,
                    require_existing_ssh=False,
                    sleep=self.clock.sleep,
                ):
                    raise body_error

        self.assertIs(ctx.exception.original_error, body_error)
        self.assertIn("verify ingress", str(ctx.exception).lower())
        self.assertNotIn(RUNNER_IP, str(ctx.exception))
        stubber.assert_no_pending_responses()

    def test_temporary_ssh_access_noop_when_runner_already_present_and_restores_on_open_verify_failure(self) -> None:
        # No-op when runner /32 is already in port 22.
        already_ports = [
            _port(22, [f"{OPERATOR_IP}/32", f"{RUNNER_IP}/32"]),
            _port(80, ["0.0.0.0/0"]),
            _port(443, ["0.0.0.0/0"]),
        ]
        already_rules = firewall.normalize_firewall_rules(already_ports)
        noop_client, noop_stubber = support.make_stubbed_client("lightsail")
        with noop_stubber:
            with firewall.temporary_ssh_access(
                noop_client,
                INSTANCE_NAME,
                already_rules,
                RUNNER_IP,
                require_existing_ssh=True,
                sleep=self.clock.sleep,
            ) as active:
                self.assertEqual(active, already_rules)
        noop_stubber.assert_no_pending_responses()

        # If effective rule verification times out and delayed visibility shows temporary rules, restore runs.
        original_ports = [_port(22, [f"{OPERATOR_IP}/32"]), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        updated_ports = [
            _port(22, [f"{OPERATOR_IP}/32", f"{RUNNER_IP}/32"]),
            _port(80, ["0.0.0.0/0"]),
            _port(443, ["0.0.0.0/0"]),
        ]
        original_rules = firewall.normalize_firewall_rules(original_ports)
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "put_instance_public_ports",
            {"operation": {"id": "op-open", "status": "Started"}},
            {"instanceName": INSTANCE_NAME, "portInfos": updated_ports},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-open", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-open"},
        )
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        # Recovery polling: first read still original, second read shows temporary rules -> restore runs.
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(updated_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber.add_response(
            "put_instance_public_ports",
            {"operation": {"id": "op-restore", "status": "Started"}},
            {"instanceName": INSTANCE_NAME, "portInfos": original_ports},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-restore", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-restore"},
        )
        stubber.add_response(
            "get_instance",
            {"instance": _instance_with_ports(original_ports)},
            {"instanceName": INSTANCE_NAME},
        )

        with stubber:
            with self.assertRaises(firewall.FirewallOperationError):
                with firewall.temporary_ssh_access(
                    client,
                    INSTANCE_NAME,
                    original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    verify_max_attempts=1,
                    sleep=self.clock.sleep,
                ):
                    self.fail("Body must not execute when opening SSH failed verification")
        stubber.assert_no_pending_responses()


class TestTemporarySshRecovery(support.OfflineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.original_ports = [_port(22, [f"{OPERATOR_IP}/32"]), _port(80, ["0.0.0.0/0"]), _port(443, ["0.0.0.0/0"])]
        self.updated_ports = [
            _port(22, [f"{OPERATOR_IP}/32", f"{RUNNER_IP}/32"]),
            _port(80, ["0.0.0.0/0"]),
            _port(443, ["0.0.0.0/0"]),
        ]
        self.concurrent_ports = [
            _port(22, [f"{SECOND_OPERATOR_IP}/32"]),
            _port(80, ["0.0.0.0/0"]),
            _port(443, ["0.0.0.0/0"]),
        ]
        self.original_rules = firewall.normalize_firewall_rules(self.original_ports)

    def test_read_timeout_immediate_and_delayed_visibility_restores_and_keeps_original_error(self) -> None:
        for delayed_reads in (0, 2):
            with self.subTest(delayed_reads=delayed_reads):
                self.clock.sleeps.clear()
                client, stubber = support.make_stubbed_client("lightsail")
                calls: list[str] = []
                body_ran = False

                # Pre-mutation read + recovery reads + restore confirmation
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                for _ in range(delayed_reads):
                    stubber.add_response(
                        "get_instance",
                        {"instance": _instance_with_ports(self.original_ports)},
                        {"instanceName": INSTANCE_NAME},
                    )
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.updated_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                stubber.add_response(
                    "get_operation",
                    {"operation": {"id": "op-restore", "status": "Succeeded", "isTerminal": True}},
                    {"operationId": "op-restore"},
                )
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )

                orig_get_instance = client.get_instance
                put_count = 0

                def traced_get_instance(**kwargs: Any) -> Any:
                    calls.append("get_instance")
                    return orig_get_instance(**kwargs)

                def fake_put_ports(**kwargs: Any) -> Any:
                    nonlocal put_count
                    put_count += 1
                    calls.append(f"put:{put_count}")
                    if put_count == 1:
                        self.assertEqual(kwargs["portInfos"], self.updated_ports)
                        raise ReadTimeoutError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")
                    self.assertEqual(kwargs["portInfos"], self.original_ports)
                    return {"operation": {"id": "op-restore", "status": "Started"}}

                with (
                    stubber,
                    mock.patch.object(client, "get_instance", side_effect=traced_get_instance),
                    mock.patch.object(client, "put_instance_public_ports", side_effect=fake_put_ports),
                ):
                    with self.assertRaisesRegex(firewall.FirewallOperationError, "transport failure"):
                        with firewall.temporary_ssh_access(
                            client,
                            INSTANCE_NAME,
                            self.original_rules,
                            RUNNER_IP,
                            require_existing_ssh=True,
                            recovery_max_attempts=3,
                            recovery_poll_interval=2.0,
                            sleep=self.clock.sleep,
                        ):
                            body_ran = True

                self.assertFalse(body_ran)
                self.assertEqual(put_count, 2)
                expected_calls = [
                    "get_instance",
                    "put:1",
                    *(["get_instance"] * (delayed_reads + 1)),
                    "put:2",
                    "get_instance",
                ]
                self.assertEqual(calls, expected_calls)
                self.assertEqual(self.clock.sleeps, [2.0] * delayed_reads)
                stubber.assert_no_pending_responses()

    def test_read_timeout_unchanged_rules_polls_bounded_times_and_skips_redundant_write(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        put_calls: list[Any] = []
        body_ran = False

        # 1 pre-mutation read + 3 recovery reads (must not conclude after 1 unchanged read).
        for _ in range(4):
            stubber.add_response(
                "get_instance",
                {"instance": _instance_with_ports(self.original_ports)},
                {"instanceName": INSTANCE_NAME},
            )

        def timeout_put(**kwargs: Any) -> Any:
            put_calls.append(kwargs)
            raise ReadTimeoutError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with stubber, mock.patch.object(client, "put_instance_public_ports", side_effect=timeout_put):
            with self.assertRaisesRegex(firewall.FirewallOperationError, "transport failure"):
                with firewall.temporary_ssh_access(
                    client,
                    INSTANCE_NAME,
                    self.original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    recovery_max_attempts=3,
                    recovery_poll_interval=1.5,
                    sleep=self.clock.sleep,
                ):
                    body_ran = True

        self.assertFalse(body_ran)
        self.assertEqual(len(put_calls), 1)
        self.assertEqual(self.clock.sleeps, [1.5, 1.5])
        stubber.assert_no_pending_responses()

        with self.assertRaises(ValueError):
            with firewall.temporary_ssh_access(
                client,
                INSTANCE_NAME,
                self.original_rules,
                RUNNER_IP,
                recovery_max_attempts=1,
            ):
                pass

    def test_malformed_acknowledgments_recover_if_temporary_rules_appear(self) -> None:
        for bad_ack in (None, {}, {"operation": {}}):
            with self.subTest(bad_ack=bad_ack):
                self.clock.sleeps.clear()
                client, stubber = support.make_stubbed_client("lightsail")
                body_ran = False
                put_count = 0

                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                # Recovery sees original then delayed updated rules -> restores original.
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.updated_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                stubber.add_response(
                    "get_operation",
                    {"operation": {"id": "op-restore", "status": "Succeeded", "isTerminal": True}},
                    {"operationId": "op-restore"},
                )
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )

                def fake_put(**kwargs: Any) -> Any:
                    nonlocal put_count
                    put_count += 1
                    if put_count == 1:
                        return bad_ack
                    self.assertEqual(kwargs["portInfos"], self.original_ports)
                    return {"operation": {"id": "op-restore", "status": "Started"}}

                with stubber, mock.patch.object(client, "put_instance_public_ports", side_effect=fake_put):
                    with self.assertRaises(firewall.FirewallOperationError):
                        with firewall.temporary_ssh_access(
                            client,
                            INSTANCE_NAME,
                            self.original_rules,
                            RUNNER_IP,
                            require_existing_ssh=True,
                            recovery_max_attempts=3,
                            recovery_poll_interval=1.0,
                            sleep=self.clock.sleep,
                        ):
                            body_ran = True

                self.assertFalse(body_ran)
                self.assertEqual(put_count, 2)
                self.assertEqual(self.clock.sleeps, [1.0])
                stubber.assert_no_pending_responses()

    def test_uncertain_opening_with_unreadable_target_or_changed_identity_fails_without_mutating(self) -> None:
        # Case 1: Target becomes unreadable during recovery.
        client1, stubber1 = support.make_stubbed_client("lightsail")
        put_calls1 = 0
        stubber1.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber1.add_client_error("get_instance", service_error_code="AccessDeniedException", http_status_code=403)

        def timeout_put1(**_kwargs: Any) -> Any:
            nonlocal put_calls1
            put_calls1 += 1
            raise ReadTimeoutError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with stubber1, mock.patch.object(client1, "put_instance_public_ports", side_effect=timeout_put1):
            with self.assertRaises(firewall.FirewallRestoreError) as ctx1:
                with firewall.temporary_ssh_access(
                    client1,
                    INSTANCE_NAME,
                    self.original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    sleep=self.clock.sleep,
                ):
                    self.fail("Body must not start after uncertain opening")

        self.assertEqual(put_calls1, 1)
        self.assertIsInstance(ctx1.exception.original_error, firewall.FirewallOperationError)
        self.assertIn("verify ingress", str(ctx1.exception).lower())
        self.assertNotIn(OPERATOR_IP, str(ctx1.exception))
        self.assertNotIn(RUNNER_IP, str(ctx1.exception))
        stubber1.assert_no_pending_responses()

        # Case 2: Replacement host (different ARN) appears during recovery -> never mutate.
        client2, stubber2 = support.make_stubbed_client("lightsail")
        put_calls2 = 0
        stubber2.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.original_ports, arn=INSTANCE_ARN)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber2.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.updated_ports, arn=REPLACEMENT_ARN)},
            {"instanceName": INSTANCE_NAME},
        )

        def timeout_put2(**_kwargs: Any) -> Any:
            nonlocal put_calls2
            put_calls2 += 1
            raise ReadTimeoutError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with stubber2, mock.patch.object(client2, "put_instance_public_ports", side_effect=timeout_put2):
            with self.assertRaises(firewall.FirewallRestoreError) as ctx2:
                with firewall.temporary_ssh_access(
                    client2,
                    INSTANCE_NAME,
                    self.original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    sleep=self.clock.sleep,
                ):
                    self.fail("Body must not start after uncertain opening")

        self.assertEqual(put_calls2, 1)
        self.assertIsInstance(ctx2.exception.original_error, firewall.FirewallOperationError)
        self.assertIn("verify ingress", str(ctx2.exception).lower())
        stubber2.assert_no_pending_responses()

    def test_uncertain_opening_with_concurrent_rule_change_or_failed_restoration_fails_with_restore_error(self) -> None:
        # Case 1: Concurrent rule change by another actor -> never overwrite unexpected rules.
        client1, stubber1 = support.make_stubbed_client("lightsail")
        put_calls1 = 0
        stubber1.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber1.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.concurrent_ports)},
            {"instanceName": INSTANCE_NAME},
        )

        def timeout_put1(**_kwargs: Any) -> Any:
            nonlocal put_calls1
            put_calls1 += 1
            raise ReadTimeoutError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with stubber1, mock.patch.object(client1, "put_instance_public_ports", side_effect=timeout_put1):
            with self.assertRaises(firewall.FirewallRestoreError) as ctx1:
                with firewall.temporary_ssh_access(
                    client1,
                    INSTANCE_NAME,
                    self.original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    sleep=self.clock.sleep,
                ):
                    self.fail("Body must not start after uncertain opening")

        self.assertEqual(put_calls1, 1)
        self.assertIsInstance(ctx1.exception.original_error, firewall.FirewallOperationError)
        self.assertIn("verify ingress", str(ctx1.exception).lower())
        self.assertNotIn(SECOND_OPERATOR_IP, str(ctx1.exception))
        stubber1.assert_no_pending_responses()

        # Case 2: Temporary rules appear after timeout, then restoration write fails.
        client2, stubber2 = support.make_stubbed_client("lightsail")
        put_calls2 = 0
        stubber2.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber2.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.updated_ports)},
            {"instanceName": INSTANCE_NAME},
        )

        def failing_puts(**_kwargs: Any) -> Any:
            nonlocal put_calls2
            put_calls2 += 1
            raise ReadTimeoutError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with stubber2, mock.patch.object(client2, "put_instance_public_ports", side_effect=failing_puts):
            with self.assertRaises(firewall.FirewallRestoreError) as ctx2:
                with firewall.temporary_ssh_access(
                    client2,
                    INSTANCE_NAME,
                    self.original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    sleep=self.clock.sleep,
                ):
                    self.fail("Body must not start after uncertain opening")

        self.assertEqual(put_calls2, 2)
        self.assertIsInstance(ctx2.exception.original_error, firewall.FirewallOperationError)
        self.assertIn("verify ingress", str(ctx2.exception).lower())
        stubber2.assert_no_pending_responses()

    def test_exit_revalidation_skips_redundant_write_and_refuses_drift_or_replacement(self) -> None:
        # Subcase A: Already restored before normal exit and before exceptional exit -> skip redundant write.
        for body_fails in (False, True):
            with self.subTest(case="already_restored", body_fails=body_fails):
                client, stubber = support.make_stubbed_client("lightsail")
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                stubber.add_response(
                    "put_instance_public_ports",
                    {"operation": {"id": "op-open", "status": "Started"}},
                    {"instanceName": INSTANCE_NAME, "portInfos": self.updated_ports},
                )
                stubber.add_response(
                    "get_operation",
                    {"operation": {"id": "op-open", "status": "Succeeded", "isTerminal": True}},
                    {"operationId": "op-open"},
                )
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.updated_ports)},
                    {"instanceName": INSTANCE_NAME},
                )
                # Pre-restore read shows original rules already restored -> no second put_instance_public_ports.
                stubber.add_response(
                    "get_instance",
                    {"instance": _instance_with_ports(self.original_ports)},
                    {"instanceName": INSTANCE_NAME},
                )

                with stubber:
                    if body_fails:
                        with self.assertRaisesRegex(RuntimeError, "deploy boom"):
                            with firewall.temporary_ssh_access(
                                client,
                                INSTANCE_NAME,
                                self.original_rules,
                                RUNNER_IP,
                                require_existing_ssh=True,
                                sleep=self.clock.sleep,
                            ):
                                raise RuntimeError("deploy boom")
                    else:
                        with firewall.temporary_ssh_access(
                            client,
                            INSTANCE_NAME,
                            self.original_rules,
                            RUNNER_IP,
                            require_existing_ssh=True,
                            sleep=self.clock.sleep,
                        ):
                            pass
                stubber.assert_no_pending_responses()

        # Subcase B: Concurrent rule drift before normal exit -> refuse overwrite, raise FirewallRestoreError.
        client_drift, stubber_drift = support.make_stubbed_client("lightsail")
        stubber_drift.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.original_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber_drift.add_response(
            "put_instance_public_ports",
            {"operation": {"id": "op-open", "status": "Started"}},
            {"instanceName": INSTANCE_NAME, "portInfos": self.updated_ports},
        )
        stubber_drift.add_response(
            "get_operation",
            {"operation": {"id": "op-open", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-open"},
        )
        stubber_drift.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.updated_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber_drift.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.concurrent_ports)},
            {"instanceName": INSTANCE_NAME},
        )

        with stubber_drift:
            with self.assertRaises(firewall.FirewallRestoreError) as ctx_drift:
                with firewall.temporary_ssh_access(
                    client_drift,
                    INSTANCE_NAME,
                    self.original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    sleep=self.clock.sleep,
                ):
                    pass
        self.assertIsNone(ctx_drift.exception.original_error)
        self.assertIn("verify ingress", str(ctx_drift.exception).lower())
        stubber_drift.assert_no_pending_responses()

        # Subcase C: Replacement host before exceptional exit -> refuse mutation, retain body error.
        client_repl, stubber_repl = support.make_stubbed_client("lightsail")
        stubber_repl.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.original_ports, arn=INSTANCE_ARN)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber_repl.add_response(
            "put_instance_public_ports",
            {"operation": {"id": "op-open", "status": "Started"}},
            {"instanceName": INSTANCE_NAME, "portInfos": self.updated_ports},
        )
        stubber_repl.add_response(
            "get_operation",
            {"operation": {"id": "op-open", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-open"},
        )
        stubber_repl.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.updated_ports, arn=INSTANCE_ARN)},
            {"instanceName": INSTANCE_NAME},
        )
        stubber_repl.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.updated_ports, arn=REPLACEMENT_ARN)},
            {"instanceName": INSTANCE_NAME},
        )

        body_err = RuntimeError("body failed")
        with stubber_repl:
            with self.assertRaises(firewall.FirewallRestoreError) as ctx_repl:
                with firewall.temporary_ssh_access(
                    client_repl,
                    INSTANCE_NAME,
                    self.original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    sleep=self.clock.sleep,
                ):
                    raise body_err
        self.assertIs(ctx_repl.exception.original_error, body_err)
        self.assertIn("verify ingress", str(ctx_repl.exception).lower())
        stubber_repl.assert_no_pending_responses()

        # Subcase D: Pre-mutation live rules mismatch caller rules -> fails before sending any write.
        client_stale, stubber_stale = support.make_stubbed_client("lightsail")
        stubber_stale.add_response(
            "get_instance",
            {"instance": _instance_with_ports(self.concurrent_ports)},
            {"instanceName": INSTANCE_NAME},
        )
        with stubber_stale:
            with self.assertRaises(firewall.FirewallOperationError):
                with firewall.temporary_ssh_access(
                    client_stale,
                    INSTANCE_NAME,
                    self.original_rules,
                    RUNNER_IP,
                    require_existing_ssh=True,
                    sleep=self.clock.sleep,
                ):
                    self.fail("Body must not run when pre-mutation rules do not match")
        stubber_stale.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
