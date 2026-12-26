# Verify AWS operation and retire Heroku

## Independent operation verification (December 26, 2026)

All checks below ran against the live AWS production host `groceries-production` (`micro_3_0`, `us-east-1a`, static IP
`54.84.77.178`) serving `https://api.groceries-app.com` on release `51983795968-1` (artifact `17925618852`, commit
`4b3e4b525da44e3c11dfc4d9df51e86c4da913cd`, SHA-256 `b73a2f7dd4f1d6424933662a2dbbd7396a0a800703023beb6b02c33e8bcd5ae9`)
while Heroku `cjb-groceries` remained frozen in maintenance (`web=0`, `503`).

### Production backup and isolated recovery

1. Ran the first post-cutover quarterly backup on `groceries-production`:
   - Archive: `quarterly/20261226T224345Z-4373056b.dump` (2,097,445 bytes, `AES256`,
     `sha256=3ed0c1cb3c49bb804e242f6ce0d92f78bc038ef326845b2c6df9d9ad058f734f`, quarter `2026-Q4`) with paired
     `quarterly/20261226T224345Z-4373056b.verified.json` in `ProductionBackupBucket`.
   - Enabled and started `groceries-backup.timer` (`active`, `enabled`).
   - `/usr/local/libexec/groceries/backup-db check` passed (`2026-Q4`, 1 verified quarterly copy retained).
   - Confirmed all six core units active and enabled: `postgresql@17-main.service`, `groceries.service`,
     `caddy.service`, `groceries-heartbeat.timer`, `groceries-monitoring.timer`, and `groceries-backup.timer`.
2. Downloaded the quarterly archive and manifest from S3 independently, verified `mode == "quarterly"`,
   `ServerSideEncryption == "AES256"`, and SHA-256, and restored into an isolated disposable Lightsail `micro_3_0` host
   (PostgreSQL 17 socket-only, `cluster_name=groceries_restore_rehearsal`, outbound SMTP blocked, Ed25519 host key
   enrolled via write-once S3 object) using `ops/aws/restore-db.sh` into `groceries_staging_rehearsal_s3`.
3. Ran `checks.sql` from [restore-rehearsal.md](restore-rehearsal.md) against both `groceries-production` (read-only)
   and the isolated recovery target. All **17/17** `check:` lines matched identically (`cmp -s`).
4. Deleted the isolated Lightsail instance, purged all versions from and deleted the temporary enrollment S3 bucket,
   and removed all private local recovery files.

### SES receipt and alarm delivery

- **SES**: Sent a zero-database-write `SharedListNotificationMailer` message from `groceries-production`
  (`no-reply@groceries-app.com`) over SES SMTP STARTTLS. CloudWatch `AWS/SES` for `groceries-transactional` recorded
  the delivery with `Bounce=0` and `Complaint=0`. The operator confirmed inbox receipt with the expected
  `https://groceries-app.com/` link.
- **Lightsail platform alarm**: Executed `aws lightsail test-alarm` (`ALARM`) on
  `groceries-monitoring-production-host-status`. The operator confirmed receipt of both `OK -> ALARM` and
  `ALARM -> OK` recovery emails.
- **CloudWatch SNS alarm**: Executed a non-disruptive `aws cloudwatch set-alarm-state` (`ALARM`, then reset to `OK`) on
  `groceries-monitoring-production-backup-failure`. Alarm history confirmed SNS publish to `OperatorAlerts`, and the
  operator confirmed inbox receipt of the SNS alert email.
- **Post-check state**: All five CloudWatch alarms (`application-errors`, `backup-failure`, `mail-failure`,
  `missing-heartbeat`, `ses-delivery-failure`) and the Lightsail `host-status` alarm report `OK` with notifications
  enabled. `https://api.groceries-app.com/lists` returns `401`.

### Disposable staging, local feature checks, tunnel cleanup, and early stop

- **Provisioning**:
  [Run AWS staging #52019916800](https://github.com/cbrenner04/groceries-service/actions/runs/52019916800)
  (`52019916800-1`, `master` commit `561a535578d4ab9397a7d1a4e8361885c86d80ae`, `micro_3_0`, release SHA-256
  `2e98c8b2344c0dd5712d17ade11bf429a0db11857bf5ae8fffde7dd27df1bf0e`).
- **Local feature checks** (`groceries_features` commit `bb40756`, reporting disabled via `RESULTS_URL=` so the local
  result is recorded independently of reporting):
  ```sh
  ENV=staging HEADLESS=true RESULTS_URL= bundle exec rspec \
    spec/features/lists/lists_spec.rb:37 \
    spec/features/lists/lists_spec.rb:94 \
    spec/features/lists/lists_spec.rb:113
  ```
  - Result: **3 examples, 0 failures** (`is created`, `is shared with a new user`,
    `is shared with a previously shared with user`), zero browser console errors.
  - Local workstation note: a temporary public DNS resolver / loopback CONNECT relay (keeping TLS and CORS checks in
    effect) bypassed local stub-resolver NXDOMAIN caching, and a temporary `-r` preload shim outside
    `groceries_features` handled Chrome 159's rejection of Capybara 3.40.0's `Storage.clearDataForOrigin(origin: "*")`
    call (matching [capacity.md](capacity.md)).
- **Tunnel cleanup**: Verified zero leftover staging SSH tunnel processes after RSpec exited and confirmed the run's
  private session directory was removed.
- **Early stop**:
  [Manage AWS staging #52021733191](https://github.com/cbrenner04/groceries-service/actions/runs/52021733191)
  (`action=stop`, `run_id=52019916800-1`) removed the host and DNS record. Verified only `groceries-production` and
  `groceries-production-ip` remain in Lightsail, zero extra disks exist, `StagingBackupBucket` is empty, and
  `api-staging.groceries-app.com` DNS is absent.

---

## Retirement condition checks

- **Old-host traffic**:
  - `cjb-groceries` has been in maintenance (`web=0`, `503`) since `2026-12-26T22:22:20Z`. Recent router logs show only
    cutover verification probes (`H80` `503`).
  - `cjb-groceries-staging` has been idle since `2026-12-26T21:20:23Z` (last traffic was the Step 20 rehearsal).
- **Installed-client compatibility**:
  - Published web clients on `groceries-app.com` and `www.groceries-app.com` target `https://api.groceries-app.com`.
    Published staging web on `staging.groceries-app.com` targets `https://api-staging.groceries-app.com`.
  - Local iOS build `1.0 (1)` targets `cjb-groceries.herokuapp.com`. As recorded in [cutover.md](cutover.md), neither
    current user relies on Heroku after cutover; rebuilding iOS for `api.groceries-app.com` is separate work.
- **Add-on dependencies**: All add-ons are attached exclusively to their owning app (`heroku addons:info` verified):
  - `cjb-groceries`: `postgresql-colorful-77559` (`heroku-postgresql:essential-0`, `$5/month`),
    `mailgun-flat-54627` (`mailgun:starter`, `$0`), `newrelic-asymmetrical-43562` (`newrelic:wayne`, `$0`),
    `papertrail-opaque-22712` (`papertrail:choklad`, `$0`), `sentry-animate-72096` (`sentry:f1`, `$0`).
  - `cjb-groceries-staging`: `postgresql-fluffy-60229` (`heroku-postgresql:essential-0`, `$5/month`),
    `newrelic-clean-13661` (`newrelic:wayne`, `$0`), `papertrail-trapezoidal-53377` (`papertrail:choklad`, `$0`).

---

## Retain the verified export and retire the service apps

### Retained final Heroku export

Before retiring `cjb-groceries`, the final frozen Heroku backup `b010` (`2026-12-26T22:22:26Z`) was downloaded over
verified TLS, checked against its recorded cutover digest, and archived in `ProductionBackupBucket` (AES256-encrypted,
versioned, deletion-protected for `ProductionBackupUser`):

- Archive: `manual/20261226T222226Z-heroku-final-b010.dump` (2,100,186 bytes)
- Manifest: `manual/20261226T222226Z-heroku-final-b010.verified.json`
- Verified SHA-256 (source and S3 read-back): `05421266208288512488fa7ea062b82ad37c4c54202a88b970f4e15a59246f98`

### Operator retirement procedure

After confirming the rollback window is complete and verifying `manual/20261226T222226Z-heroku-final-b010.dump` and a
current quarterly backup exist in `ProductionBackupBucket`:

1. Recheck Heroku router logs for unexpected traffic:
   ```sh
   heroku logs -n 200 -a cjb-groceries
   heroku logs -n 200 -a cjb-groceries-staging
   ```
2. Destroy both service apps and their exclusively attached add-ons (explicit operator action):
   ```sh
   heroku apps:destroy --app cjb-groceries-staging --confirm cjb-groceries-staging
   heroku apps:destroy --app cjb-groceries --confirm cjb-groceries
   ```
3. Confirm AWS production continues unaffected:
   - `curl -sS -o /dev/null -w '%{http_code}\n' https://api.groceries-app.com/lists` returns `401`.
   - All five CloudWatch alarms and `groceries-monitoring-production-host-status` remain `OK`.
   - `ProductionBackupBucket` still holds `manual/20261226T222226Z-heroku-final-b010.dump` and the latest verified
     `quarterly/` archive.

---

## Cancel the shared Heroku Eco plan

The operator confirmed that the separate static client has already been migrated off Heroku. `heroku apps --all`
returned only `cjb-groceries`, `cjb-groceries-staging`, and collaborator app `mrbills-server` (owned by a different
account, maintenance `on`, `0` dynos).

After retiring `cjb-groceries` and `cjb-groceries-staging`:

1. Confirm zero operator-owned apps or Eco dynos remain on the Heroku billing account (`heroku apps` returns no
   operator-owned apps).
2. Cancel the `$5/month` Eco Dyno subscription in Heroku Account Billing.
3. Keep Eco cancellation tracked as open until cancellation is confirmed and reflected on the next Heroku invoice.
   Never double-count the separate static client's savings against the service migration.

---

## Cost reconciliation

### Baseline vs expected monthly recurring costs (USD)

| Item | Pre-migration baseline | Post-retirement expected | Status |
| --- | ---: | ---: | --- |
| `cjb-groceries` Basic web dyno | `$7.00` | `$0.00` | Scaled to `0` (`2026-12-26`); pending app retirement |
| `cjb-groceries` Postgres Essential-0 | `$5.00` | `$0.00` | Pending app retirement |
| `cjb-groceries-staging` Postgres Essential-0 | `$5.00` | `$0.00` | Pending app retirement |
| **Direct service subtotal** | **`$17.00`** | **`$0.00`** | Retires with both Heroku service apps |
| Shared Heroku Eco plan | `$5.00` | `$0.00` | Open until zero Eco workloads confirmed & canceled |
| Unexplained part of `$25` bill | `$3.00` | TBD | Reconcile on first full post-retirement Heroku bill |
| AWS Lightsail `micro_3_0` (IPv4) | `$0.00` | `$7.00` | Active (`groceries-production`) |
| AWS staging, SES, S3, CW/SNS | `$0.00` | `~$0.05–$1.00` | Active; verify usage on first full AWS bill |

Existing AWS frontend hosting (Route 53 hosted zone, S3 static buckets, CloudFront) is excluded from service migration
savings. AWS Cost Explorer MTD for `2026-12-01` through `2026-12-26` (captured on cutover day) showed `$0.00` billed so
far for Lightsail, CloudWatch, and SNS, alongside existing frontend charges (`$2.04` Route 53, `$0.12` CloudFront,
`$0.06` S3, `$0.32` tax).

### First full-bill check

After the first full post-retirement billing cycle closes on both Heroku and AWS:

1. Inspect the Heroku invoice to confirm `$0.00` for `cjb-groceries`, `cjb-groceries-staging`, and (once canceled) the
   `$5.00` Eco plan, and identify or confirm removal of the remaining `$3.00` from the reported `$25.00` monthly total.
2. Inspect AWS Cost Explorer grouped by service for the first full calendar month:
   ```sh
   aws ce get-cost-and-usage --region us-east-1 \
     --time-period Start=YYYY-MM-01,End=YYYY-MM-01 \
     --granularity MONTHLY --metrics UnblendedCost \
     --group-by Type=DIMENSION,Key=SERVICE --output json --no-cli-pager
   ```
   Verify Lightsail (`$7.00` production plus temporary staging hours), S3 backup storage, SES, CloudWatch, and SNS
   match the `$7–$8/month` budget (`~$120/year` gross savings against `$17/month` direct service charges, or
   `~$180/year` combined once the `$5/month` Eco plan is canceled).
3. Record the actual reconciled figures and close out Step 23 in `TODO.md`.
