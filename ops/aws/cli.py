from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from ops.aws.lib import github

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2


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


def sanitize_text(text: str, secrets: Iterable[str] = ()) -> str:
    return github.sanitize_text(text, secrets=secrets)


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
    try:
        github.write_outputs(outputs, output_file)
    except github.GitHubOutputError as exc:
        raise ValidationError(str(exc)) from exc


def append_github_summary(
    markdown: str,
    summary_file: Path | None = None,
    *,
    secrets: Iterable[str] = (),
) -> None:
    github.append_summary(markdown, summary_file, secrets=secrets)


def _lazy_handler(module_path: str, func_name: str) -> Callable[[argparse.Namespace], int]:
    def _dispatch(args: argparse.Namespace) -> int:
        module = __import__(module_path, fromlist=[func_name])
        return int(getattr(module, func_name)(args))

    return _dispatch


def _configure_staging(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="staging_action", metavar="ACTION", required=True)

    identity = subparsers.add_parser(
        "identity",
        help="Validate staging settings and record run identity.",
        description="Validate staging settings and record run identity.",
    )
    identity.add_argument("--mode", choices=("provision", "finalize"), default="provision")
    identity.add_argument("--role-arn", default=None)
    identity.add_argument("--hosted-zone-id", default=None)
    identity.add_argument("--host-key-bucket", default=None)
    identity.add_argument("--tls-bucket", default=None)
    identity.add_argument("--github-run-id", default=None)
    identity.add_argument("--github-run-attempt", default=None)
    identity.add_argument("--interactive", default=None)
    identity.add_argument("--output-file", default=None)
    identity.set_defaults(_handler=_lazy_handler("ops.aws.staging.provision", "handle_identity"))

    prov = subparsers.add_parser(
        "provision",
        help="Provision disposable staging host, bootstrap and publish HTTPS.",
        description="Provision disposable staging host, bootstrap and publish HTTPS.",
    )
    prov.add_argument("--run-id", default=None)
    prov.add_argument("--expires-at", default=None)
    prov.add_argument("--bundle", default=None)
    prov.add_argument("--interactive", default=None)
    prov.add_argument("--local-ssh-ipv4", default=None)
    prov.add_argument("--hosted-zone-id", default=None)
    prov.add_argument("--host-key-bucket", default=None)
    prov.add_argument("--tls-bucket", default=None)
    prov.add_argument("--release-dir", default=None)
    prov.add_argument("--release-commit", default=None)
    prov.add_argument("--release-sha256", default=None)
    prov.add_argument("--work-dir", default=None)
    prov.add_argument("--output-file", default=None)
    prov.set_defaults(_handler=_lazy_handler("ops.aws.staging.provision", "handle_provision"))

    teardown = subparsers.add_parser(
        "teardown",
        help="Remove owned staging DNS and delete the verified Lightsail host.",
        description="Remove owned staging DNS and delete the verified Lightsail host.",
    )
    teardown.add_argument("--run-id", default=None)
    teardown.add_argument("--hosted-zone-id", default=None)
    teardown.add_argument("--staging-ipv4", default=None)
    teardown.add_argument("--output-file", default=None)
    teardown.set_defaults(_handler=_lazy_handler("ops.aws.staging.finalize", "handle_teardown"))

    connection = subparsers.add_parser(
        "connection",
        help="Write the retained staging-connection.json artifact.",
        description="Write the retained staging-connection.json artifact.",
    )
    connection.add_argument("--output", required=True)
    connection.add_argument("--run-id", default=None)
    connection.add_argument("--ipv4", default=None)
    connection.add_argument("--expiry", default=None)
    connection.add_argument("--ssh-host-key", default=None)
    connection.add_argument("--service-commit", default=None)
    connection.add_argument("--release-artifact-id", default=None)
    connection.add_argument("--release-sha256", default=None)
    connection.add_argument("--retain-host", default=None)
    connection.add_argument("--github-ref", default=None)
    connection.add_argument("--default-branch", default=None)
    connection.set_defaults(_handler=_lazy_handler("ops.aws.staging.report", "handle_connection"))

    summary = subparsers.add_parser(
        "summary",
        help="Publish the AWS staging run summary and final status.",
        description="Publish the AWS staging run summary and final status.",
    )
    summary.add_argument("--summary-file", default=None)
    summary.add_argument("--run-id", default=None)
    summary.add_argument("--workflow-run-attempt", default=None)
    summary.add_argument("--service-commit", default=None)
    summary.add_argument("--release-artifact-id", default=None)
    summary.add_argument("--release-sha256", default=None)
    summary.add_argument("--staging-ipv4", default=None)
    summary.add_argument("--expiry", default=None)
    summary.add_argument("--ssh-host-key", default=None)
    summary.add_argument("--host-ready", default=None)
    summary.add_argument("--local-ssh-configured", default=None)
    summary.add_argument("--retain-host", default=None)
    summary.add_argument("--should-teardown", default=None)
    summary.add_argument("--teardown-ok", default=None)
    summary.add_argument("--provision-result", default=None)
    summary.add_argument("--provision-error", default=None)
    summary.add_argument("--teardown-note", default=None)
    summary.add_argument("--mask-secret", action="append", default=[])
    summary.set_defaults(_handler=_lazy_handler("ops.aws.staging.report", "handle_summary"))

    validate_request = subparsers.add_parser("validate-request", help="Validate a staging management dispatch.")
    validate_request.set_defaults(_handler=_lazy_handler("ops.aws.staging.authorize", "handle_validate_request"))

    authorize = subparsers.add_parser("authorize", help="Replace SSH access for one staging attempt.")
    authorize.add_argument("run_id", nargs="?")
    authorize.add_argument("operator_ipv4", nargs="?")
    authorize.set_defaults(_handler=_lazy_handler("ops.aws.staging.authorize", "handle_authorize"))

    stop = subparsers.add_parser("stop", help="Stop one staging attempt after confirming DNS absence.")
    stop.add_argument("run_id", nargs="?")
    stop.set_defaults(_handler=_lazy_handler("ops.aws.staging.stop", "handle_stop"))

    validate_cleanup = subparsers.add_parser("validate-cleanup", help="Validate the staging cleanup role and zone.")
    validate_cleanup.set_defaults(_handler=_lazy_handler("ops.aws.staging.expire", "handle_validate_cleanup"))

    expire = subparsers.add_parser("expire", help="Clean up expired staging runs.")
    expire.set_defaults(_handler=_lazy_handler("ops.aws.staging.expire", "handle_expire"))

    host = subparsers.add_parser("host", help="Create or delete a disposable staging host.")
    host_actions = host.add_subparsers(dest="host_action", metavar="ACTION", required=True)
    create = host_actions.add_parser("create", help="Create a disposable staging host and enroll its SSH pin.")
    create.add_argument("run_id")
    create.add_argument("expires_at")
    create.add_argument("ssh_ipv4_cidr")
    create.add_argument("bundle", nargs="?", choices=("nano_3_0", "micro_3_0"), default="nano_3_0")
    create.set_defaults(_handler=_lazy_handler("ops.aws.staging.host", "handle_host_create"))
    delete = host_actions.add_parser("delete", help="Delete a verified disposable staging host.")
    delete.add_argument("run_id")
    delete.set_defaults(_handler=_lazy_handler("ops.aws.staging.host", "handle_host_delete"))

    dns = subparsers.add_parser("dns", help="Publish, verify or remove staging DNS.")
    dns.add_argument("dns_action", choices=("publish", "verify", "remove"))
    dns.add_argument("run_id")
    dns.set_defaults(_handler=_lazy_handler("ops.aws.staging.proxy", "handle_dns"))


def _staging_fallback(_args: argparse.Namespace) -> int:
    raise ValidationError("Specify a staging subcommand. Run 'bin/aws staging --help' for usage.")


def _configure_release(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="release_action", metavar="ACTION", required=True)
    select = subparsers.add_parser("select", help="Select the exact confirmed staging release.")
    select.add_argument("--target", choices=("disposable-rehearsal", "production"), required=True)
    select.set_defaults(_handler=_lazy_handler("ops.aws.release.select", "handle_select"))
    validate = subparsers.add_parser("validate-target", help="Validate release target settings before AWS OIDC.")
    validate.add_argument("--target", choices=("disposable-rehearsal", "production"), required=True)
    validate.set_defaults(_handler=_lazy_handler("ops.aws.release.targets", "handle_validate_target"))
    deploy = subparsers.add_parser("deploy", help="Verify and activate a release on a verified AWS target.")
    deploy.add_argument("--target", choices=("disposable-rehearsal", "production"), required=True)
    deploy.set_defaults(_handler=_lazy_handler("ops.aws.release.deploy", "handle_deploy"))
    summary = subparsers.add_parser("summary", help="Publish the activation and cleanup outcomes.")
    summary.add_argument("--target", choices=("disposable-rehearsal", "production"), required=True)
    summary.set_defaults(_handler=_lazy_handler("ops.aws.lib.github", "handle_deploy_summary"))


def _release_fallback(_args: argparse.Namespace) -> int:
    raise ValidationError("Specify a release subcommand. Run 'bin/aws release --help' for usage.")


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        name="staging",
        help="Provision, tear down and report disposable AWS staging runs.",
        configure=_configure_staging,
        handler=_staging_fallback,
    ),
    CommandSpec(
        name="release",
        help="Promote an exact tested AWS release.",
        configure=_configure_release,
        handler=_release_fallback,
    ),
)


class _CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValidationError(message)


def build_parser(commands: Sequence[CommandSpec] = COMMANDS) -> argparse.ArgumentParser:
    epilog = "No operational subcommands are registered yet." if not commands else None
    parser = _CliArgumentParser(
        prog="bin/aws",
        description="AWS automation CLI for groceries-service.",
        epilog=epilog,
    )
    if commands:
        subparsers = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
        for command in commands:
            subparser = subparsers.add_parser(command.name, help=command.help, description=command.help)
            subparser.set_defaults(_handler=command.handler)
            command.configure(subparser)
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
    from ops.aws.cli import main as canonical_main

    raise SystemExit(canonical_main())
