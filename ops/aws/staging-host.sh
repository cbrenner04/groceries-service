#!/usr/bin/env bash
set +x
set -euo pipefail

service_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
exec "$service_root/bin/aws" staging host "$@"
