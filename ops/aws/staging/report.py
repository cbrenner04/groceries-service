from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ops.aws import cli
from ops.aws.lib import firewall, github, lightsail, ssh
from ops.aws.staging import host

MAX_CONNECTION_ARTIFACT_BYTES = 4096
CONNECTION_FILENAME = "staging-connection.json"

_COMMIT_PATTERN = re.compile(r"\A[0-9a-f]{40}\Z")
_ARTIFACT_ID_PATTERN = re.compile(r"\A[1-9][0-9]*\Z")
_SHA256_PATTERN = re.compile(r"\A[0-9a-f]{64}\Z")


class ReportValidationError(ValueError):
    """Invalid staging connection artifact or run summary input."""


@dataclass(frozen=True)
class ConnectionDetails:
    run_id: str
    ipv4: str
    expiry: str
    ssh_host_key: str
    service_commit: str
    release_artifact_id: str
    release_sha256: str
    api_url: str = host.STAGING_API_URL
    frontend_url: str = host.STAGING_FRONTEND_URL


@dataclass(frozen=True)
class SummaryContext:
    run_id: str
    workflow_run_attempt: str
    service_commit: str
    release_artifact_id: str
    release_sha256: str
    staging_ipv4: str
    expiry: str
    ssh_host_key: str
    host_ready: bool
    local_ssh_configured: bool
    retain_host: bool
    should_teardown: bool
    teardown_ok: str
    provision_result: str = "success"
    provision_error: str = ""
    teardown_note: str = ""
    github_server_url: str = "https://github.com"
    github_repository: str = "cbrenner04/groceries-service"
    masked_secrets: tuple[str, ...] = ()


def build_connection_payload(details: ConnectionDetails) -> dict[str, str]:
    try:
        run_id = lightsail.validate_github_run_attempt_id(details.run_id)
        ipv4 = firewall.validate_public_ipv4(details.ipv4)
        lightsail.parse_utc_timestamp(details.expiry)
        host_key = ssh.validate_ed25519_host_key(details.ssh_host_key)
    except (lightsail.LightsailError, firewall.FirewallError, ssh.SshError) as exc:
        raise ReportValidationError(str(exc)) from exc

    if details.api_url != host.STAGING_API_URL:
        raise ReportValidationError("Unexpected staging api_url for connection artifact.")
    if details.frontend_url != host.STAGING_FRONTEND_URL:
        raise ReportValidationError("Unexpected staging frontend_url for connection artifact.")
    if not _COMMIT_PATTERN.match(details.service_commit):
        raise ReportValidationError("Invalid service_commit for connection artifact.")
    if not _ARTIFACT_ID_PATTERN.match(details.release_artifact_id):
        raise ReportValidationError("Invalid release_artifact_id for connection artifact.")
    if not _SHA256_PATTERN.match(details.release_sha256):
        raise ReportValidationError("Invalid release_sha256 for connection artifact.")

    return {
        "run_id": run_id,
        "ipv4": ipv4,
        "expiry": details.expiry,
        "ssh_host_key": host_key,
        "api_url": details.api_url,
        "frontend_url": details.frontend_url,
        "service_commit": details.service_commit,
        "release_artifact_id": details.release_artifact_id,
        "release_sha256": details.release_sha256,
    }


def write_connection_artifact(
    details: ConnectionDetails,
    output_path: Path,
    *,
    retain_host: bool,
    github_ref: str,
    default_branch: str,
) -> Path:
    if not retain_host:
        raise ReportValidationError("Refusing to emit staging-connection.json for a non-retained run.")
    if not default_branch or github_ref != f"refs/heads/{default_branch}":
        raise ReportValidationError("Refusing to emit staging-connection.json outside the default branch.")
    if output_path.name != CONNECTION_FILENAME:
        raise ReportValidationError(f"Connection artifact filename must be {CONNECTION_FILENAME}.")

    payload = build_connection_payload(details)
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    if len(encoded) >= MAX_CONNECTION_ARTIFACT_BYTES:
        raise ReportValidationError("staging-connection.json exceeds the 4096-byte consumer cap.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(encoded)
    return output_path


def determine_teardown_state(
    *,
    retain_host: bool,
    should_teardown: bool,
    teardown_ok: str,
) -> str:
    if retain_host:
        return "retained"
    normalized_ok = teardown_ok.strip().lower()
    if normalized_ok == "true":
        return "removed"
    if normalized_ok == "false" or should_teardown:
        return "cleanup_failed"
    return "not_run"


def render_summary(ctx: SummaryContext) -> tuple[str, int]:
    host_state = "ready" if ctx.host_ready else "not_ready"
    teardown_state = determine_teardown_state(
        retain_host=ctx.retain_host,
        should_teardown=ctx.should_teardown,
        teardown_ok=ctx.teardown_ok,
    )

    lines = [
        "## AWS staging run",
        "",
        "| Item | Value |",
        "| --- | --- |",
        f"| Run ID | `{ctx.run_id}` (attempt {ctx.workflow_run_attempt}) |",
        f"| Service commit | `{ctx.service_commit}` |",
        f"| Release artifact ID | `{ctx.release_artifact_id}` |",
        f"| Release SHA-256 | `{ctx.release_sha256}` |",
        f"| Staging API | {host.STAGING_API_URL} |",
        f"| Staging frontend | {host.STAGING_FRONTEND_URL} |",
        f"| Host IPv4 | {ctx.staging_ipv4} |",
        f"| Expires (UTC) | {ctx.expiry} |",
        f"| Host | {host_state} |",
        f"| Teardown | {teardown_state} |",
        "| E2E tests | Local only (not run by Actions) |",
    ]

    if ctx.retain_host:
        manage_url = f"{ctx.github_server_url}/{ctx.github_repository}/actions/workflows/manage-staging.yml"
        lines.extend(
            [
                "",
                "### Browser staging",
                "",
                f"Use {host.STAGING_FRONTEND_URL} for browser testing. The API is available at {host.STAGING_API_URL}.",
                "",
                "### SSH access and early stop",
                "",
                f"Use [Manage AWS staging]({manage_url}) with run ID `{ctx.run_id}` "
                "to authorize one public IPv4 for SSH or stop the run early.",
            ]
        )
        if ctx.local_ssh_configured and ctx.staging_ipv4 and ctx.ssh_host_key:
            lines.extend(
                [
                    "",
                    "### Local feature tests",
                    "",
                    "This host was retained with SSH open to **local_ssh_ipv4**. "
                    "From `groceries_features`, run `ENV=staging bundle exec rspec`.",
                    "",
                    f"Enrolled SSH public pin: `{ctx.staging_ipv4} {ctx.ssh_host_key}`",
                ]
            )
        else:
            lines.append(
                "Port 22 remains limited to the provisioner. Choose **authorize** to enable SSH from your public IPv4."
            )
    elif teardown_state == "removed":
        lines.extend(["", "The disposable host and DNS for this run were removed at the end of the workflow."])
    elif teardown_state == "cleanup_failed":
        lines.extend(
            ["", "Guarded teardown did not complete. Scheduled expiry remains enabled as the cleanup backstop."]
        )

    if ctx.provision_error:
        safe_prov = github.sanitize_single_line(ctx.provision_error, secrets=ctx.masked_secrets)
        lines.extend(["", f"**Provisioning note:** {safe_prov}"])
    if ctx.teardown_note:
        safe_td = github.sanitize_single_line(ctx.teardown_note, secrets=ctx.masked_secrets)
        lines.extend(["", f"**Teardown note:** {safe_td}"])

    markdown = github.sanitize_text("\n".join(lines) + "\n", secrets=ctx.masked_secrets)
    provision_ok = ctx.host_ready and ctx.provision_result == "success"
    exit_code = cli.EXIT_OK if (provision_ok and teardown_state != "cleanup_failed") else cli.EXIT_ERROR
    return markdown, exit_code


def publish_summary(ctx: SummaryContext, *, summary_file: Path | None = None) -> int:
    markdown, exit_code = render_summary(ctx)
    github.append_summary(markdown, summary_file=summary_file, secrets=ctx.masked_secrets)
    return exit_code


def handle_connection(args: argparse.Namespace) -> int:
    def opt(arg_val: str | None, env_name: str, default: str = "") -> str:
        return arg_val if arg_val is not None else os.environ.get(env_name, default)

    try:
        retain_host = github.parse_bool(opt(args.retain_host, "RETAIN_HOST", "false"), default=False)
        details = ConnectionDetails(
            run_id=opt(args.run_id, "RUN_ID"),
            ipv4=opt(args.ipv4, "STAGING_IPV4"),
            expiry=opt(args.expiry, "EXPIRY"),
            ssh_host_key=opt(args.ssh_host_key, "SSH_HOST_KEY"),
            service_commit=opt(args.service_commit, "RELEASE_COMMIT"),
            release_artifact_id=opt(args.release_artifact_id, "RELEASE_ARTIFACT_ID"),
            release_sha256=opt(args.release_sha256, "RELEASE_SHA256"),
        )
        write_connection_artifact(
            details,
            cli.resolve_path(args.output, cwd=args.cwd),
            retain_host=retain_host,
            github_ref=opt(args.github_ref, "GITHUB_REF"),
            default_branch=opt(args.default_branch, "DEFAULT_BRANCH"),
        )
    except (ReportValidationError, github.GitHubOutputError) as exc:
        raise cli.ValidationError(str(exc)) from exc
    return cli.EXIT_OK


def _collect_masked_secrets(explicit: Iterable[str]) -> tuple[str, ...]:
    values = [item for item in explicit if item]
    local_ssh_ip = os.environ.get("LOCAL_SSH_IPV4", "").strip()
    if local_ssh_ip:
        values.append(local_ssh_ip)
    return tuple(values)


def handle_summary(args: argparse.Namespace) -> int:
    def opt(arg_val: str | None, env_name: str, default: str = "") -> str:
        return arg_val if arg_val is not None else os.environ.get(env_name, default)

    try:
        host_ready = github.parse_bool(opt(args.host_ready, "HOST_READY", "false"), default=False)
        local_ssh_configured = github.parse_bool(
            opt(args.local_ssh_configured, "LOCAL_SSH_CONFIGURED", "false"),
            default=False,
        )
        retain_host = github.parse_bool(opt(args.retain_host, "RETAIN_HOST", "false"), default=False)
        should_teardown = github.parse_bool(opt(args.should_teardown, "SHOULD_TEARDOWN", "false"), default=False)
    except github.GitHubOutputError as exc:
        raise cli.ValidationError(str(exc)) from exc

    ctx = SummaryContext(
        run_id=opt(args.run_id, "RUN_ID"),
        workflow_run_attempt=opt(
            args.workflow_run_attempt,
            "WORKFLOW_RUN_ATTEMPT",
            os.environ.get("GITHUB_RUN_ATTEMPT", ""),
        ),
        service_commit=opt(args.service_commit, "RELEASE_COMMIT"),
        release_artifact_id=opt(args.release_artifact_id, "RELEASE_ARTIFACT_ID"),
        release_sha256=opt(args.release_sha256, "RELEASE_SHA256"),
        staging_ipv4=opt(args.staging_ipv4, "STAGING_IPV4"),
        expiry=opt(args.expiry, "EXPIRY"),
        ssh_host_key=opt(args.ssh_host_key, "SSH_HOST_KEY"),
        host_ready=host_ready,
        local_ssh_configured=local_ssh_configured,
        retain_host=retain_host,
        should_teardown=should_teardown,
        teardown_ok=opt(args.teardown_ok, "TEARDOWN_OK"),
        provision_result=opt(args.provision_result, "PROVISION_RESULT", "success"),
        provision_error=opt(args.provision_error, "PROVISION_ERROR"),
        teardown_note=opt(args.teardown_note, "TEARDOWN_NOTE"),
        github_server_url=os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
        github_repository=os.environ.get("GITHUB_REPOSITORY", "cbrenner04/groceries-service"),
        masked_secrets=_collect_masked_secrets(args.mask_secret),
    )
    summary_file = cli.resolve_path(args.summary_file, cwd=args.cwd) if args.summary_file else None
    return publish_summary(ctx, summary_file=summary_file)
