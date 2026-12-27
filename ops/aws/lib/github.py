from __future__ import annotations

import os
import re
import sys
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
