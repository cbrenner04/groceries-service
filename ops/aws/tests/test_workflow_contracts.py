"""Cross-workflow contracts for the AWS jobs, checked without an Actions service."""

from __future__ import annotations

import re

from ops.aws.tests.support import AWS_DIR, SERVICE_ROOT, OfflineTestCase

WORKFLOWS = SERVICE_ROOT / ".github" / "workflows"
DEFAULT_BRANCH = "${{ github.event.repository.default_branch }}"
WORKFLOW_SHA = "${{ github.sha }}"
SERVICE_REF = "${{ inputs.ref || github.sha }}"
DEFAULT_BRANCH_ONLY = "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
STAGING_GROUP = "groceries-aws-staging"
PRODUCTION_GROUP = "groceries-aws-production-deploy"
SETUP = "run: ops/aws/setup-runner.sh"
OIDC = "uses: aws-actions/configure-aws-credentials@"

JOBS = {
    "build-aws-release": ("build", "verify"),
    "run-staging": ("build", "provision", "finalize"),
    "manage-staging": ("manage",),
    "expire-staging": ("expire",),
    "deploy-aws-release": ("select-release", "deploy-rehearsal", "deploy-production"),
    "verify-staging-access": ("verify-role",),
    "test-aws-automation": ("test-aws-automation",),
}


def entries(block, indent):
    """Read literal mapping headers at a known indentation in these workflows."""
    return dict(re.findall(rf"(?m)^ {{{indent}}}([\w-]+):[ \t]*(.*)$", block))


def section(block, literal_header):
    """Get the lines nested below a literal mapping header or step."""
    header = re.search(rf"(?m)^([ ]*){re.escape(literal_header)}$", block)
    if not header:
        raise AssertionError(f"Missing workflow header {literal_header!r}")
    lines = []
    for line in block[header.end():].splitlines():
        if line.strip() and len(line) - len(line.lstrip()) <= len(header[1]):
            break
        lines.append(line)
    return "\n".join(lines)


class WorkflowContractsTest(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.workflows = {name: (WORKFLOWS / f"{name}.yml").read_text() for name in JOBS}
        self.jobs = {
            (name, job): section(section(workflow, "jobs:"), f"{job}:")
            for name, workflow in self.workflows.items() for job in JOBS[name]
        }

    def test_workflow_filenames_jobs_and_dispatch_contract(self):
        files = {path.stem for path in WORKFLOWS.glob("*.yml") if "AWS" in path.read_text().splitlines()[0]}
        self.assertEqual(files, JOBS.keys())
        for name, workflow in self.workflows.items():
            with self.subTest(workflow=name):
                self.assertEqual(tuple(entries(section(workflow, "jobs:"), 2)), JOBS[name])

        expected = {
            "build-aws-release": {"ref": {"type": "string"}},
            "run-staging": {
                "ref": {"type": "string"},
                "interactive": {"type": "boolean", "default": "true"},
                "local_ssh_ipv4": {"type": "string"},
                "bundle": {"type": "choice", "default": "micro_3_0", "options": ""},
            },
            "manage-staging": {
                "action": {"type": "choice", "required": "true", "options": ""},
                "run_id": {"type": "string", "required": "true"},
                "operator_ipv4": {"type": "string"},
            },
            "deploy-aws-release": {
                "target": {"type": "choice", "default": "disposable-rehearsal", "required": "true", "options": ""},
                "staging_run_id": {"type": "string", "required": "true"},
                "confirm_local_e2e_passed": {"type": "boolean", "default": "false", "required": "true"},
                "rehearsal_run_id": {"type": "string", "required": "false"},
                "rehearsal_force_failure": {"type": "boolean", "default": "false", "required": "false"},
            },
            "expire-staging": {},
            "verify-staging-access": {},
        }
        choices = {
            "bundle": ["micro_3_0", "nano_3_0"],
            "action": ["authorize", "stop"],
            "target": ["disposable-rehearsal", "production"],
        }
        for name, inputs in expected.items():
            with self.subTest(workflow=name):
                dispatch = section(self.workflows[name], "workflow_dispatch:")
                if not inputs:
                    self.assertFalse(dispatch.strip())
                    continue
                block = section(dispatch, "inputs:")
                self.assertEqual(entries(block, 6).keys(), inputs.keys())
                for field, contract in inputs.items():
                    field_block = section(block, f"{field}:")
                    actual = entries(field_block, 8)
                    actual.pop("description", None)
                    self.assertEqual(actual, contract)
                    if "options" in contract:
                        self.assertEqual(re.findall(r"(?m)^          - (.*)$", field_block), choices[field])
        self.assertIn('cron: "19 * * * *"', self.workflows["expire-staging"])

    def test_dependencies_approvals_concurrency_and_guards(self):
        expected = {
            ("build-aws-release", "verify"): ("build", None, None, None),
            ("run-staging", "provision"): ("build", "staging", "90", None),
            ("run-staging", "finalize"): ("[build, provision]", "staging", "20", "always()"),
            ("manage-staging", "manage"): (None, "staging", "20", DEFAULT_BRANCH_ONLY),
            ("expire-staging", "expire"): (None, "staging-cleanup", "15", None),
            ("deploy-aws-release", "select-release"): (None, None, "10", DEFAULT_BRANCH_ONLY),
            ("deploy-aws-release", "deploy-rehearsal"): (
                "select-release", "staging", "25", "inputs.target == 'disposable-rehearsal'",
            ),
            ("deploy-aws-release", "deploy-production"): (
                "select-release", "production", "25", "inputs.target == 'production'",
            ),
            ("verify-staging-access", "verify-role"): (
                None, "${{ matrix.environment }}", "5", DEFAULT_BRANCH_ONLY,
            ),
            ("test-aws-automation", "test-aws-automation"): (None, None, "15", None),
        }
        for key, job in self.jobs.items():
            with self.subTest(job=key):
                settings = entries(job, 4)
                self.assertEqual(
                    tuple(settings.get(field) for field in ("needs", "environment", "timeout-minutes", "if")),
                    expected.get(key, (None, None, None, None)),
                )
        for name, job, group, indent in (
            ("run-staging", None, STAGING_GROUP, 2),
            ("manage-staging", None, STAGING_GROUP, 2),
            ("expire-staging", None, "expire-aws-staging", 2),
            ("deploy-aws-release", "deploy-rehearsal", STAGING_GROUP, 6),
            ("deploy-aws-release", "deploy-production", PRODUCTION_GROUP, 6),
        ):
            with self.subTest(workflow=name, job=job):
                block = self.workflows[name] if job is None else self.jobs[name, job]
                self.assertEqual(entries(section(block, "concurrency:"), indent), {
                    "group": group, "cancel-in-progress": "false",
                })
        finalize = self.jobs["run-staging", "finalize"]
        self.assertEqual(finalize.count("if: env.SHOULD_TEARDOWN == 'true'"), 3)
        self.assertEqual(finalize.count(f"if: env.RETAIN_HOST == 'true' && {DEFAULT_BRANCH_ONLY}"), 2)
        retain_condition = (
            "inputs.interactive == true && needs.provision.result == 'success' "
            "&& needs.provision.outputs.host_ready == 'true'"
        )
        self.assertIn(f"RETAIN_HOST: ${{{{ {retain_condition} }}}}", finalize)
        self.assertIn(
            f"SHOULD_TEARDOWN: ${{{{ needs.provision.outputs.create_attempted == 'true' && !({retain_condition}) }}}}",
            finalize,
        )
        for name, job in (
            ("run-staging", "finalize"), ("manage-staging", "manage"),
            ("deploy-aws-release", "deploy-rehearsal"), ("deploy-aws-release", "deploy-production"),
        ):
            with self.subTest(job=job):
                self.assertIn("if: always()", self.jobs[name, job])

    def test_runner_setup_trusted_refs_and_oidc_roles(self):
        self.assertIn(f"ref: {SERVICE_REF}", self.jobs["run-staging", "build"])
        self.assertIn("uses: ./.github/workflows/build-aws-release.yml", self.jobs["run-staging", "build"])
        for job in ("build", "verify"):
            with self.subTest(job=job):
                block = self.jobs["build-aws-release", job]
                checkout_steps = [
                    step for step in block.split("\n      - name: ") if "uses: actions/checkout@" in step
                ]
                self.assertEqual(len(checkout_steps), 2 if job == "build" else 1)
                self.assertIn("path: tooling", checkout_steps[0])
                self.assertNotRegex(checkout_steps[0], r"(?m)^          ref:")
                if job == "build":
                    self.assertIn(f"ref: {SERVICE_REF}", checkout_steps[1])
                    self.assertIn("path: service", checkout_steps[1])
                self.assertLess(block.index('python-version: "3.12"'), block.index("run: "))

        boundaries = (
            ("run-staging", "provision", DEFAULT_BRANCH, "staging identity --mode provision",
             "AWS_STAGING_ROLE_ARN", "identity", "3600", "staging provision"),
            ("run-staging", "finalize", DEFAULT_BRANCH, "staging identity --mode finalize",
             "AWS_STAGING_ROLE_ARN", "deploy_role", "900", "staging teardown"),
            ("manage-staging", "manage", WORKFLOW_SHA, "staging validate-request",
             "AWS_STAGING_ROLE_ARN", "request", "900", "staging authorize"),
            ("expire-staging", "expire", WORKFLOW_SHA, "staging validate-cleanup",
             "AWS_STAGING_ROLE_ARN", "cleanup_config", "900", "staging expire"),
            ("deploy-aws-release", "deploy-rehearsal", WORKFLOW_SHA,
             "release validate-target --target disposable-rehearsal", "AWS_STAGING_ROLE_ARN", "role", "1800",
             "release deploy --target disposable-rehearsal"),
            ("deploy-aws-release", "deploy-production", WORKFLOW_SHA, "release validate-target --target production",
             "AWS_PRODUCTION_ROLE_ARN", "config", "1800", "release deploy --target production"),
        )
        for name, job, ref, validate, role, account, duration, operation in boundaries:
            with self.subTest(job=job):
                block = self.jobs[name, job]
                ordered = (
                    "uses: actions/checkout@", f"ref: {ref}", 'python-version: "3.12"', SETUP,
                    f"./bin/aws {validate}", OIDC, f"./bin/aws {operation}",
                )
                positions = [block.index(item) for item in ordered]
                self.assertEqual(positions, sorted(positions))
                self.assertEqual(re.findall(r"(?m)^          ref: (.+)$", block), [ref])
                self.assertIn(f"role-to-assume: ${{{{ env.{role} }}}}", block)
                self.assertIn(f"{role}: ${{{{ vars.{role} }}}}", block)
                self.assertIn(f"allowed-account-ids: ${{{{ steps.{account}.outputs.account_id }}}}", block)
                self.assertIn(f"role-duration-seconds: {duration}", block)
                self.assertIn("unset-current-credentials: true", block)
                self.assertIn("id-token: write", block + self.workflows[name].split("\njobs:")[0])
        for name, job, command in (
            ("deploy-aws-release", "select-release", "./bin/aws release select"),
            ("test-aws-automation", "test-aws-automation", "./bin/aws --help"),
        ):
            block = self.jobs[name, job]
            self.assertLess(block.index('python-version: "3.12"'), block.index(SETUP))
            self.assertLess(block.index(SETUP), block.index(command))
            self.assertNotIn("id-token:", block)
            self.assertNotIn(OIDC, block)
        self.assertIn(f"ref: {WORKFLOW_SHA}", self.jobs["deploy-aws-release", "select-release"])
        self.assertIn("groceries-staging-deploy", self.workflows["verify-staging-access"])
        self.assertIn("groceries-staging-cleanup", self.workflows["verify-staging-access"])

    def test_release_and_connection_artifact_handoffs(self):
        build = self.jobs["build-aws-release", "build"]
        self.assertEqual(entries(section(build, "outputs:"), 6), {
            "artifact_id": "${{ steps.upload.outputs.artifact-id }}",
            "commit": "${{ steps.revision.outputs.commit }}",
            "sha256": "${{ steps.package.outputs.sha256 }}",
        })
        call = section(self.workflows["build-aws-release"], "workflow_call:")
        for key in ("artifact_id", "commit", "sha256"):
            self.assertIn(f"value: ${{{{ jobs.build.outputs.{key} }}}}", section(call, f"{key}:"))
        self.assertIn("name: groceries-service-${{ steps.revision.outputs.commit }}-${{ github.run_attempt }}", build)
        self.assertIn("path: ${{ runner.temp }}/release/", build)
        verify = self.jobs["build-aws-release", "verify"]
        self.assertIn("artifact-ids: ${{ needs.build.outputs.artifact_id }}", verify)
        self.assertIn("path: ${{ runner.temp }}/release", verify)
        provision = self.jobs["run-staging", "provision"]
        self.assertIn("artifact-ids: ${{ env.RELEASE_ARTIFACT_ID }}", provision)
        self.assertIn("RELEASE_ARTIFACT_ID: ${{ needs.build.outputs.artifact_id }}", provision)
        self.assertIn("path: ${{ runner.temp }}/release", provision)
        self.assertEqual(entries(section(provision, "outputs:"), 6), {
            "run_id": "${{ steps.identity.outputs.run_id }}",
            "expiry": "${{ steps.identity.outputs.expiry }}",
            "staging_ipv4": "${{ steps.host.outputs.ip }}",
            "ssh_host_key": "${{ steps.host.outputs.ssh_host_key }}",
            **{key: f"${{{{ steps.host.outputs.{key} }}}}" for key in (
                "host_ready", "create_attempted", "provision_error", "local_ssh_configured",
            )},
        })
        finalize = self.jobs["run-staging", "finalize"]
        self.assertIn('--output "$RUNNER_TEMP/staging-connection.json"', finalize)
        self.assertIn("name: staging-connection-${{ env.RUN_ID }}", finalize)
        self.assertIn("path: ${{ runner.temp }}/staging-connection.json", finalize)
        selection = {
            "STAGING_RUN_ID": "staging_run_id", "RUN_NUMBER": "run_number", "RUN_ATTEMPT": "run_attempt",
            "RELEASE_COMMIT": "service_commit", "RELEASE_ARTIFACT_ID": "release_artifact_id",
            "RELEASE_SHA256": "release_sha256",
        }
        select = self.jobs["deploy-aws-release", "select-release"]
        self.assertIn("CONFIRM_LOCAL_E2E: ${{ inputs.confirm_local_e2e_passed }}", select)
        self.assertEqual(entries(section(select, "outputs:"), 6), {
            value: f"${{{{ steps.select.outputs.{value} }}}}" for value in selection.values()
        })
        for job in ("deploy-rehearsal", "deploy-production"):
            block = entries(section(self.jobs["deploy-aws-release", job], "env:"), 6)
            for env, key in selection.items():
                self.assertEqual(block[env], f"${{{{ needs.select-release.outputs.{key} }}}}")

    def test_migrated_workflows_keep_programs_in_checkout_and_paths_exist(self):
        for name, workflow in self.workflows.items():
            with self.subTest(workflow=name):
                self.assertNotRegex(workflow, r"(?m)^\s*(?:function\s+\w+|[\w-]+\s*\(\s*\)\s*\{)")
                self.assertNotRegex(workflow, r"(?m)^\s*(?:exec\s+)?python[\d.]*\s+(-[^ ]*c\b|<?<<)")
                self.assertNotRegex(workflow, r"(?m)^\s*shell:\s*python")
                self.assertNotIn("install-staging-proxy.sh", workflow)
                for path in re.findall(r"(?:tooling/|\./)?(ops/aws/[\w./-]+|bin/aws)(?=[ \t\n\"']|$)", workflow):
                    self.assertTrue((SERVICE_ROOT / path).exists(), path)
                for pin in re.findall(r"(?m)^\s*uses: [^@\n]+@([^\s]+)", workflow):
                    self.assertRegex(pin, r"^[0-9a-f]{40}$")
        for job, script in (("build", "build.sh"), ("verify", "verify.sh")):
            block = self.jobs["build-aws-release", job]
            self.assertEqual(section(block, "sparse-checkout: |").split(), [
                "ops/aws/release/package.py", f"ops/aws/release/{script}",
            ])
            self.assertIn("sparse-checkout-cone-mode: false", block)

    def test_host_payload_files_exist(self):
        # Keep the payload independent of the runner's Python installation.
        for path in (
            "bootstrap-host.sh", "install-release.sh", "prepare-staging-db.sh", "staging-mail.sh",
            "groceries.service", "Caddyfile", "host/configure-proxy.sh", "host/restore_tls.py",
            "deploy-release.sh", "health-check.sh", "backup-db.sh", "restore-db.sh",
            "backup/storage.py", "groceries-backup.service", "groceries-backup.timer",
            "install-monitoring.sh", "monitoring/send_monitoring.py",
        ):
            with self.subTest(payload=path):
                self.assertTrue((AWS_DIR / path).is_file())
