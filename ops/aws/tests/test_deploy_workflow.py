from __future__ import annotations

import re

from ops.aws.tests.support import OfflineTestCase, SERVICE_ROOT


class DeploymentWorkflowTest(OfflineTestCase):
    def test_checkout_role_and_token_boundaries(self):
        workflow = (SERVICE_ROOT / ".github/workflows/deploy-aws-release.yml").read_text()
        blocks = re.split(r"^  ([a-z-]+):\n", workflow.split("\njobs:\n", 1)[1], flags=re.M)
        jobs = dict(zip(blocks[1::2], blocks[2::2], strict=True))
        self.assertEqual(set(jobs), {"select-release", "deploy-rehearsal", "deploy-production"})
        select = jobs["select-release"]
        self.assertIn("github.event.repository.default_branch", select)
        self.assertNotIn("id-token: write", select)
        self.assertNotIn("configure-aws-credentials", select)
        for job in jobs.values():
            self.assertIn("ref: ${{ github.sha }}", job)
            self.assertIn("persist-credentials: false", job)
            self.assertIn("run: ops/aws/setup-runner.sh", job)
            self.assertIn("actions: read", job)
            self.assertIn("contents: read", job)
            self.assertEqual(job.count("GH_TOKEN:"), 1)
            self.assertRegex(job, r"(?m)^          GH_TOKEN: ")
        for name, target, environment, group, role in (
            ("deploy-rehearsal", "disposable-rehearsal", "staging", "groceries-aws-staging", "role"),
            ("deploy-production", "production", "production", "groceries-aws-production-deploy", "config"),
        ):
            with self.subTest(job=name):
                job = jobs[name]
                self.assertIn("needs: select-release", job)
                self.assertIn(f"if: inputs.target == '{target}'", job)
                self.assertIn(f"environment: {environment}", job)
                self.assertIn(f"group: {group}", job)
                self.assertIn("cancel-in-progress: false", job)
                self.assertIn("timeout-minutes: 25", job)
                self.assertIn("id-token: write", job)
                self.assertIn(f"allowed-account-ids: ${{{{ steps.{role}.outputs.account_id }}}}", job)
                self.assertLess(job.index("release validate-target"), job.index("configure-aws-credentials"))
                self.assertLess(job.index("configure-aws-credentials"), job.index("release deploy"))
                self.assertRegex(job, rf"run: ./bin/aws release deploy --target {target}\n")
                self.assertIn("if: always()", job)
                self.assertIn(f"release summary --target {target}", job)
        self.assertNotIn("--simulate-readiness-failure", jobs["deploy-production"])

    def test_missing_deploy_outputs_report_uncertainty_even_without_aws_dependencies(self):
        outcome = self.run_cli(
            ["release", "summary", "--target", "production"],
            extra_env={"GITHUB_STEP_SUMMARY": str(self.paths.github_step_summary), "DEPLOY_OUTCOME": "cancelled"},
        )
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        summary = self.paths.read_summary()
        self.assertIn("| Activation | `unverified` |", summary)
        self.assertIn("| Firewall cleanup | `unverified` |", summary)
        self.assertIn("| Outcome | `cancelled` |", summary)
