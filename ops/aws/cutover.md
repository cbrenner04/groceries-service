# Move production writes to AWS

## Confirm readiness

The production target is the PostgreSQL 17 database `groceries` on the
`groceries-production` Lightsail instance in `us-east-1`. The stable API
`api.groceries-app.com` currently proxies to `cjb-groceries.herokuapp.com`.
Supported browser builds use the stable name. Clients that still hard-code
the Heroku hostname are retired for this cutover. Keep that hostname and its
data available for rollback under maintenance.

The [selected staging run](https://github.com/cbrenner04/groceries-service/actions/runs/51983795968)
and [production deployment](https://github.com/cbrenner04/groceries-service/actions/runs/52000926504)
record the same release. Check the running host again over pinned SSH:

- Staging run and attempt `51983795968-1`
- Artifact `17925618852`
- Commit `4b3e4b525da44e3c11dfc4d9df51e86c4da913cd`
- SHA-256 `b73a2f7dd4f1d6424933662a2dbbd7396a0a800703023beb6b02c33e8bcd5ae9`

Compare `/etc/groceries/release-identity.json` and the `COMMIT` and `SHA256`
files under `/opt/groceries/current` with the
[capacity trial](capacity.md). Check the production Caddy upstream and save
the exact live Caddyfile, Heroku dyno formation and scheduled jobs for rollback.
Record the named rollback owner, the approved window and its cutoff. Budget
from the [restore rehearsal](restore-rehearsal.md) and include time for the
routing and smoke checks.

Confirm SES, the outage and recovery notifications, and database recovery
evidence. Route 53 publishes `v=DMARC1; p=none` at
`_dmarc.groceries-app.com`. Check public DNS and the received authentication
results for both SES senders and the Mailgun rollback path using the approved
inbox and the [mail runbook](check-email.md). Record inbox receipt and aligned
DMARC PASS for all three messages. Keep the source app, add-on and Mailgun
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
and an already-restored target. The service-state check was exercised with
simulated systemd responses. Confirm the real service state on the host
before running the restore.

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

Run on the pinned production host. Confirm the existing target belongs to
`groceries`, has no application objects or sessions, and is still unreachable
from either public API path. Record the original connection limit and CONNECT
grants before applying maintenance settings. Keep the archive and the
temporary working files in a private mode-0700 directory on encrypted
storage owned by `groceries`.

```bash
sudo systemctl stop groceries.service groceries-backup.timer
sudo -u postgres psql -X -v ON_ERROR_STOP=1 --dbname=groceries \
  -c 'REVOKE CONNECT ON DATABASE groceries FROM PUBLIC' \
  -c 'ALTER DATABASE groceries CONNECTION LIMIT 1' \
  -c 'CREATE EXTENSION IF NOT EXISTS pg_stat_statements'
sudo install -o root -g groceries -m 0750 ops/aws/restore-db.sh /usr/local/bin/restore-db
sudo -u groceries env TMPDIR="$private_dir" /usr/local/bin/restore-db \
  --production groceries "$private_dir/heroku.dump" "$expected_sha256"
```

The restore commits in one transaction. On failure, keep traffic frozen and
investigate before retrying against the verified empty target. Compare the
source and target checks using the rehearsal runbook, including table counts,
sequence values and state, extensions, and view definition and count.
Verify authenticated reads using an isolated copy of the restored database
with the same application release and approved test data, without public
ingress or outbound mail. Login and token renewal can write token state.
Keep them off the final production database until the write gate. Record
pass or fail for each check without recording private sample values.

## Switch the stable API while writes are blocked

Keep Heroku in maintenance. Prepare a Caddy production profile whose upstream
is `127.0.0.1:3300` and whose public route initially responds with maintenance.
Validate both the maintenance and serving configurations with Caddy. Preserve
the previous Heroku proxy file. Activate the local profile with the public
maintenance response in place.

Start `groceries.service` and check the local AWS app and public HTTPS
hostname before removing the maintenance response. While bringing Puma up for these checks, keep public
requests blocked and use only unauthenticated health and preflight probes.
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
