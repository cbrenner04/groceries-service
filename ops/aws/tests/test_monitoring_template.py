import re

from support import AWS_DIR, OfflineTestCase


def resource_blocks(template):
    # The template uses two-space indentation for logical resource names.
    resources = template.split("\nResources:\n", 1)[1].split("\nOutputs:\n", 1)[0]
    parts = re.split(r"^  (\w+):\n", resources, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def application_metrics():
    resources = resource_blocks((AWS_DIR / "monitoring.yml").read_text())
    metric_names = ("ServerError", "RailsException")
    event_names = []
    for name in metric_names:
        block = resources[f"{name}Metric"]
        pattern = re.search(r"""^      FilterPattern: '\{ \$\.event = "(\w+)" \}'$""", block, re.MULTILINE)
        if not pattern:
            raise AssertionError(f"Unexpected filter pattern for {name}")
        event_names.append(pattern[1])
    return resources["RepeatedApplicationErrors"], dict(zip(metric_names, event_names, strict=True))


class MonitoringTemplateTest(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.template = (AWS_DIR / "monitoring.yml").read_text()
        self.resources = resource_blocks(self.template)

    def test_every_cloudwatch_alarm_has_one_action_per_state_through_the_same_gate(self):
        alarms = {
            name: block for name, block in self.resources.items() if "Type: AWS::CloudWatch::Alarm\n" in block
        }
        self.assertEqual(set(alarms), {
            "MissingHeartbeat", "RepeatedApplicationErrors", "MailFailures", "SesDeliveryFailures", "BackupFailures",
        })
        for name, block in alarms.items():
            with self.subTest(alarm=name):
                self.assertEqual(re.findall(r"^      \w*Actions:.*$", block, re.MULTILINE), [
                    "      AlarmActions: [!Ref OperatorAlerts]", "      OKActions: [!Ref OperatorAlerts]",
                ])
                self.assertEqual(re.findall(r"^      ActionsEnabled:.*$", block, re.MULTILINE), [
                    "      ActionsEnabled: !If [Notify, true, false]",
                ])
                self.assertEqual(re.findall(r"^    Condition: (\w+)$", block, re.MULTILINE),
                                 ["WatchSesDelivery"] if name == "SesDeliveryFailures" else [])
        self.assertIn('  Notify: !Equals [!Ref Notifications, "enabled"]', self.template)
        self.assertIn('  WatchSesDelivery: !Equals [!Ref MonitorSesDelivery, "enabled"]', self.template)
        self.assertIn('  Notifications:\n    Type: String\n    Default: "disabled"', self.template)
        subscriptions = [block for block in self.resources.values() if "Type: AWS::SNS::Subscription" in block]
        self.assertEqual(len(subscriptions), 1)
        self.assertIn("TopicArn: !Ref OperatorAlerts\n      Protocol: email\n      Endpoint: !Ref OperatorEmail",
                      subscriptions[0])

    def test_lightsail_keeps_both_triggers_and_confirmed_contact_gate(self):
        self.assertIn('  NotifyLightsail: !And [!Condition Notify, !Equals [!Ref LightsailContact, "confirmed"]]',
                      self.template)
        host = self.resources["HostStatus"]
        for line in (
            "Type: AWS::Lightsail::Alarm",
            "Condition: MonitorHost",
            'ContactProtocols: !If [NotifyLightsail, ["Email"], !Ref AWS::NoValue]',
            "NotificationEnabled: !If [NotifyLightsail, true, false]",
            'NotificationTriggers: !If [NotifyLightsail, ["ALARM", "OK"], !Ref AWS::NoValue]',
        ):
            self.assertIn(line, host)

    def test_application_alarm_uses_two_dimensionless_counts_and_their_maximum(self):
        alarm, names = application_metrics()
        self.assertEqual(names, {"ServerError": "server_error", "RailsException": "rails_exception"})
        for name in names:
            block = self.resources[f"{name}Metric"]
            self.assertRegex(block, rf'MetricName: {name}\n          MetricValue: "1"')
            self.assertNotIn("Dimensions", block)
        self.assertIn("Expression: MAX([server,exception])", alarm)
        self.assertIn("EvaluationPeriods: 1", alarm)
        self.assertIn("Threshold: 3", alarm)
        self.assertIn("ComparisonOperator: GreaterThanOrEqualToThreshold", alarm)
        self.assertIn("TreatMissingData: notBreaching", alarm)
        self.assertEqual(re.findall(r"MetricName: (\w+)\n            Period: (\d+)\n            Stat: (\w+)", alarm),
                         [("ServerError", "300", "Sum"), ("RailsException", "300", "Sum")])
