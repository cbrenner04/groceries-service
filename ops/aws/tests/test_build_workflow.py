from __future__ import annotations

import re
import unittest

from ops.aws.tests import support


class TestBuildWorkflow(unittest.TestCase):
    workflow = (support.SERVICE_ROOT / ".github/workflows/build-aws-release.yml").read_text(encoding="utf-8")

    def test_events_and_permissions(self) -> None:
        for path in (
            ".github/workflows/build-aws-release.yml",
            "ops/aws/build-release.sh",
            "ops/aws/release/package.py",
            "ops/aws/release/build.sh",
            "ops/aws/release/verify.sh",
        ):
            self.assertIn(f"      - {path}\n", self.workflow)
        self.assertIn("\n  workflow_dispatch:\n", self.workflow)
        self.assertIn("\n  workflow_call:\n", self.workflow)
        self.assertIn("\npermissions:\n  contents: read\n\njobs:", self.workflow)
        self.assertNotIn("id-token:", self.workflow)

    def test_checkouts_and_action_pins(self) -> None:
        _, build = self.workflow.split("\n  build:\n", 1)
        build, verify = build.split("\n  verify:\n", 1)
        self.assertEqual(re.findall(r"^\s+uses: (\S+)", self.workflow, flags=re.MULTILINE), [
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
            "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
            "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
        ])
        for job, script in ((build, "build.sh"), (verify, "verify.sh")):
            self.assertIn("runs-on: ubuntu-26.04", job)
            self.assertIn('python-version: "3.12"', job)
            self.assertIn("          path: tooling\n", job)
            self.assertIn("sparse-checkout: |\n", job)
            self.assertIn("            ops/aws/release/package.py\n", job)
            self.assertIn(f"            ops/aws/release/{script}\n", job)
            self.assertIn("sparse-checkout-cone-mode: false", job)
        self.assertEqual(self.workflow.count("persist-credentials: false"), 3)
        self.assertEqual(self.workflow.count("          ref:"), 1)
        self.assertIn("          ref: ${{ inputs.ref || github.sha }}\n          path: service\n", build)
        self.assertIn("    needs: build\n", verify)
        self.assertIn("artifact-ids: ${{ needs.build.outputs.artifact_id }}", verify)

    def test_outputs_and_artifact_identity(self) -> None:
        for name, source in (
            ("artifact_id", "steps.upload.outputs.artifact-id"),
            ("commit", "steps.revision.outputs.commit"),
            ("sha256", "steps.package.outputs.sha256"),
        ):
            self.assertIn(f"        value: ${{{{ jobs.build.outputs.{name} }}}}", self.workflow)
            self.assertIn(f"      {name}: ${{{{ {source} }}}}", self.workflow)
        self.assertIn("name: groceries-service-${{ steps.revision.outputs.commit }}-${{ github.run_attempt }}",
                      self.workflow)
        self.assertIn("compression-level: 0", self.workflow)
        self.assertIn("if-no-files-found: error", self.workflow)
        for command in ("revision", "build", "verify"):
            self.assertIn(f"python3 tooling/ops/aws/release/package.py {command}", self.workflow)
        self.assertNotIn("docker run", self.workflow)
