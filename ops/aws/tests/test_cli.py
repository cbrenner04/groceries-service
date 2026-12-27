from __future__ import annotations

import argparse
import io
import os
import shutil
import socket
import subprocess
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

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

    def _venv_extra_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        venv_bin = str(Path(sys.executable).parent)
        env = {"PATH": f"{venv_bin}{os.pathsep}{os.environ['PATH']}"}
        if extra:
            env.update(extra)
        return env

    def test_real_launcher_matches_imported_cli_for_staging_identity_finalize(self) -> None:
        caller_dir = self.paths.root / "launcher-cwd"
        caller_dir.mkdir()
        valid_role = "arn:aws:iam::123456789012:role/groceries-staging-deploy"
        valid_zone = "Z0123456789ABCDEF"

        # Valid settings: launcher and imported cli.main agree on exit 0, output file and streams.
        valid_env = {
            "AWS_STAGING_ROLE_ARN": valid_role,
            "AWS_STAGING_HOSTED_ZONE_ID": valid_zone,
        }
        launcher_ok = self.run_cli(
            ["staging", "identity", "--mode", "finalize", "--output-file", "launcher-out.txt"],
            cwd=caller_dir,
            extra_env=self._venv_extra_env(valid_env),
        )
        imported_stdout = io.StringIO()
        imported_stderr = io.StringIO()
        with mock.patch.dict(os.environ, valid_env):
            imported_ok_code = cli.main(
                ["staging", "identity", "--mode", "finalize", "--output-file", "imported-out.txt"],
                stdout=imported_stdout,
                stderr=imported_stderr,
                cwd=caller_dir,
            )

        self.assertEqual(launcher_ok.returncode, cli.EXIT_OK, msg=launcher_ok.stderr)
        self.assertEqual(imported_ok_code, cli.EXIT_OK)
        self.assertEqual(launcher_ok.stdout, imported_stdout.getvalue())
        self.assertEqual(launcher_ok.stderr, imported_stderr.getvalue())
        self.assertNotIn("Traceback", launcher_ok.stderr)
        self.assertEqual(
            (caller_dir / "launcher-out.txt").read_text(encoding="utf-8"),
            "account_id=123456789012\n",
        )
        self.assertEqual(
            (caller_dir / "imported-out.txt").read_text(encoding="utf-8"),
            (caller_dir / "launcher-out.txt").read_text(encoding="utf-8"),
        )

        # Invalid role settings: launcher and imported cli.main agree on exit 2, no traceback, redacted output.
        fake_secret = "ghp_" + "S" * 36
        invalid_env = {
            "AWS_STAGING_ROLE_ARN": f"arn:aws:iam::123456789012:role/{fake_secret}",
            "AWS_STAGING_HOSTED_ZONE_ID": valid_zone,
        }
        launcher_bad = self.run_cli(
            ["staging", "identity", "--mode", "finalize", "--output-file", "launcher-bad.txt"],
            cwd=caller_dir,
            extra_env=self._venv_extra_env(invalid_env),
        )
        bad_stdout = io.StringIO()
        bad_stderr = io.StringIO()
        with mock.patch.dict(os.environ, invalid_env):
            imported_bad_code = cli.main(
                ["staging", "identity", "--mode", "finalize", "--output-file", "imported-bad.txt"],
                stdout=bad_stdout,
                stderr=bad_stderr,
                cwd=caller_dir,
            )

        self.assertEqual(launcher_bad.returncode, cli.EXIT_USAGE, msg=launcher_bad.stderr)
        self.assertEqual(imported_bad_code, cli.EXIT_USAGE)
        self.assertEqual(launcher_bad.stdout, bad_stdout.getvalue())
        self.assertEqual(launcher_bad.stderr, bad_stderr.getvalue())
        self.assertNotIn("Traceback", launcher_bad.stderr)
        self.assertNotIn("Traceback", bad_stderr.getvalue())
        self.assertNotIn(fake_secret, launcher_bad.stdout)
        self.assertNotIn(fake_secret, launcher_bad.stderr)
        self.assertFalse((caller_dir / "launcher-bad.txt").exists())
        self.assertFalse((caller_dir / "imported-bad.txt").exists())

        # Symlink invocation preserves argument forwarding, original cwd and exit codes.
        symlink_launcher = caller_dir / "aws-link"
        symlink_launcher.symlink_to(support.CLI_LAUNCHER)
        symlink_ok = self.run_allowed_command(
            [str(symlink_launcher), "staging", "identity", "--mode", "finalize", "--output-file", "symlink-out.txt"],
            cwd=caller_dir,
            extra_env=self._venv_extra_env(valid_env),
        )
        self.assertEqual(symlink_ok.returncode, cli.EXIT_OK, msg=symlink_ok.stderr)
        self.assertEqual(
            (caller_dir / "symlink-out.txt").read_text(encoding="utf-8"),
            "account_id=123456789012\n",
        )
        symlink_bad = self.run_allowed_command(
            [str(symlink_launcher), "staging", "identity", "--mode", "finalize"],
            cwd=caller_dir,
            extra_env=self._venv_extra_env(invalid_env),
        )
        self.assertEqual(symlink_bad.returncode, cli.EXIT_USAGE, msg=symlink_bad.stderr)
        self.assertNotIn("Traceback", symlink_bad.stderr)

    def test_operational_error_returns_one_and_programming_error_stays_visible(self) -> None:
        def configure(parser: argparse.ArgumentParser) -> None:
            parser.add_argument("--kind", choices=("operational", "bug"), required=True)

        def handle(args: argparse.Namespace) -> int:
            if args.kind == "operational":
                raise cli.CliError("AWS step failed with token-value", secrets=("token-value",))
            raise RuntimeError("unexpected programming error")

        spec = cli.CommandSpec(name="synthetic", help="Synthetic handler.", configure=configure, handler=handle)

        stderr = io.StringIO()
        code = cli.main(["synthetic", "--kind", "operational"], commands=(spec,), stdout=io.StringIO(), stderr=stderr)
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertNotIn("token-value", stderr.getvalue())
        self.assertIn("[REDACTED]", stderr.getvalue())

        with self.assertRaisesRegex(RuntimeError, "unexpected programming error"):
            cli.main(["synthetic", "--kind", "bug"], commands=(spec,), stdout=io.StringIO(), stderr=io.StringIO())

    def test_all_05_commands_preserved_without_aws_calls_on_help_or_validation(self) -> None:
        caller_dir = self.paths.root / "help-cwd"
        caller_dir.mkdir()
        help_result = self.run_cli(["staging", "--help"], cwd=caller_dir, extra_env=self._venv_extra_env())
        self.assertEqual(help_result.returncode, cli.EXIT_OK, msg=help_result.stderr)
        for subcommand in (
            "identity",
            "provision",
            "teardown",
            "connection",
            "summary",
            "validate-request",
            "authorize",
            "stop",
            "validate-cleanup",
            "expire",
            "host",
            "dns",
        ):
            self.assertIn(subcommand, help_result.stdout)

        validate_result = self.run_cli(
            ["staging", "validate-request"],
            cwd=caller_dir,
            extra_env=self._venv_extra_env({"STAGING_ACTION": "invalid"}),
        )
        self.assertEqual(validate_result.returncode, cli.EXIT_USAGE, msg=validate_result.stderr)
        self.assertNotIn("Traceback", validate_result.stderr)


_FAKE_PYTHON_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
log_file="${FAKE_PYTHON_LOG:?}"
version="${FAKE_PY_VERSION:-3.12}"
in_venv="${FAKE_IN_VENV:-0}"
printf '%s\\n' "$0 $*" >> "$log_file"

if [[ "${1:-}" == "--version" ]]; then
  printf 'Python %s.0\\n' "$version"
  exit 0
fi

if [[ "${1:-}" == "-c" ]]; then
  code="${2:-}"
  if [[ "$version" != "3.12" ]]; then
    exit 1
  fi
  if [[ "$code" == *"base_prefix"* && "$in_venv" != "1" ]]; then
    exit 1
  fi
  exit 0
fi

if [[ "${1:-}" == "-m" && "${2:-}" == "venv" ]]; then
  shift 2
  clear_flag=0
  target=""
  for arg in "$@"; do
    if [[ "$arg" == "--clear" ]]; then
      clear_flag=1
    else
      target="$arg"
    fi
  done
  if (( clear_flag )) && [[ -d "$target" ]]; then
    rm -rf -- "$target"
  fi
  mkdir -p "$target/bin"
  printf 'home = /fake/bin\\nversion = %s.0\\n' "$version" > "$target/pyvenv.cfg"
  cat > "$target/bin/python" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export FAKE_IN_VENV=1
export FAKE_PY_VERSION="${version}"
exec "${FAKE_BASE_PYTHON:?}" "\\$@"
EOF
  chmod +x "$target/bin/python"
  exit 0
fi

if [[ "${1:-}" == "-m" && "${2:-}" == "pip" ]]; then
  if [[ "${FAKE_PIP_FAIL:-0}" == "1" ]]; then
    printf 'fake pip install failure\\n' >&2
    exit 1
  fi
  exit 0
fi

printf 'Unexpected fake python invocation: %s\\n' "$*" >&2
exit 1
"""


class TestSetupRunnerSafety(support.OfflineTestCase):
    def _create_fake_python(self) -> tuple[Path, Path]:
        fake_bin = self.paths.tmpdir / "fake-bin"
        fake_bin.mkdir(exist_ok=True)
        fake_python = fake_bin / "python3.12"
        fake_python.write_text(_FAKE_PYTHON_SCRIPT, encoding="utf-8")
        fake_python.chmod(0o755)
        log_file = self.paths.tmpdir / "fake-python.log"
        log_file.write_text("", encoding="utf-8")
        return fake_python, log_file

    def _run_setup_runner(
        self,
        *,
        script_path: Path = support.SETUP_RUNNER_SCRIPT,
        args: tuple[str, ...] = (),
        fake_python: Path,
        log_file: Path,
        github_path: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env: dict[str, str] = {
            "PYTHON_BIN": str(fake_python),
            "FAKE_BASE_PYTHON": str(fake_python),
            "FAKE_PYTHON_LOG": str(log_file),
            "GITHUB_PATH": str(github_path if github_path is not None else self.paths.github_path),
        }
        if extra_env:
            env.update(extra_env)
        return self.run_allowed_command(
            ["bash", "-c", 'exec "$1" "${@:2}"', "_", str(script_path), *args],
            cwd=self.paths.tmpdir,
            extra_env=env,
        )

    def test_refuses_populated_directory_and_symlink_leaving_sentinels_intact(self) -> None:
        fake_python, log_file = self._create_fake_python()

        # Case 1: Explicit populated directory without a valid venv.
        populated = self.paths.tmpdir / "populated-target"
        populated.mkdir()
        sentinel = populated / "important.txt"
        sentinel.write_text("do not delete\n", encoding="utf-8")
        dot_sentinel = populated / ".keep"
        dot_sentinel.write_text("hidden\n", encoding="utf-8")

        result = self._run_setup_runner(args=(str(populated),), fake_python=fake_python, log_file=log_file)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "do not delete\n")
        self.assertEqual(dot_sentinel.read_text(encoding="utf-8"), "hidden\n")
        self.assertEqual(self.paths.github_path.read_text(encoding="utf-8"), "")
        self.assertNotIn("-m venv", log_file.read_text(encoding="utf-8"))
        self.assertNotIn("-m pip", log_file.read_text(encoding="utf-8"))

        # Case 2: Symlink destination (with and without trailing slash).
        symlink_real = self.paths.tmpdir / "symlink-real"
        symlink_real.mkdir()
        real_sentinel = symlink_real / "keep.txt"
        real_sentinel.write_text("real data\n", encoding="utf-8")
        symlink_target = self.paths.tmpdir / "venv-link"
        symlink_target.symlink_to(symlink_real)

        for arg in (str(symlink_target), f"{symlink_target}/"):
            with self.subTest(arg=arg):
                res = self._run_setup_runner(args=(arg,), fake_python=fake_python, log_file=log_file)
                self.assertNotEqual(res.returncode, 0)
                self.assertTrue(symlink_target.is_symlink())
                self.assertEqual(real_sentinel.read_text(encoding="utf-8"), "real data\n")
                self.assertEqual(self.paths.github_path.read_text(encoding="utf-8"), "")

        # Case 3: Incompatible Python 3.11 venv is also refused without clearing.
        old_venv = self.paths.tmpdir / "py311-venv"
        (old_venv / "bin").mkdir(parents=True)
        (old_venv / "pyvenv.cfg").write_text("version = 3.11.9\n", encoding="utf-8")
        old_marker = old_venv / "sentinel.txt"
        old_marker.write_text("stay\n", encoding="utf-8")
        old_py = old_venv / "bin" / "python"
        old_py.write_text(
            f"#!/usr/bin/env bash\nexport FAKE_IN_VENV=1\nexport FAKE_PY_VERSION=3.11\nexec {fake_python} \"$@\"\n",
            encoding="utf-8",
        )
        old_py.chmod(0o755)

        res_old = self._run_setup_runner(args=(str(old_venv),), fake_python=fake_python, log_file=log_file)
        self.assertNotEqual(res_old.returncode, 0)
        self.assertEqual(old_marker.read_text(encoding="utf-8"), "stay\n")
        self.assertEqual(self.paths.github_path.read_text(encoding="utf-8"), "")

    def test_fresh_target_repeat_setup_and_failed_pip_installation(self) -> None:
        fake_python, log_file = self._create_fake_python()
        fresh_target = self.paths.tmpdir / "fresh-venv"

        # Fresh target succeeds without --clear and publishes bin to GITHUB_PATH.
        res1 = self._run_setup_runner(args=(str(fresh_target),), fake_python=fake_python, log_file=log_file)
        self.assertEqual(res1.returncode, 0, msg=res1.stderr)
        log_text = log_file.read_text(encoding="utf-8")
        self.assertNotIn("--clear", log_text)
        self.assertIn(f"-m venv {fresh_target}", log_text)
        self.assertIn("-m pip install", log_text)
        self.assertEqual(
            self.paths.github_path.read_text(encoding="utf-8").splitlines(),
            [f"{fresh_target}/bin"],
        )

        # Repeat setup reuses compatible 3.12 venv without clearing existing files.
        marker = fresh_target / "existing-marker"
        marker.write_text("preserve me\n", encoding="utf-8")
        log_file.write_text("", encoding="utf-8")
        repeat_github_path = self.paths.tmpdir / "repeat_github_path.txt"
        repeat_github_path.write_text("", encoding="utf-8")

        res2 = self._run_setup_runner(
            args=(str(fresh_target),),
            fake_python=fake_python,
            log_file=log_file,
            github_path=repeat_github_path,
        )
        self.assertEqual(res2.returncode, 0, msg=res2.stderr)
        repeat_log = log_file.read_text(encoding="utf-8")
        self.assertNotIn("--clear", repeat_log)
        self.assertNotIn("-m venv", repeat_log)
        self.assertIn("-m pip install", repeat_log)
        self.assertEqual(marker.read_text(encoding="utf-8"), "preserve me\n")
        self.assertEqual(
            repeat_github_path.read_text(encoding="utf-8").splitlines(),
            [f"{fresh_target}/bin"],
        )

        # Failed pip install exits non-zero and does NOT publish GITHUB_PATH.
        fail_github_path = self.paths.tmpdir / "fail_github_path.txt"
        fail_github_path.write_text("", encoding="utf-8")
        fail_target = self.paths.tmpdir / "failed-venv"
        res_fail = self._run_setup_runner(
            args=(str(fail_target),),
            fake_python=fake_python,
            log_file=log_file,
            github_path=fail_github_path,
            extra_env={"FAKE_PIP_FAIL": "1"},
        )
        self.assertNotEqual(res_fail.returncode, 0)
        self.assertEqual(fail_github_path.read_text(encoding="utf-8"), "")

    def test_preserves_runner_default_and_local_default_destinations(self) -> None:
        fake_python, log_file = self._create_fake_python()

        # Runner default: $RUNNER_TEMP/aws-automation-venv
        runner_temp = self.paths.tmpdir / "runner-temp"
        runner_temp.mkdir()
        runner_gh_path = self.paths.tmpdir / "runner_gh_path.txt"
        runner_gh_path.write_text("", encoding="utf-8")
        res_runner = self._run_setup_runner(
            fake_python=fake_python,
            log_file=log_file,
            github_path=runner_gh_path,
            extra_env={"RUNNER_TEMP": str(runner_temp)},
        )
        self.assertEqual(res_runner.returncode, 0, msg=res_runner.stderr)
        expected_runner_venv = runner_temp / "aws-automation-venv"
        self.assertTrue((expected_runner_venv / "pyvenv.cfg").is_file())
        self.assertEqual(
            runner_gh_path.read_text(encoding="utf-8").splitlines(),
            [f"{expected_runner_venv}/bin"],
        )

        # Local default: <service_root>/.venv inside an isolated fixture repo copy.
        fixture_repo = self.paths.tmpdir / "fixture-service"
        fixture_aws = fixture_repo / "ops" / "aws"
        fixture_aws.mkdir(parents=True)
        fixture_script = fixture_aws / "setup-runner.sh"
        shutil.copy2(support.SETUP_RUNNER_SCRIPT, fixture_script)
        shutil.copy2(support.AWS_DIR / "requirements.txt", fixture_aws / "requirements.txt")
        shutil.copy2(
            support.AWS_DIR / "staging-host-requirements.txt",
            fixture_aws / "staging-host-requirements.txt",
        )
        local_gh_path = self.paths.tmpdir / "local_gh_path.txt"
        local_gh_path.write_text("", encoding="utf-8")

        res_local = self._run_setup_runner(
            script_path=fixture_script,
            fake_python=fake_python,
            log_file=log_file,
            github_path=local_gh_path,
        )
        self.assertEqual(res_local.returncode, 0, msg=res_local.stderr)
        expected_local_venv = fixture_repo.resolve() / ".venv"
        self.assertTrue((expected_local_venv / "pyvenv.cfg").is_file())
        self.assertEqual(
            local_gh_path.read_text(encoding="utf-8").splitlines(),
            [f"{expected_local_venv}/bin"],
        )


if __name__ == "__main__":
    unittest.main()
