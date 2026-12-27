from __future__ import annotations

import json
import os
from io import StringIO
from unittest import mock

from botocore.exceptions import ClientError

from ops.aws import cli
from ops.aws.lib import firewall, lightsail, route53
from ops.aws.staging import authorize, finalize, host, proxy, stop
from ops.aws.tests import support
from ops.aws.tests.test_finalize import (
    HOST_IP, INSTANCE_NAME, RUN_ID, SUCCESSOR_IP, ZONE_ID,
    _dns_absent, _dns_exact, _op_started, _op_done, _staging_instance,
)

OPERATOR_IP = "8.8.4.4"
DEPLOY_ROLE = "arn:aws:iam::123456789012:role/groceries-staging-deploy"


def not_found() -> ClientError:
    return ClientError({"Error": {"Code": "NotFoundException"}}, "GetInstance")


class TestManagement(support.OfflineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ls = mock.Mock()
        self.dns = mock.Mock()
        self.dns.list_resource_record_sets.return_value = _dns_exact(HOST_IP)
        self.instance = _staging_instance()
        self.web_ports = [
            {"fromPort": port, "toPort": port, "protocol": "tcp", "cidrs": ["0.0.0.0/0"]}
            for port in (80, 443)
        ]
        self.instance["networking"] = {"ports": self.web_ports}
        self.ls.get_instance.return_value = {"instance": self.instance}

    def authorize(self) -> bool:
        return authorize.authorize_run(
            self.ls, self.dns, RUN_ID, ZONE_ID, OPERATOR_IP, now=self.clock.now, sleep=self.clock.sleep,
        )

    def stop(self) -> host.HostDeleteOutcome:
        return stop.stop_run(self.ls, self.dns, RUN_ID, ZONE_ID, sleep=self.clock.sleep)

    def test_authorize_preserves_web_and_repeats_without_write(self) -> None:
        desired = [{"fromPort": 22, "toPort": 22, "protocol": "tcp", "cidrs": [f"{OPERATOR_IP}/32"]}]
        desired += self.web_ports
        effective = {**self.instance, "networking": {"ports": desired}}
        self.ls.get_instance.side_effect = [
            {"instance": self.instance}, {"instance": self.instance}, {"instance": effective},
            {"instance": effective}, {"instance": effective},
        ]
        self.ls.put_instance_public_ports.return_value = _op_started()
        self.ls.get_operation.return_value = _op_done()

        self.assertTrue(self.authorize())
        self.assertFalse(self.authorize())
        self.ls.put_instance_public_ports.assert_called_once_with(instanceName=INSTANCE_NAME, portInfos=desired)
        self.ls.get_operation.assert_called_once_with(operationId="op-del")
        self.ls.tag_resource.assert_not_called()

    def test_authorize_refuses_stale_ownership_or_rules(self) -> None:
        updated = {**self.instance, "arn": "replacement"}
        changed_rules = {**self.instance, "networking": {"ports": self.web_ports[:1]}}
        for changed, error in ((updated, lightsail.LightsailError), (changed_rules, firewall.FirewallError)):
            with self.subTest(changed=changed):
                self.ls.get_instance.side_effect = [{"instance": self.instance}, {"instance": changed}]
                with self.assertRaises(error):
                    self.authorize()
        self.ls.put_instance_public_ports.assert_not_called()

    def test_authorize_refuses_unsafe_hosts_and_dns(self) -> None:
        expired = _staging_instance()
        expired["tags"][-1]["value"] = "2020-01-01T00:00:00Z"
        for instance in (expired, _staging_instance(environment="production"), _staging_instance(
            disks=[{"name": "data", "isSystemDisk": False}],
        )):
            with self.subTest(instance=instance):
                self.ls.get_instance.return_value = {"instance": instance}
                with self.assertRaises(lightsail.LightsailError):
                    self.authorize()

        ambiguous = _dns_exact(HOST_IP)
        ambiguous["ResourceRecordSets"][0]["ResourceRecords"].append({"Value": SUCCESSOR_IP})
        self.ls.get_instance.return_value = {"instance": self.instance}
        self.dns.list_resource_record_sets.return_value = ambiguous
        with self.assertRaises(route53.Route53Error):
            self.authorize()
        self.ls.get_instance.side_effect = not_found()
        with self.assertRaises(lightsail.LightsailError):
            self.authorize()
        self.ls.put_instance_public_ports.assert_not_called()

    def test_authorize_failed_operation_is_unsuccessful(self) -> None:
        self.ls.put_instance_public_ports.return_value = _op_started()
        self.ls.get_operation.return_value = {"operation": {**_op_done()["operation"], "status": "Failed"}}
        with self.assertRaises(firewall.FirewallOperationError):
            self.authorize()
        self.ls.put_instance_public_ports.assert_called_once()

    def test_authorize_times_out_when_ingress_never_changes(self) -> None:
        self.ls.put_instance_public_ports.return_value = _op_started()
        self.ls.get_operation.return_value = _op_done()
        with self.assertRaisesRegex(firewall.FirewallOperationError, "Timed out"):
            self.authorize()
        self.assertEqual(self.clock.sleeps, [3.0] * 19)
        self.ls.put_instance_public_ports.assert_called_once()

    def test_stop_leaves_successor_and_failed_run_teardown_deletes_only_old_host(self) -> None:
        self.dns.list_resource_record_sets.return_value = _dns_exact(SUCCESSOR_IP)
        with self.assertRaises(route53.Route53Error):
            self.stop()
        self.ls.delete_instance.assert_not_called()

        self.ls.get_instance.side_effect = [{"instance": self.instance}, {"instance": self.instance}, not_found()]
        self.ls.delete_instance.return_value = _op_started()
        self.ls.get_operation.return_value = _op_done()
        self.assertTrue(finalize.teardown_staging_run(
            self.ls, self.dns, run_id=RUN_ID, hosted_zone_id=ZONE_ID, sleep=self.clock.sleep,
        ).ok)
        self.ls.delete_instance.assert_called_once_with(instanceName=INSTANCE_NAME)
        self.dns.change_resource_record_sets.assert_not_called()

    def test_stop_retries_after_dns_removed_but_delete_failed(self) -> None:
        self.dns.list_resource_record_sets.side_effect = [_dns_exact(HOST_IP), _dns_absent()]
        self.ls.delete_instance.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteInstance")
        with self.assertRaises(host.HostDeletionError):
            self.stop()
        self.dns.change_resource_record_sets.assert_called_once()
        change = self.dns.change_resource_record_sets.call_args.kwargs["ChangeBatch"]["Changes"]
        self.assertEqual(change, [{
            "Action": "DELETE", "ResourceRecordSet": _dns_exact(HOST_IP)["ResourceRecordSets"][0],
        }])

        self.dns.list_resource_record_sets.side_effect = None
        self.dns.list_resource_record_sets.return_value = _dns_absent()
        self.ls.get_instance.side_effect = [{"instance": self.instance}, {"instance": self.instance}, not_found()]
        self.ls.delete_instance.side_effect = None
        self.ls.delete_instance.return_value = _op_started()
        self.ls.get_operation.return_value = _op_done()
        self.assertEqual(self.stop(), host.HostDeleteOutcome.DELETED)
        self.ls.get_instance.side_effect = not_found()
        self.assertEqual(self.stop(), host.HostDeleteOutcome.ALREADY_ABSENT)
        self.dns.change_resource_record_sets.assert_called_once()
        self.assertEqual(self.ls.delete_instance.call_count, 2)

    def test_stop_refuses_successor_published_during_dns_removal(self) -> None:
        self.dns.list_resource_record_sets.side_effect = [_dns_exact(HOST_IP), _dns_exact(SUCCESSOR_IP)]
        with self.assertRaises(route53.Route53Error):
            self.stop()
        self.dns.change_resource_record_sets.assert_called_once()
        self.ls.delete_instance.assert_not_called()

    def test_stop_refuses_replacement_after_dns_removal(self) -> None:
        self.dns.list_resource_record_sets.side_effect = [_dns_exact(HOST_IP), _dns_absent()]
        replacement = {**self.instance, "arn": "replacement"}
        self.ls.get_instance.side_effect = [
            {"instance": self.instance}, {"instance": self.instance}, {"instance": replacement},
        ]
        with self.assertRaises(host.HostDeletionError):
            self.stop()
        self.ls.delete_instance.assert_not_called()
        self.dns.change_resource_record_sets.assert_called_once()


class TestManagementRequest(support.OfflineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.event = self.paths.tmpdir / "event.json"
        self.attempt = {
            "id": int(RUN_ID.split("-")[0]), "run_attempt": 1, "path": ".github/workflows/run-staging.yml",
            "head_branch": "master", "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
        }
        self.env = {
            "GITHUB_EVENT_PATH": str(self.event), "GITHUB_REPOSITORY": "cbrenner04/groceries-service",
            "DEFAULT_BRANCH": "master", "AWS_STAGING_ROLE_ARN": DEPLOY_ROLE, "AWS_STAGING_HOSTED_ZONE_ID": ZONE_ID,
            "GITHUB_OUTPUT": str(self.paths.github_output),
        }

    def validate(self, action: str, ip: str, **env: str) -> tuple[int, str, str]:
        self.event.write_text(json.dumps({"inputs": {"action": action, "run_id": RUN_ID, "operator_ipv4": ip}}))
        out, err = StringIO(), StringIO()
        with mock.patch.dict(os.environ, self.env | env):
            status = cli.main(["staging", "validate-request"], stdout=out, stderr=err)
        return status, out.getvalue(), err.getvalue()

    def test_success_masks_ip_and_emits_only_safe_outputs(self) -> None:
        response = support.make_completed_process(["gh"], stdout=json.dumps(self.attempt))
        with mock.patch("ops.aws.lib.github.subprocess.run", return_value=response) as gh:
            self.assertEqual(self.validate("authorize", OPERATOR_IP), (0, f"::add-mask::{OPERATOR_IP}\n", ""))
        self.assertTrue(gh.call_args.args[0][-1].endswith("/actions/runs/51983795968/attempts/1"))
        self.assertEqual(self.paths.read_github_outputs(), {"run_id": RUN_ID, "account_id": "123456789012"})

    def test_wrong_attempt_event_branch_path_or_conclusion_is_rejected(self) -> None:
        for key, value in (
            ("id", 1), ("run_attempt", 2), ("path", ".github/workflows/other.yml"), ("head_branch", "other"),
            ("event", "push"), ("status", "in_progress"), ("conclusion", "failure"),
        ):
            response = support.make_completed_process(["gh"], stdout=json.dumps(self.attempt | {key: value}))
            with self.subTest(field=key), mock.patch("ops.aws.lib.github.subprocess.run", return_value=response):
                status, _, err = self.validate("authorize", OPERATOR_IP)
                self.assertNotEqual(status, 0)
                self.assertNotIn(OPERATOR_IP, err)
                self.assertEqual(self.paths.read_github_outputs(), {})

    def test_bad_configuration_and_ip_fail_before_github_or_aws(self) -> None:
        with mock.patch("ops.aws.lib.github.subprocess.run") as gh, mock.patch.object(
            lightsail, "make_lightsail_client",
        ) as aws:
            for action, ip, env in (
                ("authorize", "127.0.0.1", {}),
                ("stop", OPERATOR_IP, {}),
                ("authorize", OPERATOR_IP, {"AWS_STAGING_ROLE_ARN": DEPLOY_ROLE.replace("deploy", "cleanup")}),
                ("authorize", OPERATOR_IP, {"AWS_STAGING_HOSTED_ZONE_ID": "invalid"}),
            ):
                self.assertNotEqual(self.validate(action, ip, **env)[0], 0)
            self.assertEqual(self.paths.read_github_outputs(), {})
            gh.assert_not_called()
            aws.assert_not_called()


class TestLegacyCommands(support.OfflineTestCase):
    def test_host_create_uses_caller_relative_pin_and_preserves_json(self) -> None:
        out, err = StringIO(), StringIO()
        bucket = "test-staging-host-keys"
        result = mock.Mock(instance_id="instance-id", ip=HOST_IP, expiry="2026-12-27T12:00:00Z")
        with mock.patch.object(host, "create_staging_host", return_value=result) as create, mock.patch.object(
            lightsail, "make_lightsail_client",
        ), mock.patch.object(host, "make_s3_client"), mock.patch.dict(os.environ, {
            "AWS_STAGING_HOST_KEY_BUCKET": bucket, "STAGING_KNOWN_HOSTS_FILE": "relative/pin",
        }):
            status = cli.main(
                ["staging", "host", "create", "legacy-run", result.expiry, f"{OPERATOR_IP}/32"],
                cwd=self.paths.tmpdir, stdout=out, stderr=err,
            )
        self.assertEqual(status, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue()), {
            "instance_id": result.instance_id, "ip": HOST_IP, "expiry": result.expiry, "run_id": "legacy-run",
        })
        self.assertEqual(create.call_args.kwargs["known_hosts_path"], self.paths.tmpdir.resolve() / "relative/pin")
        self.assertEqual(create.call_args.kwargs["host_key_bucket"], bucket)
        self.assertEqual(create.call_args.kwargs["bundle"], "nano_3_0")

    def test_dns_publish_verify_and_remove_delegate_to_shared_policies(self) -> None:
        instance = _staging_instance(run_id="legacy-run")
        instance["tags"][-1]["value"] = "2099-12-27T12:00:00Z"
        ls = mock.Mock()
        ls.get_instance.return_value = {"instance": instance}
        dns = mock.Mock()
        with (
            mock.patch.object(lightsail, "make_lightsail_client", return_value=ls),
            mock.patch.object(route53, "make_route53_client", return_value=dns),
            mock.patch.object(route53, "create_a_record", return_value=(mock.Mock(), "/change/TEST")) as create,
            mock.patch.object(route53, "wait_for_propagation") as wait,
            mock.patch.object(proxy, "verify_https_and_cors") as verify,
            mock.patch.object(proxy.shutil, "which", return_value="/usr/bin/dig"),
            mock.patch.object(route53, "delete_owned_a_record") as delete,
            mock.patch.dict(os.environ, {"AWS_STAGING_HOSTED_ZONE_ID": ZONE_ID, "STAGING_IPV4": HOST_IP}),
        ):
            for action in ("publish", "verify", "remove"):
                out, err = StringIO(), StringIO()
                status = cli.main(["staging", "dns", action, "legacy-run"], stdout=out, stderr=err)
                self.assertEqual(status, 0, err.getvalue())
            delete.call_args.kwargs["revalidate"]()
        create.assert_called_once_with(dns, ZONE_ID, HOST_IP)
        wait.assert_called_once_with(dns, "/change/TEST", expected_ipv4=HOST_IP, resolve_a=proxy.default_resolve_a)
        verify.assert_called_once_with(HOST_IP, run_id="legacy-run")
        self.assertEqual(delete.call_args.args, (dns, ZONE_ID, HOST_IP))
        ls.get_instance.assert_called_with(instanceName="groceries-staging-legacy-run")
