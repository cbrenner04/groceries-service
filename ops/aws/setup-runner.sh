#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
service_root=$(cd -- "$script_dir/../.." && pwd -P)
requirements="$script_dir/requirements.txt"
python_bin=${PYTHON_BIN:-python3.12}

if ! command -v "$python_bin" >/dev/null 2>&1; then
  printf 'Expected %s on PATH to create the AWS automation virtual environment.\n' "$python_bin" >&2
  exit 1
fi

"$python_bin" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)' || {
  printf 'Expected Python 3.12 for the AWS automation virtual environment (got %s).\n' "$("$python_bin" --version)" >&2
  exit 1
}

if [[ -n "${1:-}" ]]; then
  venv_dir=$1
elif [[ -n "${RUNNER_TEMP:-}" ]]; then
  venv_dir="$RUNNER_TEMP/aws-automation-venv"
else
  venv_dir="$service_root/.venv"
fi

"$python_bin" -m venv --clear "$venv_dir"
"$venv_dir/bin/python" -m pip install --disable-pip-version-check --no-cache-dir --requirement "$requirements"

if [[ -n "${GITHUB_PATH:-}" ]]; then
  printf '%s\n' "$venv_dir/bin" >> "$GITHUB_PATH"
fi
