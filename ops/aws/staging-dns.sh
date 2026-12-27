#!/usr/bin/env bash
set -euo pipefail

service_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
status=0
"$service_root/bin/aws" staging dns "$@" || status=$?
if [[ "$status" == 2 ]]; then
  exit 1
fi
exit "$status"
