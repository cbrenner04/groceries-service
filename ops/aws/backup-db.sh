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
    /usr/bin/python3 -I - "$@" <<'PYTHON'
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

KEEP_QUARTERLY = 4
MAX_QUARTERLY_AGE = timedelta(days=95)
FUTURE_SKEW = timedelta(minutes=5)
QUARTER_MONTHS = (1, 4, 7, 10)
CHUNK_SIZE = 1024 * 1024
HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
QUARTER_RE = re.compile(r"^[0-9]{4}-Q[1-4]$")


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def parse_utc(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("invalid timestamp")
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    return parsed.replace(tzinfo=timezone.utc)


def format_utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def quarter_of(dt):
    return f"{dt.year}-Q{(dt.month - 1) // 3 + 1}"


def s3_client():
    client = boto3.Session(profile_name="default").client(
        "s3",
        region_name="us-east-1",
        endpoint_url="https://s3.us-east-1.amazonaws.com",
        config=Config(
            signature_version="s3v4",
            connect_timeout=10,
            read_timeout=60,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )

    def add_if_none_match(request, **_kwargs):
        request.headers["If-None-Match"] = "*"

    client.meta.events.register("before-sign.s3.PutObject", add_if_none_match)
    return client


def sha256_file(path):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest(), base64.b64encode(digest.digest()).decode("ascii")


def sha256_bytes(data):
    digest = hashlib.sha256(data)
    return digest.hexdigest(), base64.b64encode(digest.digest()).decode("ascii")


def verify_archive_head(s3, bucket, key, expected_size, expected_sha256_hex):
    expected_b64 = base64.b64encode(bytes.fromhex(expected_sha256_hex)).decode("ascii")
    head = s3.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
    return (
        head.get("ServerSideEncryption") == "AES256"
        and head.get("ContentLength") == expected_size
        and head.get("ChecksumSHA256") == expected_b64
    )


def verify_archive_readback(s3, bucket, key, expected_size, expected_sha256_hex):
    if not verify_archive_head(s3, bucket, key, expected_size, expected_sha256_hex):
        return False
    response = s3.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    digest = hashlib.sha256()
    size = 0
    try:
        while True:
            chunk = body.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    finally:
        body.close()
    return size == expected_size and digest.hexdigest() == expected_sha256_hex


def list_verified_quarterly(s3, bucket, environment):
    verified = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix="quarterly/"):
        for item in page.get("Contents", []):
            key = item["Key"]
            if not key.endswith(".verified.json"):
                continue
            try:
                response = s3.get_object(Bucket=bucket, Key=key)
                raw = response["Body"].read()
                manifest = json.loads(raw.decode("utf-8"))
                archive_key = manifest["archive_key"]
                size_bytes = manifest["size_bytes"]
                sha256_hex = manifest["sha256"]
                quarter = manifest["quarter"]
                created_at = parse_utc(manifest["created_at"])
                if (
                    manifest.get("version") != 1
                    or manifest.get("mode") != "quarterly"
                    or manifest.get("environment") != environment
                    or not isinstance(archive_key, str)
                    or not archive_key.startswith("quarterly/")
                    or not archive_key.endswith(".dump")
                    or not isinstance(size_bytes, int)
                    or size_bytes <= 0
                    or not isinstance(sha256_hex, str)
                    or not HEX_SHA256.fullmatch(sha256_hex)
                    or not isinstance(quarter, str)
                    or not QUARTER_RE.fullmatch(quarter)
                ):
                    continue
                if not verify_archive_head(s3, bucket, archive_key, size_bytes, sha256_hex):
                    continue
            except (KeyError, TypeError, ValueError, json.JSONDecodeError, ClientError):
                continue
            verified.append({
                "manifest_key": key,
                "archive_key": archive_key,
                "created_at": created_at,
                "quarter": quarter,
            })
    verified.sort(key=lambda entry: (entry["created_at"], entry["manifest_key"]))
    return verified


def check_freshness(verified, now):
    current_quarter = quarter_of(now)
    if not verified:
        return False, f"Missed quarterly backup: no verified quarterly copies found for {current_quarter}."
    latest = verified[-1]
    age = now - latest["created_at"]
    if latest["quarter"] != current_quarter:
        return (
            False,
            f"Missed quarterly backup: latest verified copy is {latest['quarter']} "
            f"({format_utc(latest['created_at'])}), expected {current_quarter}.",
        )
    if age < -FUTURE_SKEW:
        return False, f"Invalid quarterly backup timestamp in the future: {format_utc(latest['created_at'])}."
    if age > MAX_QUARTERLY_AGE:
        return (
            False,
            f"Missed quarterly backup: latest verified copy ({format_utc(latest['created_at'])}) "
            f"exceeds maximum age of {MAX_QUARTERLY_AGE.days} days.",
        )
    return (
        True,
        f"Verified quarterly backup current ({latest['quarter']}, "
        f"{len(verified)} verified quarterly copies retained).",
    )


def plan_scheduled(bucket, environment):
    s3 = s3_client()
    now = utc_now()
    current_quarter = quarter_of(now)
    verified = list_verified_quarterly(s3, bucket, environment)
    if now.month in QUARTER_MONTHS and now.day == 1:
        if any(entry["quarter"] == current_quarter for entry in verified):
            ok, message = check_freshness(verified, now)
            if ok:
                print(message)
                return 0
            print(message, file=sys.stderr)
            return 1
        return 20
    ok, message = check_freshness(verified, now)
    if ok:
        print(message)
        return 0
    print(message, file=sys.stderr)
    return 1


def run_check(bucket, environment):
    s3 = s3_client()
    now = utc_now()
    verified = list_verified_quarterly(s3, bucket, environment)
    ok, message = check_freshness(verified, now)
    if ok:
        print(message)
        return 0
    print(message, file=sys.stderr)
    return 1


def upload_and_verify(bucket, environment, mode, dump_path, toc_entries, label, timestamp_override):
    s3 = s3_client()
    created_at = parse_utc(timestamp_override) if timestamp_override else utc_now()
    stamp = created_at.strftime("%Y%m%dT%H%M%SZ")
    suffix = secrets.token_hex(4)
    if mode == "manual" and label:
        stem = f"{mode}/{stamp}-{label}-{suffix}"
    else:
        stem = f"{mode}/{stamp}-{suffix}"
    archive_key = f"{stem}.dump"
    manifest_key = f"{stem}.verified.json"

    size_bytes, sha256_hex, sha256_b64 = sha256_file(dump_path)
    with dump_path.open("rb") as handle:
        s3.put_object(
            Bucket=bucket,
            Key=archive_key,
            Body=handle,
            ServerSideEncryption="AES256",
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=sha256_b64,
            Metadata={
                "backup-mode": mode,
                "backup-environment": environment,
                "backup-sha256": sha256_hex,
            },
        )

    if not verify_archive_readback(s3, bucket, archive_key, size_bytes, sha256_hex):
        print("Uploaded backup archive failed S3 verification.", file=sys.stderr)
        return 1

    manifest = {
        "version": 1,
        "mode": mode,
        "environment": environment,
        "created_at": format_utc(created_at),
        "archive_key": archive_key,
        "size_bytes": size_bytes,
        "sha256": sha256_hex,
        "pg_dump_format": "custom",
        "toc_entries": toc_entries,
    }
    if mode == "quarterly":
        manifest["quarter"] = quarter_of(created_at)
    elif label:
        manifest["label"] = label

    manifest_bytes = (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8")
    manifest_sha256_hex, manifest_sha256_b64 = sha256_bytes(manifest_bytes)
    s3.put_object(
        Bucket=bucket,
        Key=manifest_key,
        Body=manifest_bytes,
        ContentType="application/json",
        ServerSideEncryption="AES256",
        ChecksumAlgorithm="SHA256",
        ChecksumSHA256=manifest_sha256_b64,
    )
    if not verify_archive_head(s3, bucket, manifest_key, len(manifest_bytes), manifest_sha256_hex):
        print("Uploaded backup verification manifest failed S3 head check.", file=sys.stderr)
        return 1

    expired = 0
    retained = None
    if mode == "quarterly":
        verified = list_verified_quarterly(s3, bucket, environment)
        if not any(entry["manifest_key"] == manifest_key for entry in verified):
            print("New quarterly backup did not appear in verified S3 listing; skipping rotation.", file=sys.stderr)
            return 1
        if len(verified) > KEEP_QUARTERLY:
            to_expire = verified[:-KEEP_QUARTERLY]
            for entry in to_expire:
                s3.delete_object(Bucket=bucket, Key=entry["manifest_key"])
                s3.delete_object(Bucket=bucket, Key=entry["archive_key"])
                expired += 1
        retained = min(len(verified), KEEP_QUARTERLY)
        print(
            f"Verified {mode} backup {archive_key} ({size_bytes} bytes, sha256={sha256_hex[:12]}..., "
            f"{retained} verified quarterly copies retained, {expired} expired)."
        )
    else:
        print(f"Verified {mode} backup {archive_key} ({size_bytes} bytes, sha256={sha256_hex[:12]}...).")
    return 0


def main():
    action = sys.argv[1]
    try:
        if action == "plan-scheduled":
            return plan_scheduled(sys.argv[2], sys.argv[3])
        if action == "check":
            return run_check(sys.argv[2], sys.argv[3])
        if action == "upload":
            return upload_and_verify(
                bucket=sys.argv[2],
                environment=sys.argv[3],
                mode=sys.argv[4],
                dump_path=Path(sys.argv[5]),
                toc_entries=int(sys.argv[6]),
                label=sys.argv[7],
                timestamp_override=sys.argv[8],
            )
        print(f"Unknown backup action: {action}", file=sys.stderr)
        return 1
    except (BotoCoreError, ClientError, OSError, ValueError) as exc:
        print(f"Backup storage operation failed: {type(exc).__name__}.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
PYTHON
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
