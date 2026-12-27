from __future__ import annotations

import base64
import copy
from contextlib import contextmanager
from unittest import mock

from ops.aws import cli
from ops.aws.lib import artifacts, firewall, lightsail, ssh
from ops.aws.release import deploy, targets
from ops.aws.tests.support import OfflineTestCase, make_completed_process
from ops.aws.tests.test_artifacts import COMMIT, RELEASE, REPOSITORY

OLD_COMMIT = "b" * 40
IP = "8.8.4.4"
RUNNER_IP = "1.1.1.1"
PIN = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"x" * 32).decode()
EXPIRY = "2026-12-27T00:00:00Z"
REHEARSAL_RUN = "124-1"
ACCOUNT = "123456789012"


def instance_config(production=False):
    name = "groceries-production" if production else f"groceries-staging-{REHEARSAL_RUN}"
    tags = {"groceries-environment": "production"} if production else {
        "groceries-environment": "disposable-staging", "groceries-run-id": REHEARSAL_RUN,
        "groceries-expires-at": EXPIRY,
    }
    return {
        "name": name, "arn": f"arn:aws:lightsail:us-east-1:{ACCOUNT}:Instance/abc", "state": {"name": "running"},
        "blueprintId": "ubuntu_24_04", "bundleId": "micro_3_0", "publicIpAddress": IP, "isStaticIp": production,
        "tags": [{"key": key, "value": value} for key, value in tags.items()],
        "hardware": {"disks": [{"isSystemDisk": True}]},
        "networking": {"ports": [
            {"fromPort": port, "toPort": port, "protocol": "tcp", "cidrs": [cidr]}
            for port, cidr in ((22, "9.9.9.9/32"), (80, "0.0.0.0/0"), (443, "0.0.0.0/0"))
        ]},
    }


class TargetTest(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.client = mock.Mock()
        self.connection = {"run_id": REHEARSAL_RUN, "ipv4": IP, "ssh_host_key": PIN, "expiry": EXPIRY}
        attempt = mock.patch("ops.aws.lib.github.require_successful_staging_attempt")
        connection = mock.patch.object(artifacts, "read_connection", return_value=self.connection)
        self.addCleanup(attempt.stop)
        self.addCleanup(connection.stop)
        self.attempt = attempt.start()
        connection.start()

    def resolve(self, instance, *, production=False):
        self.client.get_instance.return_value = {"instance": instance}
        config = targets.TargetConfig(
            name="groceries-production" if production else f"groceries-staging-{REHEARSAL_RUN}",
            account_id=ACCOUNT, rehearsal_run_id="" if production else REHEARSAL_RUN,
            force_failure=not production, ip=IP if production else "", host_key=PIN if production else "",
        )
        return targets.resolve_target(self.client, config, REPOSITORY, "master", RUNNER_IP, now=self.clock.now)

    def test_resolves_exact_rehearsal_and_production_hosts(self):
        self.assertTrue(self.resolve(instance_config()).force_failure)
        self.attempt.assert_called_once_with(REPOSITORY, "master", "124", "1")
        self.assertFalse(self.resolve(instance_config(production=True), production=True).force_failure)
        self.client.put_instance_public_ports.assert_not_called()

    def test_rejects_crossed_inputs_before_creating_client(self):
        for name, env in (
            ("production", {"REHEARSAL_RUN_ID": REHEARSAL_RUN}),
            ("production", {"REHEARSAL_FORCE_FAILURE": "true"}),
            ("disposable-rehearsal", {"REHEARSAL_RUN_ID": ""}),
        ):
            with (
                self.subTest(name=name, env=env),
                mock.patch.dict("os.environ", env),
                mock.patch.object(lightsail, "make_lightsail_client") as client,
            ):
                self.assertEqual(cli.main(["release", "validate-target", "--target", name]), 2)
                self.assertEqual(cli.main(["release", "deploy", "--target", name]), 2)
                client.assert_not_called()

    def test_rejects_unsafe_live_target_before_any_writes(self):
        staging = instance_config()
        production = instance_config(production=True)
        for instance, is_production in (
            (staging | {"tags": production["tags"]}, False),
            (staging | {"hardware": {"disks": [{"isSystemDisk": False}]}}, False),
            (staging | {"isStaticIp": True}, False),
            (staging | {"state": {"name": "stopped"}}, False),
            (production | {"publicIpAddress": "1.0.0.1"}, True),
            (production | {"networking": {"ports": production["networking"]["ports"][1:]}}, True),
        ):
            with self.subTest(instance=instance), self.assertRaises((cli.CliError, lightsail.LightsailError,
                                                                   firewall.FirewallError)):
                self.resolve(instance, production=is_production)
        ingress = copy.deepcopy(production)
        ingress["networking"]["ports"][0]["cidrs"] = ["0.0.0.0/0"]
        with self.assertRaises(firewall.FirewallError):
            self.resolve(ingress, production=True)
        self.connection.pop("ssh_host_key")
        with self.assertRaises((cli.CliError, ssh.SshError)):
            self.resolve(staging)
        self.client.put_instance_public_ports.assert_not_called()
        self.client.get_instance_access_details.assert_not_called()


class DeployTest(OfflineTestCase):
    def exercise(self, fault="", *, force_failure=False):
        events = []
        session = mock.Mock()
        session.make_remote_temp_dir.return_value = "/run/groceries-deploy.A1B2C3D4"
        config = targets.TargetConfig(f"groceries-staging-{REHEARSAL_RUN}", ACCOUNT, REHEARSAL_RUN, force_failure)
        target = targets.DeployTarget(config, IP, PIN, (), mock.Mock())

        @contextmanager
        def ingress(*args, **kwargs):
            events.append("firewall open")
            try:
                yield
            finally:
                events.append("firewall restore")
                if fault == "firewall":
                    raise firewall.FirewallRestoreError("Restoration failed.")

        @contextmanager
        def connect(*args, **kwargs):
            events.append("ssh access")
            if fault == "access":
                raise ssh.SshAccessError("Access failed.")
            try:
                yield session
            finally:
                events.append("local SSH cleanup")

        def upload(*args, **kwargs):
            if fault == "transfer":
                raise ssh.SshCommandError("Transfer failed.")

        def remote(command, **kwargs):
            if "cat " in command[-1]:
                events.append("inspect")
                running = events.count("inspect") == 2
                if running and fault == "inspect":
                    raise ssh.SshCommandError("Inspect failed.")
                current = OLD_COMMIT if not running or fault in {"rollback", "failed rollback"} else COMMIT
                return make_completed_process(command, stdout=current + "\n")
            events.append("activate")
            self.assertEqual("--simulate-readiness-failure" in command, force_failure)
            error = ""
            if fault == "rollback":
                error = (
                    f"Release {COMMIT} failed readiness checks; rolled back to prior release {OLD_COMMIT} "
                    "without modifying the database."
                )
            if fault == "interrupt":
                raise KeyboardInterrupt
            if fault == "failed rollback":
                error = f"Release {COMMIT} failed readiness checks and prior release {OLD_COMMIT} did not recover."
            return make_completed_process(command, returncode=int(bool(error)), stderr=error)

        def artifact(repository, release, work):
            events.append("verify artifact")
            if fault == "artifact":
                raise artifacts.ArtifactError("Verification failed.")
            return work

        def resolve(*args):
            events.append("verify target")
            if fault == "target":
                raise cli.CliError("Target verification failed.")
            return target

        session.run.side_effect = remote
        session.upload_file.side_effect = upload
        session.remove_remote_dir.side_effect = lambda *args, **kwargs: events.append("remote cleanup")
        report = deploy.DeployReport()
        with (
            mock.patch.object(artifacts, "download_release", side_effect=artifact),
            mock.patch.object(targets, "resolve_target", side_effect=resolve),
            mock.patch.object(firewall, "temporary_ssh_access", side_effect=ingress),
            mock.patch.object(ssh, "open_ssh_session", side_effect=connect),
            mock.patch.object(deploy, "default_resolve_runner_ipv4", return_value=RUNNER_IP),
        ):
            result = deploy.deploy_release(mock.Mock(), REPOSITORY, "master", RELEASE, config, report)
        return result, report, events

    def test_verification_failure_never_opens_firewall(self):
        for fault in ("artifact", "target"):
            with self.subTest(fault=fault):
                result, report, events = self.exercise(fault)
                self.assertFalse(result)
                self.assertEqual(report.firewall_cleanup, "not_started")
                self.assertNotIn("firewall open", events)

    def test_cleanup_and_report_for_deployment_paths(self):
        for fault in ("", "access", "transfer", "rollback", "failed rollback", "inspect", "interrupt", "firewall"):
            with self.subTest(fault=fault):
                result, report, events = self.exercise(fault, force_failure=fault == "rollback")
                self.assertEqual(result, not fault)
                self.assertEqual(events[:3], ["verify artifact", "verify target", "firewall open"])
                self.assertEqual(events[-1], "firewall restore")
                if fault != "access":
                    self.assertLess(events.index("remote cleanup"), events.index("local SSH cleanup"))
                    self.assertLess(events.index("local SSH cleanup"), events.index("firewall restore"))
                self.assertEqual(report.firewall_cleanup, "failed" if fault == "firewall" else "verified")
                self.assertEqual(report.prior_commit, "unknown" if fault in {"access", "transfer"} else OLD_COMMIT)
                if fault in {"rollback", "failed rollback"}:
                    self.assertEqual(report.running_commit, OLD_COMMIT)
                    self.assertEqual(report.activation, "rolled_back" if fault == "rollback" else "rollback_failed")
                if fault == "interrupt":
                    self.assertEqual(report.activation, "uncertain")
                if fault == "inspect":
                    self.assertEqual(report.running_commit, "unknown")
                if fault in {"", "firewall"}:
                    self.assertEqual(report.running_commit, COMMIT)

    def test_access_failure_restores_exact_ingress_with_shared_firewall_guard(self):
        live = instance_config(production=True)
        original = copy.deepcopy(live["networking"]["ports"])
        client = mock.Mock()
        client.get_instance.side_effect = lambda **kwargs: {"instance": copy.deepcopy(live)}
        client.get_operation.return_value = {"operation": {"status": "Succeeded", "isTerminal": True}}

        def put(*, instanceName, portInfos):
            self.assertEqual(instanceName, "groceries-production")
            live["networking"]["ports"] = copy.deepcopy(portInfos)
            return {"operations": [{"id": "update"}]}

        def access_failure(*, instanceName, protocol):
            self.assertEqual(instanceName, "groceries-production")
            self.assertEqual(protocol, "ssh")
            self.assertEqual(live["networking"]["ports"][0]["cidrs"], [f"{RUNNER_IP}/32", "9.9.9.9/32"])
            return {"accessDetails": {}}

        client.put_instance_public_ports.side_effect = put
        client.get_instance_access_details.side_effect = access_failure
        config = targets.TargetConfig("groceries-production", ACCOUNT, ip=IP, host_key=PIN)
        report = deploy.DeployReport()
        with (
            mock.patch.object(artifacts, "download_release", side_effect=lambda repo, release, work: work),
            mock.patch.object(deploy, "default_resolve_runner_ipv4", return_value=RUNNER_IP),
        ):
            self.assertFalse(deploy.deploy_release(client, REPOSITORY, "master", RELEASE, config, report))
        self.assertEqual(report.firewall_cleanup, "verified")
        self.assertEqual(live["networking"]["ports"], original)
        self.assertEqual(client.put_instance_public_ports.call_count, 2)
        self.assertEqual(client.get_instance_access_details.call_count, 1)
