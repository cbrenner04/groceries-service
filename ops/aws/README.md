# AWS Automation Contracts (Baseline `2d80c07`)

This document records the baseline automation contracts for `groceries-service` at commit `2d80c07` before the Python
refactor series ([`specs/active/aws-automation-refactor/TODO.md`](../../../specs/active/aws-automation-refactor/TODO.md),
workspace-relative). It distinguishes **current baseline behavior** from **known differences** to resolve deliberately
in later specs.

Baseline totals: **7 GitHub Actions workflows** and **17 shell scripts** (4,157 lines), plus 1 Python enrollment
helper (`staging-host-key.py`), 1 pip pin file (`staging-host-requirements.txt`), 5 CloudFormation templates, 3 systemd
unit files, 1 `Caddyfile`, and 6 operational/historical runbooks.

- [1. Callers, Execution Environments, and Payloads](#1-callers-execution-environments-and-payloads)
- [2. Public Interfaces and Consumer Contracts](#2-public-interfaces-and-consumer-contracts) (workflow matrix, artifacts, consumers, host services)
- [3. Failure Matrix and Cleanup Policies](#3-failure-matrix-and-cleanup-policies) (cleanup policies, SSH firewall/targets, failure table)
- [4. Known Baseline Differences (Current Behavior vs Later Corrections)](#4-known-baseline-differences-current-behavior-vs-later-corrections)
- [5. Compatibility Check Assignment (Specs 02-10)](#5-compatibility-check-assignment-specs-02-10)
- [6. Local Python CLI and Offline Tests](#6-local-python-cli-and-offline-tests)
- [7. Installing and Verifying Host Services](#7-installing-and-verifying-host-services)
- [8. Infrequent Host Tools](#8-infrequent-host-tools)

---

## 1. Callers, Execution Environments, and Payloads

### 1.1 Operation Categories

| Category | Entry Points | Role |
| --- | --- | --- |
| **Recurring CI & build** | `ci.yml`, `build-aws-release.yml`, `build-release.sh` | Ruby tests/lint and reproducible Ubuntu 24.04 x86-64 release packaging + clean-container verification |
| **Recurring staging lifecycle** | `run-staging.yml`, `manage-staging.yml`, `expire-staging.yml`, `verify-staging-access.yml`, `staging-host.sh`, `staging-host-key.py`, `staging-dns.sh`, `install-staging-proxy.sh`, `manage-staging.sh`, `expire-staging.sh`, `bootstrap-host.sh`, `install-release.sh`, `prepare-staging-db.sh`, `staging-mail.sh` | Provision, expose HTTPS, authorize local SSH, stop early, and expire disposable staging runs |
| **Recurring release deployment** | `deploy-aws-release.yml`, `deploy-release.sh`, `health-check.sh` | Promote a staging-verified immutable artifact to a rehearsal host or production |
| **Recurring host services** | `backup-db.sh`, `groceries-backup.{service,timer}`, `install-monitoring.sh`, `health-check.sh`, `groceries.service` | Scheduled PostgreSQL S3 backups, CloudWatch redacted log forwarding, local Puma/PG heartbeat |
| **Recovery (infrequent)** | `restore-db.sh`, `restore-rehearsal.md` | Transactional guarded PostgreSQL 17 restore (rehearsal default; `--production` opt-in) |
| **Host preparation (build-once / recovery)** | `prepare-production.sh`, `production-host.yml`, `staging-access.yml`, `backup-storage.yml`, `monitoring.yml`, `ses.yml`, `Caddyfile` | Initial Lightsail/IAM/S3/SES/monitoring stack setup and host provisioning |
| **Capacity trials (infrequent)** | `measure-host.sh`, `capacity.md` | Lightsail `nano_3_0` vs `micro_3_0` sizing benchmarks (`micro_3_0` selected) |
| **Historical cutover & retirement docs** | `check-email.md`, `legacy-routing.md`, `cutover.md`, `retirement.md` | SES verification, Heroku proxy compatibility, production data cutover, and Heroku retirement |

### 1.2 Baseline Shell Scripts and Helpers (17 Shell + 2 Support Files)

Line counts below are a frozen snapshot at baseline commit `2d80c07`.

| File | Lines | Runs On | Primary Caller(s) | Purpose |
| --- | ---: | --- | --- | --- |
| `ops/aws/build-release.sh` | 62 | Docker container (`ubuntu:24.04` `linux/amd64`) | `build-aws-release.yml` (`build` job) | Compile pinned Ruby, archive allowlisted tracked app files, install production gems, package `release.tar.gz` + `COMMIT` + `.sha256` |
| `ops/aws/staging-host.sh` | 193 | GitHub runner (or operator) | `run-staging.yml` (`provision`, `finalize`), `manage-staging.sh` (`stop`), `expire-staging.sh` | `create`: launch tagged Lightsail Ubuntu host, set firewall, enroll Ed25519 host key via S3; `delete`: tag/attachment-guarded deletion + poll |
| `ops/aws/staging-host-key.py` | 90 | GitHub runner (or operator) | `staging-host.sh create` (also referenced by `restore-rehearsal.md`) | Generate 600s S3 presigned PUT (`IfNoneMatch: *`) and write Lightsail `launch.sh` user-data that generates Ed25519 host key and uploads pubkey |
| `ops/aws/staging-host-requirements.txt` | 1 | GitHub runner | `run-staging.yml` (`provision`) | Pins `boto3==1.45.8` (single source of boto3 pin for runner code) |
| `ops/aws/staging-dns.sh` | 211 | GitHub runner (or operator) | Sourced by `install-staging-proxy.sh`; called by `install-staging-proxy.sh`, `run-staging.yml` (`finalize`), `manage-staging.sh` (`stop`) | `publish` (CREATE `api-staging` A record + `INSYNC`/`dig` poll), `verify` (HTTPS/HTTP 308/CORS/preflight), `remove` (guarded DELETE) |
| `ops/aws/install-staging-proxy.sh` | 141 | GitHub runner (SSHes into staging host) | `run-staging.yml` (`provision`) | Restore cached Caddy TLS state from S3, install/configure Caddy on host, publish DNS, start Caddy, verify HTTPS, save updated TLS state to S3 |
| `ops/aws/manage-staging.sh` | 203 | GitHub runner (or operator) | `manage-staging.yml` | `authorize RUN_ID IPV4` (replace port 22 with single `/32`); `stop RUN_ID` (remove owned DNS, confirm absent, delete host) |
| `ops/aws/expire-staging.sh` | 73 | GitHub runner (or operator) | `expire-staging.yml` | Discover expired `disposable-staging` instances, re-verify identity before deleting owned DNS A record, call `staging-host.sh delete` |
| `ops/aws/bootstrap-host.sh` | 81 | Remote Lightsail host (root) | `run-staging.yml` (`provision`), `prepare-production.sh` | Install PG 17 (PGDG) + Ruby runtime libs, bind PG to `localhost`, create `groceries` OS/PG user, initialize `/etc/groceries/runtime.env` |
| `ops/aws/install-release.sh` | 109 | Remote Lightsail host (root) | `run-staging.yml` (`provision`), `prepare-production.sh`, `measure-host.sh` | Reject legacy telemetry settings, verify SHA-256/`COMMIT`, unpack to `/opt/groceries/releases/<commit>`, switch `current`, install `groceries.service` + `telemetry.conf`, restart + HTTP HEAD readiness + rollback |
| `ops/aws/prepare-staging-db.sh` | 114 | Remote Lightsail host (root) | `run-staging.yml` (`provision`) | Verify Lightsail `get-instance` JSON on stdin matches local private IP & disposable tags, create `groceries_staging_<run_id>` DB, load `db/schema.rb` via `rails runner` |
| `ops/aws/staging-mail.sh` | 69 | Remote Lightsail host (root) | `run-staging.yml` (`provision`) | Install `python3-aiosmtpd`, configure `groceries-staging-mail.service` on `127.0.0.1:1025`, add `groceries.service.d/staging-mail.conf` drop-in |
| `ops/aws/deploy-release.sh` | 276 | Remote Lightsail host (root) | `deploy-aws-release.yml` (`deploy-rehearsal`, `deploy-production`) | Repeat-deploy activation: telemetry guard, unpack/verify release, PG 17 localhost + unapplied migration check, install `health-check` + `groceries.service` + `telemetry.conf`, switch `current`, check `health-check` + CORS, rollback on failure, write `/etc/groceries/release-identity.json` |
| `ops/aws/health-check.sh` | 16 | Remote Lightsail host (`groceries` user) | `groceries-heartbeat.service`, `deploy-release.sh`, `measure-host.sh` | Check `http://127.0.0.1:3300/lists` returns `401` and `psql` `SELECT 1` over `/var/run/postgresql`; print `heartbeat_ok` |
| `ops/aws/backup-db.sh` | 516 | Remote Lightsail host (`groceries` via systemd, or root) | `groceries-backup.service` (`scheduled`), operator (`quarterly`, `manual`, `check`), `prepare-production.sh` (`check`), `measure-host.sh` (`manual`), `restore-rehearsal.md` (`manual`) | `pg_dump --format=custom` + TOC check + embedded Python S3 upload (`AES256`, `If-None-Match: *`, SHA-256 readback, `.verified.json` manifest, 4-quarter rotation, 95-day freshness check) |
| `ops/aws/restore-db.sh` | 130 | Remote Lightsail host (`groceries` user) | Operator (`restore-rehearsal.md`, `cutover.md`, `retirement.md`) | Verify SHA-256 on private copy, filter `pg_stat_statements` extension/comment from TOC, run single-transaction guarded restore (mode-specific cluster/listen/connlimit/empty-DB/advisory-lock checks) |
| `ops/aws/install-monitoring.sh` | 253 | Remote Lightsail host (root) | `prepare-production.sh`, operator (staging monitoring trial) | Install `python3-boto3`, write `/etc/groceries/monitoring.credentials`, install `health-check` + embedded `send-monitoring.py` + 4 systemd units/timers |
| `ops/aws/prepare-production.sh` | 782 | Operator machine (SSHes into production host) | Operator (initial production setup; pre-cutover) | Verify staging artifact, CloudFormation stacks, Lightsail host/IP/firewall/DNS, staging IAM isolation; upload secrets/release/scripts over pinned SSH; bootstrap, install release, maintenance Caddy, monitoring, backups; verify local & public HTTPS/CORS/ports/CloudWatch heartbeat |
| `ops/aws/measure-host.sh` | 928 | Operator machine (SSHes into staging host) | Operator (sizing trial; `capacity.md`) | Verify retained staging host & connection artifact; upload inline `sampler.py`; run `idle`, `workload` (synthetic API + optional `groceries_features` RSpec), and `maintenance` (monitoring, backup, release install, restart, local DB upgrade rehearsal) |

### 1.3 Sourced Scripts, Copied Siblings, Generated Files, and Installed Paths

#### Sourced Scripts
- `ops/aws/install-staging-proxy.sh` sources `ops/aws/staging-dns.sh` for `fail`, `aws_json`, and `read_staging_instance`, and also invokes `"$script_dir/staging-dns.sh" publish|verify` as a subprocess.

#### Sibling and Payload Transfers

| Caller | Files Transferred / Expected Siblings | Remote Staging Location |
| --- | --- | --- |
| `run-staging.yml` (`provision`) | Release: `release.tar.gz`, `COMMIT`, `release.tar.gz.sha256`; Repo: `bootstrap-host.sh`, `install-release.sh`, `prepare-staging-db.sh`, `staging-mail.sh`, `groceries.service` | `/tmp/groceries-bootstrap.XXXXXXXX` (not deleted on host; disposable VM) |
| `install-staging-proxy.sh` | Repo: `Caddyfile`; Optional S3 download: `restore.tar.gz` (`api-staging/caddy-data.tar.gz`) | `/run/groceries-staging-caddy.XXXXXXXX` (removed on `EXIT`) |
| `deploy-aws-release.yml` (`deploy-rehearsal` & `deploy-production`) | Release: `release.tar.gz`, `COMMIT`, `release.tar.gz.sha256`; Repo: `deploy-release.sh`, `groceries.service`, `health-check.sh` | `/run/groceries-deploy.XXXXXXXX` (removed on `EXIT`) |
| `prepare-production.sh` | Release: `release.tar.gz`, `COMMIT`, `release.tar.gz.sha256`; Generated/local: `runtime.env`, `release-identity.json`, `monitoring.credentials`, `backup.credentials`, `backup.env`, `Caddyfile` (maintenance 503); Repo: `bootstrap-host.sh`, `install-release.sh`, `groceries.service`, `install-monitoring.sh`, `health-check.sh`, `backup-db.sh`, `groceries-backup.service`, `groceries-backup.timer` | `/run/groceries-prepare.XXXXXXXX` (removed on `EXIT`) |
| `measure-host.sh` | Generated inline: `sampler.py`, `seed_users.rb`; Maintenance phase: release artifact + `install-release.sh`, `groceries.service`; streams `health-check.sh` via stdin if monitoring absent | `/run/groceries-sizing.XXXXXXXX` (removed on `EXIT`) |
| `install-release.sh` (sibling requirement) | Expects `groceries.service` in same directory (`$unit_dir`) | — |
| `deploy-release.sh` (sibling requirement) | Expects `groceries.service` and `health-check.sh` in same directory (`$unit_dir`) | — |
| `install-monitoring.sh` (sibling requirement) | Expects `health-check.sh` in same directory (`$script_dir`) | — |
| `staging-host.sh` (sibling requirement) | Expects `staging-host-key.py` in same directory (`$script_dir`) | — |
| `manage-staging.sh` (sibling requirement) | Expects `staging-dns.sh` and `staging-host.sh` in same directory (`$script_dir`) | — |
| `expire-staging.sh` (sibling requirement) | Expects `staging-host.sh` in same directory (`$script_dir`) | — |

#### Generated Files and Host Systemd / Filesystem Paths

| Path on Host (or Runner) | Owner / Mode | Writer | Purpose |
| --- | --- | --- | --- |
| `/etc/ssh/ssh_host_ed25519_key{,.pub}` & `/etc/ssh/sshd_config.d/00-groceries-staging-host-key.conf` | `root` | `launch.sh` (generated by `staging-host-key.py`) | Disposable host Ed25519 key enrollment at first boot |
| `/etc/apt/sources.list.d/groceries-pgdg.sources` & `/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc` | `root:root` `0644` | `bootstrap-host.sh` | PGDG Noble repository for PostgreSQL 17 |
| `/etc/groceries/` | `root:root` `0700` | `bootstrap-host.sh`, `prepare-production.sh`, `deploy-release.sh` | Private host configuration directory |
| `/etc/groceries/runtime.env` | `root:root` `0600` | `bootstrap-host.sh` (staging) / `prepare-production.sh` (production) | `DATABASE_URL`, `SECRET_KEY_BASE`, and (production) `CLIENT_URL`, `SMTP_*` |
| `/etc/groceries/release-identity.json` | `root:root` `0644` | `deploy-release.sh`, `prepare-production.sh` | Active release provenance (run ID, artifact ID, commit, SHA-256, prior commit, timestamp) |
| `/etc/groceries/backup.env` & `/etc/groceries/backup.credentials` | `root:root` `0600` | `prepare-production.sh` / operator | `BACKUP_ENVIRONMENT`, `BACKUP_BUCKET`, and S3 IAM `[default]` profile |
| `/etc/groceries/monitoring.credentials` | `root:root` `0600` | `install-monitoring.sh` | CloudWatch Logs `SenderUser` `[default]` IAM profile |
| `/opt/groceries/releases/<commit>` | `root:root` `0755` | `install-release.sh`, `deploy-release.sh` | Unpacked release (`app/`, `ruby/`, `COMMIT`, `SHA256`) |
| `/opt/groceries/current` & `/opt/groceries/previous` | symlinks (`releases/<commit>`) | `install-release.sh`, `deploy-release.sh` | Atomic active and rollback release pointers |
| `/usr/local/libexec/groceries/health-check` | `root:root` `0755` | `install-monitoring.sh`, `deploy-release.sh` | Puma 401 + PG `SELECT 1` probe (`heartbeat_ok`) |
| `/usr/local/libexec/groceries/send-monitoring.py` | `root:root` `0644` | `install-monitoring.sh` | Redacted journal-to-CloudWatch forwarder (`python3 -I`) |
| `/usr/local/libexec/groceries/backup-db` | `root:root` `0755` | `prepare-production.sh` / operator | Installed `backup-db.sh` |
| `/usr/local/bin/restore-db` | `root:groceries` `0750` | Operator (`restore-rehearsal.md`, `cutover.md`) | Installed `restore-db.sh` |
| `/etc/caddy/Caddyfile` & `/var/lib/caddy/.local/share/caddy` | `root:root` `0644` / `caddy:caddy` `0700` | `install-staging-proxy.sh`, `prepare-production.sh`, cutover | HTTPS reverse proxy config and ACME account/certificate state |
| `/etc/systemd/system/groceries.service` | `root:root` `0644` | `install-release.sh`, `deploy-release.sh` | Puma API unit (`127.0.0.1:3300`, `groceries` user, `WEB_CONCURRENCY=1`, `RAILS_MAX_THREADS=5`) |
| `/etc/systemd/system/groceries.service.d/telemetry.conf` | `root:root` `0644` | `install-release.sh`, `deploy-release.sh` | Sets `NEW_RELIC_AGENT_ENABLED=false`; unsets `SENTRY_DSN`, `NEW_RELIC_LICENSE_KEY`, `NRCONFIG`, `PAPERTRAIL_API_TOKEN` |
| `/etc/systemd/system/groceries.service.d/staging-mail.conf` | `root:root` `0644` | `staging-mail.sh` | Orders after `groceries-staging-mail.service`; sets `STAGING_SMTP_ADDRESS=127.0.0.1 STAGING_SMTP_PORT=1025` |
| `/etc/systemd/system/groceries-staging-mail.service` | `root:root` `0644` | `staging-mail.sh` | Local `aiosmtpd` mailbox sink on `127.0.0.1:1025`, `DynamicUser=yes`, `IPAddressDeny=any`, `IPAddressAllow=localhost`, state `/var/lib/groceries-staging-mail/maildir` |
| `/etc/systemd/system/groceries-backup.{service,timer}` | `root:root` `0644` | `prepare-production.sh` / operator | Daily 03:00 UTC timer (`Persistent=true`); runs `backup-db scheduled` as `groceries` with `LoadCredential=aws:/etc/groceries/backup.credentials`, `StateDirectory=groceries-backup` |
| `/etc/systemd/system/groceries-monitoring.{service,timer}` | `root:root` `0644` | `install-monitoring.sh` | 30s timer (`OnBootSec=20s`, `OnUnitInactiveSec=30s`); `DynamicUser=yes`, `SupplementaryGroups=systemd-journal`, `LoadCredential=aws:/etc/groceries/monitoring.credentials`, `StateDirectory=groceries-monitoring` |
| `/etc/systemd/system/groceries-heartbeat.{service,timer}` | `root:root` `0644` | `install-monitoring.sh` | ~60s timer (`OnBootSec=15s`, `OnUnitInactiveSec=55s`); runs `health-check` as `groceries` with `EnvironmentFile=/etc/groceries/runtime.env` |
| `/run/lock/groceries-bootstrap.lock`, `groceries-install-release.lock`, `groceries-monitoring.lock`, `groceries-local-features.lock` | root / lock files | `bootstrap-host.sh`, `install-release.sh`, `deploy-release.sh`, `prepare-staging-db.sh`, `staging-mail.sh`, `install-monitoring.sh`, `aws_staging.rb` | Host-side advisory `flock` locks (`groceries-backup` locks `$STATE_DIRECTORY/lock`, default `/var/lib/groceries-backup/lock`) |

### 1.4 Release Build: Two Checkouts, Archive Allowlist, and Clean-Runner Verification

`build-aws-release.yml` enforces a strict separation between build tooling, service source, and runtime verification:

1. **Two checkouts in `build` (`ubuntu-26.04`)**:
   - **`tooling` checkout**: `actions/checkout` at the workflow ref (default, no `ref:`), `sparse-checkout: ops/aws/build-release.sh`, `sparse-checkout-cone-mode: false`, `persist-credentials: false`. Mounted read-only at `/build-release.sh:ro`.
   - **`service` checkout**: `actions/checkout` at `inputs.ref || github.sha`, `path: service`, `persist-credentials: false`. Mounted read-only at `/source:ro`.
   - Runner reads `git rev-parse HEAD`, `.ruby-version` (stripping optional `ruby-` prefix), and `BUNDLED WITH` from `Gemfile.lock` (both validated against `^[0-9]+\.[0-9]+\.[0-9]+$`) without executing service code on the runner.
2. **Container build (`ubuntu:24.04`, `--platform linux/amd64`)**:
   - Only `$RUNNER_TEMP/release:/output` is writable. Compiles Ruby from `cache.ruby-lang.org` with `--enable-load-relative --disable-install-doc`, installs pinned Bundler (`--env-shebang --force`), runs `bundle config set --local without "development test"` and `BUNDLE_FROZEN=true bundle install`, rewrites absolute build-path shebangs in `ruby/bin/*` to `#!/usr/bin/env ruby`.
   - **Archive allowlist** (`git archive "$commit" -- ...`):
     `.ruby-version`, `Gemfile`, `Gemfile.lock`, `Procfile`, `Rakefile`, `app`, **`bin`**, `config.ru`, `db`, `public`, `config/application.rb`, `config/boot.rb`, `config/client.yml`, `config/database.yml`, `config/environment.rb`, `config/environments/production.rb`, `config/initializers`, `config/locales`, `config/newrelic.yml`, `config/puma.rb`, `config/routes.rb`.
   - Because `bin` is in the allowlist (for `bin/rails`, `bin/bundle`, `bin/rake`, etc.), spec 02 must exclude `bin/aws` during archive extraction without requiring `bin/aws` to exist in older selected commits.
   - Packages deterministic ownership (`--owner=0 --group=0 --numeric-owner`) into `release.tar.gz`, writes `COMMIT`, and computes `release.tar.gz.sha256` (`<64-hex>  release.tar.gz`).
   - Uploads artifact `groceries-service-<commit>-<run_attempt>` with `compression-level: 0`.
3. **Separate clean-runner `verify` job (`ubuntu-26.04`, `needs: build`)**:
   - Downloads by immutable `artifact-ids: ${{ needs.build.outputs.artifact_id }}` (never by name).
   - Runs a fresh `ubuntu:24.04` `linux/amd64` container with `/artifact:ro` and installs **only** the minimal runtime packages (`ca-certificates`, `libcrypt1`, `libffi8`, `libgmp10`, `libpq5`, `libreadline8t64`, `libssl3t64`, `libyaml-0-2`, `zlib1g` — matching `bootstrap-host.sh`).
   - Verifies `sha256sum --check --strict release.tar.gz.sha256`, checks `RELEASE_SHA256` against `release.tar.gz`, checks outer and inner `COMMIT`, runs `bundle check`, executes the `Procfile` `web:` command with `--version`, loads native gems (`openssl`, `psych`, `pg`, `nokogiri`, `bcrypt`, `bootsnap`), and verifies `ldd` finds zero `not found` shared libraries across all `*.so` under `ruby/`.

---

## 2. Public Interfaces and Consumer Contracts

### 2.1 GitHub Actions Workflow Matrix

Action SHA pins used across AWS workflows (all preserved):
- `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1` (`v7.0.1`)
- `aws-actions/configure-aws-credentials@789683517d297d8e6dae7a179e3ab5483a61a739` (`v6.3.3`)
- `actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9` (`v7.0.2`)
- `actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333` (`v8.0.2`)

| Workflow File & Name | Triggers | Permissions | Trusted Ref / Branch Guard | Jobs, Environment & OIDC Role (Duration / Session) | Inputs (Defaults) | Outputs | Concurrency & Timeouts | Retry Behavior |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `.github/workflows/ci.yml` (`Ruby`) | `push`, `pull_request` on `master` | Default repo permissions (no `id-token`) | Checkout trigger ref (`actions/checkout@v7`) | `test` (`ubuntu-latest`, `postgres:19` service); no env/OIDC | None | None | No concurrency group; default timeout | Standard PR/push rerun |
| `.github/workflows/build-aws-release.yml` (`Build AWS release`) | `pull_request` (paths: workflow + `ops/aws/build-release.sh`), `workflow_dispatch`, `workflow_call` | `contents: read` | `tooling`: workflow ref (sparse); `service`: `inputs.ref \|\| github.sha`; `verify`: no checkout | `build` (`ubuntu-26.04`) → `verify` (`ubuntu-26.04`); no env/OIDC | `ref` (string, optional; defaults to `github.sha`) | `artifact_id`, `commit`, `sha256` | No concurrency group; default timeout | `curl --retry 3`, `bundle install --retry 3`; rerun increments `run_attempt` in artifact name |
| `.github/workflows/run-staging.yml` (`Run AWS staging`) | `workflow_dispatch` | `contents: read`, `id-token: write` | Both `provision` and `finalize` check out `default_branch` (`persist-credentials: false`); `build` uses `inputs.ref \|\| github.sha` | `build` (reusable) → `provision` (`staging`, `groceries-staging-deploy`, 3600s, `staging-run-<run_id>`) → `finalize` (`if: always()`, `staging`, `groceries-staging-deploy` only when `SHOULD_TEARDOWN == 'true'`, 900s, `staging-finalize-<run_id>`) | `ref` (string), `interactive` (bool, default `true`), `local_ssh_ipv4` (string), `bundle` (`micro_3_0` \| `nano_3_0`, default `micro_3_0`) | `provision` outputs: `run_id`, `expiry`, `staging_ipv4`, `ssh_host_key`, `host_ready`, `create_attempted`, `provision_error`, `local_ssh_configured` | `groceries-aws-staging` (`cancel-in-progress: false`); `provision` 90m, `finalize` 20m | Rerun creates new `<run_id>-<attempt>`; occupied DNS blocks blind rerun; `finalize` cleans failed runs; `expire-staging.yml` is backstop |
| `.github/workflows/manage-staging.yml` (`Manage AWS staging`) | `workflow_dispatch` | `actions: read`, `contents: read`, `id-token: write` | `if: github.ref == refs/heads/<default_branch>`; checks out `github.sha` | `manage` (`staging`, `groceries-staging-deploy`, 900s, `staging-manage-<run>-<attempt>`) | `action` (`authorize` \| `stop`, required), `run_id` (string, required), `operator_ipv4` (string, required for `authorize`, forbidden for `stop`) | Step summary only (`Target run`, `Action`, `Outcome`; never logs IP) | `groceries-aws-staging` (`cancel-in-progress: false`); 20m | Idempotent: `authorize` is no-op if already matching; `stop` succeeds if host already absent and permits retry after DNS removal |
| `.github/workflows/expire-staging.yml` (`Expire AWS staging runs`) | `schedule` (`cron: "19 * * * *"`), `workflow_dispatch` | `contents: read`, `id-token: write` | Checks out trigger ref (no `if:` branch guard at baseline; scheduled runs use default branch) | `expire` (`staging-cleanup`, `groceries-staging-cleanup`, 900s, `staging-expiry-<run>-<attempt>`) | None | None | `expire-aws-staging` (`cancel-in-progress: false`, independent of deploy group); 15m | Continues past individual candidate failures, exits `1`, next hourly pass retries |
| `.github/workflows/verify-staging-access.yml` (`Verify AWS staging access`) | `workflow_dispatch` | Workflow `{}`; job `id-token: write` | `if: github.ref == refs/heads/<default_branch>`; no checkout | Matrix `verify-role` (`fail-fast: false`): `staging` (`groceries-staging-deploy`) and `staging-cleanup` (`groceries-staging-cleanup`), 900s, `staging-access-<run>-<attempt>` | None | Step summary (`OIDC role assumption passed.`) | None; 5m | Manual re-dispatch |
| `.github/workflows/deploy-aws-release.yml` (`Deploy AWS release`) | `workflow_dispatch` | `actions: read`, `contents: read`, `id-token: write` | `select-release`: `if: github.ref == refs/heads/<default_branch>` (no checkout); deploy jobs check out `github.sha` | `select-release` (no env/OIDC) → `deploy-rehearsal` (`staging`, `groceries-staging-deploy`, 1800s, `staging-rehearsal-deploy-<run>-<attempt>`) OR `deploy-production` (`production` protected approval env, `groceries-production-deploy`, 1800s, `production-deploy-<run>-<attempt>`) | `target` (`disposable-rehearsal` \| `production`, default `disposable-rehearsal`), `staging_run_id` (required), `confirm_local_e2e_passed` (bool, default `false`, required), `rehearsal_run_id` (rehearsal only), `rehearsal_force_failure` (bool, default `false`, rehearsal only) | `select-release`: `staging_run_id`, `run_number`, `run_attempt`, `service_commit`, `release_artifact_id`, `release_sha256`; deploy steps: `prior_commit`, `running_commit`, `deploy_ok` | `deploy-rehearsal`: `groceries-aws-staging`; `deploy-production`: `groceries-aws-production-deploy` (both `cancel-in-progress: false`); `select` 10m, deploy 25m | Re-dispatch after investigating failure; host-side rollback preserves prior release without DB changes |

*Note: `<default_branch>` in workflow expressions refers to `github.event.repository.default_branch` (currently `master` for this repository).*

Required GitHub environment variables (validated before OIDC in every AWS workflow):
- `staging`: `AWS_STAGING_ROLE_ARN` (`arn:aws:iam::<12-digits>:role/groceries-staging-deploy`), `AWS_STAGING_HOSTED_ZONE_ID` (`^Z[A-Z0-9]+$`), plus for `run-staging.yml`: `AWS_STAGING_HOST_KEY_BUCKET`, `AWS_STAGING_TLS_BUCKET` (`^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$`).
- `staging-cleanup`: `AWS_STAGING_ROLE_ARN` (`arn:aws:iam::<12-digits>:role/groceries-staging-cleanup`), `AWS_STAGING_HOSTED_ZONE_ID`.
- `production`: `AWS_PRODUCTION_ROLE_ARN` (`arn:aws:iam::<12-digits>:role/groceries-production-deploy`), `AWS_PRODUCTION_INSTANCE_NAME` (`^groceries-production(-[a-z0-9-]+)?$`), `AWS_PRODUCTION_STATIC_IP` (routable public IPv4), `AWS_PRODUCTION_SSH_HOST_KEY` (`^ssh-ed25519 [A-Za-z0-9+/]+={0,2}$`).

### 2.2 Identifiers, Pins, Artifacts, and Promotion Evidence

- **Run ID formats**:
  - **GitHub run-attempt ID** (`run-staging.yml` produces `${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}`; required by `manage-staging.yml`, `manage-staging.sh`, `deploy-aws-release.yml`, `deploy-release.sh`, `prepare-production.sh`, `measure-host.sh`, `aws_staging.rb`): `^[1-9][0-9]{0,29}-[1-9][0-9]{0,8}$`, max length 40.
  - **General staging run ID** (`staging-host.sh`, `staging-dns.sh`, `expire-staging.sh`, `prepare-staging-db.sh`): `^[a-z0-9][a-z0-9-]{0,39}$` (1–40 chars).
  - **Lightsail instance name**: `groceries-staging-<run_id>`.
  - **Staging PostgreSQL database name**: `groceries_staging_<run_id with '-' replaced by '_'>`.
  - **Expiry (`groceries-expires-at`)**: Canonical UTC ISO-8601 `YYYY-MM-DDTHH:MM:SSZ` (`+24h` if `interactive=true`, `+3h` if `interactive=false`).
- **Staging SSH public pin**:
  - Enrolled via write-once S3 object `ssh-host-keys/<run_id>/<32-hex>` in `StagingHostKeyBucket` (presigned PUT valid 600s, bucket policy enforces `s3:if-none-match = "*"`, `s3:signatureAge <= 600000`, HTTPS only, 1-day lifecycle expiration; runner checks `0 < Size <= 512`).
  - Written to `known_hosts` as `<ipv4> ssh-ed25519 <base64-pubkey>\n`.
  - Strict consumer pattern (`aws_staging.rb`, `measure-host.sh`): `^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}$`.
  - Workflow/script pattern (`run-staging.yml`, `staging-host.sh`, `deploy-aws-release.yml`): `^ssh-ed25519 [A-Za-z0-9+/]+={0,2}$` (`staging-host.sh` also validates via `ssh-keygen -lf`).
- **Connection artifact**: `staging-connection-<run_id>` (uploaded by `run-staging.yml` `finalize` **only** when `RETAIN_HOST == 'true'` and `github.ref == refs/heads/<default_branch>`).
  - Contains exactly one file: `staging-connection.json` (must stay **under 4096 bytes** because `aws_staging.rb` calls `File.read(..., 4096)`).
  - Exact 9 fields (all JSON strings at baseline):
    `run_id`, `ipv4`, `expiry`, `ssh_host_key`, `api_url` (`https://api-staging.groceries-app.com`), `frontend_url` (`https://staging.groceries-app.com`), `service_commit` (40 lowercase hex), `release_artifact_id` (digits `^[1-9][0-9]*$`, emitted as string by `jq --arg` and parsed with `tostring`), `release_sha256` (64 lowercase hex).
  - Contains no secrets, signed URLs, private keys, or test credentials.
- **Release artifact**: `groceries-service-<commit>-<run_attempt>` (`compression-level: 0`).
  - Contains strictly 3 regular top-level files (no subdirectories or traversal):
    - `COMMIT`: `<40-hex>\n`
    - `release.tar.gz`: deterministic root-owned tarball containing `./COMMIT`, `./ruby/...`, `./app/...`
    - `release.tar.gz.sha256`: `<64-hex>  release.tar.gz\n` (two spaces, GNU `sha256sum` format)
- **Promotion evidence**:
  - `deploy-aws-release.yml` `select-release` verifies `confirm_local_e2e_passed == true`, default-branch successful `run-staging.yml` `workflow_dispatch` attempt, unexpired `staging-connection-<staging_run_id>`, and matching unexpired `groceries-service-<commit>-<run_attempt>` by `release_artifact_id` and `workflow_run.id`.
  - Protected `production` environment requires operator approval after reviewing `select-release`'s summary (`service_commit`, `release_artifact_id`, `release_sha256`) against local E2E output.
  - On host activation, `deploy-release.sh` writes `/etc/groceries/release-identity.json` (`staging_run_id`, `staging_run_number`, `staging_run_attempt`, `release_artifact_id`, `service_commit`, `release_sha256`, `previous_commit`, `deployed_at_utc`) and each installed release keeps `/opt/groceries/releases/<commit>/{COMMIT,SHA256}`.

### 2.3 Consumer Traces

#### Local Feature Tests (`groceries_features/spec/support/aws_staging.rb` — Read-Only Consumer)
1. Resolves `api-staging.groceries-app.com.` via `dig` (`A` and `AAAA`); requires exactly 1 public IPv4.
2. Calls `aws lightsail get-instances` (`us-east-1`), matches exactly 1 `running` instance with `publicIpAddress == ip`, `isStaticIp == false`, `name == groceries-staging-<run_id>`, system disks only, tags `groceries-environment=disposable-staging`, `groceries-run-id=<run_id>`, single future UTC `groceries-expires-at`, and no port rule covering `5432`.
3. Verifies GitHub attempt `repos/cbrenner04/groceries-service/actions/runs/<run>/attempts/<attempt>` matches `actions/workflows/run-staging.yml` (`default_branch`, `workflow_dispatch`, `completed`/`success`, `head_repository.full_name == cbrenner04/groceries-service`).
4. Lists `actions/runs/<run>/artifacts?per_page=100`, requires exactly 1 unexpired `staging-connection-<run_id>`, downloads it, reads `staging-connection.json` (4096-byte cap), and validates all 9 fields including strict Ed25519 pin.
5. Discovers operator public IPv4 via `https://checkip.amazonaws.com`. Checks if port 22 is already strictly `tcp 22..22 [<operator_ip>/32]` (no IPv6/aliases).
6. If unauthorized and `AWS_STAGING_AUTO_AUTHORIZE` is `1|true|yes`: dispatches `POST repos/cbrenner04/groceries-service/actions/workflows/manage-staging.yml/dispatches` (`X-GitHub-Api-Version: 2026-03-10`) with `{ref: <default_branch>, inputs: {action: "authorize", run_id: <run_id>, operator_ipv4: <ip>}}`, watches the returned `workflow_run_id` via `gh run watch --exit-status`, and re-confirms DNS, host identity, and port 22 rule.
7. Fetches `lightsail get-instance-access-details --protocol ssh`, writes private `0600` `known_hosts`, `key`, `key-cert.pub` in a `0700` tmpdir, opens pinned SSH tunnel `-L 127.0.0.1:<ephemeral>:127.0.0.1:5432` holding `/run/lock/groceries-local-features.lock`, verifies PG `listen_addresses == localhost` and DB owner `groceries`, sets ephemeral session password, verifies Sequel connection over `127.0.0.1`, prints run/commit/SHA-256, shares private `session.json` across parallel workers via `GROCERIES_AWS_STAGING_SESSION`, and tears down tunnel + tmpdir on exit.

#### Promotion After Host Teardown (`deploy-aws-release.yml`)
1. `select-release` accepts `staging_run_id` (`<run>-<attempt>`), `confirm_local_e2e_passed=true`, and `target`.
2. Queries GitHub API only (no AWS role assumed, no Lightsail lookup for the source staging run):
   - `GET actions/runs/<run>/attempts/<attempt>` → must be `completed`/`success` `workflow_dispatch` on `default_branch` for `.github/workflows/run-staging.yml`.
   - `GET actions/runs/<run>/artifacts?per_page=100` (paginated) → exactly 1 unexpired `staging-connection-<staging_run_id>` containing only `staging-connection.json`.
   - Extracts `service_commit`, `release_artifact_id`, `release_sha256`.
   - `GET actions/artifacts/<release_artifact_id>` → must be unexpired, `workflow_run.id == <run>`, and `name == groceries-service-<service_commit>-<attempt>`.
3. Because only GitHub Actions run metadata and unexpired artifacts are consulted, stopping or expiring the source staging host before promotion does not block promotion.
4. Both `deploy-rehearsal` and `deploy-production` independently re-verify `actions/artifacts/<release_artifact_id>`, download its ZIP by ID, enforce exact 3-file contents without path traversal, and verify `COMMIT`, `release.tar.gz.sha256`, and streamed SHA-256 of `release.tar.gz` before touching the target host.

### 2.4 Backup, Restore, and Monitoring Host Contracts

| Subsystem | Installed Command(s) | Credentials & Env Files | Locks & State | Schedule / Triggers | External Resources & Constraints |
| --- | --- | --- | --- | --- | --- |
| **Backup** | `/usr/local/libexec/groceries/backup-db` (`0755`, from `backup-db.sh`); `groceries-backup.{service,timer}` (`0644`) | Systemd: `LoadCredential=aws:/etc/groceries/backup.credentials`, `EnvironmentFile=/etc/groceries/runtime.env` + `/etc/groceries/backup.env` (`SECRET_KEY_BASE` unset before Python). Root CLI: reads `0:600` files directly | `flock -x` on `$STATE_DIRECTORY/lock` (`/var/lib/groceries-backup/lock`, `0600`); temp dumps in `$STATE_DIRECTORY/work.XXXXXX` or `/var/tmp/groceries-backup.XXXXXX` (`0700`) | Daily `03:00:00 UTC` (`Persistent=true`, `AccuracySec=5m`, `TimeoutStartSec=900`); `scheduled` dumps only on Jan/Apr/Jul/Oct 1 if current quarter absent (internal Python exit code `20`), otherwise runs freshness check | Separate versioned `AES256` S3 buckets (`ProductionBackupBucket` / `StagingBackupBucket` in `backup-storage.yml`). Write-once `If-None-Match: *`; SHA-256 + `AES256` readback before writing `.verified.json`; retains 4 verified quarterly copies (`quarterly/`), rotates oldest only after new copy verified; never deletes `manual/`; freshness fails if missing current quarter, age `> 95d`, or future skew `> 5m`. `staging` requires `groceries_staging_*` DB; `production` forbids `groceries_staging_*` and `--timestamp` |
| **Restore** | `/usr/local/bin/restore-db` (`root:groceries` `0750`, from `restore-db.sh`) | Run as `groceries` user over local Unix socket `/var/run/postgresql:5432` (peer auth, `--no-password`); no AWS credentials | PostgreSQL transaction advisory lock `pg_try_advisory_xact_lock(901703)` + single transaction | Manual operator invocation only (`restore-db [--production] DATABASE ARCHIVE SHA256`) | Default mode: `groceries_staging_rehearsal_*`, `cluster_name = groceries_restore_rehearsal`, `listen_addresses = ''`. `--production`: `groceries`, `listen_addresses = localhost`, `datconnlimit = 1`, `groceries.service` + `groceries-backup.{timer,service}` all `inactive`. Both modes: PG 17, Unix socket (`inet_server_addr() IS NULL`), `PUBLIC` has no `CONNECT`, zero other sessions, only `plpgsql` + `pg_stat_statements` (in `public`), empty `public` schema, no large objects/FDW/event triggers/publications, SHA-256 verified on private copy, `pg_stat_statements` filtered from TOC. Redacts `psql` diagnostics |
| **Monitoring** | `/usr/local/libexec/groceries/health-check` (`0755`), `/usr/local/libexec/groceries/send-monitoring.py` (`0644`); `groceries-monitoring.{service,timer}`, `groceries-heartbeat.{service,timer}` (`0644`) | Heartbeat: `User=groceries`, `EnvironmentFile=/etc/groceries/runtime.env`. Sender: `DynamicUser=yes`, `SupplementaryGroups=systemd-journal`, `LoadCredential=aws:/etc/groceries/monitoring.credentials` | Install lock: `/run/lock/groceries-monitoring.lock`. Sender cursor: `/var/lib/groceries-monitoring/cursor` (atomic `.pending` replace) | Heartbeat: `OnBootSec=15s`, `OnUnitInactiveSec=55s`, `TimeoutStartSec=12`. Sender: `OnBootSec=20s`, `OnUnitInactiveSec=30s`, `TimeoutStartSec=25` | `SenderUser` scoped solely to `logs:PutLogEvents` on `/groceries/monitoring/<stack>` stream `host`. Reads max 1,000 journal entries (`--after-cursor`, fallback `--since=-15 minutes`), emits only structured redacted JSON events: `heartbeat`, `backup_failure` (systemd `MESSAGE_ID=d9b373ed55a64feb8242e02dbe79a49c`), `server_error` (`status`), `rails_exception`, `mail_failure` (deduped per request), `backtrace` (max 5 verified `app/` or `lib/` frames). Never ships raw messages or secrets. Alarms in `monitoring.yml`: `host-status` (Lightsail), `missing-heartbeat`, `application-errors`, `mail-failure`, `backup-failure`, optional `ses-delivery-failure` |

---

## 3. Failure Matrix and Cleanup Policies

### 3.1 Absent Resources vs API Failure & Cleanup Policy Comparison

All guarded AWS operations distinguish **confirmed absence** (Lightsail `NotFoundException`; Route 53 zero matching records) from **indeterminate/API failure** (IAM denial, throttling, timeout, malformed JSON). An API error must never be treated as absence or clean teardown.

| Cleanup Caller | Absent Host (`NotFoundException`) | DNS Points to This Run's IP | DNS Already Absent (`__absent__`) | DNS Points to Another IP (Successor) | Unknown Host IP + Present DNS | Ambiguous DNS / API Error |
| --- | --- | --- | --- | --- | --- | --- |
| **Manual `stop`** (`manage-staging.sh`) | Succeeds (`exit 0`, already absent; does not touch DNS) | Removes owned A record via `staging-dns.sh remove`, re-reads DNS, requires `__absent__`, then deletes host | Proceeds to `confirm_instance` + `staging-host.sh delete` (supports retry after DNS removal) | **Refuses** to delete host (`exit 1`: DNS still points to a host) | Fails before DNS check (requires live public IP on host) | Fails closed (`exit 1`; no mutation) |
| **Automatic `finalize`** (`run-staging.yml`) | Notes no host remains; checks DNS; if DNS absent, `staging-host.sh delete` exits `0` | Removes owned A record via `staging-dns.sh remove`, confirms DNS no longer points to this IP (`__absent__` or successor IP), then calls `staging-host.sh delete` | Leaves DNS untouched; calls `staging-host.sh delete` | **Leaves successor DNS in place**; deletes only the verified old host via `staging-host.sh delete` | **Fails teardown** (`exit 1`: refuses to delete host or guess DNS ownership) | Fails teardown (`teardown_ok=false`, summary exits `1`; expiry backstop retries) |
| **Scheduled `expire`** (`expire-staging.sh`) | `staging-host.sh delete` treats `NotFoundException` as `0` | Re-fetches instance and confirms exact `arn`, `name`, `publicIpAddress`, sorted `tags`, `isStaticIp == false`, system disks only; deletes exact A record; calls `staging-host.sh delete` | Skips DNS delete; calls `staging-host.sh delete` | **Leaves successor DNS in place**; deletes only the verified expired host | Skips DNS delete if candidate has no IP; attempts `staging-host.sh delete` | Logs failure, sets `status=1`, continues remaining candidates; next hourly pass retries |

### 3.2 SSH Firewall & Target Verification Comparison

| Policy Dimension | `manage-staging.sh authorize` | `deploy-aws-release.yml` (`deploy-rehearsal`) | `deploy-aws-release.yml` (`deploy-production`) |
| --- | --- | --- | --- |
| **Port 22 mutation** | **Replace** port 22 CIDRs with `["<operator_ipv4>/32"]` (drops prior runner/operator IP); no-op if already identical | **Append** `<runner_ip>/32` to existing port 22 CIDRs (`unique \| sort`); restore `original_ports` in `EXIT` trap | **Append** `<runner_ip>/32` to existing port 22 CIDRs (`unique \| sort`); restore `original_ports` in `EXIT` trap |
| **Allowed initial port layout** | TCP `fromPort == toPort`; ports `[80, 443]` or `[22, 80, 443]`; 80/443 contain `0.0.0.0/0` | TCP `fromPort == toPort`; no IPv6/aliases; ports `[80, 443]` or `[22, 80, 443]`; 80/443 strictly `["0.0.0.0/0"]` | TCP `fromPort == toPort`; no IPv6/aliases; ports strictly `[22, 80, 443]`; port 22 has `>= 1` `/32` CIDR (not `0.0.0.0/0`); 80/443 strictly `["0.0.0.0/0"]` |
| **Target host checks** | `groceries-staging-<run_id>`, `running`, `isStaticIp == false`, system disks only, `disposable-staging`, matching `run-id`, future UTC expiry, DNS matches IP, successful default-branch `run-staging.yml` attempt | Same disposable host/tag/disk/future-expiry checks + live `staging-connection-<rehearsal_run_id>` pin & IP match + successful default-branch `run-staging.yml` attempt (no DNS check) | Configured `groceries-production*` name, `running`, `ubuntu_24_04`, `micro_3_0`, `isStaticIp == true`, `publicIpAddress == AWS_PRODUCTION_STATIC_IP`, `groceries-environment=production`, no `groceries-run-id`/`groceries-expires-at` tags, env-pinned Ed25519 key |
| **Fault injection** | N/A | `--simulate-readiness-failure` allowed (host also enforces `db_name =~ ^groceries_staging_`) | **Forbidden** in `select-release`, `deploy-production` config step, and host `deploy-release.sh` |
| **Post-mutation verification** | Polls `get-operation` (60×3s) + polls `get-instance` & DNS (20×3s) until effective firewall matches `desired` | Polls `get-operation` (60×3s) for open and restore; restore failure exits `1` even if `deploy_ok=true` | Polls `get-operation` (60×3s) for open and restore; restore failure exits `1` even if `deploy_ok=true` |

### 3.3 Operation Failure Matrix

| Operation | Preconditions | Allowed Changes | Refusal Conditions | Retries & Polling | Final Status | Offline Test / Rehearsal |
| --- | --- | --- | --- | --- | --- | --- |
| **Build & verify release** (`build-aws-release.yml`, `build-release.sh`) | Valid `ref`, valid semver in `.ruby-version` & `Gemfile.lock` | Compile in container, upload `groceries-service-<commit>-<attempt>` | Invalid version format, missing archive files, SHA-256/`COMMIT` mismatch, failing `bundle check`/native gem/`ldd` | `curl --retry 3`, `bundle --retry 3`; rerun creates new attempt | Fails workflow; no bad artifact passes `verify` | `test_packaging.py` (02, 06), `test_build_workflow.py` (06); PR container build (06, 10) |
| **Staging preflight & host create** (`run-staging.yml`, `staging-host.sh create`, `staging-host-key.py`) | Valid staging env vars/role; `api-staging` DNS `__absent__`; valid public `local_ssh_ipv4` (if set) & runner IPv4; unused `known_hosts` path | Write `create_attempted=true`; create tagged Lightsail host; set ports 22/80/443; enroll S3 Ed25519 key | Occupied or unreadable DNS; non-public IP; invalid bundle/expiry; Lightsail API error; S3 enrollment object invalid/oversized/unexpected or host identity changed | Instance running poll 60×3s; S3 key poll 300s (3s interval); host-side S3 PUT 6×3s (412 = already registered) | On failure: `host_ready=false`, `provision_error` set, `finalize` runs teardown; partial create with no IP leaves tagged instance (see note below) | `test_lightsail.py` (03), `test_provision.py` (04), `test_lifecycle.py` (10); live staging run (10) |
| **Host bootstrap, install, mail, DB** (`bootstrap-host.sh`, `install-release.sh`, `staging-mail.sh`, `prepare-staging-db.sh`) | Ubuntu 24.04 `amd64`, root, valid `runtime.env`, matching release digest/commit, matching Lightsail JSON on stdin for DB | Install PG 17/libs/aiosmtpd; unpack release; switch `current`; create run DB & load schema | Legacy telemetry env or Papertrail config; wrong DB in `runtime.env`; existing commit dir with different SHA-256; non-localhost PG; mismatched Lightsail private IP/tags; nonempty DB without matching `ar_internal_metadata` | Puma readiness 45×1s; SMTP listener 15×1s | On `install-release.sh` failure: rolls back `current` to `prior` (or stops Puma & removes `current` on first install); `provision` fails → `finalize` tears down | `test_provision.py` (04); live staging run (10) |
| **Staging HTTPS proxy & DNS** (`install-staging-proxy.sh`, `staging-dns.sh`) | Confirmed running unexpired staging host; enrolled `known_hosts`; valid zone & TLS bucket | Restore Caddy TLS archive from S3; install/start Caddy; CREATE `api-staging` A (TTL 60); verify HTTPS/308/CORS/preflight; conditional S3 PUT (`--if-match` ETag or `--if-none-match *`) | Unconfirmed host; unsafe/empty TLS tar; DNS already points to another IP; ETag mismatch on S3 PUT; TLS/CORS/preflight check failure | DNS CREATE readback 15×2s; `INSYNC`+`dig` 40×3s; HTTPS/CORS 60×3s | `trap` restarts Caddy after archive tar & removes remote/local tmpdir; failure triggers `finalize` teardown | `test_route53.py` (03), `test_proxy.py` (04); live staging run (10) |
| **Interactive operator SSH (`local_ssh_ipv4`)** (`run-staging.yml`) | `interactive=true`, non-empty validated `local_ssh_ipv4`, HTTPS verified | Replace port 22 CIDR with `<local_ssh_ipv4>/32` | Non-public IP (rejected pre-create); Lightsail `put-instance-public-ports` or `get-operation` failure/timeout | Operation poll 60×3s | Failure leaves `host_ready=false` → `finalize` tears down host & DNS | `test_firewall.py` (03), `test_provision.py` (04) |
| **Staging cancellation / timeout / finalize** (`run-staging.yml` `finalize`) | `if: always()`; teardown runs iff `create_attempted == 'true'` and not (`interactive=true` & `provision=success` & `host_ready=true`) | Recover missing IP from Lightsail (if tagged); remove owned DNS; delete verified host; or upload `staging-connection-<run_id>` (retained default-branch only); publish summary | Unknown IP while DNS present; DNS lookup/removal error; host tag/attachment mismatch; host delete timeout | Host deletion poll 60×3s | Exits `0` only if `host_ready=true` and `teardown != cleanup_failed`; emits `retained`, `removed`, `cleanup_failed`, or `not_run`; expiry handles runner loss | `test_finalize.py` (04), `test_staging_contract.py` (04), `test_lifecycle.py` (10); noninteractive rehearsal (10) |
| **Manual authorize** (`manage-staging.yml`, `manage-staging.sh authorize`) | Default branch; valid `<run>-<attempt>` & public IPv4; successful default-branch `run-staging.yml` dispatch; running unexpired host matching DNS | Replace port 22 with `[<operator_ipv4>/32]` (preserving 80/443); mask IP | Non-default branch; failed/wrong attempt; absent/expired/production/static-IP/extra-disk host; ambiguous or mismatched DNS; unexpected firewall; concurrent identity/DNS/firewall change | Operation poll 60×3s; effective firewall + identity + DNS verify 20×3s | Prints redacted outcome; never extends expiry or changes DNS; operator can retry same run ID | `test_firewall.py` (03), `test_manage.py` (05), `test_staging_contract.py` (05); twice-authorize rehearsal (10) |
| **Manual stop** (`manage-staging.yml`, `manage-staging.sh stop`) | Default branch; valid `<run>-<attempt>`; empty `operator_ipv4` | Remove owned DNS via `staging-dns.sh remove`; delete verified host via `staging-host.sh delete` | Non-empty `operator_ipv4`; production/mismatched tags/attachments; ambiguous DNS; DNS still pointing to **any** host (even successor); API/deletion error | Host deletion poll 60×3s; retryable after partial DNS removal | Succeeds if host already absent or DNS confirmed `__absent__` + host deleted; exits `1` on partial failure | `test_manage.py` (05), `test_staging_contract.py` (05), `test_lifecycle.py` (10); early + stale stop rehearsal (10) |
| **Scheduled expiry** (`expire-staging.yml`, `expire-staging.sh`) | `staging-cleanup` role & valid hosted zone | Delete exact owned `api-staging` A record; delete verified expired host | Non-disposable or unexpired or malformed-expiry host; static IP or extra disks; identity/tag/IP changed between discovery and re-check | Per-candidate failure continues loop, exits `1`; hourly cron (`19 * * * *`) retries | Exits `0` if all expired runs cleaned (or none); exits `1` if any candidate failed | `test_lightsail.py` (03), `test_route53.py` (03), `test_expire.py` (05), `test_lifecycle.py` (10) |
| **Release selection** (`deploy-aws-release.yml` `select-release`) | Default branch; `confirm_local_e2e_passed=true`; valid `staging_run_id`; valid target-specific rehearsal inputs | None (read-only GitHub API; no AWS role) | Unconfirmed E2E; rehearsal inputs set for `production` or missing for `disposable-rehearsal`; failed/wrong staging run; missing/expired/duplicate connection or release artifact; metadata mismatch | None | Outputs release identity + approval summary; fails before any deploy job | `test_artifacts.py` (07), `test_deploy.py` (07), `test_deploy_workflow.py` (07) |
| **Release transfer & activation** (`deploy-aws-release.yml`, `deploy-release.sh`) | Verified artifact re-checked by ID & SHA-256; verified target host & ports; pinned Ed25519 SSH; PG 17 localhost; zero unapplied migrations | Temporarily add runner `/32` to port 22; upload release + host files; install `health-check`, `groceries.service`, `telemetry.conf`; switch `current`; verify `heartbeat_ok` + CORS; update `previous` & `release-identity.json`; restore original firewall & remove `/run/groceries-deploy.*` | Artifact tampering/traversal/expiry; target tag/IP/bundle/firewall mismatch; telemetry env/Papertrail present; PG not localhost; unapplied release migrations or nonempty DB without `schema_migrations`; readiness/CORS failure or `--simulate-readiness-failure` | Lightsail op poll 60×3s; readiness poll 45×1s | On activation failure: rolls back `current` to `prior` + verifies prior readiness without DB changes (`deploy_ok=false`, exits `1`); if rollback also fails, exits `1` with error; `EXIT` trap removes tmpdir & restores firewall (firewall restore failure forces `exit 1` even if `deploy_ok=true`) | `test_firewall.py` / `test_ssh.py` (03), `test_deploy.py` / `test_deploy_workflow.py` (07), `test_lifecycle.py` (10); forced-failure rollback + success rehearsal on disposable host (10) |
| **Backup** (`backup-db.sh`) | Root or systemd `groceries` with `LoadCredential`; `0:600` config/creds; local PG socket DB matching `BACKUP_ENVIRONMENT` | `pg_dump`, S3 `PutObject` (`If-None-Match: *`, `AES256`, `SHA256`), `.verified.json`, rotate oldest `quarterly/` beyond 4 verified copies | Wrong permissions/symlink; env/DB mismatch (`staging` vs `production`); `--timestamp` in production; empty dump or missing `schema_migrations` TOC; S3 readback/head failure; freshness > 95d / wrong quarter / future skew > 5m | S3 client `max_attempts: 3` (`standard`); daily timer retries missed quarterly runs | Failed verification skips rotation & exits `1` (triggers `backup_failure` journal alert via systemd `MESSAGE_ID`) | `test_backup.py` (08), `test_host_install.py` (08) |
| **Monitoring** (`send-monitoring.py`) | `DynamicUser`, `systemd-journal` group, `LoadCredential=aws`, `STATE_DIRECTORY` | Forward redacted JSON events to CloudWatch Logs; atomically advance `cursor` | `journalctl` failure; CloudWatch `PutLogEvents` error or `rejectedLogEventsInfo` | Falls back to `--since=-15 minutes` if saved cursor fails; boto3 `total_max_attempts: 2`; timer retries every 30s | Exits `1` with redacted stderr; does not advance cursor on upload failure | `test_monitoring.py` (08), `test_host_install.py` (08) |
| **Restore** (`restore-db.sh`) | `groceries` user; regular nonempty archive; lowercase SHA-256; isolated empty PG 17 target matching mode | Single-transaction SQL restore into verified empty DB | Wrong user/DB name; active systemd units (`--production`); SHA-256 mismatch; non-PG17/wrong `cluster_name`/`listen_addresses`/TCP connection; concurrent restore (advisory lock); `PUBLIC` `CONNECT` grant; active sessions; nonempty schema/extra extensions/objects | None (manual retry only against confirmed empty target) | Rolls back entire transaction on any error; redacts `psql` diagnostics | `test_restore_guards.py` (08); isolated Lightsail PG 17 rehearsal (`restore-rehearsal.md`, verified in `retirement.md`) |

---

## 4. Known Baseline Differences (Current Behavior vs Later Corrections)

The following baseline inconsistencies at `2d80c07` are recorded here so later specs address or preserve them
explicitly rather than changing behavior silently:

1. **DNS ambiguity coverage**: `manage-staging.sh` (`--max-items 2`) rejects coexisting `AAAA`/`CNAME`, multi-value records, aliases, and weighted/health-checked records. `run-staging.yml` (`read_staging_dns_ipv4`), `staging-dns.sh` (`read_record`), and `expire-staging.sh` query `--max-items 1` and inspect only `.ResourceRecordSets[0]`, so coexisting `AAAA`/`CNAME` records are not caught there (unified in spec 03/04/05).
2. **Public IPv4 validation**: `manage-staging.sh` and `deploy-aws-release.yml` require `IPv4Address.is_global and not is_multicast and not is_reserved`; `run-staging.yml` checks `is_global`; `staging-host.sh` and `staging-dns.sh` only check 0–255 dotted-quad syntax without excluding RFC 1918/loopback ranges (unified in spec 03).
3. **Partial create with no returned IP**: In `run-staging.yml` `finalize`, if `create_attempted=true` and `provision` returned no IP, `finalize` runs `lightsail get-instance` and asserts `.publicIpAddress != ""` before calling `staging-host.sh delete`. If a host failed before receiving an IP, that `jq -e` check aborts `finalize` instead of deleting the tagged instance (addressed in spec 04).
4. **Lightsail operation polling**: `staging-host.sh` checks only the initial response (`status != "Failed"`) for `put-instance-public-ports` and does not poll `get-operation` to terminal state, unlike `run-staging.yml`, `manage-staging.sh`, and `deploy-aws-release.yml` (unified in spec 03/04/05).
5. **Lightsail listing pagination**: `expire-staging.sh` relies on AWS CLI auto-pagination for `lightsail get-instances`; the boto3 port must paginate explicitly across `pageToken` (spec 03/05).
6. **`run-staging.yml` summary instructions**: For `RETAIN_HOST == true && LOCAL_SSH_CONFIGURED == true`, the baseline summary still prints instructions for the retired `bin/run-aws-staging` wrapper and manual `STAGING_*` exports, whereas `groceries_features` (spec 11b) uses `ENV=staging bundle exec rspec` via `aws_staging.rb` (updated in spec 04/10).
7. **`expire-staging.yml` ref guard**: Unlike `manage-staging.yml`, `verify-staging-access.yml`, and `deploy-aws-release.yml`, `expire-staging.yml` has no `if: github.ref == ...` guard on manual `workflow_dispatch` and checks out the trigger ref by default (scheduled runs use the default branch; review in spec 05).
8. **Default staging bundle**: `run-staging.yml` defaults `bundle` to `micro_3_0`, while `staging-host.sh create` still defaults its optional 5th argument to `nano_3_0` (which failed sizing in `capacity.md`; preserve CLI compatibility or document in spec 04/05).
9. **Post-cutover `Caddyfile` and `prepare-production.sh`**: Live production cut over to local Puma (`cutover.md`, `retirement.md`), while `ops/aws/Caddyfile` still proxies `groceries-production` to Heroku and `prepare-production.sh` still embeds a maintenance `503` Caddyfile and pre-cutover empty-DB assumptions (reviewed in spec 09; do not run against live production).
10. **Host Python runtime dependency**: `backup-db.sh` invokes `/usr/bin/python3 -I` with `boto3` (`python3-boto3`), which is installed by `install-monitoring.sh` (or manually) rather than `bootstrap-host.sh` (tracked in spec 08).

---

## 5. Compatibility Check Assignment (Specs 02-10)

Every workflow, artifact contract, host service, and external consumer has a compatibility check assigned below:

| Workflow / Consumer / Artifact | Assigned Spec(s) | Offline Tests & Verification |
| --- | --- | --- |
| `ops/aws/build-release.sh` (`bin/aws` exclusion + Rails binstubs) | 02, 06 | `ops/aws/tests/test_packaging.py` (local fixture extraction); PR build in `build-aws-release.yml` |
| `.github/workflows/build-aws-release.yml` & `groceries-service-<commit>-<run_attempt>` artifact | 06, 10 | `ops/aws/tests/test_packaging.py`, `ops/aws/tests/test_build_workflow.py`, `test_workflow_contracts.py`; clean Ubuntu 24.04 PR build |
| Shared AWS & SSH primitives (`lightsail`, `route53`, `firewall`, `ssh`) | 03 | `ops/aws/tests/test_lightsail.py`, `test_route53.py`, `test_firewall.py`, `test_ssh.py` |
| `.github/workflows/run-staging.yml` & `staging-connection-<run_id>` artifact | 04, 10 | `ops/aws/tests/test_provision.py`, `test_proxy.py`, `test_finalize.py`, `test_staging_contract.py`, `test_lifecycle.py`, `test_workflow_contracts.py`; live disposable run (10) |
| `.github/workflows/manage-staging.yml` & `groceries_features/spec/support/aws_staging.rb` consumer | 04, 05, 10 | `ops/aws/tests/test_staging_contract.py` (connection JSON round-trip & dispatch payload), `test_manage.py`, `test_workflow_contracts.py`; live local `ENV=staging rspec` + authorize + early/stale stop (10) |
| `.github/workflows/expire-staging.yml` & `staging-host.sh` / `staging-dns.sh` / `manage-staging.sh` / `expire-staging.sh` launchers | 05, 10 | `ops/aws/tests/test_expire.py`, `test_manage.py`, `test_lifecycle.py`, `test_workflow_contracts.py`, `bash -n` |
| `.github/workflows/deploy-aws-release.yml` & post-teardown promotion + rollback | 07, 10 | `ops/aws/tests/test_artifacts.py`, `test_deploy.py`, `test_deploy_workflow.py`, `test_lifecycle.py`, `test_workflow_contracts.py`; live `disposable-rehearsal` forced-failure rollback + success (10) |
| `.github/workflows/verify-staging-access.yml` & `.github/workflows/ci.yml` (preserved unchanged) | 02, 10 | `actionlint` in `test-aws-automation.yml` (02); `test_workflow_contracts.py` (10); existing Ruby CI (`bundle exec rubocop && bundle exec rspec`) |
| `backup-db.sh`, `install-monitoring.sh`, `restore-db.sh`, host install manifest | 08 | `ops/aws/tests/test_backup.py`, `test_monitoring.py`, `test_monitoring_template.py`, `test_restore_guards.py`, `test_host_install.py` (SQL restore remains isolated rehearsal per `restore-rehearsal.md`) |
| `prepare-production.sh`, `measure-host.sh`, `Caddyfile`, migration runbooks | 09, 10 | Read-only disposition review in `ops/aws/README.md` (09); linked from final operating runbook (10) |

---

## 6. Local Python CLI and Offline Tests

AWS automation Python code runs on Python 3.12 with the single `boto3` pin in
`ops/aws/staging-host-requirements.txt` (referenced by `ops/aws/requirements.txt`).

### Local Setup

From the `groceries-service` root:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r ops/aws/requirements.txt
```

GitHub Actions runners call `ops/aws/setup-runner.sh` before OIDC to create an isolated Python 3.12 virtual
environment under `$RUNNER_TEMP/aws-automation-venv` and expose its `bin` directory via `GITHUB_PATH` without
modifying system Python.

### Command Help

Invoke the CLI launcher by repository path. Never add the repository `bin` directory to `PATH` (it would shadow
the AWS CLI). `bin/aws` is excluded from packaged release artifacts.

```bash
./bin/aws --help
```

### Offline Tests and Static Checks

Run the credential-free unit test suite, shell syntax checks, and workflow lint from the `groceries-service` root:

```bash
python -m unittest discover -s ops/aws/tests -p 'test_*.py' -v
bash -n bin/aws ops/aws/setup-runner.sh ops/aws/build-release.sh
actionlint \
  -config-file <(printf 'self-hosted-runner:\n  labels:\n    - ubuntu-26.04\n') \
  -ignore 'shellcheck reported issue in this script: SC(2016|2129):(info|style):' \
  .github/workflows/build-aws-release.yml \
  .github/workflows/deploy-aws-release.yml \
  .github/workflows/expire-staging.yml \
  .github/workflows/manage-staging.yml \
  .github/workflows/run-staging.yml \
  .github/workflows/test-aws-automation.yml \
  .github/workflows/verify-staging-access.yml
```

Offline tests disable EC2 metadata, isolate AWS config/credentials files to empty temporary paths, block unexpected
network and subprocess calls, and use synthetic credentials with `botocore.stub.Stubber`. The `actionlint` command
above matches `.github/workflows/test-aws-automation.yml` (all seven AWS workflows, keeping `.github/workflows/ci.yml`
independent).

---

## 7. Installing and Verifying Host Services

The [baseline inventory](#1-callers-execution-environments-and-payloads) describes the original embedded programs. Use the following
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
