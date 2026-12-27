from __future__ import annotations

import argparse
import io
import os
import socket
import subprocess
import unittest
import urllib.request
from pathlib import Path

from ops.aws import cli
from ops.aws.tests import support


class TestOfflineBoundary(support.OfflineTestCase):
    def test_blocks_unexpected_network_access(self) -> None:
        with self.assertRaises(support.OfflineGuardError):
            socket.create_connection(("127.0.0.1", 80), timeout=1)

        with self.assertRaises(support.OfflineGuardError):
            urllib.request.urlopen("https://example.com")

    def test_blocks_unexpected_subprocess_access(self) -> None:
        with self.assertRaises(support.OfflineGuardError):
            subprocess.run(["echo", "blocked"], check=False)

        with self.assertRaises(support.OfflineGuardError):
            subprocess.Popen(["echo", "blocked"])

        with self.assertRaises(support.OfflineGuardError):
            self.run_allowed_command(["curl", "https://example.com"])

    def test_blocks_unstubbed_sdk_calls_and_allows_stubbed_calls(self) -> None:
        self.assertEqual(os.environ["AWS_EC2_METADATA_DISABLED"], "true")
        self.assertEqual(Path(os.environ["AWS_CONFIG_FILE"]).read_text(encoding="utf-8"), "")
        self.assertEqual(Path(os.environ["AWS_SHARED_CREDENTIALS_FILE"]).read_text(encoding="utf-8"), "")

        unstubbed_client, _ = support.make_stubbed_client("sts")
        with self.assertRaises(support.OfflineGuardError):
            unstubbed_client.get_caller_identity()

        client, stubber = support.make_stubbed_client("sts")
        stubber.add_response(
            "get_caller_identity",
            {
                "UserId": "TESTUSERID",
                "Account": "123456789012",
                "Arn": "arn:aws:sts::123456789012:assumed-role/groceries-staging-deploy/test",
            },
            {},
        )
        with stubber:
            identity = client.get_caller_identity()
        self.assertEqual(identity["Account"], "123456789012")
        stubber.assert_no_pending_responses()

    def test_fake_clock_and_process_result_helpers(self) -> None:
        start = self.clock.now()
        self.clock.sleep(5)
        self.assertEqual(self.clock.sleeps, [5.0])
        self.assertEqual((self.clock.now() - start).total_seconds(), 5.0)
        self.assertEqual(self.clock.monotonic(), 5.0)

        result = support.make_completed_process(["echo", "ok"], returncode=0, stdout="ok\n")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "ok\n")


class TestCliLauncherAndDispatch(support.OfflineTestCase):
    def test_shell_scripts_pass_syntax_check(self) -> None:
        for script in (support.CLI_LAUNCHER, support.SETUP_RUNNER_SCRIPT):
            result = self.run_bash_syntax_check(script)
            self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_help_from_another_directory_has_no_side_effects(self) -> None:
        other_dir = self.paths.root / "caller-workdir"
        other_dir.mkdir()

        result = self.run_cli(["--help"], cwd=other_dir)
        self.assertEqual(result.returncode, cli.EXIT_OK, msg=result.stderr)
        self.assertIn("bin/aws", result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.paths.read_github_outputs(), {})
        self.assertEqual(self.paths.read_summary(), "")

    def test_launcher_sanitizes_unknown_command_and_supports_symlink_invocation(self) -> None:
        other_dir = self.paths.root / "caller-cwd"
        other_dir.mkdir()
        symlink_launcher = other_dir / "aws-link"
        symlink_launcher.symlink_to(support.CLI_LAUNCHER)

        help_result = self.run_allowed_command([str(symlink_launcher), "--help"], cwd=other_dir)
        self.assertEqual(help_result.returncode, cli.EXIT_OK, msg=help_result.stderr)
        self.assertIn("bin/aws", help_result.stdout)

        fake_token = "ghp_" + "Z" * 36
        unknown_result = self.run_cli([fake_token], cwd=other_dir)
        self.assertEqual(unknown_result.returncode, cli.EXIT_USAGE)
        self.assertNotIn(fake_token, unknown_result.stderr)
        self.assertIn("[REDACTED]", unknown_result.stderr)

    def test_requirements_reuses_single_boto3_pin(self) -> None:
        requirements = (support.AWS_DIR / "requirements.txt").read_text(encoding="utf-8").strip()
        self.assertEqual(requirements, "-r staging-host-requirements.txt")

    def test_missing_and_unknown_commands_return_usage_exit_code(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = cli.main([], stdout=stdout, stderr=stderr)
        self.assertEqual(exit_code, cli.EXIT_USAGE)
        self.assertIn("command", stderr.getvalue().lower())

        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = cli.main(["not-a-command"], stdout=stdout, stderr=stderr)
        self.assertEqual(exit_code, cli.EXIT_USAGE)
        self.assertIn("not-a-command", stderr.getvalue())

    def test_relative_path_resolution_uses_original_working_directory(self) -> None:
        caller_dir = self.paths.root / "nested" / "caller"
        caller_dir.mkdir(parents=True)
        resolved_paths: list[Path] = []

        def configure(parser: argparse.ArgumentParser) -> None:
            parser.add_argument("--input", required=True)

        def handle(args: argparse.Namespace) -> int:
            resolved_paths.append(cli.resolve_path(args.input, cwd=args.cwd))
            return cli.EXIT_OK

        command = cli.CommandSpec(
            name="inspect",
            help="Inspect a relative file input.",
            configure=configure,
            handler=handle,
        )

        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = cli.main(
            ["inspect", "--input", "fixtures/sample.json"],
            commands=(command,),
            stdout=stdout,
            stderr=stderr,
            cwd=caller_dir,
        )
        self.assertEqual(exit_code, cli.EXIT_OK, msg=stderr.getvalue())
        self.assertEqual(resolved_paths, [(caller_dir / "fixtures" / "sample.json").resolve()])

    def test_validation_and_operational_errors_return_sanitized_output(self) -> None:
        def configure(parser: argparse.ArgumentParser) -> None:
            parser.add_argument("--mode", required=True)

        fake_gh_token = "ghp_" + "X" * 36
        fake_aws_key = "AKIA" + "0" * 16

        def handle(args: argparse.Namespace) -> int:
            if args.mode == "validate":
                raise cli.ValidationError(
                    f"Invalid token {fake_gh_token} for "
                    "https://bucket.s3.amazonaws.com/key?X-Amz-Signature=deadbeef1234&X-Amz-Credential=abc"
                )
            raise cli.CliError(f"Failed with key {fake_aws_key} and secret-value", secrets=("secret-value",))

        command = cli.CommandSpec(
            name="check",
            help="Synthetic validation command.",
            configure=configure,
            handler=handle,
        )

        stderr = io.StringIO()
        code = cli.main(["check", "--mode", "validate"], commands=(command,), stdout=io.StringIO(), stderr=stderr)
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertNotIn(fake_gh_token, stderr.getvalue())
        self.assertNotIn("deadbeef1234", stderr.getvalue())
        self.assertIn("[REDACTED]", stderr.getvalue())

        stderr = io.StringIO()
        code = cli.main(["check", "--mode", "fail"], commands=(command,), stdout=io.StringIO(), stderr=stderr)
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertNotIn(fake_aws_key, stderr.getvalue())
        self.assertNotIn("secret-value", stderr.getvalue())
        self.assertIn("[REDACTED]", stderr.getvalue())

    def test_resolve_path_rejects_empty_and_nul(self) -> None:
        with self.assertRaises(cli.ValidationError):
            cli.resolve_path("   ")
        with self.assertRaises(cli.ValidationError):
            cli.resolve_path("bad\x00path")

    def test_sanitize_text_redacts_pem_and_bearer_tokens(self) -> None:
        raw = (
            "Authorization: Bearer top-secret-jwt\n"
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "secret-key-material\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
        )
        sanitized = cli.sanitize_text(raw)
        self.assertNotIn("top-secret-jwt", sanitized)
        self.assertNotIn("secret-key-material", sanitized)
        self.assertIn("[REDACTED]", sanitized)

    def test_github_output_and_summary_adapters(self) -> None:
        cli.write_github_outputs({"run_id": "12345-1", "host_ready": "true"}, self.paths.github_output)
        self.assertEqual(self.paths.read_github_outputs(), {"run_id": "12345-1", "host_ready": "true"})

        with self.assertRaises(cli.ValidationError):
            cli.write_github_outputs({"bad key": "value"}, self.paths.github_output)

        with self.assertRaises(cli.ValidationError):
            cli.write_github_outputs({"run_id": "line1\nline2"}, self.paths.github_output)

        cli.append_github_summary(
            "Run summary with operator 203.0.113.10\n",
            self.paths.github_step_summary,
            secrets=("203.0.113.10",),
        )
        self.assertNotIn("203.0.113.10", self.paths.read_summary())
        self.assertIn("[REDACTED]", self.paths.read_summary())


if __name__ == "__main__":
    unittest.main()
