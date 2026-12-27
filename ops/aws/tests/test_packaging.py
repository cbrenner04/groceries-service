from __future__ import annotations

import os
import stat
import unittest
from pathlib import Path

from ops.aws.tests import support


class TestReleasePackagingFilter(support.OfflineTestCase):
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
            ["bash", "-c", script, "_", str(support.BUILD_RELEASE_SCRIPT), str(repo), commit, str(destination)],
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


if __name__ == "__main__":
    unittest.main()
