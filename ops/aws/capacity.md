# AWS Lightsail host sizing decision

## Decision

Select **`micro_3_0`** ($7/month public IPv4: 2 vCPU, 1 GB RAM, 40 GB SSD, `us-east-1`) for the production
`groceries-service` host.

- **`nano_3_0` ($5/month, 512 MB RAM)** failed during provisioning on the target release before HTTPS, schema load,
  monitoring, or authenticated API traffic could start.
- **`micro_3_0` ($7/month, 1 GB RAM)** passed all acceptance criteria across idle, concurrent API + local feature
  tests, and full-stack maintenance peaks:
  - Minimum `MemAvailable` across all phases: **113.2 MiB** (threshold: `>= 100 MiB`)
  - Sustained swap: **0 s** (`SwapTotal: 0.0 MiB`, `pswpin: 0`, `pswpout: 0`)
  - Kernel OOM kills: **0**
  - HTTP 5xx responses: **0**
  - Local feature suite (`ENV=staging rspec`): **3 examples, 0 failures** (verified twice)

---

## Bundle comparison

Both trials used the same `master` service commit (`4b3e4b525da44e3c11dfc4d9df51e86c4da913cd`) with Ubuntu 24.04
x86-64, PostgreSQL 17, Puma (`WEB_CONCURRENCY=1`, `RAILS_MAX_THREADS=5`, New Relic/Sentry/Papertrail disabled), and
Caddy.

| Bundle | Run / Attempt | Release Artifact ID | Release SHA-256 | Min `MemAvailable` | Swap / OOM / 5xx | Local Feature Checks | Outcome |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `nano_3_0` ($5, 512 MB) | `51982680890-1` | `17925676375` | `693192a2b5cc57bf340b15dab7149c4820131536dd6225f9181ee582e5fd0dff` | N/A (host hung during bootstrap) | Host unresponsive over SSH | Not run (host never reached ready) | **Fail** |
| `micro_3_0` ($7, 1 GB) | `51983795968-1` | `17925618852` | `b73a2f7dd4f1d6424933662a2dbbd7396a0a800703023beb6b02c33e8bcd5ae9` | **113.2 MiB** | `0 s` / `0` / `0` | **3 examples, 0 failures** (2 passes) | **Pass (selected)** |

---

## Trial 1: `$5 nano_3_0` (`51982680890-1`)

- **Workflow**: [Run AWS staging #51982680890](https://github.com/cbrenner04/groceries-service/actions/runs/51982680890)
  (`bundle=nano_3_0`, `interactive=true`)
- **Service commit**: `4b3e4b525da44e3c11dfc4d9df51e86c4da913cd`
- **Release**: artifact `17925676375`, SHA-256 `693192a2b5cc57bf340b15dab7149c4820131536dd6225f9181ee582e5fd0dff`
- **Observed failure**:
  1. `bootstrap-host.sh` installed PostgreSQL 17 (`shared_buffers=128MB`) and created the `groceries` role.
  2. `install-release.sh` verified the archive checksum, unpacked the release, started Puma (`groceries.service`), and
     enabled the unit after local readiness succeeded.
  3. Immediately afterward, `staging-mail.sh` ran `apt-get` while PostgreSQL 17 and Puma were both resident on 512 MB
     RAM with zero swap. The instance stopped responding over SSH (`Timeout, server ... not responding`) after ~2
     minutes — before Caddy, database schema setup, monitoring, or any API traffic.
  4. The workflow `finalize` job confirmed `api-staging.groceries-app.com` DNS was absent and deleted
     `groceries-staging-51982680890-1`.

This reproduces the earlier Step 06 finding on the final telemetry-free release and rules out `nano_3_0`.

---

## Trial 2: `$7 micro_3_0` (`51983795968-1`)

- **Workflow**: [Run AWS staging #51983795968](https://github.com/cbrenner04/groceries-service/actions/runs/51983795968)
  (`bundle=micro_3_0`, `interactive=true`, provisioned in 2m57s)
- **Service commit**: `4b3e4b525da44e3c11dfc4d9df51e86c4da913cd`
- **Release**: artifact `17925618852`, SHA-256 `b73a2f7dd4f1d6424933662a2dbbd7396a0a800703023beb6b02c33e8bcd5ae9`
- **Host hardware**: 2 vCPU, 1 GB RAM (`909.4 MiB` kernel `MemTotal`, `0.0 MiB` swap), 40 GB SSD (`38,609 MiB` root)
- **Full-stack services installed during measurement**: PostgreSQL 17, Puma (`groceries.service`), Caddy HTTPS proxy,
  `groceries-staging-mail.service`, temporary CloudWatch `groceries-heartbeat` and `groceries-monitoring` timers
  (`Notifications=disabled`), and `/usr/local/libexec/groceries/backup-db` pointed at the staging backup bucket.
- **Measurement script**: `ops/aws/measure-host.sh all 51983795968-1` (plus confirmation `workload` pass)
- **Feature suite revision**: `groceries_features` commit `bb4075616289f5006d7cbc7a7ef4e64ffbf7f89c`
- **Feature command**:
  ```sh
  HEADLESS=true ENV=staging bundle exec rspec \
    spec/features/lists/lists_spec.rb:37 \
    spec/features/lists/lists_spec.rb:94 \
    spec/features/lists/lists_spec.rb:113
  ```
  - Results reporting was kept outside the pass criteria.
  - Local workstation setup note: Chrome 159 required matching `chromedriver` 159 on `PATH` (to bypass an older
    quarantined Homebrew binary) and a temporary `-r` preload shim outside `groceries_features` to clear the staging
    origins instead of Capybara 3.40.0's `Storage.clearDataForOrigin(origin: "*")` call rejected by Chrome 159.

### Phase measurements

| Phase | Duration | Min `MemAvailable` | Median `MemAvailable` | Swap / OOM / 5xx | Peak Process RSS (MiB) | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| Idle | 20.2 s | 345.8 MiB | 346.1 MiB | `0` / `0` / `0` | Puma 237.6, PG 96.3, Caddy 24.0, Mail 24.0 | Disk 3,047 / 38,609 MiB (8%); 10× HTTPS `GET /lists` → 401 (p50 135.6 ms, p95 175.7 ms) |
| Workload + RSpec (pass 1) | 63.7 s | 268.8 MiB | 281.9 MiB | `0` / `0` / `0` | Puma 249.7, PG 255.4, Caddy 26.0, Mail 24.0, Mon 40.1 | 6 concurrent pairs × 4 rounds + 3 RSpec examples (3 passed, 0 failed); 305/306 HTTP (p50 208.6 ms, p95 954.0 ms; 1 client 20 s timeout → 1 follow-up 403, 0× 5xx) |
| Workload + RSpec (pass 2) | 60.7 s | **113.2 MiB** | 267.0 MiB | `0` / `0` / `0` | Puma 260.0, PG 253.8, Caddy 23.5, Mail 23.9, Mon 45.9 | 6 concurrent pairs × 4 rounds + 3 RSpec examples (3 passed, 0 failed); 306/306 HTTP (`282× 200`, `24× 204`, 0 errors, p50 187.6 ms, p95 817.4 ms, max 19,059.6 ms) |
| Maintenance · Monitoring | 6.1 s | 251.9 MiB | 282.2 MiB | `0` / `0` / `0` | Puma 249.8, PG 228.2, Mon 46.9 | `groceries-heartbeat.service` + `groceries-monitoring.service` forwarding to CloudWatch Logs on 20.22 MiB DB |
| Maintenance · Backup | 7.1 s | 272.2 MiB | 280.5 MiB | `0` / `0` / `0` | Puma 249.8, PG 228.2 | `backup-db manual` uploaded 1,427,122-byte compressed dump of 20.22 MiB DB to staging S3 bucket with SHA-256 read-back verification |
| Maintenance · Release install | 17.3 s | 148.5 MiB | 242.4 MiB | `0` / `0` / `0` | Puma 244.1, PG 228.2, Mon 45.4 | Verified SHA-256, full `tar -xzf` extraction, `install-release.sh`, Puma restart and readiness check |
| Maintenance · Restart | 9.1 s | 240.0 MiB | 247.3 MiB | `0` / `0` / `0` | Puma 236.6, PG 96.3, Caddy 21.6 | `systemctl restart groceries.service` ready in 2,322 ms; 5× post-restart HTTPS 401 (p50 141.0 ms, max 212.7 ms) |
| Maintenance · DB upgrade rehearsal | 9.1 s | 145.9 MiB | 225.7 MiB | `0` / `0` / `0` | Puma 236.6, PG 117.8, Ruby CLI 105.8, `pg_tools` 11.9, Mon 27.4 | `pg_dump` + `createdb` + `pg_restore` + `ANALYZE` (15,000 `list_items`, `active_lists=1`) + concurrent `rails db:migrate:status` (30 up) + `dropdb` |

### Operational notes for Step 17 (`prepare-production.sh`)

- Keep `WEB_CONCURRENCY=1` and `RAILS_MAX_THREADS=5` explicit; a second Puma worker would consume ~200+ MiB and
  breach the 100 MiB headroom margin during release unpack or concurrent `rails db:migrate` execution.
- Peak latency tail (up to ~19 s under 12 concurrent synthetic clients + browser tests) comes from synchronous
  `bcrypt` (`token_cost=10`) + SMTP notification delivery sharing 5 Puma threads on 2 vCPU, not memory pressure
  (load average peaked at 0.72). For single-household production traffic this leaves generous headroom.
- Root disk usage stayed at 8% (3.0 GiB of 38.6 GiB) with 2 releases and a 20.22 MiB database.

---

## Teardown verification

- Stopped `51983795968-1` via [Manage AWS staging #51988238108](https://github.com/cbrenner04/groceries-service/actions/runs/51988238108).
- Revoked both temporary trial IAM access keys (monitoring sender and staging backup user), emptied the staging
  backup bucket, and deleted the temporary `groceries-monitoring-sizing-51983795968` CloudFormation stack.
- Confirmed zero Lightsail instances, zero extra disks or static IPs, and no `api-staging.groceries-app.com` DNS
  record remain.
