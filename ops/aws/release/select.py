from __future__ import annotations

import argparse
import os

from ops.aws import cli
from ops.aws.lib import artifacts, github, lightsail


def handle_select(args: argparse.Namespace) -> int:
    from ops.aws.release import targets

    repository = os.environ.get("GITHUB_REPOSITORY", "")
    branch = os.environ.get("DEFAULT_BRANCH", "")
    try:
        if not github.parse_bool(os.environ.get("CONFIRM_LOCAL_E2E")):
            raise cli.ValidationError(
                "Confirm local E2E success for this exact staging run, attempt, commit and artifact."
            )
        targets.read_rehearsal_options(args.target)
        run_id = lightsail.validate_github_run_attempt_id(os.environ.get("STAGING_RUN_ID", ""))
        number, attempt = run_id.split("-")
        github.require_successful_staging_attempt(repository, branch, number, attempt)
        connection = artifacts.read_connection(repository, run_id)
        release = artifacts.Release(
            run_id, str(connection.get("service_commit")), str(connection.get("release_artifact_id")),
            str(connection.get("release_sha256")),
        )
        artifacts.verify_metadata(repository, release)
    except (github.GitHubOutputError, lightsail.LightsailError, artifacts.ArtifactError, OSError) as exc:
        raise cli.CliError(str(exc)) from exc

    cli.write_github_outputs({
        "staging_run_id": release.run_id,
        "run_number": release.run_number,
        "run_attempt": release.run_attempt,
        "service_commit": release.commit,
        "release_artifact_id": release.artifact_id,
        "release_sha256": release.sha256,
    })
    summary = (
        "## Selected AWS release\n"
        "| Item | Value |\n| --- | --- |\n"
        f"| Target | `{args.target}` |\n"
        f"| Staging run ID | `{release.run_id}` (attempt {release.run_attempt}) |\n"
        f"| Service commit | `{release.commit}` |\n"
        f"| Release artifact ID | `{release.artifact_id}` |\n"
        f"| Release SHA-256 | `{release.sha256}` |\n"
        "| Local E2E confirmed | `true` |\n"
    )
    if args.target == "production":
        summary += (
            "\nCompare commit, artifact ID and SHA-256 against your local E2E test record "
            "before approving the protected `production` deployment.\n"
        )
    cli.append_github_summary(summary)
    return cli.EXIT_OK
