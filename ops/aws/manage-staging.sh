#!/usr/bin/env bash
set +x
set -euo pipefail

case "${1:-}:$#" in
  authorize:3 | stop:2) ;;
  *)
    printf '%s\n' 'Usage: manage-staging.sh authorize RUN_ID IPV4 | stop RUN_ID' >&2
    exit 1
    ;;
esac

service_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
status=0
"$service_root/bin/aws" staging "$@" || status=$?
if [[ "$status" == 2 ]]; then
  exit 1
fi
exit "$status"
