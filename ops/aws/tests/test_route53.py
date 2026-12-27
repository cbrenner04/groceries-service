from __future__ import annotations

import unittest
from datetime import datetime, timezone
from typing import Any

from botocore.exceptions import EndpointConnectionError

from ops.aws.lib import route53
from ops.aws.tests import support

ZONE_ID = "Z1234567890ABC"
RECORD_NAME = "api-staging.groceries-app.com."
HOST_IP = "52.20.10.5"
OTHER_IP = "52.20.10.99"


def _plain_a_record(ip: str = HOST_IP, *, ttl: int = 60, name: str = RECORD_NAME) -> dict[str, Any]:
    return {
        "Name": name,
        "Type": "A",
        "TTL": ttl,
        "ResourceRecords": [{"Value": ip}],
    }


def _change_info(change_id: str = "/change/C1234567890", status: str = "PENDING") -> dict[str, Any]:
    return {
        "Id": change_id,
        "Status": status,
        "SubmittedAt": datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc),
    }


class TestRoute53Reads(support.OfflineTestCase):
    def test_make_route53_client_uses_us_east_1_timeouts_and_bounded_retries(self) -> None:
        self.assertEqual(route53.DEFAULT_REGION, "us-east-1")
        client = route53.make_route53_client()
        self.assertEqual(client.meta.region_name, "aws-global")
        self.assertEqual(client._request_signer.region_name, "us-east-1")
        self.assertEqual(client.meta.config.connect_timeout, route53.DEFAULT_CONNECT_TIMEOUT)
        self.assertEqual(client.meta.config.read_timeout, route53.DEFAULT_READ_TIMEOUT)
        self.assertEqual(
            client.meta.config.retries,
            {"total_max_attempts": route53.DEFAULT_MAX_ATTEMPTS, "mode": "standard"},
        )

    def test_read_exact_record_handles_exact_absent_and_non_conflicting_txt(self) -> None:
        client, stubber = support.make_stubbed_client("route53")
        stubber.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [
                    _plain_a_record(HOST_IP, ttl=90),
                    {"Name": RECORD_NAME, "Type": "TXT", "TTL": 60, "ResourceRecords": [{"Value": '"v=test"'}]},
                    _plain_a_record(OTHER_IP, ttl=300, name="api.groceries-app.com."),
                ],
                "IsTruncated": False,
                "MaxItems": "100",
            },
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        stubber.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [
                    {"Name": RECORD_NAME, "Type": "TXT", "TTL": 60, "ResourceRecords": [{"Value": '"v=test"'}]},
                    _plain_a_record(OTHER_IP, ttl=60, name="other.groceries-app.com."),
                ],
                "IsTruncated": False,
                "MaxItems": "100",
            },
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )

        with stubber:
            exact = route53.read_exact_record(client, ZONE_ID, RECORD_NAME)
            self.assertEqual(exact.status, route53.RecordStatus.EXACT)
            self.assertEqual(exact.record, route53.PlainARecord(name=RECORD_NAME, ipv4=HOST_IP, ttl=90))

            absent = route53.read_exact_record(client, ZONE_ID, RECORD_NAME)
            self.assertEqual(absent.status, route53.RecordStatus.ABSENT)
            self.assertIsNone(absent.record)

        stubber.assert_no_pending_responses()

    def test_read_exact_record_paginates_to_detect_conflicting_aaaa_or_cname(self) -> None:
        client, stubber = support.make_stubbed_client("route53")
        stubber.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [_plain_a_record(HOST_IP)],
                "IsTruncated": True,
                "NextRecordName": RECORD_NAME,
                "NextRecordType": "AAAA",
                "MaxItems": "100",
            },
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        stubber.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [
                    {"Name": RECORD_NAME, "Type": "AAAA", "TTL": 60, "ResourceRecords": [{"Value": "2001:db8::1"}]}
                ],
                "IsTruncated": True,
                "NextRecordName": "unrelated.groceries-app.com.",
                "NextRecordType": "A",
                "MaxItems": "100",
            },
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "AAAA",
                "MaxItems": "100",
            },
        )

        with stubber:
            result = route53.read_exact_record(client, ZONE_ID, RECORD_NAME)

        self.assertEqual(result.status, route53.RecordStatus.AMBIGUOUS)
        self.assertIsNone(result.record)
        self.assertEqual(len(result.raw_records), 2)
        stubber.assert_no_pending_responses()

    def test_read_exact_record_flags_multiple_alias_weighted_cname_and_health_checked_as_ambiguous(self) -> None:
        ambiguous_sets: list[tuple[str, list[dict[str, Any]]]] = [
            (
                "multiple_values",
                [
                    {
                        "Name": RECORD_NAME,
                        "Type": "A",
                        "TTL": 60,
                        "ResourceRecords": [{"Value": HOST_IP}, {"Value": OTHER_IP}],
                    }
                ],
            ),
            (
                "alias",
                [
                    {
                        "Name": RECORD_NAME,
                        "Type": "A",
                        "AliasTarget": {
                            "HostedZoneId": "Z9999999999",
                            "DNSName": "dualstack.example.com.",
                            "EvaluateTargetHealth": False,
                        },
                    }
                ],
            ),
            (
                "weighted",
                [
                    {
                        "Name": RECORD_NAME,
                        "Type": "A",
                        "TTL": 60,
                        "SetIdentifier": "primary",
                        "Weight": 100,
                        "ResourceRecords": [{"Value": HOST_IP}],
                    }
                ],
            ),
            (
                "health_checked",
                [
                    {
                        "Name": RECORD_NAME,
                        "Type": "A",
                        "TTL": 60,
                        "HealthCheckId": "hc-123",
                        "ResourceRecords": [{"Value": HOST_IP}],
                    }
                ],
            ),
            (
                "cname",
                [
                    {
                        "Name": RECORD_NAME,
                        "Type": "CNAME",
                        "TTL": 60,
                        "ResourceRecords": [{"Value": "other.groceries-app.com."}],
                    }
                ],
            ),
        ]

        for label, record_sets in ambiguous_sets:
            with self.subTest(label=label):
                client, stubber = support.make_stubbed_client("route53")
                stubber.add_response(
                    "list_resource_record_sets",
                    {"ResourceRecordSets": record_sets, "IsTruncated": False, "MaxItems": "100"},
                    {
                        "HostedZoneId": ZONE_ID,
                        "StartRecordName": RECORD_NAME,
                        "StartRecordType": "A",
                        "MaxItems": "100",
                    },
                )
                with stubber:
                    result = route53.read_exact_record(client, ZONE_ID, RECORD_NAME)
                self.assertEqual(result.status, route53.RecordStatus.AMBIGUOUS)
                self.assertIsNone(result.record)
                stubber.assert_no_pending_responses()

    def test_read_exact_record_raises_api_error_on_unreadable_access_denied_or_transport_failure(self) -> None:
        with self.assertRaises(route53.Route53Error):
            route53.read_exact_record(object(), "invalid-zone", RECORD_NAME)

        denied_client, denied_stubber = support.make_stubbed_client("route53")
        denied_stubber.add_client_error(
            "list_resource_record_sets",
            service_error_code="AccessDenied",
            service_message="Access Denied",
            http_status_code=403,
            expected_params={
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        with denied_stubber:
            with self.assertRaises(route53.Route53ApiError):
                route53.read_exact_record(denied_client, ZONE_ID, RECORD_NAME)
        denied_stubber.assert_no_pending_responses()

        class MalformedClient:
            def list_resource_record_sets(self, **_kwargs: Any) -> dict[str, Any]:
                return {"ResourceRecordSets": "not-a-list"}

        with self.assertRaises(route53.Route53ApiError):
            route53.read_exact_record(MalformedClient(), ZONE_ID, RECORD_NAME)

        class TransportClient:
            def list_resource_record_sets(self, **_kwargs: Any) -> dict[str, Any]:
                raise EndpointConnectionError(endpoint_url="https://route53.amazonaws.com")

        with self.assertRaises(route53.Route53ApiError):
            route53.read_exact_record(TransportClient(), ZONE_ID, RECORD_NAME)


class TestRoute53WritesAndPropagation(support.OfflineTestCase):
    def test_create_a_record_creates_when_absent_and_confirms_readback(self) -> None:
        client, stubber = support.make_stubbed_client("route53")
        stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        stubber.add_response(
            "change_resource_record_sets",
            {"ChangeInfo": _change_info("/change/C999", "PENDING")},
            {
                "HostedZoneId": ZONE_ID,
                "ChangeBatch": {
                    "Changes": [{"Action": "CREATE", "ResourceRecordSet": _plain_a_record(HOST_IP, ttl=60)}]
                },
            },
        )
        stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(HOST_IP, ttl=60)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )

        with stubber:
            record, change_id = route53.create_a_record(client, ZONE_ID, HOST_IP, sleep=self.clock.sleep)

        self.assertEqual(record, route53.PlainARecord(name=RECORD_NAME, ipv4=HOST_IP, ttl=60))
        self.assertEqual(change_id, "/change/C999")
        self.assertEqual(self.clock.sleeps, [])
        stubber.assert_no_pending_responses()

    def test_create_a_record_refuses_to_overwrite_existing_or_ambiguous_record_with_no_writes(self) -> None:
        for label, record_sets in (
            ("other_deployment", [_plain_a_record(OTHER_IP)]),
            (
                "cname_conflict",
                [{"Name": RECORD_NAME, "Type": "CNAME", "TTL": 60, "ResourceRecords": [{"Value": "x.example."}]}],
            ),
        ):
            with self.subTest(label=label):
                client, stubber = support.make_stubbed_client("route53")
                stubber.add_response(
                    "list_resource_record_sets",
                    {"ResourceRecordSets": record_sets, "IsTruncated": False, "MaxItems": "100"},
                    {
                        "HostedZoneId": ZONE_ID,
                        "StartRecordName": RECORD_NAME,
                        "StartRecordType": "A",
                        "MaxItems": "100",
                    },
                )
                with stubber:
                    with self.assertRaises(route53.Route53ConflictError):
                        route53.create_a_record(client, ZONE_ID, HOST_IP, sleep=self.clock.sleep)
                stubber.assert_no_pending_responses()

    def test_create_a_record_recovers_from_lost_response_or_racing_create_on_readback(self) -> None:
        class LostResponseClient:
            def __init__(self) -> None:
                self.reads = 0
                self.writes = 0

            def list_resource_record_sets(self, **_kwargs: Any) -> dict[str, Any]:
                self.reads += 1
                if self.reads <= 2:
                    return {"ResourceRecordSets": [], "IsTruncated": False, "MaxItems": "100"}
                return {"ResourceRecordSets": [_plain_a_record(HOST_IP)], "IsTruncated": False, "MaxItems": "100"}

            def change_resource_record_sets(self, **_kwargs: Any) -> dict[str, Any]:
                self.writes += 1
                raise EndpointConnectionError(endpoint_url="https://route53.amazonaws.com")

        lost_client = LostResponseClient()
        record, change_id = route53.create_a_record(
            lost_client,
            ZONE_ID,
            HOST_IP,
            confirm_attempts=5,
            confirm_interval=2.0,
            sleep=self.clock.sleep,
        )
        self.assertEqual(record.ipv4, HOST_IP)
        self.assertIsNone(change_id)
        self.assertEqual(lost_client.writes, 1)
        self.assertEqual(self.clock.sleeps, [2.0])

        # Racing CREATE where another deployment won must fail with conflict.
        race_client, race_stubber = support.make_stubbed_client("route53")
        race_stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        race_stubber.add_client_error(
            "change_resource_record_sets",
            service_error_code="InvalidChangeBatch",
            service_message="RRSet already exists.",
            http_status_code=400,
        )
        race_stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(OTHER_IP)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        with race_stubber:
            with self.assertRaises(route53.Route53ConflictError):
                route53.create_a_record(race_client, ZONE_ID, HOST_IP, sleep=self.clock.sleep)
        race_stubber.assert_no_pending_responses()

    def test_delete_owned_a_record_preserves_exact_ttl_requires_revalidation_and_never_calls_get_change(self) -> None:
        client, stubber = support.make_stubbed_client("route53")
        stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(HOST_IP, ttl=120)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        stubber.add_response(
            "change_resource_record_sets",
            {"ChangeInfo": _change_info("/change/CDELETE", "PENDING")},
            {
                "HostedZoneId": ZONE_ID,
                "ChangeBatch": {
                    "Changes": [{"Action": "DELETE", "ResourceRecordSet": _plain_a_record(HOST_IP, ttl=120)}]
                },
            },
        )
        events: list[str] = []

        with stubber:
            result = route53.delete_owned_a_record(
                client,
                ZONE_ID,
                HOST_IP,
                revalidate=lambda: events.append("revalidated"),
            )

        self.assertEqual(events, ["revalidated"])
        self.assertEqual(result.outcome, route53.DeleteOutcome.DELETED)
        self.assertEqual(result.deleted_record, route53.PlainARecord(name=RECORD_NAME, ipv4=HOST_IP, ttl=120))
        stubber.assert_no_pending_responses()

    def test_delete_owned_a_record_aborts_on_revalidation_ambiguity_or_other_owner(self) -> None:
        # Revalidation failure prevents DELETE write.
        client, stubber = support.make_stubbed_client("route53")
        stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(HOST_IP)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )

        def fail_revalidate() -> None:
            raise RuntimeError("host identity changed")

        with stubber:
            with self.assertRaisesRegex(RuntimeError, "host identity changed"):
                route53.delete_owned_a_record(client, ZONE_ID, HOST_IP, revalidate=fail_revalidate)
        stubber.assert_no_pending_responses()

        # Ambiguous record raises conflict with zero writes.
        amb_client, amb_stubber = support.make_stubbed_client("route53")
        amb_stubber.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [
                    _plain_a_record(HOST_IP),
                    {"Name": RECORD_NAME, "Type": "AAAA", "TTL": 60, "ResourceRecords": [{"Value": "2001:db8::1"}]},
                ],
                "IsTruncated": False,
                "MaxItems": "100",
            },
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        with amb_stubber:
            with self.assertRaises(route53.Route53ConflictError):
                route53.delete_owned_a_record(amb_client, ZONE_ID, HOST_IP)
        amb_stubber.assert_no_pending_responses()

        # Owned by another IP leaves successor untouched with zero writes.
        other_client, other_stubber = support.make_stubbed_client("route53")
        other_stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(OTHER_IP)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        with other_stubber:
            result = route53.delete_owned_a_record(other_client, ZONE_ID, HOST_IP)
        self.assertEqual(result.outcome, route53.DeleteOutcome.OWNED_BY_OTHER)
        self.assertEqual(result.observed_record, route53.PlainARecord(name=RECORD_NAME, ipv4=OTHER_IP, ttl=60))
        other_stubber.assert_no_pending_responses()

    def test_delete_owned_a_record_rereads_after_failed_delete_or_concurrent_replacement(self) -> None:
        # Case 1: replaced by successor between read and delete.
        client, stubber = support.make_stubbed_client("route53")
        stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(HOST_IP)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        stubber.add_client_error(
            "change_resource_record_sets",
            service_error_code="InvalidChangeBatch",
            service_message="Record values did not match.",
            http_status_code=400,
        )
        stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(OTHER_IP)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        with stubber:
            replaced = route53.delete_owned_a_record(client, ZONE_ID, HOST_IP)
        self.assertEqual(replaced.outcome, route53.DeleteOutcome.OWNED_BY_OTHER)
        self.assertEqual(replaced.observed_record.ipv4, OTHER_IP)
        stubber.assert_no_pending_responses()

        # Case 2: record still owned by HOST_IP after failed delete -> error!
        still_client, still_stubber = support.make_stubbed_client("route53")
        still_stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(HOST_IP)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        still_stubber.add_client_error(
            "change_resource_record_sets",
            service_error_code="AccessDenied",
            service_message="Access Denied",
            http_status_code=403,
        )
        still_stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(HOST_IP)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        with still_stubber:
            with self.assertRaises(route53.Route53ApiError):
                route53.delete_owned_a_record(still_client, ZONE_ID, HOST_IP)
        still_stubber.assert_no_pending_responses()

        # Case 3: record disappeared between read and delete -> already absent.
        gone_client, gone_stubber = support.make_stubbed_client("route53")
        gone_stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [_plain_a_record(HOST_IP)], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        gone_stubber.add_client_error(
            "change_resource_record_sets",
            service_error_code="InvalidChangeBatch",
            service_message="Record not found.",
            http_status_code=400,
        )
        gone_stubber.add_response(
            "list_resource_record_sets",
            {"ResourceRecordSets": [], "IsTruncated": False, "MaxItems": "100"},
            {
                "HostedZoneId": ZONE_ID,
                "StartRecordName": RECORD_NAME,
                "StartRecordType": "A",
                "MaxItems": "100",
            },
        )
        with gone_stubber:
            gone = route53.delete_owned_a_record(gone_client, ZONE_ID, HOST_IP)
        self.assertEqual(gone.outcome, route53.DeleteOutcome.ALREADY_ABSENT)
        gone_stubber.assert_no_pending_responses()

    def test_wait_for_propagation_polls_change_and_resolver_separately(self) -> None:
        client, stubber = support.make_stubbed_client("route53")
        stubber.add_response("get_change", {"ChangeInfo": _change_info("/change/C1", "PENDING")}, {"Id": "/change/C1"})
        stubber.add_response("get_change", {"ChangeInfo": _change_info("/change/C1", "INSYNC")}, {"Id": "/change/C1"})

        answers = iter([[], [HOST_IP]])

        def resolve_a(name: str) -> list[str]:
            self.assertEqual(name, RECORD_NAME)
            return next(answers)

        with stubber:
            route53.wait_for_propagation(
                client,
                "/change/C1",
                expected_ipv4=HOST_IP,
                record_name=RECORD_NAME,
                resolve_a=resolve_a,
                max_attempts=5,
                poll_interval=3.0,
                sleep=self.clock.sleep,
            )

        # Attempt 1: PENDING -> sleep; Attempt 2: INSYNC + [] -> sleep; Attempt 3: [HOST_IP] -> done.
        self.assertEqual(self.clock.sleeps, [3.0, 3.0])
        stubber.assert_no_pending_responses()

        timeout_client, timeout_stubber = support.make_stubbed_client("route53")
        timeout_stubber.add_response(
            "get_change", {"ChangeInfo": _change_info("/change/C2", "PENDING")}, {"Id": "/change/C2"}
        )
        timeout_stubber.add_response(
            "get_change", {"ChangeInfo": _change_info("/change/C2", "PENDING")}, {"Id": "/change/C2"}
        )
        with timeout_stubber:
            with self.assertRaises(route53.Route53PropagationError):
                route53.wait_for_propagation(
                    timeout_client,
                    "/change/C2",
                    expected_ipv4=HOST_IP,
                    max_attempts=2,
                    poll_interval=1.0,
                    sleep=self.clock.sleep,
                )
        timeout_stubber.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
