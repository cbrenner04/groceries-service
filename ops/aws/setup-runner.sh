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

while [[ "$venv_dir" != "/" && "$venv_dir" == */ ]]; do
  venv_dir=${venv_dir%/}
done

if [[ -L "$venv_dir" ]]; then
  printf 'Refusing to use symlink destination for AWS automation virtual environment: %s\n' "$venv_dir" >&2
  exit 1
fi

if [[ -e "$venv_dir" && ! -d "$venv_dir" ]]; then
  printf 'Refusing to overwrite non-directory destination for AWS automation virtual environment: %s\n' "$venv_dir" >&2
  exit 1
fi

is_dir_empty() {
  (
    shopt -s nullglob dotglob
    local entries=("$1"/*)
    (( ${#entries[@]} == 0 ))
  )
}

is_compatible_venv() {
  local dir=$1
  [[ -f "$dir/pyvenv.cfg" && ! -L "$dir/pyvenv.cfg" ]] || return 1
  [[ -d "$dir/bin" && ! -L "$dir/bin" ]] || return 1
  [[ -x "$dir/bin/python" ]] || return 1
  "$dir/bin/python" -c \
    'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) and sys.prefix != sys.base_prefix else 1)' \
    >/dev/null 2>&1
}

if [[ -d "$venv_dir" ]] && ! is_dir_empty "$venv_dir"; then
  if ! is_compatible_venv "$venv_dir"; then
    printf 'Refusing nonempty destination without a compatible Python 3.12 virtual environment: %s\n' "$venv_dir" >&2
    exit 1
  fi
else
  "$python_bin" -m venv "$venv_dir"
fi

if ! is_compatible_venv "$venv_dir"; then
  printf 'AWS automation virtual environment is not a valid Python 3.12 environment: %s\n' "$venv_dir" >&2
  exit 1
fi

"$venv_dir/bin/python" -m pip install --disable-pip-version-check --no-cache-dir --requirement "$requirements"

if [[ -n "${GITHUB_PATH:-}" ]]; then
  printf '%s\n' "$venv_dir/bin" >> "$GITHUB_PATH"
fi
