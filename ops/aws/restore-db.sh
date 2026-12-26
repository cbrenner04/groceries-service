#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

production=false
if [[ "${1:-}" == --production ]]; then
  production=true
  shift
fi

[[ $# -eq 3 ]] || fail "Usage: restore-db.sh [--production] DATABASE ARCHIVE SHA256"
database=$1
archive=$2
expected_digest=$3
if [[ "$production" == true ]]; then
  [[ "$database" == groceries ]] || fail "Production mode requires the groceries database."
  for unit in groceries.service groceries-backup.timer groceries-backup.service; do
    [[ "$(systemctl show --property=ActiveState --value "$unit")" == inactive ]] ||
      fail "Confirm $unit is inactive before a production restore."
  done
else
  [[ "$database" =~ ^groceries_staging_rehearsal_[a-z0-9_]{1,35}$ ]] ||
    fail "The database must have a groceries_staging_rehearsal_* name."
fi
[[ "$expected_digest" =~ ^[a-f0-9]{64}$ ]] || fail "Expected a lowercase SHA-256 digest."
[[ -f "$archive" && ! -L "$archive" && -s "$archive" ]] || fail "Expected a regular, nonempty archive."
[[ "$(id -un)" == groceries ]] || fail "Run as the groceries Unix account."

work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
# Check the same private copy that pg_restore reads.
cp -- "$archive" "$work_dir/archive"
checksum=$(sha256sum < "$work_dir/archive")
[[ "${checksum%% *}" == "$expected_digest" ]] || fail "Archive checksum mismatch."

pg_bin=/usr/lib/postgresql/17/bin
if ! env -i "$pg_bin/pg_restore" --format=custom --list "$work_dir/archive" \
  >"$work_dir/toc" 2>"$work_dir/diagnostics"; then
  fail "Could not list the PostgreSQL custom archive."
fi
# PostgreSQL requires an administrator to install and own pg_stat_statements.
# Keep the preinstalled extension and restore application extensions normally.
awk '!/^[0-9]+; [0-9]+ [0-9]+ EXTENSION - pg_stat_statements([[:space:]]|$)/ &&
     !/^[0-9]+; [0-9]+ [0-9]+ COMMENT - EXTENSION ("pg_stat_statements"|pg_stat_statements)([[:space:]]|$)/' \
  "$work_dir/toc" >"$work_dir/restore.toc"
if ! env -i "$pg_bin/pg_restore" --format=custom --no-owner --no-acl --no-tablespaces \
  --use-list="$work_dir/restore.toc" --file="$work_dir/restore.sql" "$work_dir/archive" \
  2>"$work_dir/diagnostics"; then
  fail "Could not read the PostgreSQL custom archive."
fi

# Run the guard and restore in one transaction and serialize concurrent restores.
# Render the complete archive before starting psql so an incomplete stream cannot commit.
if ! env -i "$pg_bin/psql" --no-psqlrc --no-password --quiet --set=ON_ERROR_STOP=1 \
  --host=/var/run/postgresql --port=5432 --username=groceries --dbname="$database" \
  --set="production=$production" --single-transaction --file=- --file="$work_dir/restore.sql" >"$work_dir/diagnostics" 2>&1 <<'SQL'
SET LOCAL groceries.production_restore = :'production';

DO $guard$
DECLARE
  production boolean := current_setting('groceries.production_restore')::boolean;
BEGIN
  IF current_setting('server_version_num')::integer NOT BETWEEN 170000 AND 179999
     OR (production AND current_setting('listen_addresses') <> 'localhost')
     OR (NOT production AND (current_setting('cluster_name') <> 'groceries_restore_rehearsal'
                            OR current_setting('listen_addresses') <> ''))
     OR inet_server_addr() IS NOT NULL
     OR NOT pg_try_advisory_xact_lock(901703)
  THEN
    RAISE EXCEPTION 'Target is not an idle, local PostgreSQL 17 cluster for this restore mode.';
  END IF;

  IF NOT EXISTS (
       SELECT FROM pg_database
       WHERE datname = current_database() AND datdba = current_user::regrole
         AND (NOT production OR (datname = 'groceries' AND datconnlimit = 1))
         AND NOT EXISTS (
           SELECT FROM aclexplode(coalesce(datacl, acldefault('d', datdba)))
           WHERE grantee = 0 AND privilege_type = 'CONNECT'
         )
     )
     OR EXISTS (
       SELECT FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()
     )
     OR EXISTS (
       SELECT FROM pg_namespace WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'public', 'pg_toast')
     )
     OR NOT EXISTS (
       SELECT FROM pg_extension WHERE extname = 'pg_stat_statements' AND extnamespace = 'public'::regnamespace
     )
     OR EXISTS (SELECT FROM pg_extension WHERE extname NOT IN ('plpgsql', 'pg_stat_statements'))
     OR EXISTS (
       SELECT FROM pg_depend AS object
       WHERE object.refclassid = 'pg_namespace'::regclass AND object.refobjid = 'public'::regnamespace
         AND NOT EXISTS (
           SELECT FROM pg_extension AS stats
           WHERE stats.extname = 'pg_stat_statements'
             AND ((object.classid = 'pg_extension'::regclass AND object.objid = stats.oid) OR EXISTS (
               SELECT FROM pg_depend AS member
               WHERE (member.classid, member.objid) = (object.classid, object.objid)
                 AND member.refclassid = 'pg_extension'::regclass
                 AND member.refobjid = stats.oid AND member.deptype = 'e'
             ))
         )
     )
     OR EXISTS (SELECT FROM pg_largeobject_metadata)
     OR EXISTS (SELECT FROM pg_foreign_server)
     OR EXISTS (SELECT FROM pg_event_trigger)
     OR EXISTS (SELECT FROM pg_publication)
  THEN
    RAISE EXCEPTION 'Target is not an empty, restricted database owned by groceries.';
  END IF;
END
$guard$;
SQL
then
  # Details from pg_restore or psql can contain private row values.
  if grep -Fq 'Target is not an ' "$work_dir/diagnostics"; then
    fail "Restore refused: the target must be isolated, idle, restricted, and empty."
  fi
  fail "Restore failed and the transaction was rolled back."
fi

printf 'Restore committed to %s.\n' "$database"
