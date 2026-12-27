from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from typing import Any

from botocore.exceptions import EndpointConnectionError

from ops.aws.lib import lightsail
from ops.aws.tests import support


def _make_staging_instance(
    *,
    run_id: str = "51983795968-1",
    name: str | None = None,
    arn: str = "arn:aws:lightsail:us-east-1:123456789012:Instance/abc-123",
    state: str = "running",
    public_ip: str | None = "52.20.10.5",
    private_ip: str | None = "172.26.1.10",
    is_static_ip: bool = False,
    expires_at: str = "2026-12-27T12:00:00Z",
    environment: str = "disposable-staging",
    tags: list[dict[str, str]] | None = None,
    disks: list[dict[str, Any]] | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    instance_name = name if name is not None else f"groceries-staging-{run_id}"
    resolved_tags = (
        tags
        if tags is not None
        else [
            {"key": "groceries-expires-at", "value": expires_at},
            {"key": "groceries-environment", "value": environment},
            {"key": "groceries-run-id", "value": run_id},
        ]
    )
    resolved_disks = (
        disks
        if disks is not None
        else [
            {
                "name": f"{instance_name}-system",
                "isSystemDisk": True,
                "createdAt": created_at or datetime(2026, 12, 26, 11, 0, 0, tzinfo=timezone.utc),
            }
        ]
    )
    payload: dict[str, Any] = {
        "name": instance_name,
        "arn": arn,
        "createdAt": created_at or datetime(2026, 12, 26, 11, 0, 0, tzinfo=timezone.utc),
        "blueprintId": "ubuntu_24_04",
        "bundleId": "micro_3_0",
        "isStaticIp": is_static_ip,
        "state": {"code": 16 if state == "running" else 80, "name": state},
        "tags": resolved_tags,
        "hardware": {"disks": resolved_disks},
    }
    if public_ip is not None:
        payload["publicIpAddress"] = public_ip
    if private_ip is not None:
        payload["privateIpAddress"] = private_ip
    return payload


class TestLightsailClientAndReads(support.OfflineTestCase):
    def test_make_lightsail_client_uses_us_east_1_timeouts_and_bounded_retries(self) -> None:
        client = lightsail.make_lightsail_client()
        self.assertEqual(client.meta.region_name, "us-east-1")
        self.assertEqual(client.meta.config.connect_timeout, lightsail.DEFAULT_CONNECT_TIMEOUT)
        self.assertEqual(client.meta.config.read_timeout, lightsail.DEFAULT_READ_TIMEOUT)
        self.assertEqual(
            client.meta.config.retries,
            {"total_max_attempts": lightsail.DEFAULT_MAX_ATTEMPTS, "mode": "standard"},
        )

    def test_get_instance_distinguishes_found_missing_access_denied_and_transport_error(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        instance = _make_staging_instance()
        stubber.add_response(
            "get_instance",
            {"instance": instance},
            {"instanceName": "groceries-staging-51983795968-1"},
        )
        stubber.add_client_error(
            "get_instance",
            service_error_code="NotFoundException",
            service_message="The Instance does not exist.",
            http_status_code=404,
            expected_params={"instanceName": "groceries-staging-missing"},
        )
        stubber.add_client_error(
            "get_instance",
            service_error_code="AccessDeniedException",
            service_message="User is not authorized.",
            http_status_code=403,
            expected_params={"instanceName": "groceries-staging-denied"},
        )
        stubber.add_client_error(
            "get_instance",
            service_error_code="ServiceException",
            service_message="Internal error.",
            http_status_code=500,
            expected_params={"instanceName": "groceries-staging-500"},
        )

        with stubber:
            found = lightsail.get_instance(client, "groceries-staging-51983795968-1")
            self.assertEqual(found.status, lightsail.InstanceLookupStatus.FOUND)
            self.assertEqual(found.instance, instance)

            missing = lightsail.get_instance(client, "groceries-staging-missing")
            self.assertEqual(missing.status, lightsail.InstanceLookupStatus.MISSING)
            self.assertIsNone(missing.instance)

            with self.assertRaises(lightsail.LightsailApiError):
                lightsail.get_instance(client, "groceries-staging-denied")

            with self.assertRaises(lightsail.LightsailApiError):
                lightsail.get_instance(client, "groceries-staging-500")

        stubber.assert_no_pending_responses()

        class TransportFailureClient:
            def get_instance(self, **_kwargs: Any) -> dict[str, Any]:
                raise EndpointConnectionError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with self.assertRaises(lightsail.LightsailApiError):
            lightsail.get_instance(TransportFailureClient(), "groceries-staging-51983795968-1")

    def test_get_instance_rejects_malformed_response_without_instance_key(self) -> None:
        class EmptyResponseClient:
            def get_instance(self, **_kwargs: Any) -> dict[str, Any]:
                return {}

        with self.assertRaises(lightsail.LightsailApiError):
            lightsail.get_instance(EmptyResponseClient(), "groceries-staging-51983795968-1")

    def test_list_instances_paginates_all_pages_in_order(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        first = _make_staging_instance(run_id="smoke-1")
        second = _make_staging_instance(run_id="smoke-2")
        third = _make_staging_instance(run_id="smoke-3")

        stubber.add_response("get_instances", {"instances": [first], "nextPageToken": "page-2"}, {})
        stubber.add_response(
            "get_instances",
            {"instances": [second], "nextPageToken": "page-3"},
            {"pageToken": "page-2"},
        )
        stubber.add_response("get_instances", {"instances": [third]}, {"pageToken": "page-3"})

        with stubber:
            results = lightsail.list_instances(client)
        self.assertEqual([item["name"] for item in results], [first["name"], second["name"], third["name"]])
        stubber.assert_no_pending_responses()

    def test_list_instances_rejects_repeated_token_access_denied_and_transport_error(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response("get_instances", {"instances": [], "nextPageToken": "loop"}, {})
        stubber.add_response("get_instances", {"instances": [], "nextPageToken": "loop"}, {"pageToken": "loop"})
        with stubber:
            with self.assertRaises(lightsail.LightsailApiError):
                lightsail.list_instances(client)
        stubber.assert_no_pending_responses()

        denied_client, denied_stubber = support.make_stubbed_client("lightsail")
        denied_stubber.add_client_error(
            "get_instances",
            service_error_code="AccessDeniedException",
            service_message="Denied",
            http_status_code=403,
            expected_params={},
        )
        with denied_stubber:
            with self.assertRaises(lightsail.LightsailApiError):
                lightsail.list_instances(denied_client)
        denied_stubber.assert_no_pending_responses()

        class BrokenClient:
            def get_instances(self, **_kwargs: Any) -> dict[str, Any]:
                raise EndpointConnectionError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with self.assertRaises(lightsail.LightsailApiError):
            lightsail.list_instances(BrokenClient())


class TestLightsailOperationPolling(support.OfflineTestCase):
    def test_wait_for_operations_handles_single_pending_then_succeeded(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-single", "status": "Started", "isTerminal": False}},
            {"operationId": "op-single"},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-single", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-single"},
        )

        with stubber:
            operations = lightsail.wait_for_operations(
                client,
                {"operation": {"id": "op-single", "status": "Started"}},
                max_attempts=5,
                poll_interval=3.0,
                sleep=self.clock.sleep,
            )

        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["status"], "Succeeded")
        self.assertEqual(self.clock.sleeps, [3.0])
        stubber.assert_no_pending_responses()

    def test_wait_for_operations_handles_plural_succeeded_and_completed_in_order(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-1", "status": "Succeeded", "isTerminal": True}},
            {"operationId": "op-1"},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-2", "status": "Started", "isTerminal": False}},
            {"operationId": "op-2"},
        )
        stubber.add_response(
            "get_operation",
            {"operation": {"id": "op-2", "status": "Completed", "isTerminal": True}},
            {"operationId": "op-2"},
        )

        with stubber:
            operations = lightsail.wait_for_operations(
                client,
                {"operations": [{"id": "op-1"}, {"id": "op-2"}]},
                max_attempts=5,
                poll_interval=2.0,
                sleep=self.clock.sleep,
            )

        self.assertEqual([op["id"] for op in operations], ["op-1", "op-2"])
        self.assertEqual(self.clock.sleeps, [2.0])
        stubber.assert_no_pending_responses()

    def test_wait_for_operations_rejects_missing_operation_id_without_polling(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        invalid_payloads: list[dict[str, Any]] = [
            {},
            {"operations": []},
            {"operation": {}},
            {"operation": {"id": ""}},
            {"operations": [{"id": "op-1"}, {"status": "Started"}]},
        ]
        with stubber:
            for payload in invalid_payloads:
                with self.subTest(payload=payload):
                    with self.assertRaises(lightsail.LightsailOperationError):
                        lightsail.wait_for_operations(client, payload, sleep=self.clock.sleep)
        self.assertEqual(self.clock.sleeps, [])
        stubber.assert_no_pending_responses()

    def test_wait_for_operations_fails_on_terminal_failure_timeout_access_denied_and_transport_error(self) -> None:
        client, stubber = support.make_stubbed_client("lightsail")
        stubber.add_response(
            "get_operation",
            {
                "operation": {
                    "id": "op-fail",
                    "status": "Failed",
                    "isTerminal": True,
                    "errorCode": "OperationFailureException",
                }
            },
            {"operationId": "op-fail"},
        )
        with stubber:
            with self.assertRaises(lightsail.LightsailOperationError):
                lightsail.wait_for_operations(
                    client,
                    {"operations": [{"id": "op-fail"}, {"id": "op-never-polled"}]},
                    max_attempts=3,
                    poll_interval=1.5,
                    sleep=self.clock.sleep,
                )
        stubber.assert_no_pending_responses()

        timeout_client, timeout_stubber = support.make_stubbed_client("lightsail")
        for _ in range(3):
            timeout_stubber.add_response(
                "get_operation",
                {"operation": {"id": "op-slow", "status": "Started", "isTerminal": False}},
                {"operationId": "op-slow"},
            )
        with timeout_stubber:
            with self.assertRaises(lightsail.LightsailOperationError):
                lightsail.wait_for_operations(
                    timeout_client,
                    {"operation": {"id": "op-slow"}},
                    max_attempts=3,
                    poll_interval=3.0,
                    sleep=self.clock.sleep,
                )
        self.assertEqual(self.clock.sleeps, [3.0, 3.0])
        timeout_stubber.assert_no_pending_responses()

        denied_client, denied_stubber = support.make_stubbed_client("lightsail")
        denied_stubber.add_client_error(
            "get_operation",
            service_error_code="AccessDeniedException",
            service_message="Denied",
            http_status_code=403,
            expected_params={"operationId": "op-denied"},
        )
        with denied_stubber:
            with self.assertRaises(lightsail.LightsailApiError):
                lightsail.wait_for_operations(denied_client, {"operation": {"id": "op-denied"}}, sleep=self.clock.sleep)
        denied_stubber.assert_no_pending_responses()

        class BrokenOpClient:
            def get_operation(self, **_kwargs: Any) -> dict[str, Any]:
                raise EndpointConnectionError(endpoint_url="https://lightsail.us-east-1.amazonaws.com")

        with self.assertRaises(lightsail.LightsailApiError):
            lightsail.wait_for_operations(BrokenOpClient(), {"operation": {"id": "op-net"}}, sleep=self.clock.sleep)


class TestLightsailOwnershipAndSerialization(support.OfflineTestCase):
    def test_general_and_github_run_attempt_grammars_are_distinct(self) -> None:
        self.assertEqual(lightsail.validate_general_run_id("smoke-test-1"), "smoke-test-1")
        self.assertEqual(lightsail.validate_general_run_id("51983795968-1"), "51983795968-1")
        self.assertEqual(lightsail.validate_general_run_id("a" * 40), "a" * 40)

        for bad_general in ("", "-bad", "Upper-1", "under_score", "a" * 41, "bad space", "smoke-1\n"):
            with self.subTest(bad_general=bad_general):
                with self.assertRaises(lightsail.LightsailOwnershipError):
                    lightsail.validate_general_run_id(bad_general)

        self.assertEqual(lightsail.validate_github_run_attempt_id("51983795968-1"), "51983795968-1")
        self.assertEqual(lightsail.validate_github_run_attempt_id("1-1"), "1-1")
        self.assertEqual(lightsail.validate_github_run_attempt_id("1" * 30 + "-" + "9" * 9), "1" * 30 + "-" + "9" * 9)

        for bad_attempt in ("smoke-test-1", "0-1", "123-0", "123", "123-1-2", "1" * 31 + "-" + "9" * 9, "", "123-1\n"):
            with self.subTest(bad_attempt=bad_attempt):
                with self.assertRaises(lightsail.LightsailOwnershipError):
                    lightsail.validate_github_run_attempt_id(bad_attempt)

    def test_parse_utc_timestamp_is_strict(self) -> None:
        parsed = lightsail.parse_utc_timestamp("2026-12-27T12:00:00Z")
        self.assertEqual(parsed, datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc))

        malformed = (
            "2026-12-27T12:00:00+00:00",
            "2026-12-27T12:00:00.000Z",
            "2026-12-27 12:00:00Z",
            "2026-12-27T12:00:00z",
            "2026-02-30T12:00:00Z",
            "2026-12-27",
            "",
            "not-a-date",
        )
        for raw in malformed:
            with self.subTest(raw=raw):
                with self.assertRaises(lightsail.LightsailOwnershipError):
                    lightsail.parse_utc_timestamp(raw)

    def test_extract_staging_ownership_preserves_arn_and_original_tags(self) -> None:
        instance = _make_staging_instance(
            run_id="smoke-1",
            tags=[
                {"key": "groceries-run-id", "value": "smoke-1"},
                {"key": "groceries-expires-at", "value": "2026-12-27T12:00:00Z"},
                {"key": "groceries-environment", "value": "disposable-staging"},
            ],
        )
        ownership = lightsail.extract_staging_ownership(
            instance,
            expected_run_id="smoke-1",
            require_running=True,
            require_unexpired=True,
            now=self.clock.now(),
        )
        self.assertEqual(ownership.arn, instance["arn"])
        self.assertEqual(ownership.name, "groceries-staging-smoke-1")
        self.assertEqual(ownership.run_id, "smoke-1")
        self.assertEqual(ownership.public_ip, "52.20.10.5")
        self.assertEqual(ownership.private_ip, "172.26.1.10")
        self.assertFalse(ownership.is_expired(self.clock.now()))
        self.assertTrue(ownership.is_expired(datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)))
        self.assertEqual(
            ownership.original_tags,
            (
                ("groceries-environment", "disposable-staging"),
                ("groceries-expires-at", "2026-12-27T12:00:00Z"),
                ("groceries-run-id", "smoke-1"),
            ),
        )

    def test_extract_staging_ownership_rejects_duplicate_tags_static_ip_data_disks_and_bad_expiry(self) -> None:
        duplicate_tags = _make_staging_instance(
            tags=[
                {"key": "groceries-environment", "value": "disposable-staging"},
                {"key": "groceries-environment", "value": "disposable-staging"},
                {"key": "groceries-run-id", "value": "51983795968-1"},
                {"key": "groceries-expires-at", "value": "2026-12-27T12:00:00Z"},
            ]
        )
        with self.assertRaises(lightsail.LightsailOwnershipError):
            lightsail.extract_staging_ownership(duplicate_tags)

        static_ip_instance = _make_staging_instance(is_static_ip=True)
        with self.assertRaises(lightsail.LightsailOwnershipError):
            lightsail.extract_staging_ownership(static_ip_instance)

        data_disk_instance = _make_staging_instance(
            disks=[
                {"name": "sys", "isSystemDisk": True},
                {"name": "extra-data", "isSystemDisk": False},
            ]
        )
        with self.assertRaises(lightsail.LightsailOwnershipError):
            lightsail.extract_staging_ownership(data_disk_instance)

        bad_expiry_instance = _make_staging_instance(expires_at="2026-12-27T12:00:00+00:00")
        with self.assertRaises(lightsail.LightsailOwnershipError):
            lightsail.extract_staging_ownership(bad_expiry_instance)

        prod_instance = _make_staging_instance(environment="production")
        with self.assertRaises(lightsail.LightsailOwnershipError):
            lightsail.extract_staging_ownership(prod_instance)

        general_on_github_mode = _make_staging_instance(run_id="smoke-1")
        with self.assertRaises(lightsail.LightsailOwnershipError):
            lightsail.extract_staging_ownership(general_on_github_mode, github_run_attempt=True)

        expired_instance = _make_staging_instance(expires_at="2026-12-26T12:00:00Z")
        with self.assertRaises(lightsail.LightsailOwnershipError):
            lightsail.extract_staging_ownership(expired_instance, require_unexpired=True, now=self.clock.now())

        stopped_instance = _make_staging_instance(state="stopped")
        with self.assertRaises(lightsail.LightsailOwnershipError):
            lightsail.extract_staging_ownership(stopped_instance, require_running=True)

    def test_confirm_staging_identity_rejects_stale_arn_ip_tags_or_attachments(self) -> None:
        original_instance = _make_staging_instance(run_id="51983795968-1")
        expected = lightsail.extract_staging_ownership(original_instance, github_run_attempt=True)

        confirmed = lightsail.confirm_staging_identity(
            expected,
            original_instance,
            github_run_attempt=True,
            require_running=True,
            require_unexpired=True,
            now=self.clock.now(),
        )
        self.assertEqual(confirmed, expected)

        stale_variants = (
            _make_staging_instance(
                run_id="51983795968-1",
                arn="arn:aws:lightsail:us-east-1:123456789012:Instance/replaced-999",
            ),
            _make_staging_instance(run_id="51983795968-1", public_ip="52.20.10.99"),
            _make_staging_instance(
                run_id="51983795968-1",
                tags=[
                    {"key": "groceries-environment", "value": "disposable-staging"},
                    {"key": "groceries-run-id", "value": "51983795968-1"},
                    {"key": "groceries-expires-at", "value": "2026-12-27T12:00:00Z"},
                    {"key": "extra-tag", "value": "unexpected"},
                ],
            ),
            _make_staging_instance(run_id="51983795968-1", is_static_ip=True),
            _make_staging_instance(
                run_id="51983795968-1",
                disks=[{"name": "sys", "isSystemDisk": True}, {"name": "data", "isSystemDisk": False}],
            ),
        )
        for stale in stale_variants:
            with self.subTest(arn=stale["arn"], ip=stale.get("publicIpAddress"), tags=stale["tags"]):
                with self.assertRaises(lightsail.LightsailOwnershipError):
                    lightsail.confirm_staging_identity(expected, stale, github_run_attempt=True)

    def test_serialize_instance_json_handles_boto3_datetimes_for_host_programs(self) -> None:
        created = datetime(2026, 12, 26, 11, 30, 45, tzinfo=timezone.utc)
        instance = _make_staging_instance(run_id="51983795968-1", created_at=created)

        serialized = lightsail.serialize_instance_json(instance)
        decoded = json.loads(serialized)

        self.assertIn("instance", decoded)
        self.assertEqual(decoded["instance"]["name"], "groceries-staging-51983795968-1")
        self.assertEqual(decoded["instance"]["privateIpAddress"], "172.26.1.10")
        self.assertEqual(decoded["instance"]["createdAt"], "2026-12-26T11:30:45Z")
        self.assertEqual(decoded["instance"]["hardware"]["disks"][0]["createdAt"], "2026-12-26T11:30:45Z")

        with self.assertRaises(TypeError):
            lightsail.serialize_instance_json({"bad": object()})


if __name__ == "__main__":
    unittest.main()
