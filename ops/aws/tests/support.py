from __future__ import annotations

import http.client
import os
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import boto3
from botocore.config import Config
from botocore.httpsession import URLLib3Session
from botocore.stub import Stubber

SERVICE_ROOT = Path(__file__).resolve().parents[3]
AWS_DIR = SERVICE_ROOT / "ops" / "aws"
CLI_LAUNCHER = SERVICE_ROOT / "bin" / "aws"
BUILD_RELEASE_SCRIPT = AWS_DIR / "build-release.sh"
SETUP_RUNNER_SCRIPT = AWS_DIR / "setup-runner.sh"

SYNTHETIC_ACCESS_KEY_ID = "TEST_ACCESS_KEY_ID"
SYNTHETIC_SECRET_ACCESS_KEY = "test-secret-access-key"
SYNTHETIC_SESSION_TOKEN = "test-session-token"
DEFAULT_AWS_REGION = "us-east-1"

_REAL_SUBPROCESS_POPEN = subprocess.Popen
_ALLOWED_LOCAL_BINARIES = frozenset({"bash", "git", "tar"})


class OfflineGuardError(RuntimeError):
    """Raised when an offline test attempts unexpected network or process access."""


class FakeClock:
    """Deterministic UTC clock and sleeper for offline tests."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        self._monotonic = 0.0
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("Sleep duration must be non-negative")
        self.sleeps.append(float(seconds))
        self._monotonic += float(seconds)
        self._now += timedelta(seconds=seconds)


@dataclass(frozen=True)
class DisposablePaths:
    root: Path
    home: Path
    tmpdir: Path
    github_output: Path
    github_step_summary: Path
    github_path: Path
    aws_config_file: Path
    aws_shared_credentials_file: Path
    known_hosts: Path

    @classmethod
    def create(cls, base_dir: Path) -> DisposablePaths:
        home = base_dir / "home"
        tmpdir = base_dir / "tmp"
        home.mkdir()
        tmpdir.mkdir()
        github_output = base_dir / "github_output.txt"
        github_step_summary = base_dir / "github_step_summary.md"
        github_path = base_dir / "github_path.txt"
        aws_config = base_dir / "aws_config"
        aws_credentials = base_dir / "aws_credentials"
        for path in (github_output, github_step_summary, github_path, aws_config, aws_credentials):
            path.write_text("", encoding="utf-8")
        return cls(
            root=base_dir,
            home=home,
            tmpdir=tmpdir,
            github_output=github_output,
            github_step_summary=github_step_summary,
            github_path=github_path,
            aws_config_file=aws_config,
            aws_shared_credentials_file=aws_credentials,
            known_hosts=base_dir / "known_hosts",
        )

    def read_github_outputs(self) -> dict[str, str]:
        outputs: dict[str, str] = {}
        for line in self.github_output.read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            key, _, value = line.partition("=")
            outputs[key] = value
        return outputs

    def read_summary(self) -> str:
        return self.github_step_summary.read_text(encoding="utf-8")


def make_completed_process(
    args: Sequence[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(args), returncode, stdout=stdout, stderr=stderr)


def _safe_path() -> str:
    python_dir = str(Path(sys.executable).resolve().parent)
    service_bin = str((SERVICE_ROOT / "bin").resolve())
    entries = [python_dir]
    for entry in os.environ.get("PATH", "/usr/bin:/bin").split(os.pathsep):
        if not entry:
            continue
        try:
            if str(Path(entry).resolve()) == service_bin:
                continue
        except OSError:
            pass
        if entry not in entries:
            entries.append(entry)
    return os.pathsep.join(entries)


def scrubbed_env(paths: DisposablePaths, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": _safe_path(),
        "HOME": str(paths.home),
        "TMPDIR": str(paths.tmpdir),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": str(paths.aws_config_file),
        "AWS_SHARED_CREDENTIALS_FILE": str(paths.aws_shared_credentials_file),
        "AWS_SDK_LOAD_CONFIG": "0",
        "AWS_DEFAULT_REGION": DEFAULT_AWS_REGION,
        "AWS_REGION": DEFAULT_AWS_REGION,
    }
    if extra:
        env.update(extra)
    return env


def make_stubbed_client(service_name: str, region_name: str = DEFAULT_AWS_REGION) -> tuple[Any, Stubber]:
    session = boto3.session.Session(
        aws_access_key_id=SYNTHETIC_ACCESS_KEY_ID,
        aws_secret_access_key=SYNTHETIC_SECRET_ACCESS_KEY,
        aws_session_token=SYNTHETIC_SESSION_TOKEN,
        region_name=region_name,
    )
    client = session.client(service_name, config=Config(retries={"max_attempts": 1}))
    return client, Stubber(client)


def _block_network(*_args: Any, **_kwargs: Any) -> Any:
    raise OfflineGuardError("Unexpected network access blocked in offline tests")


def _block_process(*_args: Any, **_kwargs: Any) -> Any:
    raise OfflineGuardError("Unexpected subprocess execution blocked in offline tests")


def _validate_allowed_command(args: Sequence[str]) -> list[str]:
    command = [str(part) for part in args]
    if not command:
        raise OfflineGuardError("Empty command is not allowed in offline tests")

    executable = command[0]
    if Path(executable).resolve() == CLI_LAUNCHER.resolve():
        return command

    if executable in _ALLOWED_LOCAL_BINARIES:
        if executable == "bash":
            if len(command) >= 2 and command[1] in ("-n", "-c"):
                return command
            raise OfflineGuardError(f"Disallowed bash invocation in offline tests: {command!r}")
        return command

    raise OfflineGuardError(f"Disallowed command in offline tests: {executable!r}")


class OfflineTestCase(unittest.TestCase):
    """Base test case enforcing credential-free, offline execution."""

    paths: DisposablePaths
    clock: FakeClock

    def setUp(self) -> None:
        super().setUp()
        temp_dir = tempfile.TemporaryDirectory(prefix="groceries-aws-test-")
        self.addCleanup(temp_dir.cleanup)
        self.paths = DisposablePaths.create(Path(temp_dir.name))
        self.clock = FakeClock()

        env_patch = mock.patch.dict(os.environ, scrubbed_env(self.paths), clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

        patches = (
            mock.patch.object(socket, "create_connection", side_effect=_block_network),
            mock.patch.object(socket.socket, "connect", side_effect=_block_network),
            mock.patch.object(socket.socket, "connect_ex", side_effect=_block_network),
            mock.patch.object(urllib.request, "urlopen", side_effect=_block_network),
            mock.patch.object(http.client.HTTPConnection, "connect", side_effect=_block_network),
            mock.patch.object(http.client.HTTPSConnection, "connect", side_effect=_block_network),
            mock.patch.object(URLLib3Session, "send", side_effect=_block_network),
            mock.patch.object(subprocess, "run", side_effect=_block_process),
            mock.patch.object(subprocess, "Popen", side_effect=_block_process),
            mock.patch.object(os, "system", side_effect=_block_process),
            mock.patch.object(os, "popen", side_effect=_block_process),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_allowed_command(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command = _validate_allowed_command(args)
        env = scrubbed_env(self.paths, extra=extra_env)
        if command[0] == "git":
            env.setdefault("GIT_CONFIG_GLOBAL", "/dev/null")
            env.setdefault("GIT_CONFIG_NOSYSTEM", "1")
            env.setdefault("GIT_TERMINAL_PROMPT", "0")
        with _REAL_SUBPROCESS_POPEN(
            command,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            stdout, stderr = process.communicate()
            returncode = process.returncode
        result = subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr=stderr)
        if check and returncode != 0:
            raise subprocess.CalledProcessError(returncode, command, output=stdout, stderr=stderr)
        return result

    def run_cli(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return self.run_allowed_command([str(CLI_LAUNCHER), *args], cwd=cwd, extra_env=extra_env)

    def run_bash_syntax_check(self, script_path: Path) -> subprocess.CompletedProcess[str]:
        return self.run_allowed_command(["bash", "-n", str(script_path)])
