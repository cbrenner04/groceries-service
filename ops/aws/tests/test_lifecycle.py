"""Exercise the real runner commands against synthetic AWS, GitHub and host state."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import subprocess
import zipfile
from datetime import timedelta
from functools import partial
from pathlib import Path
from unittest import mock

from botocore.exceptions import ClientError, EndpointConnectionError

from ops.aws import cli
from ops.aws.lib import artifacts, firewall, lightsail, route53, ssh
from ops.aws.release import deploy, package, targets
from ops.aws.staging import authorize, expire, host, provision, proxy
from ops.aws.tests import support
from ops.aws.tests.test_provision import (
    HOST_IP, HOST_KEY_BUCKET, OPERATOR_IP, ROLE_ARN, RUNNER_IP, TLS_BUCKET, VALID_HOST_KEY, ZONE_ID,
    _access_details, _staging_instance,
)

SOURCE = "101-2"
TARGET = "102-1"
SOURCE_COMMIT = "a" * 40
TARGET_COMMIT = "b" * 40
TARGET_IP = "52.20.10.6"
REPOSITORY = "example/groceries-service"
DEPLOY_RUNNER_IP = "54.20.10.11"
SYNTHETIC_TARBALL = b"offline build process output"


class LifecycleTest(support.OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.instances = {}
        self.commits = {}
        self.dns = None
        self.dns_writes = []
        self.host_deletes = []
        self.firewall_writes = []
        self.github_json = {}
        self.github_zips = {}
        self.release_dir = self.paths.root / "release"
        self.event = self.paths.root / "dispatch.json"
        self.lost_create_response = False
        self.fail_proxy_start = False
        self.lose_runner_at_proxy_start = False
        self.uploads = {}
        self.source_metadata = {}

        self.enterContext(mock.patch.dict(os.environ, {
            "GITHUB_OUTPUT": str(self.paths.github_output),
            "GITHUB_STEP_SUMMARY": str(self.paths.github_step_summary),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_EVENT_PATH": str(self.event),
            "GITHUB_REF": "refs/heads/master",
            "DEFAULT_BRANCH": "master",
            "AWS_STAGING_ROLE_ARN": ROLE_ARN,
            "AWS_STAGING_HOSTED_ZONE_ID": ZONE_ID,
            "AWS_STAGING_HOST_KEY_BUCKET": HOST_KEY_BUCKET,
            "AWS_STAGING_TLS_BUCKET": TLS_BUCKET,
            "RUNNER_TEMP": str(self.paths.tmpdir),
            "RELEASE_DIR": str(self.release_dir),
        }))

        ls = mock.Mock(spec_set=[
            "create_instances", "get_instance", "get_instances", "get_operation",
            "put_instance_public_ports", "get_instance_access_details", "delete_instance",
        ])
        ls.create_instances.side_effect = self.create_instance
        ls.get_instance.side_effect = self.get_instance
        ls.get_instances.side_effect = lambda **kw: {"instances": copy.deepcopy(list(self.instances.values()))}
        ls.get_operation.return_value = {"operation": {"status": "Succeeded", "isTerminal": True}}
        ls.put_instance_public_ports.side_effect = self.put_ports
        ls.get_instance_access_details.side_effect = self.access_details
        ls.delete_instance.side_effect = self.delete_instance
        dns = mock.Mock(spec_set=["list_resource_record_sets", "change_resource_record_sets", "get_change"])
        dns.list_resource_record_sets.side_effect = self.list_records
        dns.change_resource_record_sets.side_effect = self.change_dns
        dns.get_change.return_value = {"ChangeInfo": {"Status": "INSYNC"}}
        s3 = mock.Mock(spec_set=["list_objects_v2", "get_object", "delete_object", "put_object"])
        s3.list_objects_v2.side_effect = self.list_objects
        s3.get_object.side_effect = lambda **kw: {"Body": io.BytesIO(VALID_HOST_KEY.encode("ascii"))}

        for module, name, replacement in (
            (lightsail, "make_lightsail_client", lambda: ls),
            (route53, "make_route53_client", lambda: dns),
            (host, "make_s3_client", lambda: s3),
            (host, "compute_staging_identity", partial(host.compute_staging_identity, now=self.clock.now)),
            (provision, "provision_staging", partial(
                provision.provision_staging, resolve_runner_ipv4=lambda: RUNNER_IP,
                user_data_generator=lambda *args: "#!/bin/bash\n",
                token_factory=lambda: "c" * 32, ssh_runner=self.run_process,
                resolve_a=lambda _: [self.dns["ResourceRecords"][0]["Value"]],
                http_prober=self.probe, now=self.clock.now, monotonic=self.clock.monotonic, sleep=self.clock.sleep,
            )),
            (authorize, "authorize_run", partial(authorize.authorize_run, now=self.clock.now, sleep=self.clock.sleep)),
            (expire, "expire_runs", partial(expire.expire_runs, now=self.clock.now, sleep=self.clock.sleep)),
            (targets, "resolve_target", partial(targets.resolve_target, now=self.clock.now)),
            (firewall, "temporary_ssh_access", partial(firewall.temporary_ssh_access, sleep=self.clock.sleep)),
            (deploy, "default_resolve_runner_ipv4", lambda: DEPLOY_RUNNER_IP),
            (deploy, "datetime", mock.Mock(wraps=deploy.datetime, now=lambda _tz: self.clock.now())),
            (ssh, "open_ssh_session", partial(ssh.open_ssh_session, runner=self.run_process)),
            (subprocess, "run", self.run_process),
        ):
            self.enterContext(mock.patch.object(module, name, replacement))

    def create_instance(self, *, instanceNames, tags, **kwargs):
        self.assertEqual(len(instanceNames), 1)
        name = instanceNames[0]
        run_id = name.removeprefix("groceries-staging-")
        self.assertNotIn(name, self.instances)
        self.assertEqual(self.paths.read_github_outputs()["create_attempted"], "true")
        expiry = next(tag["value"] for tag in tags if tag["key"] == "groceries-expires-at")
        instance = _staging_instance(
            run_id=run_id, expires_at=expiry, public_ip=TARGET_IP if run_id == TARGET else HOST_IP,
            arn=f"arn:aws:lightsail:us-east-1:123456789012:Instance/{run_id}",
        )
        instance["tags"] = copy.deepcopy(tags)
        self.instances[name] = instance
        if self.lost_create_response:
            raise EndpointConnectionError(endpoint_url="https://synthetic.invalid")
        return {"operations": [{"id": "create"}]}

    def get_instance(self, *, instanceName):
        if instanceName not in self.instances:
            raise ClientError({"Error": {"Code": "NotFoundException"}}, "GetInstance")
        return {"instance": copy.deepcopy(self.instances[instanceName])}

    def access_details(self, *, instanceName, protocol):
        self.assertEqual(protocol, "ssh")
        instance = self.instances[instanceName]
        response = _access_details(instance["publicIpAddress"])
        response["accessDetails"]["instanceName"] = instanceName
        return response

    def put_ports(self, *, instanceName, portInfos):
        self.firewall_writes.append(instanceName)
        self.instances[instanceName]["networking"]["ports"] = copy.deepcopy(portInfos)
        return {"operations": [{"id": "ports"}]}

    def delete_instance(self, *, instanceName):
        self.host_deletes.append(instanceName)
        del self.instances[instanceName]
        return {"operations": [{"id": "delete"}]}

    def list_records(self, *, HostedZoneId, **kwargs):
        self.assertEqual(HostedZoneId, ZONE_ID)
        return {"ResourceRecordSets": [copy.deepcopy(self.dns)] if self.dns else [], "IsTruncated": False}

    def change_dns(self, *, HostedZoneId, ChangeBatch):
        self.assertEqual(HostedZoneId, ZONE_ID)
        change, = ChangeBatch["Changes"]
        action, record = change["Action"], change["ResourceRecordSet"]
        self.dns_writes.append(action)
        if action == "CREATE":
            self.assertIsNone(self.dns)
            self.dns = copy.deepcopy(record)
        else:
            self.assertEqual(action, "DELETE")
            self.assertEqual(self.dns, record)
            self.dns = None
        return {"ChangeInfo": {"Id": "/change/C12345"}}

    def list_objects(self, *, Bucket, Prefix, MaxKeys):
        self.assertEqual(MaxKeys, 1)
        if Bucket == HOST_KEY_BUCKET:
            self.assertTrue(Prefix.startswith("ssh-host-keys/"))
            return {"Contents": [{"Key": Prefix, "Size": len(VALID_HOST_KEY), "LastModified": self.clock.now()}]}
        self.assertEqual(Bucket, TLS_BUCKET)
        return {"KeyCount": 0, "IsTruncated": False}

    def probe(self, method, url, **kwargs):
        ip = self.dns["ResourceRecords"][0]["Value"]
        if url == proxy.STAGING_HTTP_URL:
            return proxy.HttpProbeResult(308, redirect_url=proxy.STAGING_URL, remote_ip=ip)
        headers = (
            ("Access-Control-Allow-Origin", proxy.STAGING_ORIGIN),
            ("Access-Control-Expose-Headers", ", ".join(proxy.CORS_EXPOSED_TOKENS)),
            ("Access-Control-Allow-Methods", "GET"),
            ("Access-Control-Allow-Headers", ", ".join(proxy.CORS_ALLOW_HEADERS)),
        )
        return proxy.HttpProbeResult(204 if method == "OPTIONS" else 401, remote_ip=ip, headers=headers)

    def run_process(self, args, **kwargs):
        if args[:2] == ["gh", "api"]:
            endpoint = args[-1].removeprefix(f"repos/{REPOSITORY}/actions/")
            if endpoint.endswith("/zip"):
                kwargs["stdout"].write(self.github_zips[endpoint])
                return support.make_completed_process(args)
            return support.make_completed_process(args, stdout=json.dumps(self.github_json[endpoint]))

        if args[0] == "git":
            if args[1:4] == ["rev-parse", "--verify", "HEAD^{commit}"]:
                value = self.build_commit
            elif args[1] == "rev-parse":
                value = str(self.paths.root / "service" / ".git")
            elif args[-1].endswith(":.ruby-version"):
                value = "3.4.8"
            else:
                self.assertTrue(args[-1].endswith(":Gemfile.lock"))
                value = "BUNDLED WITH\n   2.7.2"
            return support.make_completed_process(args, stdout=value + "\n")

        if args[0] == "docker":
            commit = args[-4]
            self.assertEqual(commit, self.build_commit)
            self.release_dir.joinpath("COMMIT").write_text(commit + "\n")
            self.release_dir.joinpath("release.tar.gz").write_bytes(SYNTHETIC_TARBALL)
            digest = hashlib.sha256(SYNTHETIC_TARBALL).hexdigest()
            self.release_dir.joinpath("release.tar.gz.sha256").write_text(f"{digest}  release.tar.gz\n")
            return support.make_completed_process(args)

        self.assertEqual(args[0], "ssh")
        ip = args[-2].split("@")[-1]
        name, = (name for name, instance in self.instances.items() if instance["publicIpAddress"] == ip)
        command = args[-1]
        if match := re.search(r"mktemp -d (/[^ ]+)[.]X{8}", command):
            return support.make_completed_process(args, stdout=f"{match[1]}.AbCd1234\n")
        if "cat >" in command:
            self.uploads[name, Path(command.split()[-1]).name] = kwargs["input"]
            return support.make_completed_process(args)
        if re.match(r"sudo -n /[^ ]+/install-release[.]sh ", command):
            self.commits[name] = self.build_commit
        if "configure-proxy.sh start" in command:
            self.assertIsNotNone(self.dns)
            if self.lose_runner_at_proxy_start:
                raise KeyboardInterrupt
            if self.fail_proxy_start:
                return support.make_completed_process(args, 1, stderr="simulated proxy start failure")
        if "cat " in command and "caddy-data.tar.gz" in command:
            return subprocess.CompletedProcess(args, 0, stdout=b"synthetic TLS archive", stderr=b"")
        if "/opt/groceries/current/COMMIT" in command:
            return support.make_completed_process(args, stdout=self.commits[name] + "\n")
        if "exec" in command and "deploy-release.sh" in command:
            return self.activate(args, name)
        self.assertRegex(
            command,
            r"^(sudo -n )?(chmod|bash|rm|/[^ ]+/(bootstrap-host|install-release|staging-mail|prepare-staging-db)[.]sh)"
            r"( |$)",
        )
        return support.make_completed_process(args)

    def activate(self, args, name):
        command = args[-1]
        self.assertEqual(self.uploads[name, "COMMIT"], (SOURCE_COMMIT + "\n").encode("ascii"))
        self.assertEqual(self.uploads[name, "release.tar.gz"], SYNTHETIC_TARBALL)
        self.assertIn(f"{SOURCE_COMMIT} {self.source_metadata['sha256']} {SOURCE} 701", command)
        ssh_rule = self.instances[name]["networking"]["ports"][0]
        self.assertIn(f"{DEPLOY_RUNNER_IP}/32", ssh_rule["cidrs"])
        if "--simulate-readiness-failure" in command:
            prior = self.commits[name]
            return support.make_completed_process(
                args, 1, stderr=f"Release {SOURCE_COMMIT} failed readiness checks; rolled back to prior release "
                                f"{prior} without modifying the database.",
            )
        self.commits[name] = SOURCE_COMMIT
        return support.make_completed_process(args)

    def command(self, *args, status=0, **env):
        self.paths.github_output.write_text("")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env):
            result = cli.main(args, stdout=out, stderr=err)
        self.assertEqual(result, status, err.getvalue() + out.getvalue())
        return self.paths.read_github_outputs()

    def build_release(self, commit, artifact_id, run_id):
        self.build_commit = commit
        self.release_dir = self.paths.root / f"release-{artifact_id}"
        source_dir = self.paths.root / "service"
        self.paths.github_output.write_text("")
        self.assertEqual(package.main(["revision", "--source", str(source_dir)]), 0)
        revision = self.paths.read_github_outputs()
        self.assertEqual(revision["commit"], commit)
        self.assertEqual(package.main([
            "build", "--source", str(source_dir), "--tooling", str(support.SERVICE_ROOT),
            "--output", str(self.release_dir), "--commit", revision["commit"],
        ]), 0)
        digest = self.paths.read_github_outputs()["sha256"]
        number, attempt = run_id.split("-")
        self.github_json[f"artifacts/{artifact_id}"] = {
            "id": int(artifact_id), "expired": False,
            "name": f"groceries-service-{commit}-{attempt}",
            "workflow_run": {"id": int(number), "head_sha": "c" * 40},
        }
        self.publish_zip(artifact_id, [self.release_dir / name for name in artifacts.RELEASE_FILES])
        return {"commit": commit, "sha256": digest, "artifact_id": artifact_id}

    def publish_zip(self, artifact_id, files):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            for path in files:
                archive.write(path, path.name)
        self.github_zips[f"artifacts/{artifact_id}/zip"] = payload.getvalue()

    def provision_run(self, run_id, release, *, interactive=True, status=0):
        number, attempt = run_id.split("-")
        mode = str(interactive).lower()
        identity = self.command(
            "staging", "identity", "--mode", "provision",
            GITHUB_RUN_ID=number, GITHUB_RUN_ATTEMPT=attempt, INTERACTIVE=mode,
        )
        self.assertEqual(identity["run_id"], run_id)
        outputs = self.command(
            "staging", "provision", status=status,
            RUN_ID=identity["run_id"], EXPIRES_AT=identity["expiry"], INTERACTIVE=mode,
            RELEASE_DIR=str(self.release_dir), RELEASE_COMMIT=release["commit"], RELEASE_SHA256=release["sha256"],
        )
        self.assertEqual(outputs["create_attempted"], "true")
        self.assertEqual(outputs["host_ready"], str(status == 0).lower())
        self.assertEqual(outputs["local_ssh_configured"], "false")
        return {**identity, **outputs}

    def retain(self, result, release, connection_artifact_id):
        run_id = result["run_id"]
        number, attempt = run_id.split("-")
        connection = self.paths.root / run_id / "staging-connection.json"
        connection.parent.mkdir()
        self.command(
            "staging", "connection", "--output", str(connection),
            RETAIN_HOST="true", RUN_ID=run_id, STAGING_IPV4=result["ip"], EXPIRY=result["expiry"],
            SSH_HOST_KEY=result["ssh_host_key"], RELEASE_COMMIT=release["commit"],
            RELEASE_SHA256=release["sha256"], RELEASE_ARTIFACT_ID=release["artifact_id"],
        )
        self.publish_zip(connection_artifact_id, [connection])
        self.github_json[f"runs/{number}/artifacts?per_page=100"] = [{
            "artifacts": [{
                "name": f"staging-connection-{run_id}", "id": int(connection_artifact_id), "expired": False,
            }],
        }]
        self.github_json[f"runs/{number}/attempts/{attempt}"] = {
            "id": int(number), "run_attempt": int(attempt), "path": ".github/workflows/run-staging.yml",
            "head_branch": "master", "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
        }
        return connection

    def manage(self, action, run_id, operator_ip=""):
        self.event.write_text(json.dumps({"inputs": {
            "action": action, "run_id": run_id, "operator_ipv4": operator_ip,
        }}))
        self.assertEqual(self.command("staging", "validate-request")["run_id"], run_id)
        self.command("staging", action)

    def teardown(self, result):
        self.assertEqual(
            self.command("staging", "teardown", RUN_ID=result["run_id"], STAGING_IPV4=result["ip"])["teardown_ok"],
            "true",
        )
        self.assertFalse(self.instances)
        self.assertIsNone(self.dns)

    def test_retained_source_can_be_selected_and_rehearsed_after_stop(self):
        self.source_metadata = self.build_release(SOURCE_COMMIT, "701", SOURCE)
        source = self.provision_run(SOURCE, self.source_metadata)
        connection = self.retain(source, self.source_metadata, "801")
        connection_before_stop = connection.read_bytes()
        source_name = f"groceries-staging-{SOURCE}"
        self.manage("authorize", SOURCE, OPERATOR_IP)
        self.assertEqual(self.instances[source_name]["networking"]["ports"][0]["cidrs"], [f"{OPERATOR_IP}/32"])
        self.manage("authorize", SOURCE, OPERATOR_IP)
        self.assertEqual(self.firewall_writes.count(source_name), 2)  # Creation and first authorization.
        self.manage("stop", SOURCE)
        self.manage("stop", SOURCE)
        self.assertFalse(self.instances)
        self.assertIsNone(self.dns)
        self.assertEqual(connection.read_bytes(), connection_before_stop)
        self.assertEqual(self.host_deletes, [source_name])

        target_metadata = self.build_release(TARGET_COMMIT, "702", TARGET)
        target = self.provision_run(TARGET, target_metadata)
        self.retain(target, target_metadata, "802")
        target_name = f"groceries-staging-{TARGET}"
        original = copy.deepcopy(self.instances[target_name]["networking"]["ports"])
        writes_before = len(self.firewall_writes)
        dns_before = copy.deepcopy(self.dns)
        self.manage("stop", SOURCE)
        self.assertEqual(self.host_deletes, [source_name])
        self.assertEqual(self.dns, dns_before)
        self.assertEqual(self.dns_writes, ["CREATE", "DELETE", "CREATE"])
        self.assertEqual(len(self.firewall_writes), writes_before)

        selected = self.command(
            "release", "select", "--target", "disposable-rehearsal",
            STAGING_RUN_ID=SOURCE, REHEARSAL_RUN_ID=TARGET, CONFIRM_LOCAL_E2E="true",
        )
        self.assertEqual(selected, {
            "staging_run_id": SOURCE, "run_number": "101", "run_attempt": "2", "service_commit": SOURCE_COMMIT,
            "release_artifact_id": "701", "release_sha256": self.source_metadata["sha256"],
        })
        env = {
            "STAGING_RUN_ID": selected["staging_run_id"], "RUN_NUMBER": selected["run_number"],
            "RUN_ATTEMPT": selected["run_attempt"], "RELEASE_COMMIT": selected["service_commit"],
            "RELEASE_ARTIFACT_ID": selected["release_artifact_id"], "RELEASE_SHA256": selected["release_sha256"],
            "REHEARSAL_RUN_ID": TARGET,
        }
        for forced, activation, running in (
            ("true", "rolled_back", TARGET_COMMIT), ("false", "succeeded", SOURCE_COMMIT),
        ):
            with self.subTest(forced=forced):
                deploy_env = {**env, "REHEARSAL_FORCE_FAILURE": forced}
                self.command("release", "validate-target", "--target", "disposable-rehearsal", **deploy_env)
                report = self.command(
                    "release", "deploy", "--target", "disposable-rehearsal",
                    status=int(forced == "true"), **deploy_env,
                )
                self.assertEqual(report["prior_commit"], TARGET_COMMIT)
                self.assertEqual(report["running_commit"], running)
                self.assertEqual(report["activation"], activation)
                self.assertEqual(report["firewall_cleanup"], "verified")
                self.assertEqual(report["remote_cleanup"], "verified")
                self.assertEqual(self.instances[target_name]["networking"]["ports"], original)
        self.assertEqual(self.firewall_writes[writes_before:], [target_name] * 4)
        self.manage("stop", TARGET)
        self.assertFalse(self.instances)
        self.assertIsNone(self.dns)

    def test_noninteractive_cleanup_and_no_connection_handoff(self):
        release = self.build_release(SOURCE_COMMIT, "701", SOURCE)
        result = self.provision_run(SOURCE, release, interactive=False)
        self.assertEqual(
            lightsail.parse_utc_timestamp(result["expiry"]) - self.clock.now(), timedelta(hours=3),
        )
        self.teardown(result)
        connection = self.paths.root / "staging-connection.json"
        self.command("staging", "connection", "--output", str(connection), status=2, RETAIN_HOST="false")
        self.assertFalse(connection.exists())
        self.assertEqual(self.dns_writes, ["CREATE", "DELETE"])

    def test_failure_after_dns_carries_ip_to_teardown(self):
        self.fail_proxy_start = True
        release = self.build_release(SOURCE_COMMIT, "701", SOURCE)
        result = self.provision_run(SOURCE, release, status=1)
        self.assertEqual(result["ip"], HOST_IP)
        self.assertIn("HTTPS publication failed", result["provision_error"])
        self.assertEqual(self.dns_writes, ["CREATE"])
        self.teardown(result)
        self.assertEqual(self.dns_writes, ["CREATE", "DELETE"])

    def test_lost_create_response_recovers_by_attempt_without_an_ip_output(self):
        self.lost_create_response = True
        release = self.build_release(SOURCE_COMMIT, "701", SOURCE)
        result = self.provision_run(SOURCE, release, status=1)
        self.assertEqual(result["ip"], "")
        self.assertIn("Create request failed", result["provision_error"])
        self.assertIn(f"groceries-staging-{SOURCE}", self.instances)
        self.teardown(result)
        self.assertFalse(self.dns_writes)
        self.assertFalse(self.firewall_writes)

    def test_expiry_recovers_after_runner_loss_without_finalize_outputs(self):
        release = self.build_release(SOURCE_COMMIT, "701", SOURCE)
        self.lose_runner_at_proxy_start = True
        with self.assertRaises(KeyboardInterrupt):
            self.provision_run(SOURCE, release)
        self.paths.github_output.unlink()
        role = {"AWS_STAGING_ROLE_ARN": ROLE_ARN.replace("staging-deploy", "staging-cleanup")}
        self.command("staging", "validate-cleanup", **role)
        self.command("staging", "expire", **role)
        self.assertEqual(self.dns_writes, ["CREATE"])
        self.assertFalse(self.host_deletes)
        self.clock.sleep(24 * 3600 + 1)
        self.command("staging", "expire", **role)
        self.assertEqual(self.dns_writes, ["CREATE", "DELETE"])
        self.assertEqual(self.host_deletes, [f"groceries-staging-{SOURCE}"])
        self.assertFalse(self.instances)
        self.assertIsNone(self.dns)
