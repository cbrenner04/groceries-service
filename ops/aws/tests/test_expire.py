from __future__ import annotations

import os
from io import StringIO
from typing import Any
from unittest import mock

from botocore.exceptions import ClientError

from ops.aws import cli
from ops.aws.staging import expire
from ops.aws.tests import support
from ops.aws.tests.test_finalize import (
    HOST_IP, SUCCESSOR_IP, ZONE_ID, _dns_absent, _dns_exact, _op_done, _op_started, _staging_instance,
)
from ops.aws.tests.test_manage import not_found


def expired(run_id: str, **kwargs: Any) -> dict[str, Any]:
    instance = _staging_instance(run_id=run_id, **kwargs)
    instance["tags"][-1]["value"] = "2026-12-26T12:00:00Z"
    return instance


class TestExpiry(support.OfflineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ls = mock.Mock()
        self.dns = mock.Mock()
        self.ls.delete_instance.return_value = _op_started()
        self.ls.get_operation.return_value = _op_done()

    def test_pagination_ignores_bad_candidates_and_continues_after_replacement(self) -> None:
        replaced = expired("old-replaced")
        valid = expired("old-rehearsal")
        malformed = expired("malformed")
        malformed["tags"][-1]["value"] = "2026-12-26T12:00:00+00:00"
        production = expired("production", environment="production")
        extra_disk = expired("extra-disk", disks=[{"name": "data", "isSystemDisk": False}])
        self.ls.get_instances.side_effect = [
            {"instances": [replaced, _staging_instance(), malformed], "nextPageToken": "page2"},
            {"instances": [production, extra_disk, valid]},
        ]
        self.ls.get_instance.side_effect = [
            {"instance": {**replaced, "arn": "replacement"}},
            {"instance": valid}, not_found(),
        ]
        self.dns.list_resource_record_sets.return_value = _dns_exact(SUCCESSOR_IP)

        result = expire.expire_runs(self.ls, self.dns, ZONE_ID, now=self.clock.now, sleep=self.clock.sleep)

        self.assertEqual(result.failed, ("old-replaced", "extra-disk"))
        self.assertEqual(result.cleaned, ("old-rehearsal",))
        self.assertEqual(self.ls.get_instances.call_args_list, [mock.call(), mock.call(pageToken="page2")])
        self.ls.delete_instance.assert_called_once_with(instanceName=valid["name"])
        self.dns.change_resource_record_sets.assert_not_called()
        self.dns.get_change.assert_not_called()

    def test_retries_after_dns_deleted_and_instance_api_failed(self) -> None:
        instance = expired("old-rehearsal")
        self.ls.get_instances.return_value = {"instances": [instance]}
        self.ls.get_instance.return_value = {"instance": instance}
        self.dns.list_resource_record_sets.return_value = _dns_exact(HOST_IP, ttl=90)
        self.ls.delete_instance.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteInstance")

        first = expire.expire_runs(self.ls, self.dns, ZONE_ID, now=self.clock.now, sleep=self.clock.sleep)
        self.assertEqual(first.failed, ("old-rehearsal",))
        self.dns.change_resource_record_sets.assert_called_once_with(
            HostedZoneId=ZONE_ID,
            ChangeBatch={"Changes": [{"Action": "DELETE", "ResourceRecordSet": {
                "Name": "api-staging.groceries-app.com.", "Type": "A", "TTL": 90,
                "ResourceRecords": [{"Value": HOST_IP}],
            }}]},
        )

        self.dns.list_resource_record_sets.return_value = _dns_absent()
        self.ls.get_instance.side_effect = [{"instance": instance}, not_found()]
        self.ls.delete_instance.side_effect = None
        second = expire.expire_runs(self.ls, self.dns, ZONE_ID, now=self.clock.now, sleep=self.clock.sleep)
        self.assertEqual(second.failed, ())
        self.assertEqual(second.cleaned, ("old-rehearsal",))
        self.assertEqual(self.dns.change_resource_record_sets.call_count, 1)
        self.dns.get_change.assert_not_called()

    def test_cli_returns_nonzero_for_partial_expiry_failure(self) -> None:
        with mock.patch.object(expire, "expire_runs", return_value=expire.ExpiryResult(
            cleaned=("old-cleaned",), failed=("old-failed",),
        )), mock.patch("ops.aws.lib.lightsail.make_lightsail_client"), mock.patch(
            "ops.aws.lib.route53.make_route53_client",
        ):
            with mock.patch.dict(os.environ, {
                "AWS_STAGING_ROLE_ARN": "arn:aws:iam::123456789012:role/groceries-staging-cleanup",
                "AWS_STAGING_HOSTED_ZONE_ID": ZONE_ID,
            }):
                out, err = StringIO(), StringIO()
                self.assertEqual(cli.main(["staging", "expire"], stdout=out, stderr=err), 1)
            self.assertIn("old-cleaned", out.getvalue())
            self.assertIn("old-failed", err.getvalue())


    def test_cleanup_role_preflight_rejects_deployment_role_and_bad_zone(self) -> None:
        for role, zone, status in (
            ("cleanup", "invalid", 2),
            ("deploy", ZONE_ID, 2),
            ("cleanup", ZONE_ID, 0),
        ):
            with self.subTest(role=role, zone=zone), mock.patch.dict(os.environ, {
                "AWS_STAGING_ROLE_ARN": f"arn:aws:iam::123456789012:role/groceries-staging-{role}",
                "AWS_STAGING_HOSTED_ZONE_ID": zone,
                "GITHUB_OUTPUT": str(self.paths.github_output),
            }), mock.patch("ops.aws.lib.lightsail.make_lightsail_client") as aws:
                result = cli.main(["staging", "validate-cleanup"], stdout=StringIO(), stderr=StringIO())
                self.assertEqual(result, status)
                aws.assert_not_called()
        self.assertEqual(self.paths.read_github_outputs(), {"account_id": "123456789012"})
