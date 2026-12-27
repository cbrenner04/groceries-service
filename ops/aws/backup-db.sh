#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

read_env_setting() {
  local file=$1 key=$2 line
  [[ -f "$file" && ! -L "$file" && "$(stat -c '%u:%a' -- "$file")" == 0:600 ]] ||
    fail "Expected root-owned mode 0600 configuration file: $file"
  line=$(grep -E "^${key}=" -- "$file" | tail -n 1 || true)
  printf '%s' "${line#"${key}"=}"
}

command=${1:-}
shift || true

label=
timestamp_override=
case "$command" in
  scheduled|check)
    [[ $# -eq 0 ]] || fail "Usage: backup-db.sh $command"
    ;;
  quarterly)
    if [[ $# -eq 2 && "$1" == "--timestamp" ]]; then
      timestamp_override=$2
    elif [[ $# -ne 0 ]]; then
      fail "Usage: backup-db.sh quarterly [--timestamp YYYY-MM-DDTHH:MM:SSZ]"
    fi
    ;;
  manual)
    if [[ $# -eq 1 ]]; then
      label=$1
      [[ "$label" =~ ^[a-z0-9][a-z0-9-]{0,39}$ ]] ||
        fail "Manual backup label must match ^[a-z0-9][a-z0-9-]{0,39}$."
    elif [[ $# -ne 0 ]]; then
      fail "Usage: backup-db.sh manual [LABEL]"
    fi
    ;;
  *)
    fail "Usage: backup-db.sh {scheduled|quarterly|manual [LABEL]|check}"
    ;;
esac

if [[ -n "${CREDENTIALS_DIRECTORY:-}" ]]; then
  credentials_file="${CREDENTIALS_DIRECTORY}/aws"
  [[ -f "$credentials_file" && ! -L "$credentials_file" && -r "$credentials_file" ]] ||
    fail "Missing systemd AWS backup credentials."
elif [[ $EUID -eq 0 ]]; then
  credentials_file=/etc/groceries/backup.credentials
  [[ -f "$credentials_file" && ! -L "$credentials_file" &&
    "$(stat -c '%u:%a' -- "$credentials_file")" == 0:600 ]] ||
    fail "Use a root-owned mode 0600 /etc/groceries/backup.credentials file."
  [[ -n "${DATABASE_URL:-}" ]] || DATABASE_URL=$(read_env_setting /etc/groceries/runtime.env DATABASE_URL)
  [[ -n "${BACKUP_BUCKET:-}" ]] || BACKUP_BUCKET=$(read_env_setting /etc/groceries/backup.env BACKUP_BUCKET)
  [[ -n "${BACKUP_ENVIRONMENT:-}" ]] || BACKUP_ENVIRONMENT=$(read_env_setting /etc/groceries/backup.env BACKUP_ENVIRONMENT)
else
  fail "Run via groceries-backup.service or as root."
fi

unset SECRET_KEY_BASE

local_database='^postgresql:///([a-z][a-z0-9_]{0,62})\?host=/var/run/postgresql$'
[[ "${DATABASE_URL:-}" =~ $local_database ]] ||
  fail "DATABASE_URL must target a local PostgreSQL Unix socket database."
db_name=${BASH_REMATCH[1]}

backup_bucket=${BACKUP_BUCKET:-}
backup_env=${BACKUP_ENVIRONMENT:-}
[[ "$backup_bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]] ||
  fail "Set BACKUP_BUCKET to a valid S3 bucket name."
case "$backup_env" in
  staging)
    [[ "$db_name" == groceries_staging_* ]] ||
      fail "Staging backups must target a groceries_staging_* database."
    ;;
  production)
    [[ "$db_name" != groceries_staging_* ]] ||
      fail "Production backups cannot target a groceries_staging_* database."
    [[ -z "$timestamp_override" ]] ||
      fail "Timestamp overrides are permitted only in staging."
    ;;
  *)
    fail "Set BACKUP_ENVIRONMENT to staging or production."
    ;;
esac

if [[ -n "$timestamp_override" ]]; then
  [[ "$timestamp_override" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] ||
    fail "Timestamp must match YYYY-MM-DDTHH:MM:SSZ."
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
storage_program="$script_dir/backup-storage.py"
if [[ -f "$script_dir/backup/storage.py" ]]; then
  storage_program="$script_dir/backup/storage.py"
fi
[[ -f "$storage_program" ]] || fail "Missing Groceries backup storage program: $storage_program"

state_dir=${STATE_DIRECTORY:-/var/lib/groceries-backup}
if [[ $EUID -eq 0 && ! -d "$state_dir" ]]; then
  install -d -o groceries -g groceries -m 0700 "$state_dir"
fi
lock_file="$state_dir/lock"
if [[ $EUID -eq 0 && ! -e "$lock_file" ]]; then
  install -o groceries -g groceries -m 0600 /dev/null "$lock_file"
fi
exec 9>>"$lock_file"
flock -x 9

work_dir=
cleanup() {
  if [[ -n "$work_dir" ]]; then
    rm -rf -- "$work_dir"
  fi
}
trap cleanup EXIT

run_python() {
  env -i \
    PATH=/usr/bin:/bin \
    AWS_SHARED_CREDENTIALS_FILE="$credentials_file" \
    AWS_CONFIG_FILE=/dev/null \
    AWS_EC2_METADATA_DISABLED=true \
    BOTO_CONFIG=/dev/null \
    /usr/bin/python3 -I "$storage_program" "$@"
}

create_and_verify_dump() {
  if [[ -n "${STATE_DIRECTORY:-}" ]]; then
    work_dir=$(mktemp -d "${STATE_DIRECTORY}/work.XXXXXX")
  else
    work_dir=$(mktemp -d /var/tmp/groceries-backup.XXXXXX)
    if [[ $EUID -eq 0 ]]; then
      chown groceries:groceries "$work_dir"
    fi
  fi
  chmod 0700 "$work_dir"

  dump_file="$work_dir/database.dump"
  toc_file="$work_dir/database.toc"

  if [[ $EUID -eq 0 ]]; then
    runuser -u groceries -- env -i PATH=/usr/lib/postgresql/17/bin:/usr/bin:/bin \
      /usr/lib/postgresql/17/bin/pg_dump \
      --format=custom --compress=6 --no-owner --no-acl \
      --host=/var/run/postgresql --port=5432 --dbname="$db_name" --file="$dump_file"
  else
    env -i PATH=/usr/lib/postgresql/17/bin:/usr/bin:/bin \
      /usr/lib/postgresql/17/bin/pg_dump \
      --format=custom --compress=6 --no-owner --no-acl \
      --host=/var/run/postgresql --port=5432 --dbname="$db_name" --file="$dump_file"
  fi

  [[ -s "$dump_file" ]] || fail "PostgreSQL dump archive is empty."

  env -i PATH=/usr/lib/postgresql/17/bin:/usr/bin:/bin \
    /usr/lib/postgresql/17/bin/pg_restore --list "$dump_file" > "$toc_file"

  grep -Fq '; Archive created at ' "$toc_file" || fail "Archive TOC header is missing."
  grep -Eq '^[0-9]+; [0-9]+ [0-9]+ TABLE DATA public schema_migrations([[:space:]]|$)' "$toc_file" ||
    fail "Archive TOC is missing schema_migrations table data."
  toc_entries=$(grep -Ec '^[0-9]+; ' "$toc_file")
  [[ "$toc_entries" -gt 0 ]] || fail "Archive TOC has no entries."
}

case "$command" in
  check)
    run_python check "$backup_bucket" "$backup_env"
    ;;
  scheduled)
    plan_status=0
    run_python plan-scheduled "$backup_bucket" "$backup_env" || plan_status=$?
    if [[ "$plan_status" -eq 0 ]]; then
      exit 0
    elif [[ "$plan_status" -ne 20 ]]; then
      exit "$plan_status"
    fi
    create_and_verify_dump
    run_python upload "$backup_bucket" "$backup_env" quarterly "$dump_file" "$toc_entries" "" ""
    ;;
  quarterly)
    create_and_verify_dump
    run_python upload "$backup_bucket" "$backup_env" quarterly "$dump_file" "$toc_entries" "" "$timestamp_override"
    ;;
  manual)
    create_and_verify_dump
    run_python upload "$backup_bucket" "$backup_env" manual "$dump_file" "$toc_entries" "$label" ""
    ;;
esac
