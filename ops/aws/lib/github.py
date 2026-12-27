from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from argparse import Namespace
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TextIO

_OUTPUT_KEY_PATTERN = re.compile(r"\A[A-Za-z_][A-Za-z0-9_-]*\Z")
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(X-Amz-(?:Signature|Security-Token|Credential)=)[^&\s]+"),
    re.compile(r"(?i)(Authorization:\s*(?:Bearer|Token)\s+)\S+"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
)


class GitHubOutputError(ValueError):
    """Invalid GitHub Actions output, summary or boolean input."""


def sanitize_text(text: str, secrets: Iterable[str] = ()) -> str:
    sanitized = text.replace("\r", "")
    for secret in sorted({value for value in secrets if value}, key=len, reverse=True):
        sanitized = sanitized.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


def sanitize_single_line(text: str, secrets: Iterable[str] = ()) -> str:
    cleaned = sanitize_text(text, secrets=secrets)
    return " ".join(cleaned.replace("\n", " ").replace("\x00", "").split())


def parse_bool(raw: str | bool | None, *, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if not normalized:
        return default
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise GitHubOutputError(f"Expected boolean 'true' or 'false', got {raw!r}.")


def write_outputs(
    outputs: Mapping[str, str],
    output_file: Path | None = None,
    *,
    secrets: Iterable[str] = (),
) -> None:
    target = output_file
    if target is None:
        env_path = os.environ.get("GITHUB_OUTPUT", "").strip()
        if not env_path:
            return
        target = Path(env_path)

    lines: list[str] = []
    for key, raw_value in outputs.items():
        if not isinstance(key, str) or not _OUTPUT_KEY_PATTERN.match(key):
            raise GitHubOutputError(f"Invalid GitHub output key: {key!r}")
        if not isinstance(raw_value, str):
            raise GitHubOutputError(f"GitHub output value for {key!r} must be a string.")
        if "\n" in raw_value or "\r" in raw_value or "\x00" in raw_value:
            raise GitHubOutputError(f"GitHub output value for {key!r} must be single-line.")
        safe_value = sanitize_text(raw_value, secrets=secrets)
        if "\n" in safe_value or "\r" in safe_value:
            raise GitHubOutputError(f"GitHub output value for {key!r} must be single-line.")
        lines.append(f"{key}={safe_value}\n")

    with target.open("a", encoding="utf-8") as handle:
        handle.writelines(lines)
        handle.flush()


def append_summary(
    markdown: str,
    summary_file: Path | None = None,
    *,
    secrets: Iterable[str] = (),
) -> None:
    target = summary_file
    if target is None:
        env_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if not env_path:
            return
        target = Path(env_path)

    with target.open("a", encoding="utf-8") as handle:
        handle.write(sanitize_text(markdown, secrets=secrets))
        handle.flush()


def emit_mask(value: str, *, stream: TextIO | None = None) -> None:
    if not value or "\n" in value or "\r" in value:
        return
    target = stream if stream is not None else sys.stdout
    target.write(f"::add-mask::{value}\n")
    target.flush()


def emit_error(message: str, *, secrets: Iterable[str] = (), stream: TextIO | None = None) -> None:
    target = stream if stream is not None else sys.stderr
    target.write(f"::error::{sanitize_single_line(message, secrets=secrets)}\n")
    target.flush()


def read_dispatch_inputs(event_path: str) -> Mapping[str, str]:
    try:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GitHubOutputError("Could not read GitHub dispatch inputs.") from exc
    inputs = event.get("inputs") if isinstance(event, dict) else None
    if not isinstance(inputs, dict) or any(
        value is not None and not isinstance(value, str) for value in inputs.values()
    ):
        raise GitHubOutputError("Invalid GitHub dispatch inputs.")
    return {key: value or "" for key, value in inputs.items()}


def require_successful_staging_attempt(repository: str, default_branch: str, run_id: str, attempt: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not default_branch:
        raise GitHubOutputError("Set the GitHub repository and default branch before authorizing staging.")
    error = "Authorize requires a successful provisioning attempt on the default branch."
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}"],
            capture_output=True, text=True, check=True, timeout=30,
        )
        details = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise GitHubOutputError(error) from exc

    expected = {
        "id": run_id, "run_attempt": attempt, "path": ".github/workflows/run-staging.yml",
        "head_branch": default_branch, "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
    }
    if not isinstance(details, dict) or any(str(details.get(key)) != value for key, value in expected.items()):
        raise GitHubOutputError(error)


def _actions_endpoint(repository: str, resource: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise GitHubOutputError("Set a valid GitHub repository for release deployment.")
    return f"repos/{repository}/actions/{resource}"


def read_actions_json(repository: str, resource: str, *, paginate: bool = False) -> object:
    endpoint = _actions_endpoint(repository, resource)
    options = ["--paginate", "--slurp"] if paginate else []
    try:
        result = subprocess.run(
            ["gh", "api", *options, endpoint], capture_output=True, text=True, check=True, timeout=60,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise GitHubOutputError("Could not read GitHub Actions artifact metadata.") from exc


def download_actions_artifact(repository: str, artifact_id: str, destination: Path) -> None:
    if not re.fullmatch(r"[1-9][0-9]*", artifact_id):
        raise GitHubOutputError("Invalid GitHub Actions artifact ID.")
    endpoint = _actions_endpoint(repository, f"artifacts/{artifact_id}/zip")
    try:
        with destination.open("xb") as handle:
            subprocess.run(["gh", "api", endpoint], stdout=handle, stderr=subprocess.PIPE, check=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitHubOutputError("Could not download the selected GitHub Actions artifact by ID.") from exc

_ACTIVATION_STATES = {
    "not_started", "uncertain", "succeeded", "failed", "rolled_back", "rollback_failed", "migration_refused",
}
_CLEANUP_STATES = {"not_started", "unverified", "verified", "failed"}


def _summary_value(key: str, pattern: str) -> str:
    value = os.environ.get(key, "")
    return value if re.fullmatch(pattern, value) else "unknown"


def handle_deploy_summary(args: Namespace) -> int:
    production = args.target == "production"
    name = _summary_value("AWS_PRODUCTION_INSTANCE_NAME", r"groceries-production(-[a-z0-9-]+)?")
    title = "Production AWS release" if production else "Disposable rehearsal deployment"
    run_format = r"[1-9][0-9]{0,29}-[1-9][0-9]{0,8}"
    rehearsal = _summary_value("REHEARSAL_RUN_ID", run_format)
    if not production and rehearsal != "unknown":
        name = f"groceries-staging-{rehearsal}"
    fields = {
        "Target host": name,
        "Promoted staging run": _summary_value("STAGING_RUN_ID", run_format),
        "Run attempt": _summary_value("RUN_ATTEMPT", r"[1-9][0-9]{0,8}"),
        "Release artifact ID": _summary_value("RELEASE_ARTIFACT_ID", r"[1-9][0-9]*"),
        "Selected commit": _summary_value("RELEASE_COMMIT", r"[0-9a-f]{40}"),
        "Release SHA-256": _summary_value("RELEASE_SHA256", r"[0-9a-f]{64}"),
        "Prior commit": _summary_value("PRIOR_COMMIT", r"none|[0-9a-f]{40}"),
        "Running commit": _summary_value("RUNNING_COMMIT", r"none|[0-9a-f]{40}"),
    }
    if not production:
        fields["Forced failure"] = _summary_value("REHEARSAL_FORCE_FAILURE", r"true|false")
    for label, key, allowed in (
        ("Activation", "ACTIVATION", _ACTIVATION_STATES), ("Remote cleanup", "REMOTE_CLEANUP", _CLEANUP_STATES),
        ("Firewall cleanup", "FIREWALL_CLEANUP", _CLEANUP_STATES),
    ):
        value = os.environ.get(key, "")
        fields[label] = value if value in allowed else "unverified"
    fields["Outcome"] = _summary_value("DEPLOY_OUTCOME", r"success|failure|cancelled|skipped")
    summary = f"## {title}\n\n| Item | Value |\n| --- | --- |\n"
    summary += "".join(f"| {label} | `{value}` |\n" for label, value in fields.items())
    append_summary(summary)
    return 0
