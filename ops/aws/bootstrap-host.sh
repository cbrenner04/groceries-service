#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

database=${1:-groceries}
[[ $# -le 1 && "$database" =~ ^[a-z][a-z0-9_]{0,62}$ ]] || fail "Usage: sudo bootstrap-host.sh [DATABASE_NAME]"
[[ $EUID -eq 0 ]] || fail "Run bootstrap as root."
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && "$(dpkg --print-architecture)" == amd64 ]] ||
  fail "The AWS release requires Ubuntu 24.04 x86-64."

exec 9>/run/lock/groceries-bootstrap.lock
flock 9
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl openssl postgresql-common

key_dir=/usr/share/postgresql-common/pgdg
install -d -m 0755 "$key_dir"
if [[ ! -s "$key_dir/apt.postgresql.org.asc" ]]; then
  curl --fail --silent --show-error --retry 3 --output "$key_dir/apt.postgresql.org.asc.tmp" \
    https://www.postgresql.org/media/keys/ACCC4CF8.asc
  chmod 0644 "$key_dir/apt.postgresql.org.asc.tmp"
  mv -T "$key_dir/apt.postgresql.org.asc.tmp" "$key_dir/apt.postgresql.org.asc"
fi
cat > /etc/apt/sources.list.d/groceries-pgdg.sources <<PGDG
Types: deb
URIs: https://apt.postgresql.org/pub/repos/apt
Suites: noble-pgdg
Components: main
Signed-By: $key_dir/apt.postgresql.org.asc
PGDG

apt-get update
apt-get install -y --no-install-recommends \
  postgresql-17 libcrypt1 libffi8 libgmp10 libpq5 libreadline8t64 libssl3t64 libyaml-0-2 zlib1g

if [[ "$(pg_conftool -s 17 main show listen_addresses)" != localhost ]]; then
  pg_conftool 17 main set listen_addresses localhost
  systemctl restart postgresql@17-main.service
fi
systemctl enable --now postgresql.service
systemctl start postgresql@17-main.service
listen_addresses=$(runuser -u postgres -- psql --cluster 17/main --no-psqlrc \
  --dbname postgres --tuples-only --no-align --command 'SHOW listen_addresses')
[[ "$listen_addresses" == localhost ]] || fail "PostgreSQL must listen only on localhost."

if ! id -u groceries >/dev/null 2>&1; then
  useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin groceries
fi
# Peer authentication identifies the unprivileged service account on the local socket.
# Schema setup and creation of the application database are separate from host setup.
runuser -u postgres -- psql --cluster 17/main --no-psqlrc --set ON_ERROR_STOP=1 --dbname postgres <<'SQL'
SELECT 'CREATE ROLE groceries LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'groceries')
\gexec
SQL

install -d -o root -g root -m 0755 /opt/groceries/releases
install -d -o root -g root -m 0700 /etc/groceries
settings=/etc/groceries/runtime.env
database_setting="DATABASE_URL=postgresql:///$database?host=/var/run/postgresql"

if [[ -e "$settings" ]]; then
  grep -Fqx "$database_setting" "$settings" || fail "The existing runtime settings select a different database."
  chown root:root "$settings"
  chmod 0600 "$settings"
else
  umask 077
  new_settings=$(mktemp /etc/groceries/runtime.XXXXXX)
  trap 'rm -f -- "$new_settings"' EXIT
  {
    printf '%s\nSECRET_KEY_BASE=' "$database_setting"
    openssl rand -hex 64
  } > "$new_settings"
  mv -T "$new_settings" "$settings"
fi
