#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

# Supply the response from the staging runner's authenticated Lightsail get-instance call on stdin.
# Bootstrap the host with groceries_staging_RUN_ID, replacing hyphens in RUN_ID with underscores.
run_id=${1:-}
commit=${2:-}
[[ $# -eq 2 && "$run_id" =~ ^[a-z0-9][a-z0-9-]{0,39}$ && "$commit" =~ ^[0-9a-f]{40}$ ]] ||
  fail "Usage: sudo prepare-staging-db.sh RUN_ID RELEASE_COMMIT < instance.json"
[[ $EUID -eq 0 ]] || fail "Run database preparation as root."

export PATH=/usr/sbin:/usr/bin:/sbin:/bin
socket=/var/run/postgresql
database="groceries_staging_${run_id//-/_}"
database_url="postgresql:///$database?host=$socket"
release="/opt/groceries/releases/$commit"

python3 -I -c '
import json
import subprocess
import sys

try:
    run_id = sys.argv[1]
    instance = json.load(sys.stdin)["instance"]
    tags = instance["tags"]
    addresses = json.loads(subprocess.check_output(
        ["ip", "-j", "-4", "address", "show", "scope", "global"]
    ))
    local_ips = {address["local"] for link in addresses for address in link["addr_info"]}
    environments = [tag["value"] for tag in tags if tag["key"] == "groceries-environment"]
    run_ids = [tag["value"] for tag in tags if tag["key"] == "groceries-run-id"]
    matches = (
        instance["name"] == f"groceries-staging-{run_id}"
        and instance["state"]["name"] == "running"
        and environments == ["disposable-staging"]
        and run_ids == [run_id]
        and instance["privateIpAddress"] in local_ips
    )
except (KeyError, TypeError, ValueError, subprocess.CalledProcessError):
    sys.exit(1)
sys.exit(0 if matches else 1)
' "$run_id" || fail "Lightsail staging identity does not match this host and run."

# Share the host and release locks so their settings cannot change while preparing this database.
exec 8>/run/lock/groceries-bootstrap.lock
flock 8
exec 9>/run/lock/groceries-install-release.lock
flock 9

settings=/etc/groceries/runtime.env
[[ "$(grep '^DATABASE_URL=' "$settings")" == "DATABASE_URL=$database_url" ]] ||
  fail "The runtime database must be the local database for this staging run."
[[ "$(readlink -f /opt/groceries/current)" == "$release" && "$(<"$release/COMMIT")" == "$commit" &&
  -f "$release/app/db/schema.rb" ]] || fail "Install the selected release before preparing its database."

runuser -u postgres -- env -i /usr/lib/postgresql/17/bin/psql --no-psqlrc --no-password \
  --host "$socket" --port 5432 --username postgres --dbname postgres --quiet \
  --set ON_ERROR_STOP=1 --set "database=$database" <<'SQL'
SELECT current_setting('listen_addresses') = 'localhost'
   AND EXISTS (SELECT FROM pg_roles
               WHERE rolname = 'groceries' AND rolcanlogin AND rolinherit
                 AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
   AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = 'groceries'::regrole)
   AND NOT EXISTS (SELECT FROM pg_database
                   WHERE datname = :'database'
                     AND (datdba <> 'groceries'::regrole OR datistemplate OR NOT datallowconn))
   AS safe_destination
\gset
\if :safe_destination
SELECT format('CREATE DATABASE %I OWNER groceries TEMPLATE template0', :'database')
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'database')
\gexec
\else
\echo 'The local listener, staging role or database ownership is unsafe.'
SELECT 1 / 0;
\endif
SQL

cd "$release/app"
runuser -u groceries -- env -i PATH="$release/ruby/bin:/usr/bin:/bin" RAILS_ENV=production \
  RAILS_LOG_LEVEL=error DATABASE_URL="$database_url" SECRET_KEY_BASE="$(openssl rand -hex 64)" \
  BOOTSNAP_CACHE_DIR=/var/cache/groceries "$release/ruby/bin/bundle" exec ruby bin/rails runner - <<'RUBY'
schema = "db/schema.rb"
schema_hash = Digest::SHA1.file(schema).hexdigest
pool = ActiveRecord::Base.connection_pool

pool.with_connection do |connection|
  connection.transaction do
    metadata = pool.internal_metadata
    if metadata.table_exists?
      unless metadata[:environment] == Rails.env && metadata[:schema_sha1] == schema_hash
        abort "The existing staging schema does not match this release."
      end
    else
      unless connection.data_sources.empty?
        abort "Refusing to load a schema into a nonempty staging database."
      end

      # The schema dump contains Scenic's current view definition.
      ActiveRecord::Schema.verbose = false
      load schema
      metadata.create_table_and_set_flags(Rails.env, schema_hash)
    end
  end
end
RUBY

printf 'Staging database ready for run %s.\n' "$run_id"
