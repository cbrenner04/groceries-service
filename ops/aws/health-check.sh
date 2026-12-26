#!/usr/bin/env bash
set -euo pipefail

# The protected endpoint must reach Rails and reject an unauthenticated request.
status=$(curl --silent --noproxy '*' --max-time 5 --output /dev/null --write-out '%{http_code}' \
  --header 'X-Forwarded-Proto: https' http://127.0.0.1:3300/lists) || exit 1
[[ "$status" == 401 ]] || exit 1

# Check the same database as Puma using the same unprivileged local account.
local_database='^postgresql:///([a-z][a-z0-9_]{0,62})\?host=/var/run/postgresql$'
[[ "${DATABASE_URL:-}" =~ $local_database ]] || exit 1
export PGDATABASE="${BASH_REMATCH[1]}" PGHOST=/var/run/postgresql PGCONNECT_TIMEOUT=3
result=$(psql --no-psqlrc --no-password --tuples-only --no-align \
  --set ON_ERROR_STOP=1 --command 'SELECT 1' 2>/dev/null) || exit 1
[[ "$result" == 1 ]] || exit 1
printf '%s\n' heartbeat_ok
