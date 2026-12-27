"""Build and verify an Ubuntu release using Docker and a trusted tooling checkout."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

COMMIT_PATTERN = r"[0-9a-f]{40}"
DIGEST_PATTERN = r"[0-9a-f]{64}"
VERSION_PATTERN = r"[0-9]+\.[0-9]+\.[0-9]+"
DOCKER = ["docker", "run", "--rm", "--platform", "linux/amd64"]
IMAGE = "ubuntu:24.04"


def git(source: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=source, check=True, stdout=subprocess.PIPE, text=True).stdout


def revision(source: Path, expected_commit: str | None = None) -> dict[str, str]:
    commit = git(source, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if not re.fullmatch(COMMIT_PATTERN, commit):
        raise ValueError("Expected a full service commit ID.")
    if expected_commit is not None and commit != expected_commit:
        raise ValueError("Service HEAD changed after revision selection.")

    ruby = git(source, "show", f"{commit}:.ruby-version").rstrip("\n").removeprefix("ruby-")
    lockfile = git(source, "show", f"{commit}:Gemfile.lock").splitlines()
    bundler_versions = [line.strip() for header, line in zip(lockfile, lockfile[1:]) if header == "BUNDLED WITH"]
    if not re.fullmatch(VERSION_PATTERN, ruby):
        raise ValueError("Invalid Ruby version in .ruby-version.")
    if (
        lockfile.count("BUNDLED WITH") != 1
        or not bundler_versions
        or not re.fullmatch(VERSION_PATTERN, bundler_versions[0])
    ):
        raise ValueError("Invalid Bundler version in Gemfile.lock.")
    return {"commit": commit, "ruby": ruby, "bundler": bundler_versions[0]}


def bind(path: Path, target: str, *, writable: bool = False) -> list[str]:
    if ":" in str(path):
        raise ValueError("Docker volume source paths cannot contain a colon.")
    return ["--volume", f"{path}:{target}" + ("" if writable else ":ro")]


def container_script(tooling: Path, name: str) -> Path:
    script = tooling / "ops" / "aws" / "release" / name
    if not script.is_file():
        raise ValueError(f"Missing trusted container script {name}.")
    return script


def build(source: Path, tooling: Path, output: Path, commit: str) -> str:
    selected = revision(source, commit)
    script = container_script(tooling, "build.sh")
    git_dir = Path(git(source, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()
    if any(output.is_relative_to(path) or path.is_relative_to(output) for path in (source, tooling, git_dir)):
        raise ValueError("Build output must be separate from the source and tooling checkouts.")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Build output directory must be empty.")

    # A linked worktree's .git file points outside the mounted source. Archive from its shared object store.
    git_mount = []
    if git_dir != source / ".git" or not (source / ".git").is_dir():
        git_mount = [*bind(git_dir, "/git"), "--env", "RELEASE_GIT_DIR=/git"]
    subprocess.run([
        *DOCKER, *bind(source, "/source"), *bind(script, "/build.sh"), *bind(output, "/output", writable=True),
        *git_mount, "--workdir", "/source", IMAGE,
        "bash", "/build.sh", commit, selected["ruby"], selected["bundler"], "/output",
    ], check=True)
    checksum = (output / "release.tar.gz.sha256").read_text(encoding="ascii")
    digest = re.fullmatch(rf"({DIGEST_PATTERN})  release\.tar\.gz\n", checksum)
    if digest is None:
        raise ValueError("Invalid release.tar.gz.sha256.")
    return digest[1]


def verify(tooling: Path, output: Path, commit: str, digest: str) -> None:
    script = container_script(tooling, "verify.sh")
    if not output.is_dir():
        raise ValueError("Release artifact directory does not exist.")
    subprocess.run([
        *DOCKER, *bind(output, "/artifact"), *bind(script, "/verify.sh"),
        "--workdir", "/artifact", IMAGE, "bash", "/verify.sh", commit, digest,
    ], check=True)


def write_outputs(values: dict[str, str]) -> None:
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    if target := os.environ.get("GITHUB_OUTPUT"):
        with Path(target).open("a", encoding="utf-8") as handle:
            handle.write(lines)
    else:
        print(lines, end="")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("revision", "build", "verify"):
        command = commands.add_parser(name)
        if name in ("revision", "build"):
            command.add_argument("--source", required=True, type=Path, help="Service checkout")
        if name in ("build", "verify"):
            command.add_argument("--tooling", required=True, type=Path, help="Trusted tooling checkout")
            command.add_argument("--output", required=True, type=Path, help="Release artifact directory")
            command.add_argument("--commit", required=True, help="Full service commit from revision")
        if name == "verify":
            command.add_argument("--sha256", required=True, help="Release tarball SHA-256 from build")
    args = parser.parse_args(argv)
    try:
        if args.command == "revision":
            write_outputs(revision(args.source.resolve()))
        else:
            if not re.fullmatch(COMMIT_PATTERN, args.commit):
                raise ValueError("Expected a full service commit ID.")
            tooling, output = args.tooling.resolve(), args.output.resolve()
            if args.command == "build":
                write_outputs({"sha256": build(args.source.resolve(), tooling, output, args.commit)})
            else:
                if not re.fullmatch(DIGEST_PATTERN, args.sha256):
                    raise ValueError("Expected a 64-character lowercase release SHA-256.")
                verify(tooling, output, args.commit, args.sha256)
    except subprocess.CalledProcessError as exc:
        print(f"Release {args.command} failed: {exc.cmd[0]} exited with status {exc.returncode}.", file=sys.stderr)
        return exc.returncode if exc.returncode > 0 else 128 - exc.returncode
    except (OSError, ValueError) as exc:
        print(f"Release {args.command} failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
