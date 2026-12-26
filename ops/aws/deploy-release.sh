#!/usr/bin/env bash
set +x
set -euo pipefail
umask 022

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

usage() {
  cat >&2 <<'USAGE'
Usage:
  sudo deploy-release.sh [--simulate-readiness-failure] ARTIFACT_DIR COMMIT SHA256 STAGING_RUN_ID RELEASE_ARTIFACT_ID
USAGE
  exit 2
}

simulate_failure=false
if [[ "${1:-}" == "--simulate-readiness-failure" ]]; then
  simulate_failure=true
  shift
fi

[[ $# -eq 5 ]] || usage
artifact=$1
commit=$2
checksum=$3
staging_run_id=$4
release_artifact_id=$5

[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "COMMIT must be a 40-character commit SHA."
[[ "$checksum" =~ ^[0-9a-f]{64}$ ]] || fail "SHA256 must be a 64-character SHA-256 hex digest."
[[ "$staging_run_id" =~ ^[1-9][0-9]{0,29}-[1-9][0-9]{0,8}$ && ${#staging_run_id} -le 40 ]] ||
  fail "STAGING_RUN_ID must be the GitHub run ID and attempt joined by a hyphen."
[[ "$release_artifact_id" =~ ^[1-9][0-9]*$ ]] || fail "RELEASE_ARTIFACT_ID must be a numeric GitHub artifact ID."
[[ $EUID -eq 0 ]] || fail "Run the release deployer as root."

. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && "$(dpkg --print-architecture)" == amd64 ]] ||
  fail "The AWS release requires Ubuntu 24.04 x86-64."
[[ -r /etc/groceries/runtime.env ]] || fail "Bootstrap the host before deploying a release."

root=/opt/groceries
release="$root/releases/$commit"
unit_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
[[ -f "$unit_dir/groceries.service" && -f "$unit_dir/health-check.sh" ]] ||
  fail "Required host files (groceries.service, health-check.sh) are missing beside deploy-release.sh."

exec 9>/run/lock/groceries-install-release.lock
flock 9

forbidden_env='^[[:space:]]*(export[[:space:]]+)?'
forbidden_env+='(SENTRY_[A-Z0-9_]*|NEW_?RELIC_[A-Z0-9_]*|NRCONFIG|PAPERTRAIL_[A-Z0-9_]*)[[:space:]]*='
if grep -Eiq "$forbidden_env" /etc/groceries/runtime.env; then
  fail "Omit New Relic, Sentry and Papertrail settings from /etc/groceries/runtime.env on AWS."
fi
if grep -Riq '^[[:space:]]*[^#[:space:]].*papertrailapp\.com' \
  /etc/rsyslog.conf /etc/rsyslog.d /etc/log_files.yml 2>/dev/null; then
  fail "Remove Papertrail syslog forwarding from the AWS host."
fi

database_line=$(grep -m1 '^DATABASE_URL=' /etc/groceries/runtime.env || true)
database_url=${database_line#DATABASE_URL=}
local_database='^postgresql:///([a-z][a-z0-9_]{0,62})\?host=/var/run/postgresql$'
[[ "$database_url" =~ $local_database ]] ||
  fail "DATABASE_URL in /etc/groceries/runtime.env must use the local peer socket."
db_name=${BASH_REMATCH[1]}

if [[ "$simulate_failure" == true ]]; then
  [[ "$db_name" =~ ^groceries_staging_[a-z0-9][a-z0-9_]{0,39}$ ]] ||
    fail "--simulate-readiness-failure is permitted only on disposable staging hosts."
fi

work_dir=$(mktemp -d "$root/.deploy.XXXXXX")
trap 'rm -rf -- "$work_dir"' EXIT

# Verify the release archive and unpack into a versioned directory before touching the running revision.
[[ -f "$artifact/release.tar.gz" && -f "$artifact/COMMIT" ]] ||
  fail "Artifact directory is missing release.tar.gz or COMMIT."
cp -- "$artifact/release.tar.gz" "$work_dir/release.tar.gz"
(
  cd "$work_dir"
  printf '%s  release.tar.gz\n' "$checksum" | sha256sum --check --strict >/dev/null
)
[[ "$(<"$artifact/COMMIT")" == "$commit" ]] || fail "The artifact commit does not match the selected commit."

if [[ -d "$release" ]]; then
  [[ "$(<"$release/COMMIT")" == "$commit" && "$(<"$release/SHA256")" == "$checksum" ]] ||
    fail "An installed release already uses commit $commit with different contents."
else
  mkdir -m 0755 "$work_dir/release"
  tar -xzf "$work_dir/release.tar.gz" --no-same-owner --no-same-permissions -C "$work_dir/release"
  [[ "$(<"$work_dir/release/COMMIT")" == "$commit" && -x "$work_dir/release/ruby/bin/ruby" &&
    -f "$work_dir/release/app/config.ru" ]] || fail "The release archive has unexpected contents."
  printf '%s\n' "$checksum" > "$work_dir/release/SHA256"
  mv -T -- "$work_dir/release" "$release"
fi

# Verify local PostgreSQL isolation and reject unapplied schema migrations before switching revisions.
systemctl is-active --quiet postgresql@17-main.service || fail "PostgreSQL 17 service is not active."
psql_groceries() {
  runuser -u groceries -- env -i PGDATABASE="$db_name" PGHOST=/var/run/postgresql PGCONNECT_TIMEOUT=3 \
    psql --no-psqlrc --no-password --tuples-only --no-align --set ON_ERROR_STOP=1 "$@"
}

listen_addresses=$(psql_groceries --command 'SHOW listen_addresses') ||
  fail "Could not query PostgreSQL as groceries over the local socket."
[[ "$listen_addresses" == localhost ]] || fail "PostgreSQL must listen only on localhost."

has_schema_migrations=$(psql_groceries --command "SELECT to_regclass('public.schema_migrations') IS NOT NULL") ||
  fail "Could not inspect schema_migrations in $db_name."

if [[ "$has_schema_migrations" == t ]]; then
  applied_file="$work_dir/applied-migrations"
  psql_groceries --command 'SELECT version FROM public.schema_migrations ORDER BY version' > "$applied_file" ||
    fail "Could not read applied versions from public.schema_migrations."
  python3 - "$release/app/db/migrate" "$applied_file" <<'PYTHON'
import re
import sys
from pathlib import Path

migrate_dir, applied_path = Path(sys.argv[1]), Path(sys.argv[2])
applied = {line.strip() for line in applied_path.read_text(encoding="utf-8").splitlines() if line.strip()}
expected = []
if migrate_dir.is_dir():
    for entry in sorted(migrate_dir.iterdir()):
        if not entry.is_file() or entry.suffix != ".rb":
            continue
        match = re.match(r"^([0-9]+)_", entry.name)
        if not match:
            sys.exit(f"Unexpected migration filename in release: {entry.name}")
        expected.append(match.group(1))
pending = [version for version in expected if version not in applied]
if pending:
    sys.exit(
        f"Release has unapplied schema migrations ({', '.join(pending)}). "
        "Review and apply schema changes separately before activating this release."
    )
PYTHON
else
  table_count=$(psql_groceries --command \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'") ||
    fail "Could not count public tables in $db_name."
  [[ "$table_count" == 0 ]] ||
    fail "Database $db_name has $table_count public tables without schema_migrations; refusing activation."
fi

point_link() {
  local target=$1 link=$2
  ln -s -- "$target" "$work_dir/$link"
  mv -Tf -- "$work_dir/$link" "$root/$link"
}

check_cors() {
  local origin=$1 expect_allowed=$2 headers="$work_dir/cors-headers" code
  code=$(curl -q --noproxy '*' --silent --max-time 5 --output /dev/null --dump-header "$headers" \
    --header 'X-Forwarded-Proto: https' --header "Origin: $origin" \
    --write-out '%{http_code}' http://127.0.0.1:3300/lists) || return 1
  [[ "$code" == 401 ]] || return 1
  if [[ "$expect_allowed" == true ]]; then
    grep -Fqi "access-control-allow-origin: $origin" "$headers" || return 1
  else
    ! grep -qi '^access-control-allow-origin:' "$headers" || return 1
  fi
}

verify_readiness() {
  local force_fail=$1 attempt pid hc_out allowed_origins origin
  systemctl restart groceries.service || return 1
  if [[ "$db_name" == groceries ]]; then
    allowed_origins=(https://groceries-app.com https://www.groceries-app.com)
  else
    allowed_origins=(https://staging.groceries-app.com)
  fi

  for ((attempt = 0; attempt < 45; attempt++)); do
    if systemctl is-active --quiet groceries.service &&
      systemctl is-active --quiet postgresql@17-main.service; then
      pid=$(systemctl show --property MainPID --value groceries.service)
      if [[ "$pid" =~ ^[1-9][0-9]*$ && -r "/proc/$pid/environ" ]] &&
        grep -zFxq 'NEW_RELIC_AGENT_ENABLED=false' "/proc/$pid/environ" &&
        ! grep -zEiq '^(SENTRY_[A-Z0-9_]*|NEW_?RELIC_LICENSE_KEY|NRCONFIG|PAPERTRAIL_[A-Z0-9_]*)=' \
          "/proc/$pid/environ"; then
        hc_out=$(runuser -u groceries -- env -i PATH=/usr/bin:/bin DATABASE_URL="$database_url" \
          /usr/local/libexec/groceries/health-check 2>/dev/null) || hc_out=
        if [[ "$hc_out" == heartbeat_ok ]]; then
          for origin in "${allowed_origins[@]}"; do
            check_cors "$origin" true || return 1
          done
          check_cors https://untrusted.example false || return 1
          if [[ "$force_fail" == true ]]; then
            printf 'Simulated readiness failure triggered after activating release %s.\n' "$commit" >&2
            return 1
          fi
          return 0
        fi
      fi
    fi
    sleep 1
  done
  return 1
}

install -d -m 0755 /usr/local/libexec/groceries
install -o root -g root -m 0755 "$unit_dir/health-check.sh" /usr/local/libexec/groceries/health-check
install -o root -g root -m 0644 "$unit_dir/groceries.service" /etc/systemd/system/groceries.service
install -d -o root -g root -m 0755 /etc/systemd/system/groceries.service.d
cat > "$work_dir/telemetry.conf" <<'UNIT'
[Service]
Environment=NEW_RELIC_AGENT_ENABLED=false
UnsetEnvironment=SENTRY_DSN NEW_RELIC_LICENSE_KEY NRCONFIG PAPERTRAIL_API_TOKEN
UNIT
install -o root -g root -m 0644 "$work_dir/telemetry.conf" /etc/systemd/system/groceries.service.d/telemetry.conf
systemctl daemon-reload

prior=$(readlink "$root/current" || true)
prior_commit=
if [[ -n "$prior" && -r "$root/$prior/COMMIT" ]]; then
  prior_commit=$(<"$root/$prior/COMMIT")
fi

point_link "releases/$commit" current

if ! verify_readiness "$simulate_failure" || ! systemctl enable groceries.service; then
  if [[ -n "$prior" && "$prior" != "releases/$commit" ]]; then
    point_link "$prior" current
    if ! verify_readiness false; then
      fail "Release $commit failed readiness checks and prior release ${prior_commit:-$prior} did not recover."
    fi
    fail "Release $commit failed readiness checks; rolled back to prior release ${prior_commit:-$prior} without modifying the database."
  elif [[ -z "$prior" ]]; then
    systemctl stop groceries.service || true
    rm -f -- "$root/current"
    fail "Release $commit failed readiness checks."
  else
    if [[ "$simulate_failure" == true ]]; then
      verify_readiness false ||
        fail "Simulated failure on already-running release $commit did not recover cleanly."
    fi
    fail "Release $commit failed readiness checks; running commit remains ${prior_commit:-$commit}."
  fi
fi

if [[ -n "$prior" && "$prior" != "releases/$commit" ]]; then
  point_link "$prior" previous
fi

run_number=${staging_run_id%-*}
run_attempt=${staging_run_id##*-}
deployed_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
python3 - "$work_dir/release-identity.json" \
  "$staging_run_id" "$run_number" "$run_attempt" "$release_artifact_id" \
  "$commit" "$checksum" "${prior_commit:-}" "$deployed_at" <<'PYTHON'
import json
import sys
from pathlib import Path

out_path, run_id, run_num, run_att, art_id, commit, sha, prev, deployed_at = sys.argv[1:]
payload = {
    "staging_run_id": run_id,
    "staging_run_number": run_num,
    "staging_run_attempt": run_att,
    "release_artifact_id": art_id,
    "service_commit": commit,
    "release_sha256": sha,
    "previous_commit": prev or None,
    "deployed_at_utc": deployed_at,
}
Path(out_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PYTHON
install -d -o root -g root -m 0700 /etc/groceries
install -o root -g root -m 0644 "$work_dir/release-identity.json" /etc/groceries/release-identity.json

printf 'Activated release %s (artifact=%s staging_run=%s previous=%s).\n' \
  "$commit" "$release_artifact_id" "$staging_run_id" "${prior_commit:-none}"
