from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tarfile
import stat
import unittest
from pathlib import Path
from unittest import mock

from ops.aws.tests import support


RELEASE_DIR = support.AWS_DIR / "release"


class TestReleasePackaging(support.OfflineTestCase):
    def _create_fixture_repo(self, *, include_bin_aws: bool) -> tuple[Path, str]:
        repo = self.paths.root / ("repo-with-aws" if include_bin_aws else "repo-older-ref")
        repo.mkdir()
        self.run_allowed_command(["git", "init", "-q"], cwd=repo, check=True)
        self.run_allowed_command(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        self.run_allowed_command(["git", "config", "user.name", "Offline Test"], cwd=repo, check=True)

        files = {
            ".ruby-version": "3.4.8\n",
            "Gemfile": 'source "https://rubygems.org"\n',
            "Gemfile.lock": "BUNDLED WITH\n   4.0.10\n",
            "Procfile": "web: bundle exec puma -C config/puma.rb\n",
            "Rakefile": "task :default\n",
            "config.ru": "run ->(_) { [200, {}, []] }\n",
            "app/models/list.rb": "class List; end\n",
            "app/bin/aws": "nested-app-file\n",
            "bin/rails": "#!/usr/bin/env ruby\nputs 'rails'\n",
            "bin/bundle": "#!/usr/bin/env ruby\nputs 'bundle'\n",
            "bin/rake": "#!/usr/bin/env ruby\nputs 'rake'\n",
            "bin/aws-helper": "#!/usr/bin/env bash\necho helper\n",
            "db/schema.rb": "# schema\n",
            "public/robots.txt": "User-agent: *\n",
            "config/application.rb": "# application\n",
            "config/boot.rb": "# boot\n",
            "config/client.yml": "production: {}\n",
            "config/database.yml": "production: {}\n",
            "config/environment.rb": "# environment\n",
            "config/environments/production.rb": "# production\n",
            "config/initializers/cors.rb": "# cors\n",
            "config/locales/en.yml": "en: {}\n",
            "config/newrelic.yml": "common: {}\n",
            "config/puma.rb": "# puma\n",
            "config/routes.rb": "# routes\n",
            "ops/aws/cli.py": "# excluded ops code\n",
            "spec/example_spec.rb": "# excluded spec\n",
            ".github/workflows/ci.yml": "# excluded workflow\n",
        }
        if include_bin_aws:
            files["bin/aws"] = "#!/usr/bin/env bash\nexec python3 -m ops.aws.cli \"$@\"\n"

        for relative_path, content in files.items():
            target = repo / relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            if relative_path.startswith("bin/"):
                target.chmod(0o755)

        self.run_allowed_command(["git", "add", "."], cwd=repo, check=True)
        self.run_allowed_command(["git", "commit", "-q", "-m", "Fixture commit"], cwd=repo, check=True)
        commit = self.run_allowed_command(["git", "rev-parse", "HEAD"], cwd=repo, check=True).stdout.strip()
        return repo, commit

    def _run_extract_app_archive(self, repo: Path, commit: str, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=True)
        script = 'source "$1" && extract_app_archive "$2" "$3" "$4"'
        result = self.run_allowed_command(
            ["bash", "-c", script, "_", str(RELEASE_DIR / "build.sh"), str(repo), commit, str(destination)],
            cwd=self.paths.root,
        )
        self.assertEqual(result.returncode, 0, msg=f"stdout={result.stdout}\nstderr={result.stderr}")

    def test_build_release_script_passes_syntax_check(self) -> None:
        result = self.run_bash_syntax_check(support.BUILD_RELEASE_SCRIPT)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_packaging_filter_excludes_only_bin_aws_and_keeps_rails_binstubs(self) -> None:
        repo, commit = self._create_fixture_repo(include_bin_aws=True)
        extracted = self.paths.root / "extracted-with-aws"
        self._run_extract_app_archive(repo, commit, extracted)

        self.assertFalse((extracted / "bin" / "aws").exists())
        self.assertTrue((extracted / "bin" / "rails").is_file())
        self.assertTrue((extracted / "bin" / "bundle").is_file())
        self.assertTrue((extracted / "bin" / "rake").is_file())
        self.assertTrue((extracted / "bin" / "aws-helper").is_file())
        self.assertTrue((extracted / "app" / "bin" / "aws").is_file())
        self.assertTrue(bool(os.stat(extracted / "bin" / "rails").st_mode & stat.S_IXUSR))

        self.assertFalse((extracted / "ops").exists())
        self.assertFalse((extracted / "spec").exists())
        self.assertFalse((extracted / ".github").exists())

    def test_packaging_filter_succeeds_on_older_ref_without_bin_aws(self) -> None:
        repo, commit = self._create_fixture_repo(include_bin_aws=False)
        extracted = self.paths.root / "extracted-older-ref"
        self._run_extract_app_archive(repo, commit, extracted)

        self.assertFalse((extracted / "bin" / "aws").exists())
        self.assertTrue((extracted / "bin" / "rails").is_file())
        self.assertTrue((extracted / "bin" / "bundle").is_file())
        self.assertTrue((extracted / "app" / "bin" / "aws").is_file())
        self.assertFalse((extracted / "ops").exists())


    def _driver(self, *args: str, docker=None) -> int:
        from ops.aws.release import package

        def run(command, **kwargs):
            if command[0] == "git":
                return self.run_allowed_command(command, cwd=kwargs["cwd"], check=True)
            self.assertEqual(command[0], "docker")
            self.assertTrue(kwargs["check"])
            self.assertIsNotNone(docker, "Unexpected Docker invocation")
            return docker(command)

        with mock.patch.object(subprocess, "run", side_effect=run):
            return package.main(list(args))

    def _revision(self, repo: Path) -> int:
        return self._driver("revision", "--source", str(repo))

    def test_revision_reads_committed_versions_with_or_without_prefix(self) -> None:
        repo, commit = self._create_fixture_repo(include_bin_aws=True)
        os.environ["GITHUB_OUTPUT"] = str(self.paths.github_output)
        (repo / ".ruby-version").write_text("uncommitted\n")
        self.assertEqual(self._revision(repo), 0)
        self.assertEqual(self.paths.read_github_outputs(), {"commit": commit, "ruby": "3.4.8", "bundler": "4.0.10"})

        (repo / ".ruby-version").write_text("ruby-4.0.10\n")
        self.run_allowed_command(["git", "commit", "-qam", "Change Ruby"], cwd=repo, check=True)
        self.assertEqual(self._revision(repo), 0)
        outputs = self.paths.read_github_outputs()
        self.assertNotEqual(outputs["commit"], commit)
        self.assertEqual(outputs["ruby"], "4.0.10")

    def test_revision_rejects_invalid_ruby_and_bundler_versions(self) -> None:
        repo, _ = self._create_fixture_repo(include_bin_aws=True)
        os.environ["GITHUB_OUTPUT"] = str(self.paths.github_output)
        for ruby, lock in (
            ("ruby-4.0", "BUNDLED WITH\n   4.0.10"),
            ("4.0.10", "BUNDLED WITH\n   4.0.10.pre"),
            ("4.0.10", "BUNDLED WITH\n   4.0.10\nBUNDLED WITH\n   4.0.10"),
            ("4.0.10", "BUNDLED WITH"),
            ("4.0.10", ""),
        ):
            with self.subTest(ruby=ruby, lock=lock):
                (repo / ".ruby-version").write_text(ruby + "\n")
                (repo / "Gemfile.lock").write_text(lock + "\n")
                self.run_allowed_command(["git", "commit", "-qam", "Invalid version"], cwd=repo, check=True)
                self.assertNotEqual(self._revision(repo), 0)
                self.assertEqual(self.paths.read_github_outputs(), {})

    def test_build_passes_pinned_commit_and_read_only_inputs(self) -> None:
        repo, commit = self._create_fixture_repo(include_bin_aws=True)
        output = self.paths.root / "build output"
        digest = "a" * 64
        os.environ["GITHUB_OUTPUT"] = str(self.paths.github_output)

        def docker(command):
            self.assertEqual(command, [
                "docker", "run", "--rm", "--platform", "linux/amd64",
                "--volume", f"{repo.resolve()}:/source:ro",
                "--volume", f"{RELEASE_DIR / 'build.sh'}:/build.sh:ro",
                "--volume", f"{output.resolve()}:/output",
                "--workdir", "/source", "ubuntu:24.04",
                "bash", "/build.sh", commit, "3.4.8", "4.0.10", "/output",
            ])
            (output / "release.tar.gz.sha256").write_text(f"{digest}  release.tar.gz\n")

        self.assertEqual(self._build(repo, commit, output, docker=docker), 0)
        self.assertEqual(self.paths.read_github_outputs(), {"sha256": digest})

        self.run_allowed_command(["git", "commit", "--allow-empty", "-qm", "Moved HEAD"], cwd=repo, check=True)
        self.assertNotEqual(self._build(repo, commit, output), 0)

    def test_build_mounts_shared_git_metadata_read_only_for_linked_worktrees(self) -> None:
        repo, commit = self._create_fixture_repo(include_bin_aws=True)
        worktree = self.paths.root / "linked-worktree"
        self.run_allowed_command(["git", "worktree", "add", "--detach", str(worktree), commit], cwd=repo, check=True)
        output = self.paths.root / "linked-output"

        def docker(command):
            self.assertIn(f"{worktree.resolve()}:/source:ro", command)
            self.assertIn(f"{repo.resolve() / '.git'}:/git:ro", command)
            self.assertIn("RELEASE_GIT_DIR=/git", command)
            (output / "release.tar.gz.sha256").write_text(f"{'a' * 64}  release.tar.gz\n")

        self.assertEqual(self._build(worktree, commit, output, docker=docker), 0)

    def _build(self, repo: Path, commit: str, output: Path, docker=None) -> int:
        return self._driver(
            "build", "--source", str(repo), "--tooling", str(support.SERVICE_ROOT),
            "--output", str(output), "--commit", commit, docker=docker,
        )

    def test_build_fails_without_digest_or_when_container_fails(self) -> None:
        repo, commit = self._create_fixture_repo(include_bin_aws=True)
        os.environ["GITHUB_OUTPUT"] = str(self.paths.github_output)

        def failed_build(command):
            raise subprocess.CalledProcessError(23, command)

        self.assertEqual(self._build(repo, commit, self.paths.root / "failed", docker=failed_build), 23)
        self.assertNotEqual(self._build(repo, commit, self.paths.root / "empty", docker=lambda _: None), 0)
        self.assertEqual(self.paths.read_github_outputs(), {})

    def test_verify_mounts_only_the_artifact_and_trusted_script(self) -> None:
        artifact = self.paths.root / "artifact"
        artifact.mkdir()
        commit = "a" * 40
        digest = "b" * 64

        def docker(command):
            self.assertEqual(command, [
                "docker", "run", "--rm", "--platform", "linux/amd64",
                "--volume", f"{artifact.resolve()}:/artifact:ro",
                "--volume", f"{RELEASE_DIR / 'verify.sh'}:/verify.sh:ro",
                "--workdir", "/artifact", "ubuntu:24.04", "bash", "/verify.sh", commit, digest,
            ])
            raise subprocess.CalledProcessError(17, command)

        self.assertEqual(self._driver(
            "verify", "--tooling", str(support.SERVICE_ROOT), "--output", str(artifact),
            "--commit", commit, "--sha256", digest, docker=docker,
        ), 17)

    def test_verifier_checks_both_commits_and_digests_before_application_execution(self) -> None:
        repo, commit = self._create_fixture_repo(include_bin_aws=True)
        artifact = self.paths.root / "artifact"
        artifact.mkdir()
        fake_bin = self.paths.root / "fake-bin"
        fake_bin.mkdir()
        for command, body in {
            "apt-get": "exit 0",
            "sha256sum": 'exec shasum -a 256 -c "${@: -1}"',
            "bundle": 'printf "%s\n" "$*" >> "$BUNDLE_LOG"',
        }.items():
            script = fake_bin / command
            script.write_text(f"#!/usr/bin/env bash\n{body}\n")
            script.chmod(0o755)
        bundle_log = self.paths.root / "bundle-log"
        env = {"PATH": f"{fake_bin}:{support.scrubbed_env(self.paths)['PATH']}", "BUNDLE_LOG": str(bundle_log)}
        changed_commit = "a" * 40

        for mismatch in ("outer commit", "inner commit", "manifest digest", "expected digest", None):
            with self.subTest(mismatch=mismatch):
                content = {
                    "COMMIT": ((changed_commit if mismatch == "inner commit" else commit) + "\n").encode(),
                    "app/Procfile": (repo / "Procfile").read_bytes(),
                    "ruby/bin/.keep": b"",
                }
                tarball = artifact / "release.tar.gz"
                with tarfile.open(tarball, "w:gz") as archive:
                    for name, data in content.items():
                        member = tarfile.TarInfo(name)
                        member.size = len(data)
                        archive.addfile(member, io.BytesIO(data))
                digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
                (artifact / "COMMIT").write_text((changed_commit if mismatch == "outer commit" else commit) + "\n")
                manifest_digest = "0" * 64 if mismatch == "manifest digest" else digest
                (artifact / "release.tar.gz.sha256").write_text(f"{manifest_digest}  release.tar.gz\n")
                expected_digest = "0" * 64 if mismatch == "expected digest" else digest

                result = self.run_allowed_command(
                    ["bash", "-c", 'exec bash "$@"', "_", str(RELEASE_DIR / "verify.sh"), commit, expected_digest],
                    cwd=artifact, extra_env=env,
                )
                if mismatch:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(bundle_log.exists())
                else:
                    self.assertEqual(result.returncode, 0, msg=result.stderr)
                    commands = bundle_log.read_text().splitlines()
                    self.assertEqual(commands[:2], ["check", "exec puma -C config/puma.rb --version"])
                    self.assertIn("-ropenssl -rpsych -rpg -rnokogiri -rbcrypt -rbootsnap", commands[2])


if __name__ == "__main__":
    unittest.main()
