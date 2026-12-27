from contextlib import redirect_stderr
from io import StringIO
import json
import os
from unittest import mock

from ops.aws.monitoring import send_monitoring as monitor
from support import OfflineTestCase
from test_monitoring_template import application_metrics


PRIVATE = "synthetic_private_marker"
ROUTE = 'ActionController::RoutingError (No route matches [POST] "/")'
ERROR = f"Store::ReadError ({PRIVATE})"
FAILURE = f"method=POST path=/{PRIVATE} format=json controller=Store action=save status=503"


def request_id(number):
    return f"00000000-0000-0000-0000-{number:012d}"


def rails(message, request=None, prefix=True):
    tag = f"[{request_id(request)}] " if request is not None else ""
    level = "E, [2026-12-26T19:00:00 #41] ERROR -- : " if prefix else ""
    return {"_SYSTEMD_UNIT": "groceries.service", "_PID": "41", "MESSAGE": level + tag + message}


class MonitoringTest(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.state = self.paths.root
        self.credentials = self.paths.home
        self.timestamp = int(self.clock.now().timestamp() * 1000)
        patch = mock.patch.object(monitor.time, "time", return_value=self.timestamp / 1000)
        patch.start()
        self.addCleanup(patch.stop)

    def journal(self, entries, returncode=0):
        journal = mock.MagicMock()
        journal.__enter__.return_value = journal
        journal.wait.return_value = returncode
        journal.stdout = StringIO("".join(
            json.dumps({
                "__CURSOR": f"cursor-{index}", "__REALTIME_TIMESTAMP": (self.timestamp + offset) * 1000,
                **entry,
            }) + "\n" for index, (offset, entry) in enumerate(entries)
        ))
        return journal

    def payloads(self, entries):
        with mock.patch.object(monitor.subprocess, "Popen", return_value=self.journal(entries)):
            events, _ = monitor.collect(None)
        serialized = json.dumps(events)
        self.assertNotIn(PRIVATE, serialized)
        return [json.loads(item["message"]) for item in events]

    def test_routing_burst_and_real_application_metrics(self):
        burst = [(i * 100, rails(ROUTE, i)) for i in range(4)]
        only_routes = self.payloads(burst)
        self.assertEqual(only_routes, [
            {"event": "routing_error", "exception_class": "ActionController::RoutingError"},
        ] * 4)
        alarm, filters = application_metrics()
        self.assertIn("Expression: MAX([server,exception])", alarm)
        self.assertIn("Threshold: 3", alarm)

        for count_5xx, count_exceptions in ((0, 0), (3, 2), (2, 3), (2, 2)):
            with self.subTest(server=count_5xx, exception=count_exceptions):
                fixture = burst + [(500 + i, rails(FAILURE, i)) for i in range(count_5xx)]
                fixture += [(600 + i, rails(ERROR, i + 10)) for i in range(count_exceptions)]
                events = self.payloads(fixture)
                totals = [sum(event["event"] == name for event in events) for name in filters.values()]
                self.assertEqual(totals, [count_5xx, count_exceptions])
                self.assertEqual(max(totals) >= 3, 3 in (count_5xx, count_exceptions))

    def test_class_validation_and_exact_routing_match(self):
        cases = [
            ("ActionController::RoutingError", "routing_error", True),
            ("Other::ActionController::RoutingError", "rails_exception", True),
            ("ActionController::UnrelatedRoutingError", "rails_exception", True),
            ("Errno::ENOENT", "rails_exception", True),
            ("Outer_1::InnerError", "rails_exception", True),
            ("A" * 123 + "Error", "rails_exception", True),
            ("A" * 124 + "Error", "rails_exception", False),
            ("N\N{LATIN SMALL LETTER E WITH ACUTE}sted::ReadError", "rails_exception", False),
        ]
        entries = [(i, rails(f"{name} ({PRIVATE})", i if i % 2 else None, prefix=bool(i % 2)))
                   for i, (name, _, _) in enumerate(cases)]
        self.assertEqual(self.payloads(entries), [
            {"event": event, **({"exception_class": name} if valid else {})}
            for name, event, valid in cases
        ])

    def test_heartbeat_backup_frames_and_smtp_deduplication(self):
        app = self.paths.root / "checkout"
        path = app / "app/models/example.rb"
        path.parent.mkdir(parents=True)
        path.touch()
        frame = f"app/models/example.rb:42:in `{PRIVATE}'"
        mail = f"Failed delivery of mail {PRIVATE} error_class=Net::SMTPFatalError error_message={PRIVATE}"
        smtp = f"Caused by: Net::SMTPFatalError ({PRIVATE})"
        backup = {"_PID": "1", "UNIT": "groceries-backup.service", "MESSAGE_ID": monitor.BACKUP_FAILURE}
        entries = [
            {"_SYSTEMD_UNIT": "groceries-heartbeat.service", "MESSAGE": "heartbeat_ok"},
            {"_SYSTEMD_UNIT": "groceries-heartbeat.service", "MESSAGE": PRIVATE},
            {**backup, "MESSAGE": PRIVATE},
            {**backup, "_PID": "42", "MESSAGE": PRIVATE},
            {"_SYSTEMD_UNIT": "unrelated.service", "MESSAGE": ERROR},
            rails(ROUTE, 1), rails(frame, 1),
            rails(ERROR, 2), rails(frame, 3), rails("lib/missing.rb:10", 2),
            rails(f"/tmp/{PRIVATE}/app/models/example.rb:10", 2),
            *[rails(frame, 2)] * 6,
            rails(mail, 2), rails(smtp, 2), rails(f"actionmailer (8.1.0) lib/action_mailer/{PRIVATE}", 2),
            rails(smtp, 3), rails(mail, 3),
        ]
        with mock.patch.object(monitor, "APP", app):
            self.assertEqual(self.payloads(list(enumerate(entries))), [
                {"event": "heartbeat"}, {"event": "backup_failure"},
                {"event": "routing_error", "exception_class": "ActionController::RoutingError"},
                {"event": "rails_exception", "exception_class": "Store::ReadError"},
                *[{"event": "backtrace", "file": "app/models/example.rb", "line": 42}] * 5,
                {"event": "mail_failure"}, {"event": "mail_failure"},
            ])

    def test_cursor_retry_sorts_cloudwatch_events_and_saves_cursor(self):
        cursor = self.state / "cursor"
        cursor.write_text("old-cursor\n")
        journal = self.journal([(2, rails(FAILURE, 1)), (-900_001, rails(ERROR, 2)), (1, rails(ROUTE, 1))])
        with (
            mock.patch.object(monitor.subprocess, "Popen", side_effect=[self.journal([], 1), journal]) as run,
            mock.patch.object(monitor.boto3, "Session") as session,
        ):
            logs = session.return_value.client.return_value
            logs.put_log_events.return_value = {}
            monitor.send("groceries-monitoring-fixture", self.state, self.credentials)
        self.assertEqual(run.call_count, 2)
        self.assertIn("--after-cursor", run.call_args_list[0].args[0])
        self.assertIn("old-cursor", run.call_args_list[0].args[0])
        self.assertIn("--since=-15 minutes", run.call_args_list[1].args[0])
        self.assertEqual(os.environ["AWS_SHARED_CREDENTIALS_FILE"], str(self.credentials / "aws"))
        self.assertEqual(cursor.read_text(), "cursor-2\n")
        logs.put_log_events.assert_called_once()
        payload = logs.put_log_events.call_args.kwargs
        self.assertEqual(payload["logGroupName"], "/groceries/monitoring/groceries-monitoring-fixture")
        self.assertEqual(payload["logStreamName"], "host")
        self.assertEqual([entry["timestamp"] for entry in payload["logEvents"]],
                         [self.timestamp + 1, self.timestamp + 2])
        self.assertEqual([json.loads(entry["message"]) for entry in payload["logEvents"]], [
            {"event": "routing_error", "exception_class": "ActionController::RoutingError"},
            {"event": "server_error", "status": 503},
        ])
        self.assertNotIn(PRIVATE, json.dumps(payload))
        self.assertNotIn(request_id(1), json.dumps(payload))

    def test_rejected_or_failed_send_leaves_cursor_and_redacts_failure(self):
        cursor = self.state / "cursor"
        cursor.write_text("retained\n")
        for error in (None, RuntimeError(PRIVATE)):
            with (
                self.subTest(error=error),
                mock.patch.dict(os.environ, {
                    "STATE_DIRECTORY": str(self.state), "CREDENTIALS_DIRECTORY": str(self.credentials),
                }),
                mock.patch.object(monitor.subprocess, "Popen", return_value=self.journal([(0, rails(ERROR, 1))])),
                mock.patch.object(monitor.boto3, "Session") as session,
                redirect_stderr(StringIO()) as stderr,
            ):
                put = session.return_value.client.return_value.put_log_events
                put.return_value = {"rejectedLogEventsInfo": {"tooOldLogEventEndIndex": 0}}
                put.side_effect = error
                self.assertEqual(monitor.main(["groceries-monitoring-fixture"]), 1)
                put.assert_called_once()
                self.assertEqual(cursor.read_text(), "retained\n")
                self.assertFalse(cursor.with_suffix(".pending").exists())
                self.assertEqual(stderr.getvalue(), "Groceries monitor could not collect or send events.\n")
