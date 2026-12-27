from __future__ import annotations

import argparse
import os
import signal
import tempfile
from subprocess import CompletedProcess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ops.aws import cli
from ops.aws.lib import artifacts, firewall, github, lightsail, ssh
from ops.aws.release import targets
from ops.aws.staging.provision import default_resolve_runner_ipv4

HOST_FILES = ("deploy-release.sh", "groceries.service", "health-check.sh")
AWS_DIR = Path(__file__).resolve().parents[1]
REMOTE_TEMPLATE = "/run/groceries-deploy.XXXXXXXX"
REMOTE_PREFIX = ("/run/groceries-deploy.",)
SSH_TIMEOUT = 30
DEPLOY_ERRORS = (
    cli.CliError, artifacts.ArtifactError, firewall.FirewallError, github.GitHubOutputError,
    lightsail.LightsailError, ssh.SshError, OSError, UnicodeError,
)


@dataclass
class DeployReport:
    prior_commit: str = "unknown"
    running_commit: str = "unknown"
    activation: str = "not_started"
    firewall_cleanup: str = "not_started"
    remote_cleanup: str = "not_started"

    def write(self) -> None:
        cli.write_github_outputs({
            "prior_commit": self.prior_commit,
            "running_commit": self.running_commit,
            "deploy_ok": str(self.activation == "succeeded").lower(),
            "activation": self.activation,
            "firewall_cleanup": self.firewall_cleanup,
            "remote_cleanup": self.remote_cleanup,
        })


def _read_commit(session: ssh.SshSession) -> str:
    probe = (
        "if [ ! -e /opt/groceries/current ] && [ ! -L /opt/groceries/current ]; "
        "then echo none; else cat /opt/groceries/current/COMMIT; fi"
    )
    value = session.run(["sudo", "-n", "sh", "-c", probe], timeout=SSH_TIMEOUT).stdout.strip()
    if value == "none" or artifacts.COMMIT_PATTERN.fullmatch(value):
        return value
    raise cli.CliError("Could not verify the host's current release commit.")


def _activation_result(
    result: CompletedProcess[str], release: artifacts.Release, report: DeployReport,
) -> str:
    if result.returncode == 0 and report.running_commit == release.commit:
        return "succeeded"
    if result.returncode in (0, 255) or report.running_commit == "unknown":
        return "uncertain"
    lines = result.stderr.splitlines()
    prior = report.prior_commit
    if f"Release {release.commit} failed readiness checks and prior release {prior} did not recover." in lines:
        return "rollback_failed"
    if (
        prior == report.running_commit and artifacts.COMMIT_PATTERN.fullmatch(prior)
        and f"Release {release.commit} failed readiness checks; rolled back to prior release {prior} "
        "without modifying the database." in lines
    ):
        return "rolled_back"
    if any(line.startswith("Release has unapplied schema migrations (") for line in lines):
        return "migration_refused"
    return "failed"


def _transfer_and_activate(
    client: Any, target: targets.DeployTarget, directory: Path, release: artifacts.Release, report: DeployReport,
) -> None:
    target.require_unexpired(datetime.now(timezone.utc))
    with ssh.open_ssh_session(
        client, instance_name=target.config.name, expected_ip=target.ip, host_key=target.host_key,
    ) as session:
        # Record pending cleanup before mktemp. An interrupted response can leave an unknown path.
        report.remote_cleanup = "unverified"
        report.write()
        remote_dir = session.make_remote_temp_dir(REMOTE_TEMPLATE, allowed_prefixes=REMOTE_PREFIX, timeout=SSH_TIMEOUT)
        try:
            for name in artifacts.RELEASE_FILES:
                session.upload_file(directory / name, remote_dir, name, allowed_prefixes=REMOTE_PREFIX, timeout=300)
            for name in HOST_FILES:
                session.upload_file(
                    AWS_DIR / name, remote_dir, name, allowed_prefixes=REMOTE_PREFIX, timeout=SSH_TIMEOUT,
                )

            report.prior_commit = _read_commit(session)
            target.require_unexpired(datetime.now(timezone.utc))
            report.activation = "uncertain"
            report.write()
            command = [
                "sudo", "-n", "bash", "-c", 'chmod 0755 -- "$1" "$2" && exec "$1" "${@:3}"', "--",
                f"{remote_dir}/deploy-release.sh", f"{remote_dir}/health-check.sh",
            ]
            if target.force_failure:
                command.append("--simulate-readiness-failure")
            command.extend([remote_dir, release.commit, release.sha256, release.run_id, release.artifact_id])
            try:
                result = session.run(command, check=False, timeout=540)
            finally:
                report.running_commit = _read_commit(session)
            report.activation = _activation_result(result, release, report)
        finally:
            try:
                session.remove_remote_dir(remote_dir, allowed_prefixes=REMOTE_PREFIX, timeout=SSH_TIMEOUT)
                report.remote_cleanup = "verified"
            except DEPLOY_ERRORS:
                report.remote_cleanup = "failed"
                github.emit_error("Failed to remove the remote deployment directory.")


def deploy_release(
    client: Any, repository: str, branch: str, release: artifacts.Release,
    config: targets.TargetConfig, report: DeployReport,
) -> bool:
    phase = "verify the release artifact"
    try:
        with tempfile.TemporaryDirectory(prefix="groceries-release-deploy-") as work:
            directory = artifacts.download_release(repository, release, Path(work))
            phase = "verify the deployment target and runner IPv4"
            try:
                runner_ip = firewall.validate_public_ipv4(default_resolve_runner_ipv4())
            except RuntimeError as exc:
                raise cli.CliError("Could not resolve the runner public IPv4.") from exc
            target = targets.resolve_target(client, config, repository, branch, runner_ip)
            phase = "open temporary SSH ingress"
            report.firewall_cleanup = "unverified"
            report.write()
            body_error = None
            with firewall.temporary_ssh_access(
                client, config.name, target.rules, runner_ip, require_existing_ssh=config.production,
                confirm_instance=target.confirm_instance,
            ):
                phase = "transfer, activate or verify the remote release"
                try:
                    _transfer_and_activate(client, target, directory, release, report)
                except (KeyboardInterrupt, *DEPLOY_ERRORS) as exc:
                    body_error = exc
                finally:
                    report.write()
            report.firewall_cleanup = "verified"
            if body_error is not None:
                raise body_error
    except firewall.FirewallRestoreError:
        report.firewall_cleanup = "failed"
        github.emit_error("Could not verify firewall restoration. Check Lightsail ingress before retrying.")
        return False
    except DEPLOY_ERRORS:
        github.emit_error(f"Could not {phase}. See the deployment summary for the observed state.")
        return False
    except KeyboardInterrupt:
        github.emit_error("Deployment interrupted. See the deployment summary for the observed state.")
        return False
    finally:
        report.write()

    if report.activation != "succeeded":
        github.emit_error(f"Release activation outcome: {report.activation}.")
    return report.activation == "succeeded" and report.remote_cleanup == "verified"


def _interrupt(_number, _frame) -> None:
    raise KeyboardInterrupt


def handle_deploy(args: argparse.Namespace) -> int:
    config = targets.read_target_config(args.target)
    try:
        release = artifacts.Release(
            os.environ.get("STAGING_RUN_ID", ""), os.environ.get("RELEASE_COMMIT", ""),
            os.environ.get("RELEASE_ARTIFACT_ID", ""), os.environ.get("RELEASE_SHA256", ""),
        )
    except (artifacts.ArtifactError, lightsail.LightsailError) as exc:
        raise cli.ValidationError(str(exc)) from exc
    if (release.run_number, release.run_attempt) != (os.environ.get("RUN_NUMBER"), os.environ.get("RUN_ATTEMPT")):
        raise cli.ValidationError("Release run number and attempt do not match the selected staging run ID.")

    report = DeployReport()
    report.write()
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        success = deploy_release(
            lightsail.make_lightsail_client(), os.environ.get("GITHUB_REPOSITORY", ""),
            os.environ.get("DEFAULT_BRANCH", ""), release, config, report,
        )
    finally:
        signal.signal(signal.SIGTERM, previous)
    return cli.EXIT_OK if success else cli.EXIT_ERROR
