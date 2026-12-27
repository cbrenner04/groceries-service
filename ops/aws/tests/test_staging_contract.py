from __future__ import annotations

import base64
import json
import re
import struct
import unittest
from pathlib import Path

from ops.aws import cli
from ops.aws.staging import report
from ops.aws.tests import support

RUN_ID = "51983795968-1"
HOST_IP = "52.20.10.5"
OPERATOR_IP = "54.20.10.20"
EXPIRY = "2026-12-27T12:00:00Z"
SERVICE_COMMIT = "a" * 40
RELEASE_ARTIFACT_ID = "987654321"
RELEASE_SHA256 = "b" * 64


def _make_ed25519_key(seed: int = 0x11) -> str:
    key_type = b"ssh-ed25519"
    wire = struct.pack(">I", len(key_type)) + key_type + struct.pack(">I", 32) + bytes([seed]) * 32
    return f"ssh-ed25519 {base64.b64encode(wire).decode('ascii')}"


VALID_HOST_KEY = _make_ed25519_key(0x11)


class TestConnectionArtifactContract(support.OfflineTestCase):
    def _details(self) -> report.ConnectionDetails:
        return report.ConnectionDetails(
            run_id=RUN_ID,
            ipv4=HOST_IP,
            expiry=EXPIRY,
            ssh_host_key=VALID_HOST_KEY,
            service_commit=SERVICE_COMMIT,
            release_artifact_id=RELEASE_ARTIFACT_ID,
            release_sha256=RELEASE_SHA256,
        )

    def test_connection_json_round_trip_matches_feature_helper_and_release_selector(self) -> None:
        dest = self.paths.tmpdir / "staging-connection.json"
        written = report.write_connection_artifact(
            self._details(),
            dest,
            retain_host=True,
            github_ref="refs/heads/master",
            default_branch="master",
        )
        self.assertEqual(written, dest)

        raw = dest.read_bytes()
        self.assertLess(len(raw), 4096)
        data = json.loads(raw.decode("utf-8"))

        # Exact 9 string fields expected by aws_staging.rb and deploy-aws-release.yml.
        expected_keys = {
            "run_id",
            "ipv4",
            "expiry",
            "ssh_host_key",
            "api_url",
            "frontend_url",
            "service_commit",
            "release_artifact_id",
            "release_sha256",
        }
        self.assertEqual(set(data.keys()), expected_keys)
        self.assertTrue(all(isinstance(value, str) for value in data.values()))

        # Feature helper (groceries_features/spec/support/aws_staging.rb) regex checks:
        self.assertRegex(data["run_id"], r"\A[1-9][0-9]{0,29}-[1-9][0-9]{0,8}\Z")
        self.assertEqual(data["ipv4"], HOST_IP)
        self.assertEqual(data["expiry"], EXPIRY)
        self.assertEqual(data["api_url"], "https://api-staging.groceries-app.com")
        self.assertEqual(data["frontend_url"], "https://staging.groceries-app.com")
        self.assertRegex(data["ssh_host_key"], r"\Assh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}\Z")
        # Release selector (deploy-aws-release.yml) checks:
        self.assertRegex(data["service_commit"], r"\A[0-9a-f]{40}\Z")
        self.assertRegex(data["release_artifact_id"], r"\A[1-9][0-9]*\Z")
        self.assertRegex(data["release_sha256"], r"\A[0-9a-f]{64}\Z")

    def test_connection_artifact_never_emitted_for_ineligible_runs(self) -> None:
        dest = self.paths.tmpdir / "staging-connection.json"
        # Non-retained run.
        with self.assertRaises(report.ReportValidationError):
            report.write_connection_artifact(
                self._details(),
                dest,
                retain_host=False,
                github_ref="refs/heads/master",
                default_branch="master",
            )
        self.assertFalse(dest.exists())

        # Non-default branch run.
        with self.assertRaises(report.ReportValidationError):
            report.write_connection_artifact(
                self._details(),
                dest,
                retain_host=True,
                github_ref="refs/heads/feature-branch",
                default_branch="master",
            )
        self.assertFalse(dest.exists())


class TestSummaryStatesAndRedaction(support.OfflineTestCase):
    def _context(self, **overrides: object) -> report.SummaryContext:
        base: dict[str, object] = {
            "run_id": RUN_ID,
            "workflow_run_attempt": "1",
            "service_commit": SERVICE_COMMIT,
            "release_artifact_id": RELEASE_ARTIFACT_ID,
            "release_sha256": RELEASE_SHA256,
            "staging_ipv4": HOST_IP,
            "expiry": EXPIRY,
            "ssh_host_key": VALID_HOST_KEY,
            "host_ready": True,
            "local_ssh_configured": False,
            "retain_host": True,
            "should_teardown": False,
            "teardown_ok": "",
            "provision_result": "success",
            "provision_error": "",
            "teardown_note": "",
            "masked_secrets": (OPERATOR_IP,),
        }
        base.update(overrides)
        return report.SummaryContext(**base)  # type: ignore[arg-type]

    def test_retained_browser_only_omits_public_pin_and_exits_zero(self) -> None:
        markdown, code = report.render_summary(self._context(retain_host=True, local_ssh_configured=False))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("| Host | ready |", markdown)
        self.assertIn("| Teardown | retained |", markdown)
        self.assertIn("Local only (not run by Actions)", markdown)
        self.assertNotIn(VALID_HOST_KEY, markdown)
        self.assertIn("manage-staging.yml", markdown)

    def test_retained_local_ssh_shows_pin_and_redacts_operator_ip(self) -> None:
        markdown, code = report.render_summary(
            self._context(
                retain_host=True,
                local_ssh_configured=True,
                provision_error="",
                masked_secrets=(OPERATOR_IP,),
            )
        )
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn(f"{HOST_IP} {VALID_HOST_KEY}", markdown)
        self.assertIn("ENV=staging bundle exec rspec", markdown)
        self.assertNotIn(OPERATOR_IP, markdown)

    def test_noninteractive_removed_exits_zero_without_pin(self) -> None:
        markdown, code = report.render_summary(
            self._context(
                retain_host=False,
                should_teardown=True,
                teardown_ok="true",
                teardown_note="Confirmed staging DNS record is absent; Deleted Lightsail host",
            )
        )
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("| Host | ready |", markdown)
        self.assertIn("| Teardown | removed |", markdown)
        self.assertNotIn(VALID_HOST_KEY, markdown)

    def test_cleanup_failed_reports_separately_and_exits_nonzero(self) -> None:
        markdown, code = report.render_summary(
            self._context(
                host_ready=False,
                retain_host=False,
                should_teardown=True,
                teardown_ok="false",
                provision_result="failure",
                provision_error=f"Opening port 22 to {OPERATOR_IP} failed.",
                teardown_note="Failed to delete Lightsail host.",
            )
        )
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("| Host | not_ready |", markdown)
        self.assertIn("| Teardown | cleanup_failed |", markdown)
        self.assertIn("**Provisioning note:**", markdown)
        self.assertIn("**Teardown note:**", markdown)
        self.assertNotIn(OPERATOR_IP, markdown)
        self.assertNotIn(VALID_HOST_KEY, markdown)

    def test_skipped_provisioning_and_simulated_cancellation_states(self) -> None:
        skipped_md, skipped_code = report.render_summary(
            self._context(
                run_id="",
                staging_ipv4="",
                expiry="",
                ssh_host_key="",
                host_ready=False,
                retain_host=False,
                should_teardown=False,
                teardown_ok="",
                provision_result="skipped",
            )
        )
        self.assertEqual(skipped_code, cli.EXIT_ERROR)
        self.assertIn("| Host | not_ready |", skipped_md)
        self.assertIn("| Teardown | not_run |", skipped_md)

        cancelled_md, cancelled_code = report.render_summary(
            self._context(
                host_ready=False,
                retain_host=False,
                should_teardown=True,
                teardown_ok="",
                provision_result="cancelled",
            )
        )
        self.assertEqual(cancelled_code, cli.EXIT_ERROR)
        self.assertIn("| Teardown | cleanup_failed |", cancelled_md)


class TestWorkflowAndCliWiringContracts(support.OfflineTestCase):
    def test_cli_registers_all_staging_subcommands(self) -> None:
        result = self.run_cli(["staging", "--help"])
        self.assertEqual(result.returncode, cli.EXIT_OK, msg=result.stderr)
        for subcommand in ("identity", "provision", "teardown", "connection", "summary"):
            self.assertIn(subcommand, result.stdout)

    def test_cli_connection_and_summary_end_to_end(self) -> None:
        conn_path = self.paths.tmpdir / "staging-connection.json"
        code = cli.main(
            [
                "staging",
                "connection",
                "--output",
                str(conn_path),
                "--run-id",
                RUN_ID,
                "--ipv4",
                HOST_IP,
                "--expiry",
                EXPIRY,
                "--ssh-host-key",
                VALID_HOST_KEY,
                "--service-commit",
                SERVICE_COMMIT,
                "--release-artifact-id",
                RELEASE_ARTIFACT_ID,
                "--release-sha256",
                RELEASE_SHA256,
                "--retain-host",
                "true",
                "--github-ref",
                "refs/heads/master",
                "--default-branch",
                "master",
            ],
        )
        self.assertEqual(code, cli.EXIT_OK)
        self.assertTrue(conn_path.is_file())

        summary_code = cli.main(
            [
                "staging",
                "summary",
                "--summary-file",
                str(self.paths.github_step_summary),
                "--run-id",
                RUN_ID,
                "--workflow-run-attempt",
                "1",
                "--service-commit",
                SERVICE_COMMIT,
                "--release-artifact-id",
                RELEASE_ARTIFACT_ID,
                "--release-sha256",
                RELEASE_SHA256,
                "--staging-ipv4",
                HOST_IP,
                "--expiry",
                EXPIRY,
                "--ssh-host-key",
                VALID_HOST_KEY,
                "--host-ready",
                "true",
                "--local-ssh-configured",
                "false",
                "--retain-host",
                "true",
                "--should-teardown",
                "false",
                "--provision-result",
                "success",
            ],
        )
        self.assertEqual(summary_code, cli.EXIT_OK)
        self.assertIn("| Teardown | retained |", self.paths.read_summary())

    def test_run_staging_workflow_wiring_and_retired_proxy_script(self) -> None:
        workflow_path = support.SERVICE_ROOT / ".github" / "workflows" / "run-staging.yml"
        text = workflow_path.read_text(encoding="utf-8")

        # Preserved workflow contract elements.
        self.assertIn("name: Run AWS staging", text)
        self.assertIn("group: groceries-aws-staging", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("uses: ./.github/workflows/build-aws-release.yml", text)
        self.assertIn("ref: ${{ inputs.ref || github.sha }}", text)
        self.assertIn("ref: ${{ github.event.repository.default_branch }}", text)
        self.assertIn("environment: staging", text)
        self.assertIn("timeout-minutes: 90", text)
        self.assertIn("timeout-minutes: 20", text)
        self.assertIn("role-duration-seconds: 3600", text)
        self.assertIn("role-duration-seconds: 900", text)
        self.assertIn("name: staging-connection-${{ env.RUN_ID }}", text)

        # CLI commands replace embedded bash programs.
        for command in (
            "./bin/aws staging identity --mode provision",
            "./bin/aws staging provision",
            "./bin/aws staging identity --mode finalize",
            "./bin/aws staging teardown",
            "./bin/aws staging connection",
            "./bin/aws staging summary",
        ):
            self.assertIn(command, text)

        # No embedded provisioning/proxy/teardown/summary programs remain.
        for forbidden in (
            "install-staging-proxy.sh",
            "read_staging_dns_ipv4()",
            "wait_for_lightsail_operations()",
            "open_ssh_firewall()",
            "load_ssh_credentials()",
            "sudo apt-get install",
        ):
            self.assertNotIn(forbidden, text)

        # Checkout and setup-runner happen before OIDC in both provision and finalize.
        provision_section, finalize_section = text.split("\n  finalize:\n", 1)
        for section_name, section in (("provision", provision_section), ("finalize", finalize_section)):
            with self.subTest(job=section_name):
                checkout_pos = section.index("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1")
                setup_pos = section.index("ops/aws/setup-runner.sh")
                validate_pos = section.index("./bin/aws staging identity")
                oidc_pos = section.index(
                    "aws-actions/configure-aws-credentials@789683517d297d8e6dae7a179e3ab5483a61a739"
                )
                self.assertLess(checkout_pos, setup_pos)
                self.assertLess(setup_pos, validate_pos)
                self.assertLess(validate_pos, oidc_pos)

        # Finalize OIDC stays conditional on SHOULD_TEARDOWN, and summary always runs with fallback.
        self.assertRegex(
            finalize_section,
            r"Assume staging deployment role through GitHub OIDC\s+if:\s+env\.SHOULD_TEARDOWN == 'true'",
        )
        self.assertIn("if: always()", finalize_section)

        # Retired proxy driver removed; existing management & expiry helpers still exist and pass syntax check.
        self.assertFalse((support.AWS_DIR / "install-staging-proxy.sh").exists())
        for kept in (
            support.AWS_DIR / "staging-host.sh",
            support.AWS_DIR / "staging-dns.sh",
            support.AWS_DIR / "manage-staging.sh",
            support.AWS_DIR / "expire-staging.sh",
            support.AWS_DIR / "host" / "configure-proxy.sh",
        ):
            self.assertTrue(kept.is_file(), msg=f"Missing required script {kept}")
            check = self.run_bash_syntax_check(kept)
            self.assertEqual(check.returncode, 0, msg=check.stderr)
        self.assertTrue((support.AWS_DIR / "staging-host-key.py").is_file())


class TestManagementWorkflowContract(support.OfflineTestCase):
    def test_workflows_validate_trusted_requests_before_oidc(self) -> None:
        workflows = support.SERVICE_ROOT / ".github" / "workflows"
        for filename, validate, execute, environment, group in (
            ("manage-staging.yml", "validate-request", "authorize", "staging", "groceries-aws-staging"),
            ("expire-staging.yml", "validate-cleanup", "expire", "staging-cleanup", "expire-aws-staging"),
        ):
            with self.subTest(workflow=filename):
                workflow = (workflows / filename).read_text()
                ordered = [
                    "actions/checkout@", "ref: ${{ github.sha }}", "ops/aws/setup-runner.sh",
                    f"./bin/aws staging {validate}", "aws-actions/configure-aws-credentials@",
                    f"./bin/aws staging {execute}",
                ]
                positions = [workflow.index(item) for item in ordered]
                self.assertEqual(positions, sorted(positions))
                self.assertIn(f"environment: {environment}\n", workflow)
                self.assertIn(f"group: {group}\n", workflow)
                self.assertIn("allowed-account-ids: ${{ steps.", workflow)
                self.assertIn("cancel-in-progress: false", workflow)

        management = (workflows / "manage-staging.yml").read_text()
        for field in ("action", "run_id", "operator_ipv4"):
            self.assertIn(f"      {field}:\n", management)
        self.assertIn("github.event.repository.default_branch", management)
        self.assertNotIn("inputs.operator_ipv4", management)
        self.assertIn("if: always()", management)
        self.assertIn("./bin/aws staging stop", management)
        cleanup = (workflows / "expire-staging.yml").read_text()
        self.assertIn('cron: "19 * * * *"', cleanup)
        self.assertIn("workflow_dispatch:", cleanup)


    def test_legacy_launchers_forward_arguments_and_keep_caller_directory(self) -> None:
        root = self.paths.tmpdir / "service checkout"
        scripts = root / "ops" / "aws"
        scripts.mkdir(parents=True)
        launcher = root / "bin" / "aws"
        launcher.parent.mkdir()
        launcher.write_text(
            '#!/usr/bin/env bash\nprintf "%s\\n" "$PWD" "$@" "$STAGING_KNOWN_HOSTS_FILE"\nexit "$FAKE_STATUS"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o700)
        for script, args, command, invalid_status in (
            ("manage-staging.sh", ["authorize", RUN_ID, OPERATOR_IP], ["authorize"], 1),
            ("expire-staging.sh", [], ["expire"], 2),
            ("staging-host.sh", ["create", RUN_ID, EXPIRY, f"{OPERATOR_IP}/32"], ["host", "create"], 2),
            ("staging-dns.sh", ["remove", RUN_ID], ["dns", "remove"], 1),
        ):
            with self.subTest(script=script):
                entry = scripts / script
                entry.write_bytes((support.AWS_DIR / script).read_bytes())
                # The copied compatibility launchers run only the fake local CLI above.
                for cli_status, script_status in (("0", 0), ("2", invalid_status), ("9", 9)):
                    result = self.run_allowed_command(
                        ["bash", "-c", 'bash "$@"', "test-launcher", str(entry), *args],
                        cwd=self.paths.tmpdir,
                        extra_env={"FAKE_STATUS": cli_status, "STAGING_KNOWN_HOSTS_FILE": "relative/pin"},
                    )
                    self.assertEqual(result.returncode, script_status, result.stderr)
                    forwarded = args[1:] if script != "expire-staging.sh" else args
                    self.assertEqual(
                        result.stdout.splitlines(),
                        [str(self.paths.tmpdir.resolve()), "staging", *command, *forwarded, "relative/pin"],
                    )


if __name__ == "__main__":
    unittest.main()
