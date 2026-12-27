from __future__ import annotations

import unittest
from datetime import datetime, timezone
from typing import Any

from ops.aws.staging import finalize
from ops.aws.tests import support

RUN_ID = "51983795968-1"
INSTANCE_NAME = f"groceries-staging-{RUN_ID}"
ZONE_ID = "Z0123456789ABCDEF"
HOST_IP = "52.20.10.5"
SUCCESSOR_IP = "54.10.20.30"
EXPIRY = "2026-12-27T12:00:00Z"


def _staging_instance(
    *,
    run_id: str = RUN_ID,
    public_ip: str | None = HOST_IP,
    environment: str = "disposable-staging",
    is_static_ip: bool = False,
    disks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": f"groceries-staging-{run_id}",
        "arn": "arn:aws:lightsail:us-east-1:123456789012:Instance/inst-1",
        "createdAt": datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc),
        "blueprintId": "ubuntu_24_04",
        "bundleId": "micro_3_0",
        "isStaticIp": is_static_ip,
        "privateIpAddress": "172.26.1.10",
        "state": {"code": 16, "name": "running"},
        "tags": [
            {"key": "groceries-environment", "value": environment},
            {"key": "groceries-run-id", "value": run_id},
            {"key": "groceries-expires-at", "value": EXPIRY},
        ],
        "hardware": {"disks": disks or [{"name": "sys", "isSystemDisk": True}]},
    }
    if public_ip is not None:
        payload["publicIpAddress"] = public_ip
    return payload


def _dns_exact(ipv4: str, ttl: int = 60) -> dict[str, Any]:
    return {
        "ResourceRecordSets": [
            {
                "Name": "api-staging.groceries-app.com.",
                "Type": "A",
                "TTL": ttl,
                "ResourceRecords": [{"Value": ipv4}],
            }
        ],
        "IsTruncated": False,
        "MaxItems": "100",
    }


def _dns_absent() -> dict[str, Any]:
    return {"ResourceRecordSets": [], "IsTruncated": False, "MaxItems": "100"}


def _op_started(op_id: str = "op-del") -> dict[str, Any]:
    return {"operations": [{"id": op_id, "status": "Started", "isTerminal": False}]}


def _op_done(op_id: str = "op-del") -> dict[str, Any]:
    return {"operation": {"id": op_id, "status": "Succeeded", "isTerminal": True}}


class TestStagingTeardown(support.OfflineTestCase):
    def test_noninteractive_success_removes_owned_dns_and_deletes_verified_host(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")

        # Initial DNS read -> owned by this run; delete_owned_a_record reads DNS + revalidates host + DELETEs.
        r53_stub.add_response("list_resource_record_sets", _dns_exact(HOST_IP))
        r53_stub.add_response("list_resource_record_sets", _dns_exact(HOST_IP))
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        r53_stub.add_response(
            "change_resource_record_sets",
            {"ChangeInfo": {"Id": "/change/CDEL1", "Status": "PENDING", "SubmittedAt": self.clock.now()}},
        )
        # Confirm DNS is now absent.
        r53_stub.add_response("list_resource_record_sets", _dns_absent())
        # Host delete: recheck ownership, delete_instance, poll operation, poll until NotFoundException.
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        ls_stub.add_response("delete_instance", _op_started(), {"instanceName": INSTANCE_NAME})
        ls_stub.add_response("get_operation", _op_done(), {"operationId": "op-del"})
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        ls_stub.add_client_error("get_instance", service_error_code="NotFoundException", http_status_code=404)

        with ls_stub, r53_stub:
            result = finalize.teardown_staging_run(
                ls_client,
                r53_client,
                run_id=RUN_ID,
                hosted_zone_id=ZONE_ID,
                staging_ipv4=HOST_IP,
                output_file=self.paths.github_output,
                sleep=self.clock.sleep,
            )

        self.assertTrue(result.ok)
        outputs = self.paths.read_github_outputs()
        self.assertEqual(outputs["teardown_ok"], "true")
        self.assertIn("Confirmed staging DNS record is absent", outputs["teardown_note"])
        self.assertIn(f"Deleted Lightsail host for run {RUN_ID}", outputs["teardown_note"])
        ls_stub.assert_no_pending_responses()
        r53_stub.assert_no_pending_responses()

    def test_partial_failure_without_ip_still_deletes_tagged_host_when_dns_absent(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")

        # Instance exists with valid tags, but has no publicIpAddress yet.
        no_ip_instance = _staging_instance(public_ip=None)
        ls_stub.add_response("get_instance", {"instance": no_ip_instance})
        r53_stub.add_response("list_resource_record_sets", _dns_absent())
        # Host deletion proceeds because DNS is confirmed absent.
        ls_stub.add_response("get_instance", {"instance": no_ip_instance})
        ls_stub.add_response("delete_instance", _op_started(), {"instanceName": INSTANCE_NAME})
        ls_stub.add_response("get_operation", _op_done(), {"operationId": "op-del"})
        ls_stub.add_client_error("get_instance", service_error_code="NotFoundException", http_status_code=404)

        with ls_stub, r53_stub:
            result = finalize.teardown_staging_run(
                ls_client,
                r53_client,
                run_id=RUN_ID,
                hosted_zone_id=ZONE_ID,
                staging_ipv4="",
                output_file=self.paths.github_output,
                sleep=self.clock.sleep,
            )

        self.assertTrue(result.ok)
        self.assertEqual(self.paths.read_github_outputs()["teardown_ok"], "true")
        ls_stub.assert_no_pending_responses()
        r53_stub.assert_no_pending_responses()

    def test_partial_failure_without_ip_refuses_deletion_when_dns_present(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")

        ls_stub.add_response("get_instance", {"instance": _staging_instance(public_ip=None)})
        r53_stub.add_response("list_resource_record_sets", _dns_exact(SUCCESSOR_IP))

        with ls_stub, r53_stub:
            result = finalize.teardown_staging_run(
                ls_client,
                r53_client,
                run_id=RUN_ID,
                hosted_zone_id=ZONE_ID,
                staging_ipv4="",
                output_file=self.paths.github_output,
                sleep=self.clock.sleep,
            )

        self.assertFalse(result.ok)
        self.assertEqual(self.paths.read_github_outputs()["teardown_ok"], "false")
        self.assertIn("unknown", result.note)
        ls_stub.assert_no_pending_responses()
        r53_stub.assert_no_pending_responses()

    def test_successor_dns_is_left_untouched_while_old_host_is_deleted(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")

        # Missing IP from provision output -> recovered from Lightsail.
        ls_stub.add_response("get_instance", {"instance": _staging_instance(public_ip=HOST_IP)})
        # DNS already points to a successor IP.
        r53_stub.add_response("list_resource_record_sets", _dns_exact(SUCCESSOR_IP))
        # No Route 53 DELETE call! Only Lightsail delete.
        ls_stub.add_response("get_instance", {"instance": _staging_instance(public_ip=HOST_IP)})
        ls_stub.add_response("delete_instance", _op_started(), {"instanceName": INSTANCE_NAME})
        ls_stub.add_response("get_operation", _op_done(), {"operationId": "op-del"})
        ls_stub.add_client_error("get_instance", service_error_code="NotFoundException", http_status_code=404)

        with ls_stub, r53_stub:
            result = finalize.teardown_staging_run(
                ls_client,
                r53_client,
                run_id=RUN_ID,
                hosted_zone_id=ZONE_ID,
                staging_ipv4="",
                output_file=self.paths.github_output,
                sleep=self.clock.sleep,
            )

        self.assertTrue(result.ok)
        self.assertIn(SUCCESSOR_IP, result.note)
        self.assertIn("leaving the record in place", result.note)
        ls_stub.assert_no_pending_responses()
        r53_stub.assert_no_pending_responses()

    def test_refuses_deletion_on_unknown_ownership_or_unresolved_dns_error(self) -> None:
        # Case 1: Production-tagged host or static IP -> refuses without calling delete_instance.
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")
        r53_stub.add_response("list_resource_record_sets", _dns_absent())
        ls_stub.add_response("get_instance", {"instance": _staging_instance(is_static_ip=True)})

        with ls_stub, r53_stub:
            result = finalize.teardown_staging_run(
                ls_client,
                r53_client,
                run_id=RUN_ID,
                hosted_zone_id=ZONE_ID,
                staging_ipv4=HOST_IP,
                output_file=self.paths.github_output,
                sleep=self.clock.sleep,
            )
        self.assertFalse(result.ok)
        self.assertEqual(self.paths.read_github_outputs()["teardown_ok"], "false")
        ls_stub.assert_no_pending_responses()

        # Case 2: Route 53 API failure -> refuses host deletion.
        ls_c2, ls_s2 = support.make_stubbed_client("lightsail")
        r53_c2, r53_s2 = support.make_stubbed_client("route53")
        r53_s2.add_client_error("list_resource_record_sets", service_error_code="Throttling")

        with ls_s2, r53_s2:
            result2 = finalize.teardown_staging_run(
                ls_c2,
                r53_c2,
                run_id=RUN_ID,
                hosted_zone_id=ZONE_ID,
                staging_ipv4=HOST_IP,
                output_file=self.paths.github_output,
                sleep=self.clock.sleep,
            )
        self.assertFalse(result2.ok)
        self.assertIn("DNS", result2.note)
        ls_s2.assert_no_pending_responses()

    def test_simulated_cancellation_cleanup_failure_reports_false(self) -> None:
        ls_client, ls_stub = support.make_stubbed_client("lightsail")
        r53_client, r53_stub = support.make_stubbed_client("route53")

        r53_stub.add_response("list_resource_record_sets", _dns_absent())
        ls_stub.add_response("get_instance", {"instance": _staging_instance()})
        ls_stub.add_client_error("delete_instance", service_error_code="ServiceException", http_status_code=500)

        with ls_stub, r53_stub:
            result = finalize.teardown_staging_run(
                ls_client,
                r53_client,
                run_id=RUN_ID,
                hosted_zone_id=ZONE_ID,
                staging_ipv4=HOST_IP,
                output_file=self.paths.github_output,
                sleep=self.clock.sleep,
            )

        self.assertFalse(result.ok)
        outputs = self.paths.read_github_outputs()
        self.assertEqual(outputs["teardown_ok"], "false")
        self.assertIn("Failed to delete Lightsail host", outputs["teardown_note"])


if __name__ == "__main__":
    unittest.main()
