# AWS automation runbook

## 1. Choose a workflow

Use the trusted default branch for AWS dispatches. The optional service `ref` selects the application
content to build. Build and verification tooling come from the workflow revision. Staging provision and
finalize check out the default branch. Management, expiry and release deployment use their workflow SHA.

| Workflow | When to use it | Inputs and result |
| --- | --- | --- |
| [Build AWS release](../../.github/workflows/build-aws-release.yml) | Build and independently verify a release | Optional service `ref` defaults to the workflow SHA. Returns commit, artifact ID and SHA-256. |
| [Run AWS staging](../../.github/workflows/run-staging.yml) | Create disposable staging and test HTTPS | Optional service `ref`. `interactive` defaults to true and retains a ready host for up to 24 hours. Leave `local_ssh_ipv4` empty for browser access only. `bundle` defaults to `micro_3_0` and also accepts `nano_3_0`. Noninteractive runs request teardown and have a three-hour expiry backstop. |
| [Manage AWS staging](../../.github/workflows/manage-staging.yml) | Change local SSH access or stop a run early | `action` is `authorize` or `stop`. Supply the exact `run_id` including attempt. Enter one public IPv4 for authorize and leave it empty for stop. |
| [Expire AWS staging runs](../../.github/workflows/expire-staging.yml) | Clean up expired runs | Runs hourly at minute 19 or by manual dispatch. It continues after individual failures and retries on the next pass. |
| [Verify AWS staging access](../../.github/workflows/verify-staging-access.yml) | Diagnose OIDC role configuration | Checks the assumed identity for the staging and staging-cleanup environments. Requires authorization for live role verification. |
| [Deploy AWS release](../../.github/workflows/deploy-aws-release.yml) | Activate an already-tested staging release | Use `target=disposable-rehearsal` with an active `rehearsal_run_id`. `staging_run_id` identifies the tested source. Set `confirm_local_e2e_passed` only after the full local suite passes for that release. `rehearsal_force_failure` defaults to false. Production is a separate protected environment and accepts neither rehearsal input. |
| [Test AWS automation](../../.github/workflows/test-aws-automation.yml) | Verify runner and host contracts offline | Runs on PRs and default-branch pushes that touch the AWS code, launcher or workflows. Includes Bash syntax and actionlint. |

The `staging` environment provides the `groceries-staging-deploy` role, hosted zone and, for provision,
the host-key and TLS buckets. `staging-cleanup` uses `groceries-staging-cleanup` and the same hosted zone.
Production deploy uses `groceries-production-deploy`, the configured host name, static IPv4 and pinned
Ed25519 key. The credentialed jobs validate the configured role and restrict assumption to the derived account.
Release selection uses GitHub Actions read access. The staging run, management and rehearsal share a
concurrency group. Expiry runs in its own group and rechecks ownership before deletion.

## 2. Commands and local checks

The Actions jobs install Python 3.12 and the pinned boto3 dependencies in an isolated venv using
`ops/aws/setup-runner.sh`. Runner commands use GitHub CLI for Actions metadata and artifact downloads,
OpenSSH for pinned host operations, and curl and DNS resolution for HTTPS checks. Git and Docker build the release
in an Ubuntu 24.04 x86-64 container. Verification uses an independent minimal Ubuntu 24.04 container.
The local feature suite additionally uses the AWS CLI, GitHub CLI, `dig`, OpenSSH, its configured Ruby bundle,
and a browser and driver. Host-installed services have their own dependencies.

Run these checks from the service root with a configured local Ruby test database. Use the Ruby version in
`.ruby-version`. Invoke `bin/aws` by path and keep the repo's `bin` directory out of runner `PATH`.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r ops/aws/requirements.txt
./bin/aws --help
./bin/aws staging --help
./bin/aws release --help
python -m unittest discover -s ops/aws/tests -p 'test_*.py' -v
bundle exec rubocop && bundle exec rspec
git diff --check
```

The [automation workflow](../../.github/workflows/test-aws-automation.yml) records the pinned actionlint version
and invocation. Check each changed launcher or shell payload with `bash -n PATH`.

| Entry point | Responsibility |
| --- | --- |
| `bin/aws staging identity` | Validate staging settings and derive the run ID and expiry before OIDC. |
| `bin/aws staging provision` | Guard the shared DNS name, create and tag Lightsail, enroll the SSH pin, install the checked release, prepare synthetic data, publish HTTPS and record readiness. |
| `bin/aws staging teardown` | Use provisioning outputs and live ownership to remove the matching DNS and host during finalization. |
| `bin/aws staging connection` / `summary` | Emit a retained connection record and render readiness and cleanup evidence. |
| `bin/aws staging validate-request` / `authorize` / `stop` | Validate the dispatch, replace SSH with one operator CIDR, or remove the exact run. |
| `bin/aws staging validate-cleanup` / `expire` | Validate the cleanup role and remove expired, owned staging hosts and matching DNS. |
| `bin/aws staging host` / `dns` | Low-level commands retained for callers of the legacy launchers. |
| `ops/aws/release/package.py revision` / `build` / `verify` | Select immutable source and tool versions, build the three release files, then verify the downloaded artifact in a clean container. `build-release.sh` remains a compatibility entry point. |
| `bin/aws release select` / `validate-target` / `deploy` / `summary` | Resolve the tested artifact, validate target settings before OIDC, verify the artifact and live target, and report activation and cleanup separately. |

The CLI uses shared Lightsail, Route 53, firewall, SSH and artifact code under `lib/`. The `staging/` and
`release/` packages own lifecycle decisions. Remote OS work stays in host payloads, including
`install-release.sh`, `deploy-release.sh`, `prepare-staging-db.sh` and `host/configure-proxy.sh`.

## 3. Identify a run and its release

- Record the staging workflow run ID and attempt as `<run>-<attempt>`. The instance name is
  `groceries-staging-<run>-<attempt>`. Its ownership tags include `groceries-environment=disposable-staging`,
  the exact `groceries-run-id` and the UTC `groceries-expires-at`. The database name uses the same ID with
  hyphens changed to underscores. PostgreSQL remains local to the host.
- The single plain A record for `api-staging.groceries-app.com` must match the owned host's public IPv4.
  Treat occupied or ambiguous DNS as a stop condition. An ownership mismatch, missing API response or changed
  host identity requires investigation before a write.
- The staging summary shows run and attempt, service commit, artifact ID and SHA-256, host IPv4 and expiry,
  readiness, local SSH state and teardown. Provisioning and teardown errors appear separately. The SSH host
  pin is published in the retained connection record. The local suite uses pinned SSH with a private local tunnel.
- A successful interactive run on the default branch publishes `staging-connection-<run>-<attempt>`. It contains
  one `staging-connection.json` file under 4,096 bytes. The nine string fields are `run_id`, `ipv4`, `expiry`,
  `ssh_host_key`, `api_url`, `frontend_url`, `service_commit`, `release_artifact_id`, and `release_sha256`.
- The release artifact is named `groceries-service-<commit>-<attempt>`. It contains exactly `COMMIT`,
  `release.tar.gz`, and `release.tar.gz.sha256`. Selection verifies the exact successful default-branch
  workflow attempt and the artifact ID, name and association with that run. Deployment revalidates metadata
  and checks the downloaded files and SHA-256 before opening ingress. Source and target are independent.
  The source host may be stopped before promotion while both artifacts remain available.
- Deployment reports prior and running commit, activation, remote directory cleanup and firewall restoration.
  Compare the report with the host's current release and, after success, its `/etc/groceries/release-identity.json`.
  Use the summary fields to investigate a failed job even if the activation itself succeeded.

## 4. Recover from a failed run

Start with the failed job and its summary. Use the exact run attempt, host identity, DNS ownership, expiry
and release identity when deciding whether a retry can proceed.

| Symptom | Checks and recovery |
| --- | --- |
| Staging DNS is occupied or ambiguous | Check the exact A record, alternate record types or routing policies, and the existing host's tags and expiry. If another run owns the hostname, coordinate with its operator. Use guarded stop for the owning ID once it can be taken down. Verify the record is absent and public DNS has cleared before dispatching again. Escalate ambiguous or orphaned DNS with ownership evidence. |
| Host creation failed or the create response was lost | Check the run-attempt ID and `create_attempted`. Inspect the exact instance name and tags even when there is no reported IP. Let finalize recover ownership. If it leaves a host, use guarded stop when the host and DNS can be confirmed, or verify the scheduled expiry result. Check DNS and host state before starting a fresh attempt. |
| The public IP changed | Compare fresh Lightsail identity and IP with DNS and the connection artifact. Treat the old pin and connection metadata as stale. Check whether the host can be stopped safely using fresh ownership. Resolve stale DNS through the recovery procedure before provisioning a replacement. Run the full suite on the replacement if it supplies release evidence. |
| Stop failed after removing DNS | Confirm exact DNS absence and the old instance name, ARN and tags. Retry stop for the same ID. An already absent host is an idempotent result. Check host and DNS independently, especially if a successor now owns the shared name. |
| Expiration was missed or failed | Check the UTC timestamp, ownership tags, cleanup role environment and last hourly run. For remaining owned candidates, verify the next expiry pass or use guarded stop. Check separately for matching DNS if the host is already absent. |
| Artifact ID, commit, checksum or attempt mismatched | Compare build outputs and successful workflow attempt with the retained connection artifact and local test record. Check artifact availability, exact filenames and downloaded digest. If the tested artifacts are unavailable, build and run the full staging suite on a new attempt before promotion. |
| Readiness failed after activation | Check `activation`, prior and running commit, and host readiness. `rolled_back` should pair with a ready prior release. If rollback failed or is uncertain, halt the trial and inspect the running release, service and rollback state before any retry. Preserve logs and release identity. |
| Firewall restoration failed or is unverified | Inspect ingress on the exact identified host. Compare it with the captured original rules and reconcile the temporary runner CIDR using an authorized operator. Verify SSH, web and database ingress against the original before retrying. Treat remote work directory cleanup as a separate result. |

## 5. Revert or maintain the automation

Use a reviewed PR to restore a known-good automation revision and its matching callers and payloads. Record
the failing run and outstanding cleanup before rollout. Verify offline checks and the clean-container build
at the restored revision, then run the applicable authorized staging checks. An application rollback uses
the prior verified release through the host release path and must be checked for readiness. An automation
revert does not select the application release running on a host.

Track installed host helpers and units by the source revision and installed hashes independently of the
application commit and workflow revision. Preserve the matching previous helper set and check service state
after restoring it. See [host services](#7-installing-and-verifying-host-services),
[cutover recovery](cutover.md), [legacy routing](legacy-routing.md), [restore rehearsal](restore-rehearsal.md),
[retirement](retirement.md), and [host preparation and sizing decisions](#8-infrequent-host-tools).

### Before and after

The [baseline inventory][baseline-inventory] records the original contracts. Counts below include tracked
`ops/aws/**/*.sh` only for scripts. Workflow counts are physical lines. Inline counts include nonblank lines
under `run:` for the two largest migrated workflows, including one-line commands and continuation lines.

| Measure | Baseline `2d80c07` | After refactor |
| --- | ---: | ---: |
| Shell files under `ops/aws/` | 17 | 20 |
| Lines in those shell files | 4,157 | 3,111 |
| `run-staging.yml` lines / inline run lines | 578 / 374 | 195 / 15 |
| `deploy-aws-release.yml` lines / inline run lines | 775 / 552 | 203 / 10 |
| Shell function definitions across those two workflows | 21 | 0 |
| Embedded Python heredocs across those two workflows | 8 | 0 |

The file count increased with dedicated runner setup, container and proxy scripts. Shared Python replaces the
two deployment job programs and repeated host, DNS and SSH code. Target-specific Actions steps still repeat
checkout, setup, OIDC and summary wiring to keep role and approval boundaries visible. Initial install and
repeat activation still have separate shell entry points. The two infrequent tools retain their embedded
code pending the follow-ups documented below.

## 6. Verification and disposable rehearsal

| Evidence | Status |
| --- | --- |
| Offline lifecycle and workflow contracts | 195 local tests passed. Covered by `test_lifecycle.py` and `test_workflow_contracts.py`. Simulated build, AWS, GitHub and host boundaries exercise retained-source promotion after stop, repeated authorization, stale stop, noninteractive teardown, DNS failure, lost create response, expiry after interruption, and rollback and firewall restoration. |
| Ruby and workflow checks | Locally, 223 RSpec examples passed with 100% line coverage. RuboCop found zero offenses in 63 files. Bash syntax and actionlint passed. |
| Ruby CI, Test AWS automation and clean-container Build AWS release | Passed for [PR #505][verification-pr]. The merged revision also passed both post-merge checks and the source staging build and verify jobs. |
| Authorized staging handoff | Source provisioning, artifacts, both authorizations and cleanup passed. All 171 examples passed across the December 28 attempt and operator-accepted reruns. |
| Disposable forced rollback, success, stale stop against a successor and noninteractive cleanup | Verified in the December 28 trial. Both rehearsal attempts restored the original firewall. |
| Maintenance rehearsals | Live replacement-host recovery, sizing, recovery email and successful SQL restore need separate evidence. |
| Production | Production activation, infrastructure changes, backup, restore and access to secrets are outside this trial. |

### December 27, 2026 verification

The candidate `ed757e8` passed [Ruby CI][candidate-ruby], [Test AWS automation][candidate-aws], and
[both clean-container build jobs][candidate-build]. That build used trusted default-branch tooling and the
candidate as the service revision. The merged tree `571734d` matched the candidate tree and passed
[post-merge Ruby CI][merged-ruby] and [post-merge Test AWS automation][merged-aws].

The authorized browser-only [source run][live-source] used the merged default-branch revision. Its clean-container
build, artifact verification, provision and finalize jobs passed. Public HTTPS returned the expected 401 for the
protected API and 200 for the frontend. The retained connection record matched the live host, its DNS and its
expiry `2026-12-28T15:21:25Z`. The database port was private.

| Source release field | Verified value |
| --- | --- |
| Run ID and attempt | `52128794039-1` |
| Service commit | `571734dd4c479ab5c0562aaaab23c7014e550d5a` |
| Release artifact ID | `17984205722` |
| Release SHA-256 | `0fbec66071b80c348e39729611426cfd061a3e22e8173fe3d18e0c57e258ec53` |

An independent artifact download matched the recorded commit and SHA-256. The [first authorization][authorize-first]
installed one operator CIDR. The [repeat authorization][authorize-repeat] reported existing access.

The unchanged `groceries_features` suite at `bb40756` identified the exact run, commit and release SHA-256 above.
An initial launch stopped on local DNS resolution before executing examples. Subsequent runs used a public DNS
resolver and direct HTTPS for the staging hostname in the test process, plus the matching local ChromeDriver.
The unfiltered headless `ENV=staging bundle exec rspec` run completed with **171 examples, 171 failures**.

Every example hit an error in Capybara 3.40.0's Chrome session reset. Chrome 159.0.8154.113 and ChromeDriver
159.0.8154.112 rejected `Storage.clearDataForOrigin` with `origin: "*"` as an invalid URL. A local `about:blank`
probe reproduced the error without staging and accepted the same command for a concrete origin. List requests also
returned repeated 403 responses. The relationship between those responses and failed session resets remains
unverified. Verify browser compatibility and session isolation in the feature suite before relying on a new
full staging result.

The [source stop][source-stop] removed the exact host and DNS record. The [repeat stop][source-repeat-stop]
reported that the host was already absent. Lightsail showed no remaining staging host, Route 53 and two public
resolvers confirmed DNS removal, and both source artifacts remained available. No trial ingress remained.
E2E confirmation was withheld. The target, forced rollback, successful rehearsal, successor protection and
noninteractive cleanup remain pending.


### December 28, 2026 verification

The [browser-only source][final-source] ran on the merged default branch. Its clean-container build, artifact
verification, provisioning and finalization passed. The retained connection matched the live instance and public
DNS. The protected API returned 401 and the frontend returned 200. The database port was private.
[Authorization][final-authorize] set exactly one operator IPv4 rule, and [repeat authorization][final-authorize-repeat]
reported existing access.

| Source release field | Verified value |
| --- | --- |
| Run ID and attempt | `52340130723-1` |
| Service commit | `571734dd4c479ab5c0562aaaab23c7014e550d5a` |
| Release artifact ID | `18069441667` |
| Release SHA-256 | `6230ff3305305df318d62aaedf499e4fb1a1a7ec54c2bac9caefe8e91bfe3978` |
| Expiry at provision | `2026-12-29T16:51:17Z` |

The configured `groceries_features` suite ran at `8603287` against that exact retained source. The five-worker
attempt completed 132 examples with two failures. A browser timeout on the frontend held the fifth worker at
sign-in, so it was interrupted and the parent completed cleanup. The invitation and completed-list refresh
examples both passed when rerun sequentially. The two files assigned to the interrupted worker passed serially
with 39 examples and zero failures. Both sequential runs used direct browser access and a staging-only DNS
override in the test process. All 171 examples passed across the initial attempt and reruns under the operator's
acceptance rule for this trial. The initial parallel attempt had two failures and an interrupted worker.

The [source stop][final-source-stop] removed the host and exact Route 53 record. The connection artifact and the
release artifact remained available after teardown.

[Repeat stop][final-repeat-stop] reported that the source host was already absent. The [disposable target][final-target]
`52346688375-1` started from prior commit `5a0dd861d654b817fec0610b2c6639c11744f9ed`. The two source
revisions had matching application and schema files.

| Rehearsal evidence | Observed result |
| --- | --- |
| [Forced readiness failure][final-forced] | The workflow failed as expected and reported `rolled_back`. The prior commit was running and HTTPS was ready after rollback. Remote cleanup passed and live Lightsail ingress matched the captured original rules. |
| [Successful activation][final-activate] | Deploy selected the same release artifact from the stopped source. The target reported running commit `571734dd4c479ab5c0562aaaab23c7014e550d5a`. HTTPS, remote cleanup and restoration of the original firewall all passed. |
| [Stale source stop][final-stale-stop] | The old source was already absent. The successor's ARN, IP, firewall and public HTTPS remained valid, and its exact Route 53 record matched the snapshot taken before stop. |
| [Target stop][final-target-stop] | Lightsail and Route 53 individually confirmed that the target host and staging record were absent. |

Both deployment runs skipped the production job.

The [noninteractive run][final-noninteractive] `52349540628-1` reached readiness and finalized with
`RETAIN_HOST=false` and `TEARDOWN_OK=true`. No staging connection artifact was published. Final checks found
no staging Lightsail host, matching Route 53 record, public staging DNS answer, or local trial SSH tunnel.
The available source and target release artifacts were preserved.

### Staging handoff

1. Verify the candidate's checks and the trusted merged workflow revision. Obtain explicit authorization for a
   disposable trial and read the shared hostname and existing staging state. If authorization or hostname
   availability is missing, leave the trial pending. Use synthetic data throughout.
2. Dispatch **Run AWS staging** on the default branch with `interactive=true` and an empty `local_ssh_ipv4`.
   Record the run and attempt as soon as they are available. Check both public URLs
   (`https://api-staging.groceries-app.com` and `https://staging.groceries-app.com`), expiry, and the exact
   connection and release artifacts. Verify a single operator IPv4 via **Manage AWS staging** `authorize`
   twice. The repeat should report existing access. Record the result without recording the IP.
3. From the separately configured `groceries_features` checkout, run the full existing local suite with
   `ENV=staging rspec`. Record the result against the exact run, attempt, commit, artifact ID and SHA-256.
   A failed or partial suite leaves E2E confirmation pending. See the [local staging setup][local-staging].
4. Stop the source via **Manage AWS staging** using the exact source ID. Verify matching DNS and the host
   are gone, repeat stop, and retain both artifacts. Start a fresh interactive disposable target using a
   different known-good, schema-compatible service commit. Capture its exact run ID, prior commit,
   readiness and ingress before deploying.

### Recovery trial

1. With a confirmed source, dispatch **Deploy AWS release** with `target=disposable-rehearsal`, the tested
   source ID, the live target ID, `confirm_local_e2e_passed=true` and `rehearsal_force_failure=true`.
   Expect a failed activation. Verify the previous commit is running and ready and the original firewall is
   restored. If either check fails, stop the trial. If both pass, repeat with the same source artifact
   and `rehearsal_force_failure=false`. Verify the selected commit, readiness, firewall and remote cleanup.
2. While the successor is active, repeat stop for the old ID and verify the current host and DNS are unchanged.
   Stop the target even if rehearsal failed. Exercise a noninteractive run and confirm automatic teardown.
3. For every run, retain the known cleanup owner and the exact run attempt. Use guarded stop after failure or
   interruption and verify the scheduled expiry result when it is needed. Confirm no trial host, matching DNS
   or temporary ingress remains. Record redacted run links, timestamps, artifact identity, expected and observed
   failures, cleanup and outstanding results. Keep the verification task open until the live evidence is complete.

[verification-pr]: https://github.com/cbrenner04/groceries-service/pull/505
[candidate-ruby]: https://github.com/cbrenner04/groceries-service/actions/runs/52128134313
[candidate-aws]: https://github.com/cbrenner04/groceries-service/actions/runs/52128134351
[candidate-build]: https://github.com/cbrenner04/groceries-service/actions/runs/52128150814
[merged-ruby]: https://github.com/cbrenner04/groceries-service/actions/runs/52128490897
[merged-aws]: https://github.com/cbrenner04/groceries-service/actions/runs/52128490894
[live-source]: https://github.com/cbrenner04/groceries-service/actions/runs/52128794039
[authorize-first]: https://github.com/cbrenner04/groceries-service/actions/runs/52129943119
[authorize-repeat]: https://github.com/cbrenner04/groceries-service/actions/runs/52130106125
[source-stop]: https://github.com/cbrenner04/groceries-service/actions/runs/52134708295
[source-repeat-stop]: https://github.com/cbrenner04/groceries-service/actions/runs/52134840229
[final-source]: https://github.com/cbrenner04/groceries-service/actions/runs/52340130723
[final-authorize]: https://github.com/cbrenner04/groceries-service/actions/runs/52341750115
[final-authorize-repeat]: https://github.com/cbrenner04/groceries-service/actions/runs/52341918279
[final-source-stop]: https://github.com/cbrenner04/groceries-service/actions/runs/52346352522
[final-repeat-stop]: https://github.com/cbrenner04/groceries-service/actions/runs/52346563937
[final-target]: https://github.com/cbrenner04/groceries-service/actions/runs/52346688375
[final-forced]: https://github.com/cbrenner04/groceries-service/actions/runs/52348277604
[final-activate]: https://github.com/cbrenner04/groceries-service/actions/runs/52348679208
[final-stale-stop]: https://github.com/cbrenner04/groceries-service/actions/runs/52349085969
[final-target-stop]: https://github.com/cbrenner04/groceries-service/actions/runs/52349292798
[final-noninteractive]: https://github.com/cbrenner04/groceries-service/actions/runs/52349540628
[baseline-inventory]: https://github.com/cbrenner04/groceries-service/blob/a71e1b5/ops/aws/README.md
[local-staging]: https://github.com/cbrenner04/groceries_features#disposable-aws-staging

---

## 7. Installing and Verifying Host Services

The [baseline inventory][baseline-inventory] describes the original embedded programs. Use the following
file set for the extracted host tools. A Rails service release alone does not update tools on an existing host.

| Source under `ops/aws/` | Sibling in the remote staging directory | Installed path under `/usr/local/libexec/groceries/` | Mode |
| --- | --- | --- | --- |
| `backup-db.sh` | `backup-db.sh` | `backup-db` | `0755` |
| `backup/storage.py` | `backup-storage.py` | `backup-storage.py` | `0644` |
| `install-monitoring.sh` | `install-monitoring.sh` | Installer runs from the staged directory | — |
| `monitoring/send_monitoring.py` | `send-monitoring.py` | `send-monitoring.py` | `0644` |
| `health-check.sh` | `health-check.sh` | `health-check` | `0755` |

Deliver the files from one reviewed commit over pinned SSH to a private staging directory. The backup wrapper
and monitoring installer also resolve their Python companions from the checked-out tree. When a backup or restore
rehearsal procedure calls for installing the backup wrapper by itself, use the matched backup pair. Keep
`restore-db.sh` available as a standalone command.

On an authorized host, install `python3-boto3` before using either Python program. The monitoring installer
handles that dependency, installs the sender and health check as root, and configures the monitoring and heartbeat
units. The backup installation places the root-owned storage program before the root-owned wrapper. Keep
the existing backup service, timer, environment and credential configuration. Run the wrapper's `check` command
before enabling the timer. For a new empty bucket, the production preparation script leaves the timer staged until
the first verified quarterly backup. Use the existing-host installation procedure for an existing production host.
`prepare-production.sh` is for pre-cutover preparation and installs a maintenance configuration.

Compare the installed file hashes with the source files at the reviewed commit and check root ownership and modes
with `stat`. Check effective service commands with `systemctl cat` for `groceries-backup.service`,
`groceries-monitoring.service` and `groceries-heartbeat.service`. Check that the most recent backup passes
`/usr/local/libexec/groceries/backup-db check` and that a fresh heartbeat reaches the assigned log group. Retain
the previous complete host-tool set before installing. To roll back, restore that set, including any affected unit
definitions, and repeat the file, service, heartbeat and backup check. Preserve the cursor, credentials and stored
backups during rollback.

### Monitoring Stack and Recovery Emails

Roll out `monitoring.yml` and the sender independently. Verify the deployed stack's alarm actions in CloudWatch
and compare the installed sender hash against its reviewed source. When enabled, the CloudWatch alarms each send
ALARM and OK transitions to the existing operator topic. Lightsail sends its existing platform notifications
through the confirmed regional contact. The stack controls when notifications are enabled, and the sender
controls how journal entries are classified.

Use CloudWatch Logs Insights on the host's monitoring log group to count events without retrieving raw messages.

```text
filter event in ["routing_error", "rails_exception", "server_error"]
| stats count(*) as events by event, exception_class
| sort events desc
```

Use a separately authorized disposable staging run to check recovery delivery.

1. Keep notifications disabled during setup. Confirm the existing SNS subscription in the operator inbox, allow
   the enabled alarm resources to complete their first evaluation, and wait for stable OK states.
2. Enable notifications. Replay four distinct synthetic requests that log
   `ActionController::RoutingError (No route matches [POST] "/")` in under a second. Confirm four routing events
   and verify the application alarm stays OK.
3. Trigger the same application alarm with at least three controlled Rails exceptions or three HTTP 5xx responses
   within a single five-minute period. Wait for ALARM, stop generating synthetic errors, and let the alarm
   recover naturally.
4. Compare the ALARM and OK transition timestamps and SNS actions in the same alarm's history with both emails
   received in the confirmed inbox. Disable notifications and confirm the change before teardown.

An OK transition means the alarm condition cleared. Missing samples can clear the application, mail, SES and
backup error alarms. After a backup alarm clears, check the latest verified backup independently. An OK action can
also run on INSUFFICIENT_DATA to OK during initial evaluation. Wait for initial OK states before enabling
notifications on a new stack. [CloudWatch alarm actions][cloudwatch-ok-actions]

Live recovery email delivery remains unverified until both inbox messages have been checked. The offline
restore checks exercise early refusals and inspect the PostgreSQL command and SQL guards. Successful SQL restore
still requires an isolated rehearsal.

[cloudwatch-ok-actions]: https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-cloudwatch-alarm.html#cfn-cloudwatch-alarms-okactions

---

## 8. Infrequent Host Tools

This review covers the tracked source after the release and host-service refactors. The trial results in
[capacity.md](capacity.md) and the migration records remain the evidence for the original runs.

### Production preparation

[prepare-production.sh](prepare-production.sh) was the operator's build-once tool for the pre-cutover production
host. Its target checks require a running, production-tagged Ubuntu 24.04 `micro_3_0` host in `us-east-1`.
The script has no fresh-host guard. An existing production host can pass those checks and then receive a
maintenance response, new runtime and credential files, an older release, service restarts, and a changed
backup timer. Preserve the command as a bootstrap reference. Keep it off an existing production host.

| Stage | Source behavior and classification | Safe validation and missing evidence |
| --- | --- | --- |
| Stack, target and access preflight | Repeatable reads. `production-host.yml` supplies `InstanceName`, `InstanceArn`, `StaticIpName`, `StaticIpAddress` and `ApiHostname`. `backup-storage.yml` supplies `ProductionBackupBucketName` and `monitoring.yml` supplies `LogGroup`. The script checks the static IP attachment, tags, IPv4 firewall and Route 53 A record, then simulates selected staging-role permissions. `ses.yml` is supporting infrastructure. SMTP settings are supplied separately. | Use fake stack outputs, host and DNS responses and denied IAM simulations. Exercise missing and contradictory outputs. A failed IAM role lookup skips simulation, so the summary alone cannot establish isolation. |
| Release selection and SSH | Repeatable reads followed by a short-lived Lightsail SSH session with a local Ed25519 pin. The four positional inputs bind a successful `master` staging attempt, retained connection artifact, release artifact ID, commit and digest. The caller supplies the local test result by choosing the inputs. The runner needs authenticated AWS and GitHub CLIs, jq, SSH tools, curl, dig and Python. | Use fake GitHub responses, ZIP fixtures and fake SSH to check pre-transfer refusal and cleanup. Spec 07 already tests `release/select.py`, `lib/artifacts.py` and the shared deployment path. The artifact reader checks the exact release name, rejects duplicate ZIP entries and bounds the connection file. `lib/ssh.py` supplies tested pin parsing, access-detail validation and private temporary files. The shell command still uses its own readers and SSH. |
| Initial host build and delivery | Build-once. Three regular, non-symlink mode-`0600` inputs supply Rails/SES secrets and monitoring and backup credentials. The script assembles runtime settings in a private local directory and transfers them over pinned SSH into a root-owned `/run/groceries-prepare.*` directory. The manifest includes the release triple, runtime and release identity, both credential files, backup environment and maintenance Caddyfile. It also includes `bootstrap-host.sh`, `install-release.sh`, `groceries.service`, `install-monitoring.sh`, `health-check.sh`, `backup-db.sh`, both backup units and both Python companions in section 7. | Use fake SSH and synthetic files to check the manifest, destination modes and cleanup after partial transfer. On a separately authorized disposable rebuild, verify Ubuntu amd64, root-owned runtime files, file hashes and modes and the package and service setup. Spec 08 covers the paired host files offline. Complete rebuild and interrupted-install recovery remain unverified after the refactor. |
| Database and release | Initial setup uses PostgreSQL 17 on loopback, a restricted local `groceries` role and a socket URL. It creates an empty `groceries` database from `template0` if absent and leaves a compatible existing database in place. It then installs and starts Puma. Restoring data is a separate recovery-only operation. Subsequent release updates use the approved deployment workflow and its activation and rollback path from spec 07. | On an isolated rehearsal target, prove the empty database and role guards, restore a verified archive, compare the recorded integrity checks and exercise activation and rollback. The historical S3 restore passed 17 of 17 comparisons. Spec 08's restore tests cover refusals and inspect guards. A current end-to-end replacement-host rebuild and restore remains unverified. |
| Routing and service checks | Build-once installation starts Caddy with an embedded maintenance `503`, then checks trusted public TLS, HTTP redirect, CORS and preflight, local Puma `401`, private Puma/PostgreSQL listeners and SES STARTTLS. Completed cutover moved the stable API to the local Puma upstream, where Rails supplies CORS. The checked-in production block in `Caddyfile` still targets the retired Heroku API. | Validate serving and maintenance profiles using Caddy and exercise them on an isolated hostname. Check both approved origins, untrusted-origin rejection, auth status, redirect and port isolation. Verify a fresh heartbeat using a timestamp as the script accepts any matching event in its ten-event window. STARTTLS alone establishes transport, so verify SES delivery separately in an approved exercise. |
| Monitoring and first backup | Build-once installation replaces sender credentials and installs and starts monitoring and heartbeat units. Spec 08 tests the extracted sender and backup storage and their installation manifest. The script installs the backup units and runs `backup-db check`. It starts the timer when a verified quarterly copy is present and stages the timer on the missing-quarterly branch. The first verified post-cutover quarterly copy and active timer are recorded in retirement evidence. | For repeatable maintenance, use section 7 for matched host-file updates and backup and heartbeat checks. Verify timer branches with fake responses and prove fresh delivery and a backup read-back in a separately authorized isolated exercise. Missing quarterly evidence on an existing host requires investigation because the bootstrap branch can disable its timer. |

An authorized replacement-host recovery still needs a durable copy of the approved release and provenance if the
staging artifacts expire, a validated local-Puma Caddy profile, fresh pinned access, and an isolated restore of a
verified backup before traffic moves. The checkout documents the individual pieces. It contains no rehearsed
post-retirement procedure that brings a replacement host up with restored data, validates the full service and
proves a traffic rollback. The original Heroku proxy and reverse-transfer steps depend on retired infrastructure.

See the [production host template](production-host.yml), [cutover](cutover.md), [legacy routing](legacy-routing.md),
[restore rehearsal](restore-rehearsal.md) and [retirement evidence](retirement.md).

### Capacity measurement

[measure-host.sh](measure-host.sh) is an operator tool for a retained, disposable staging run. The command checks
the exact running Lightsail name and tags, unexpired ownership, absence of a static IP and extra disks, private
PostgreSQL, staging DNS, the successful workflow attempt and matching connection metadata. It uses the artifact's
Ed25519 pin with a short-lived Lightsail SSH key and certificate. The operator needs AWS and GitHub CLI access,
authorized SSH with sudo, jq, dig, curl, Python and OpenSSL for workload credentials. The host needs Linux
`/proc`, systemd, PostgreSQL 17 and the staged service. Use an isolated synthetic database, staging mail and
staging-only backup and monitoring configuration.

| Mode | Caller and effect |
| --- | --- |
| `idle` | The first phase of the recorded `all` run. It uploads and runs the sampler, waits 15 seconds by default, then takes ten unauthenticated HTTPS latency samples. It reports memory, swap, OOM and HTTP 5xx counts, load, process RSS and disk and database size. |
| `workload` | Used by `all` and the recorded confirmation pass. A Rails runner seeds synthetic owner/partner accounts and baseline lists in the run database. The Python client signs in and exercises list CRUD and sharing, with six pairs and four rounds by default. When `FEATURES_DIR` is set, it also launches the local browser examples alongside the API workload. The report records the feature revision, status and summary. Evaluate the reported RSpec status, API errors and transport failures in addition to the command exit status. |
| `maintenance` | Used by `all`. It seeds synthetic rows toward a 20 MiB database, starts the installed heartbeat and sender or runs a local heartbeat, and runs `backup-db manual` if installed and configured. That path writes a staging S3 archive and manifest that survive script cleanup. The fallback takes and removes a local dump. The release stage downloads a ZIP, checks the tarball digest on the host, times extraction and calls `install-release.sh`. It then restarts Puma and probes HTTPS. The local upgrade trial dumps and restores to a run-specific scratch DB, analyzes it, checks counts and the view and reads Rails migration status. The trial measures restore and status costs on PostgreSQL 17 without applying migrations. |
| `all` | The full sizing trial recorded in capacity.md. It runs the three phases in order and aggregates minimum available memory, longest swap interval count, OOM and 5xx totals. Check the phase results as well. Missing journal measurements use a sentinel and HTTP counts can cover the same failures in the client and journal. The sampler's swap counters count polling intervals. |

The default feature paths still resolve in the sibling `groceries_features` checkout. Lines 37, 94 and 113 of
`spec/features/lists/lists_spec.rb` cover list creation and sharing with new and previously shared users.
`spec/spec_helper.rb` uses `spec/support/aws_staging.rb` under `ENV=staging`. The helper independently verifies
the target, handles operator SSH authorization and opens a pinned tunnel. A browser, compatible driver and feature
bundle are required. Treat `FEATURES_CMD` as trusted local shell input and keep credentials out of it and the
result JSON. Recheck line selectors and browser compatibility before comparing trials.

The sizing command uses `ops/aws/install-release.sh` with its `groceries.service` sibling and
`ops/aws/health-check.sh` for the monitoring fallback. Those paths still exist. It has its own sampling and load
logic, SSH/SCP and artifact readers. The maintenance ZIP is extracted locally with `extractall` before the host
checks the tarball digest. The shared artifact reader verifies the run and artifact metadata and rejects unexpected
ZIP entries before extraction. The shared SSH library verifies identity and protects temporary key files and
remote paths. Keep the sizing measurements and synthetic data separate from the recurring release deployment path.

Normal phase completion removes `@sizing.invalid` users and related data. The upgrade trial attempts to drop its
scratch DB on exit. The outer trap removes local and remote scratch directories on a best-effort basis.
An interruption can leave a sampler, synthetic rows or an upgrade DB. It can also leave uploaded backups,
monitoring events and release or service changes. Keep the target disposable. After failed or successful trials,
use the normal staging stop path for the exact run and verify host and DNS removal. Account separately for any
staging S3 copies, monitoring stack and temporary credentials, following the recorded sizing teardown.

The `nano_3_0` trial stalled in provisioning before HTTPS or load. The `micro_3_0` run and confirmation
established the recorded selection, with a low of 113.2 MiB available, zero sustained swap, OOM kills and 5xx,
and three passing feature examples on each workload pass. Rerun sizing for a proposed bundle change or a material
shift in Puma concurrency, database footprint, runtime/host services or expected workload that could consume that
margin. Use a separately authorized fresh staging trial with the same release, synthetic data and phase settings
across candidates. Compare the criteria and phase evidence in [capacity.md](capacity.md).

### Disposition and follow-up scope

Neither shell command has a workflow caller in the tracked service tree. Preserve both entry points until their
proposed replacements have passed the corresponding verification.

- **`prepare-production.sh` — propose extraction.** The one-time migration caller is historical. A replacement
  host still needs fresh-host provisioning, but ordinary deployment and host-service updates already have tested
  paths. A follow-up would change `ops/aws/prepare-production.sh` and `ops/aws/README.md`, reuse the checked-in
  `ops/aws/release/select.py`, `ops/aws/lib/artifacts.py` and `ops/aws/lib/ssh.py` contracts, and extend
  `ops/aws/tests/test_host_install.py` for the replacement manifest. The operator is the caller. Historical
  references in `ops/aws/{cutover,legacy-routing,capacity}.md` and `ops/aws/{production-host,backup-storage}.yml`
  should stay traceable. Preserve the four inputs, protected files, pinning, verified provenance and paired
  payloads until an approved interface replaces them. Require a fail-closed fresh-host guard, offline failure
  fixtures, and a separately authorized isolated rebuild with verified restore, routing and rollback before
  relying on the replacement for recovery.
- **`measure-host.sh` — propose extraction.** The trial harness still supports repeatable bundle comparisons.
  The sampler, probes and synthetic workload merit independent tests because the recurring automation cannot
  reproduce the measurements. A follow-up would change `ops/aws/measure-host.sh` and `ops/aws/README.md`, add
  `ops/aws/sizing/{sampler,workload}.py` and `ops/aws/tests/test_sizing.py`, and use the existing artifact and SSH
  libraries. Preserve the operator's four modes, run-ID and connection requirements, JSON and measurement
  semantics and optional feature command. The historical invocation remains in `ops/aws/capacity.md`.
  Keep the feature checkout read-only. Use fixture-based sampler and HTTP checks, fake SSH and artifact
  failures, and interruption and cleanup tests. Verify comparable observations and cleanup in an authorized
  disposable trial before retiring the embedded code.

These counts describe the two maintenance scripts separately from recurring automation. Embedded body counts
exclude heredoc delimiters. The production Bash count includes its nested SQL and Python.

| Script | Shell file lines including embedded bodies | Remaining embedded bodies |
| --- | ---: | --- |
| `prepare-production.sh` | 785 | Six Python blocks (149 lines total) for file modes, runtime assembly, two ZIP readers and local/public port checks. One host Bash block (180 lines, including 18 SQL lines and 21 Python lines). Maintenance Caddy profile (24 lines). |
| `measure-host.sh` | 928 | Four Python blocks (337 lines total) for sampling, latency probes, API workload and release ZIP extraction. Ruby seed program (20 lines), two SQL blocks (61 lines total), two host Bash blocks (44 lines total). |
