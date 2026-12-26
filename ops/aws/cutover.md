# Move production writes to AWS

## Confirm readiness

The production target is the PostgreSQL 17 database `groceries` on the
`groceries-production` Lightsail instance in `us-east-1`. The stable API
`api.groceries-app.com` currently proxies to `cjb-groceries.herokuapp.com`.
The operator confirmed that neither current user will use Heroku after
cutover. The supported production path is the stable API hostname on AWS.
The direct Heroku hostname is retired as a supported user path. Retain
Heroku for the final backup and operational rollback until the retirement
step.

The [selected staging run](https://github.com/cbrenner04/groceries-service/actions/runs/51983795968)
and [production deployment](https://github.com/cbrenner04/groceries-service/actions/runs/52000926504)
record the same release. Check the running host again over pinned SSH:

- Staging run and attempt `51983795968-1`
- Artifact `17925618852`
- Commit `4b3e4b525da44e3c11dfc4d9df51e86c4da913cd`
- SHA-256 `b73a2f7dd4f1d6424933662a2dbbd7396a0a800703023beb6b02c33e8bcd5ae9`

Compare `/etc/groceries/release-identity.json` and the `COMMIT` and `SHA256`
files under `/opt/groceries/current` with the
[capacity trial](capacity.md). The pinned December 26 Lightsail check matched
all four release values and found zero public tables in the target. Check the production Caddy upstream and save
the exact live Caddyfile, Heroku dyno formation and scheduled jobs for rollback.
Record the rollback owner, maintenance window and cutoff with the
operator's go-ahead. The rollback owner decides whether to continue or
revert if a check fails or the window runs out. The maintenance window is when writes
can be paused while the final backup, restore, routing and smoke checks run.
Use the [restore rehearsal](restore-rehearsal.md) to estimate the duration.

Confirm SES, the outage and recovery notifications, and database recovery
evidence. Route 53 publishes `v=DMARC1; p=none` at
`_dmarc.groceries-app.com`. Check public DNS and the received authentication
results for both SES senders and the Mailgun rollback path using the approved
inbox and the [mail runbook](check-email.md). Record inbox receipt and aligned
DMARC PASS for all three messages before freezing writes. The DNS policy and
accepted test sends are sufficient for runbook review. Gmail reported PASS
for SES `no-reply` and the Mailgun rollback message. The SES `do-not-reply`
retry still needs a received result. Keep the source app, add-on and Mailgun
credentials available.

Require the operator's explicit go-ahead before freezing writes. Use approved
synthetic data for smoke checks. Keep Sequel feature fixtures on disposable
staging.

## Establish the production restore

Rehearse the exact invocation below on disposable PostgreSQL 17 with a
synthetic archive and the production database name, socket, role, grants and
connection limit. Compare the same database queries on the source and
target. Confirm the tool refuses an active service, wrong target, incorrect
digest, unrestricted database, active session and nonempty target. The default
restore invocation remains restricted to rehearsal databases.

The December 26 disposable PostgreSQL 17 run restored a custom archive and
matched the synthetic source's table count, sequence value and state, view
definition and count, and extension inventory. It refused the wrong target,
wrong archive digest, an unrestricted connection limit, an occupied target
and an already-restored target. The follow-up trial preserved a pre-reset dump
of a nonempty target, terminated an open session and restored into the
recreated database. Simulated systemd states confirmed that any active unit
or a backup service still activating blocks the restore.

The December 26 Lightsail check confirmed that
the `groceries` Unix account can query all three units using
`systemctl show --property=ActiveState --value UNIT`. The live check observed
Puma active and both backup units inactive. The restore requires all three
units to report `inactive`.

Before the live restore, reserve the host and suspend release promotions,
backup jobs and manual sessions. Stop the app and its backup timer. Wait for
any in-progress backup to finish. Confirm Caddy still prevents public access to
local Puma. Confirm the PostgreSQL configuration retains loopback TCP and
accepts the app account on its local socket. Configure
`pg_stat_statements` and protected diagnostics as in the rehearsal runbook.
If the extension requires a PostgreSQL restart, do it before the freeze and
recheck maintenance and the absence of database sessions.

## Freeze all writes and capture the final archive

Verify that the Heroku app is still the authoritative writer. Enable Heroku
maintenance on `cjb-groceries`. Stop or pause all sources of writes, including
its web dynos, workers, scheduled and one-off jobs, and direct database
writers. Verify that the stable and direct hostnames reject requests and
that in-flight writes have drained. Record the freeze time and leave Heroku
frozen throughout the restore and AWS switch.

Capture the final Heroku `DATABASE` backup and record the exact backup ID.
Transfer it over verified TLS to the pinned AWS host using the protected
procedure in [the restore rehearsal](restore-rehearsal.md). Keep signed URLs,
SQL output and archive files private. Retain the final source backup and
protected validation evidence. Compute and record the received archive's
SHA-256. Capture the source checks from the frozen Heroku database using
the rehearsal SQL.

## Restore and validate while traffic is frozen

Run on the pinned production host after verifying that Heroku is frozen and
that the final capture is available. Confirm that `groceries` is the expected
AWS target, is owned by the `groceries` role, and has never accepted production
traffic. Stop if there is any evidence of AWS production writes. Record the
database's connection limit and CONNECT grants. Place the archives and
temporary working files in a private mode-0700 directory on encrypted
storage owned by `groceries`.

Stop Puma and its backup timer and let any running backup finish. Confirm
`groceries.service`, `groceries-backup.timer` and `groceries-backup.service`
all report `inactive` from the app user's systemd query above. Preserve a
protected pre-reset dump of the existing AWS target, including any
`schema_migrations` or smoke data. Verify that the dump is readable before
proceeding. Once the operator approves discarding this AWS target, block new
sessions, terminate existing sessions and recreate the database from
`template0`, matching [production preparation](prepare-production.sh).
`DROP DATABASE` stops the command sequence if any connections remain.

```bash
sudo systemctl stop groceries-backup.timer groceries.service
sudo -u groceries /usr/lib/postgresql/17/bin/pg_dump \
  --host=/var/run/postgresql --format=custom --dbname=groceries \
  --file="$private_dir/aws-before-cutover.dump"
sudo -u groceries /usr/lib/postgresql/17/bin/pg_restore \
  --list "$private_dir/aws-before-cutover.dump" >/dev/null

sudo -u postgres psql -X -v ON_ERROR_STOP=1 --dbname=postgres <<'SQL'
ALTER DATABASE groceries ALLOW_CONNECTIONS false;
SELECT pg_terminate_backend(pid, 5000)
FROM pg_stat_activity WHERE datname = 'groceries';
DROP DATABASE groceries;
CREATE DATABASE groceries OWNER groceries TEMPLATE template0 ALLOW_CONNECTIONS false CONNECTION LIMIT 1;
REVOKE CONNECT ON DATABASE groceries FROM PUBLIC;
ALTER DATABASE groceries ALLOW_CONNECTIONS true;
\connect groceries
CREATE EXTENSION pg_stat_statements;
SQL
```

If this sequence fails, stop with traffic frozen. Verify the target state and
resolve the failure before issuing any further reset commands. Keep the
pre-reset and final Heroku archives available. Restore the verified Heroku
archive into the recreated target:

```bash
sudo install -o root -g groceries -m 0750 ops/aws/restore-db.sh /usr/local/bin/restore-db
sudo -u groceries env TMPDIR="$private_dir" /usr/local/bin/restore-db \
  --production groceries "$private_dir/heroku.dump" "$expected_sha256"
```

The restore commits in one transaction. On failure, keep traffic frozen and
investigate before retrying against the verified empty target. Compare the
source and target checks using the rehearsal runbook, including table counts,
sequence values and state, extensions, and view definition and count.
For authenticated reads, restore the same verified final archive into a
separate `groceries_staging_rehearsal_cutover` database on an isolated host.
Follow [the rehearsal procedure](restore-rehearsal.md), including the
socket-only cluster, private storage and blocked SMTP. Boot the same app
release on loopback with its database URL explicitly set to that rehearsal
database and background jobs disabled. Verify the process connects to that
database before logging in with an approved test account and reading its
list. Keep login and refresh token writes on the isolated target. Record
only pass or fail, then dispose of the isolated host and its private copies
under the rehearsal retention procedure.

## Switch the stable API while writes are blocked

Keep Heroku in maintenance. Save the live Heroku proxy as the rollback
profile, following [legacy routing](legacy-routing.md). Use the embedded
production maintenance profile from [host preparation](prepare-production.sh)
for the public `503` during the switch. Build the AWS serving profile from
the production site block in the repository [Caddyfile](Caddyfile), with
`import groceries-production` and the site's upstream replaced by
`reverse_proxy 127.0.0.1:3300`. Remove the old upstream's `header_up Host`
override with that block. Rails supplies CORS in the serving profile. Validate
both files with `caddy validate --adapter caddyfile --config PATH` before
activating the maintenance profile. Keep the serving profile ready to load at
the write gate.

Start `groceries.service` and check the local AWS app and public HTTPS
hostname before removing the maintenance response. Keep public requests
blocked and use only unauthenticated health and preflight probes.
Verify both production browser origins, TLS, absence of duplicate CORS
headers, and rejection of an untrusted origin. Verify the supported browser
bundle points to the stable hostname and that direct Heroku service remains
frozen. Confirm the maintenance response remains in effect publicly.

## Resume writes and verify

After the checks pass and the rollback owner gives the go-ahead, restore the
normal production connection limit and approved grants. Remove the stable
API maintenance response and reload the validated local Puma proxy. Record
the time AWS first accepted production traffic. Check browser login and
token refresh, a list read and edit, and delivery of the approved synthetic
notifications. Verify the edit reached AWS, confirm Heroku remains frozen,
and check monitoring. Remove the synthetic records and retain the final
backup ID, archive digest, validation results and routing evidence.

## Roll back

Before AWS accepts production writes, restore the saved Heroku proxy while
Heroku remains frozen. Verify the stable path points back to Heroku and that
the AWS path cannot accept writes. Restore the saved Heroku formation and job
state and lift maintenance. Check the stable hostname using the approved
account.

After AWS accepts production writes, freeze AWS and verify both backends
reject writes. Preserve a fresh AWS backup. Reconcile all changes since the
final Heroku capture, including auth state, using the reverse-transfer
procedure and validation in the restore rehearsal. Resume Heroku only after
the rollback owner approves the reconciled target and AWS is isolated. Stop
on any mismatch. Retain the original Heroku database and credentials.
