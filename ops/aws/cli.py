from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2

_OUTPUT_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(X-Amz-(?:Signature|Security-Token|Credential)=)[^&\s]+"),
    re.compile(r"(?i)(Authorization:\s*(?:Bearer|Token)\s+)\S+"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
)


class CliError(Exception):
    """Operational CLI error with an exit code and optional secrets to redact."""

    def __init__(self, message: str, *, exit_code: int = EXIT_ERROR, secrets: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.secrets = tuple(secrets)


class ValidationError(CliError):
    """Input or argument validation error."""

    def __init__(self, message: str, *, secrets: Iterable[str] = ()) -> None:
        super().__init__(message, exit_code=EXIT_USAGE, secrets=secrets)


@dataclass(frozen=True)
class CommandSpec:
    name: str
    help: str
    configure: Callable[[argparse.ArgumentParser], None]
    handler: Callable[[argparse.Namespace], int]


COMMANDS: tuple[CommandSpec, ...] = ()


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


def resolve_path(raw_path: str | Path, *, cwd: Path | None = None) -> Path:
    value = os.fspath(raw_path)
    if not value or not value.strip() or "\x00" in value:
        raise ValidationError("Path must be a non-empty string without NUL characters.")
    candidate = Path(value)
    if candidate.is_absolute():
        return candidate.resolve(strict=False)
    base = cwd if cwd is not None else Path.cwd()
    return (base / candidate).resolve(strict=False)


def write_github_outputs(outputs: Mapping[str, str], output_file: Path | None = None) -> None:
    target = output_file
    if target is None:
        env_path = os.environ.get("GITHUB_OUTPUT", "").strip()
        if not env_path:
            return
        target = Path(env_path)

    lines: list[str] = []
    for key, value in outputs.items():
        if not _OUTPUT_KEY_PATTERN.match(key):
            raise ValidationError(f"Invalid GitHub output key: {key!r}")
        if "\n" in value or "\r" in value:
            raise ValidationError(f"GitHub output value for {key!r} must be single-line.")
        lines.append(f"{key}={value}\n")

    with target.open("a", encoding="utf-8") as handle:
        handle.writelines(lines)


def append_github_summary(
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


class _CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValidationError(message)


def build_parser(commands: Sequence[CommandSpec] = COMMANDS) -> argparse.ArgumentParser:
    epilog = (
        "No operational subcommands are registered yet."
        if not commands
        else None
    )
    parser = _CliArgumentParser(
        prog="bin/aws",
        description="AWS automation CLI for groceries-service.",
        epilog=epilog,
    )
    if commands:
        subparsers = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
        for command in commands:
            subparser = subparsers.add_parser(command.name, help=command.help, description=command.help)
            command.configure(subparser)
            subparser.set_defaults(_handler=command.handler)
    else:
        parser.add_argument("command", metavar="COMMAND", help="Registered AWS automation command.")
        parser.add_argument("args", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    commands: Sequence[CommandSpec] = COMMANDS,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    cwd: Path | None = None,
) -> int:
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr
    caller_cwd = (cwd if cwd is not None else Path.cwd()).resolve(strict=False)
    parser = build_parser(commands)

    try:
        with redirect_stdout(out_stream), redirect_stderr(err_stream):
            namespace = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else EXIT_ERROR
    except CliError as exc:
        err_stream.write(f"error: {sanitize_text(str(exc), secrets=exc.secrets)}\n")
        return exc.exit_code

    handler = getattr(namespace, "_handler", None)
    if handler is None:
        unknown = sanitize_text(str(getattr(namespace, "command", "")))
        err_stream.write(f"error: unknown command {unknown!r}. Run 'bin/aws --help' for usage.\n")
        return EXIT_USAGE

    namespace.cwd = caller_cwd
    try:
        with redirect_stdout(out_stream), redirect_stderr(err_stream):
            return int(handler(namespace))
    except CliError as exc:
        err_stream.write(f"error: {sanitize_text(str(exc), secrets=exc.secrets)}\n")
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
