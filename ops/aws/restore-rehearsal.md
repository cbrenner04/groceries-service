# PostgreSQL transfer rehearsal

## Isolate the target

Use a dedicated Ubuntu 24.04 Lightsail instance in `us-east-1` with the
production `micro_3_0` bundle. Tag it with
`groceries-environment=restore-rehearsal` and a unique rehearsal ID. Create a
throwaway operator SSH key. Restrict Lightsail ingress to TCP 22 from the
operator's current IPv4 /32 and disable IPv6. Pin the instance's Ed25519 host
key from a write-once S3 enrollment object, using the existing
`staging-host-key.py` launch helper with a dedicated private bucket. Verify
the pin with strict SSH before sending files.

Install PostgreSQL 17 and Ubuntu's `python3-boto3` package. Use the PostgreSQL
APT repository and signing key from `bootstrap-host.sh`. Configure PostgreSQL
for Unix socket access and set the rehearsal cluster name.

```bash
sudo pg_conftool 17 main set listen_addresses ''
sudo pg_conftool 17 main set cluster_name groceries_restore_rehearsal
sudo systemctl restart postgresql@17-main
sudo -u postgres psql -XAt -d postgres -c "SHOW listen_addresses; SHOW cluster_name;"
sudo ss -H -ltn '( sport = :80 or sport = :443 or sport = :3300 or sport = :5432 )'
```

Expect an empty listen address, `groceries_restore_rehearsal`, and no output
from `ss`. Create the `groceries` Unix account and matching PostgreSQL login
with peer authentication and no administrative privileges. Give the account
a mode-0700 working directory on encrypted storage. Block outbound SMTP
(TCP 25, 465, 587, 2525) and reapply and verify that block after a reboot.
Use no DNS record, web server, Rails process, feature runner, or mail sender
on this host.

Use a separate, private, versioned S3 bucket with all public-access blocks
and SSE-S3. Give the host a temporary identity scoped to the rehearsal
backup objects. Keep administrative credentials off the host and the archive,
temporary credentials, and SQL diagnostics out of Git and workflow logs.

## Restore the Heroku archive

Capture the authorized `DATABASE` backup and record its exact backup ID.
Transfer it directly to the rehearsal host over HTTPS using the short-lived
backup URL. Pipe the URL into `curl --config -` over pinned SSH so the
signed URL stays out of arguments and logs. Record the SHA-256 of the
received archive before starting the restore. Use PostgreSQL 17 tools.

Configure `shared_preload_libraries = 'pg_stat_statements'` on the rehearsal
cluster and restart it before restoring. Suppress server-side statement
diagnostics on the rehearsal cluster with `log_min_error_statement = panic`,
`log_min_messages = fatal`, and `log_parameter_max_length_on_error = 0`.
Keep client diagnostics in protected temporary storage.

On the host, create an empty database from `template0` for each restore.
Install `pg_stat_statements` as the administrator. The restore leaves this
extension in place and installs the archive's application extensions,
including `pgcrypto`, as the database owner.

```bash
target=groceries_staging_rehearsal_heroku
sudo -u postgres createdb --template=template0 --owner=groceries "$target"
sudo -u postgres psql -X -v ON_ERROR_STOP=1 --dbname="$target" \
  -c "REVOKE CONNECT ON DATABASE $target FROM PUBLIC; CREATE EXTENSION pg_stat_statements;"
sudo install -o root -g groceries -m 0750 ops/aws/restore-db.sh /usr/local/bin/restore-db
sudo -u groceries env TMPDIR=/var/lib/groceries-rehearsal /usr/local/bin/restore-db \
  "$target" /var/lib/groceries-rehearsal/heroku.dump "$expected_sha256"
```

The script verifies the archive digest and checks target ownership, active
sessions and object catalogs before loading anything. The target must be
socket-only, use the rehearsal cluster name, and contain only the approved
extensions and baseline objects. The guard and restore share a transaction.
On failure, keep traffic isolated, recheck the archive and extensions, and
retry only against an empty, restricted target.

## Compare the source and restores

Save the following as `checks.sql` in a mode-0700 operator directory. Run it
against the Heroku source and both AWS restores. The rehearsal uses a read-only
snapshot per connection. For cutover, capture the final backup and source
checks while writes are frozen. Stop on a mismatch. If Heroku writes occurred
between the rehearsal capture and the source check, obtain a fresh backup and
repeat the comparison.

Store the comparison files with mode 0600, compare their `check:` lines with
`cmp -s`, and record only which checks passed. Treat digests of sample reads
as private. The two samples exercise active-list memberships and items
without exporting rows.

```sql
\set ON_ERROR_STOP on
\pset tuples_only on
\pset format unaligned
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';

SELECT format('SELECT %L, count(*) FROM %I.%I', 'check:table:' || tablename, schemaname, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename COLLATE "C"
\gexec

SELECT 'check:sequences', count(*) FROM pg_sequences WHERE schemaname = 'public';
SELECT format('SELECT %L, last_value, is_called FROM %I.%I',
              'check:sequence:' || sequencename, schemaname, sequencename)
FROM pg_sequences WHERE schemaname = 'public' ORDER BY sequencename COLLATE "C"
\gexec

SELECT format('SELECT %L, count(*), encode(sha256(convert_to(pg_get_viewdef(%L::regclass), %L)), %L) FROM %I.%I',
              'check:view:' || c.relname, format('%I.%I', n.nspname, c.relname),
              'UTF8', 'hex', n.nspname, c.relname)
FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind = 'v'
  AND NOT EXISTS (
    SELECT FROM pg_depend AS d
    WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
  )
ORDER BY c.relname COLLATE "C"
\gexec

SELECT 'check:extension', extname FROM pg_extension ORDER BY extname COLLATE "C";
SELECT 'check:read:memberships', count(*),
       encode(sha256(convert_to(coalesce(jsonb_agg(to_jsonb(sample) ORDER BY sample.id)::text, ''), 'UTF8')), 'hex')
FROM (
  SELECT m.* FROM public.users_lists AS m
  JOIN public.active_lists AS l ON l.id = m.list_id
  JOIN public.users AS u ON u.id = m.user_id
  ORDER BY m.id LIMIT 10
) AS sample;

SELECT 'check:read:items', count(*),
       encode(sha256(convert_to(coalesce(jsonb_agg(to_jsonb(sample) ORDER BY sample.id)::text, ''), 'UTF8')), 'hex')
FROM (
  SELECT i.* FROM public.list_items AS i
  JOIN public.active_lists AS l ON l.id = i.list_id
  ORDER BY i.id LIMIT 10
) AS sample;
COMMIT;
```

Run the source check with `heroku pg:psql DATABASE -a cjb-groceries -f checks.sql`.
Run the AWS checks under the `groceries` account over the local socket with
`psql -X -v ON_ERROR_STOP=1 --dbname="$target" -f checks.sql`. Redirect
stdout and stderr to protected files.

## Recover from S3

Install the existing `backup-db.sh` on the rehearsal host. Supply a
root-owned, mode-0600 `/etc/groceries/backup.credentials` file for a temporary
identity that can read and conditionally write only this run's manual backup
objects. Use a separate bucket so ordinary staging and production credentials
cannot read the archive.

```bash
sudo env DATABASE_URL='postgresql:///groceries_staging_rehearsal_heroku?host=/var/run/postgresql' \
  BACKUP_BUCKET="$bucket" BACKUP_ENVIRONMENT=staging \
  /usr/local/bin/backup-db manual "$run_label"
```

Record the archive key printed by the job. Download its paired
`.verified.json` manifest and archive into protected storage using scoped
credentials. For example, use the following on an authorized operator
station with an encrypted private working directory.

```bash
umask 077
aws s3api get-object --bucket "$bucket" --key "${key%.dump}.verified.json" verified.json >/dev/null
aws s3api get-object --bucket "$bucket" --key "$key" --checksum-mode ENABLED archive.dump >object.json
jq -e --arg key "$key" '.archive_key == $key and .mode == "manual"' verified.json >/dev/null
jq -e '.ServerSideEncryption == "AES256"' object.json >/dev/null
expected_sha256=$(jq -er '.sha256 | select(test("^[a-f0-9]{64}$"))' verified.json)
printf '%s  archive.dump\n' "$expected_sha256" | sha256sum --check --status
```

Copy the verified archive to the host over pinned SSH and give only
`groceries` read access. Use the same restore command with a second empty
database, then compare its results to the original source checks. Use these
same commands on a new isolated host to recover a selected backup. For a
quarterly backup, check for `mode == "quarterly"` in the manifest. Leave the
backup and manifest in their original storage during recovery.

## Rehearse reversal and dispose of the copies

For a live rollback, follow the cutover runbook. Before any AWS production
writes, routing can revert to Heroku. After AWS has accepted writes, freeze
writes and reconcile them before restoring or changing routing. Keep one
writer throughout.

For the rehearsal, use a newly provisioned PostgreSQL 17 Heroku add-on on a
separate app in maintenance mode with no dynos. Turn on query-log blocking
when provisioning. Confirm the app and add-on identities, PostgreSQL version
and empty application schema. Use only the new add-on's credentials and
`sslmode=verify-full` with the AWS RDS CA bundle. Provide credentials through
a protected libpq configuration or environment.

Take a fresh dump from the AWS restore. List its archive entries and omit the
`pg_stat_statements` extension and comment if Heroku already provides the
extension. Omit the `pgcrypto` extension comment when Heroku manages its
ownership. Preserve the extension creation entry if it is absent. Restore
without ownership or grant changes and compare the same source checks.

```bash
pg_dump --host=/var/run/postgresql --format=custom --no-owner --no-acl \
  --dbname=groceries_staging_rehearsal_s3 --file=reverse.dump
pg_restore --list reverse.dump >reverse.toc
# Filter the provider-managed extension entries described above before proceeding.
pg_restore --dbname="$reverse_db" --no-password --single-transaction \
  --no-owner --no-acl --no-tablespaces --use-list=reverse.toc reverse.dump
```

After verification, revoke the scoped AWS key and remove the isolated AWS
host, temporary SSH key and dedicated bucket. Explicitly purge all versions
of that run's S3 archive, manifest and enrollment object before deleting the
bucket. Dispose of the temporary Heroku app and its only add-on after
rechecking their identities. Remove local check files, credentials and any
temporary transfers. The source capture stays in existing Heroku backup
retention. Keep normal quarterly and production backup retention in place.

## December 26, 2026 rehearsal

| Operation | Elapsed |
| --- | ---: |
| Heroku logical capture | 7 s |
| Scoped download to Lightsail | 1 s |
| First PostgreSQL 17 restore | 0.449 s |
| Source and first-target comparison | 4 s |
| Manual S3 backup with read-back verification | 2 s |
| S3 download and independent checksum verification | 0.530 s |
| Second PostgreSQL 17 restore | 0.437 s |
| Fresh AWS dump for rollback | 0.337 s |
| Reverse transfer and restore to Heroku over verified TLS | 0.527 s |
| Reverse target validation | 0.123 s |

All three targets matched the source across 10 table counts, extension
presence, the definition and row count of `active_lists`, and both sample
reads. The public schema had no sequences. The restore tool rejected the
production database name, a nonempty rehearsal database and an empty
database with an active session. No client traffic or feature runner used
the rehearsal data.

The forward database work took about **13 seconds** at the rehearsed size.
Allow an initial **5-minute maintenance window** for cutover planning, once
the targets, release and rollback path are ready. This budget includes
freezing writes, smoke checks and routing work that the database-only
rehearsal did not time. Recheck the estimate if the database grows or the
cutover routing checks require more time.

Cleanup confirmed no rehearsal host, disk, snapshot, SSH key, backup identity,
S3 bucket or object version remained. The disposable Heroku app and database
were removed. The production Heroku endpoint returned `401` and the AWS
production endpoint returned its expected `503` maintenance response.
