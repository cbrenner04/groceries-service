#!/usr/bin/env bash
set -euo pipefail
umask 022

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

artifact=${1:-}
commit=${2:-}
checksum=${3:-}
[[ $# -eq 3 && "$commit" =~ ^[0-9a-f]{40}$ && "$checksum" =~ ^[0-9a-f]{64}$ ]] ||
  fail "Usage: sudo install-release.sh ARTIFACT_DIR COMMIT SHA256"
[[ $EUID -eq 0 ]] || fail "Run the release installer as root."
[[ -r /etc/groceries/runtime.env ]] || fail "Bootstrap the host before installing a release."

root=/opt/groceries
release="$root/releases/$commit"
unit_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec 9>/run/lock/groceries-install-release.lock
flock 9
work_dir=$(mktemp -d "$root/.install.XXXXXX")
trap 'rm -rf -- "$work_dir"' EXIT

cp -- "$artifact/release.tar.gz" "$work_dir/release.tar.gz"
(
  cd "$work_dir"
  printf '%s  release.tar.gz\n' "$checksum" | sha256sum --check --strict
)
[[ "$(<"$artifact/COMMIT")" == "$commit" ]] || fail "The artifact commit does not match the selected commit."

if [[ -d "$release" ]]; then
  [[ "$(<"$release/COMMIT")" == "$commit" && "$(<"$release/SHA256")" == "$checksum" ]] ||
    fail "An installed release already uses this commit with different contents."
else
  mkdir -m 0755 "$work_dir/release"
  tar -xzf "$work_dir/release.tar.gz" --no-same-owner --no-same-permissions -C "$work_dir/release"
  [[ "$(<"$work_dir/release/COMMIT")" == "$commit" && -x "$work_dir/release/ruby/bin/ruby" &&
    -f "$work_dir/release/app/config.ru" ]] || fail "The release archive has unexpected contents."
  printf '%s\n' "$checksum" > "$work_dir/release/SHA256"
  mv -T -- "$work_dir/release" "$release"
fi

point_link() {
  local target=$1 link=$2
  ln -s -- "$target" "$work_dir/$link"
  mv -Tf -- "$work_dir/$link" "$root/$link"
}

start_and_check() {
  systemctl restart groceries.service || return 1
  for ((attempt = 0; attempt < 45; attempt++)); do
    if systemctl is-active --quiet groceries.service &&
      curl --fail --silent --output /dev/null --max-time 2 --head http://127.0.0.1:3300/; then
      return 0
    fi
    sleep 1
  done
  return 1
}

install -o root -g root -m 0644 "$unit_dir/groceries.service" /etc/systemd/system/groceries.service
systemctl daemon-reload
prior=$(readlink "$root/current" || true)
point_link "releases/$commit" current

if ! start_and_check || ! systemctl enable groceries.service; then
  if [[ -n "$prior" && "$prior" != "releases/$commit" ]]; then
    point_link "$prior" current
    if ! start_and_check; then
      fail "Release $commit failed and the previous release did not recover."
    fi
  elif [[ -z "$prior" ]]; then
    systemctl stop groceries.service
    rm -f -- "$root/current"
  fi
  fail "Release $commit failed its local Puma readiness check."
fi

if [[ -n "$prior" && "$prior" != "releases/$commit" ]]; then
  point_link "$prior" previous
fi
