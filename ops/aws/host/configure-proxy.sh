#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

action=${1:-}
staging_dir=${2:-}
data_dir=/var/lib/caddy/.local/share/caddy

case "$action" in
  install)
    [[ $# -eq 2 && -d "$staging_dir" ]] || fail "Usage: configure-proxy.sh install STAGING_DIR"
    . /etc/os-release
    [[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && "$(dpkg --print-architecture)" == amd64 ]] ||
      fail "The staging proxy requires Ubuntu 24.04 x86-64."

    if ! dpkg-query -W -f='${Status}' caddy 2>/dev/null | grep -qx 'install ok installed'; then
      export DEBIAN_FRONTEND=noninteractive
      apt-get update
      apt-get install -y --no-install-recommends caddy
    fi
    systemctl stop caddy.service

    install -d -o caddy -g caddy -m 0700 "$data_dir"
    if [[ -f "$staging_dir/restore.tar.gz" ]]; then
      [[ -f "$staging_dir/restore_tls.py" ]] || fail "Missing restore_tls.py helper."
      restore_dir=$(mktemp -d "$(dirname -- "$data_dir")/restore.XXXXXXXX")
      trap 'rm -rf -- "$restore_dir"' EXIT
      /usr/bin/python3 -I "$staging_dir/restore_tls.py" "$staging_dir/restore.tar.gz" "$restore_dir"
      chmod -R u=rwX,go= "$restore_dir"
      chown -R caddy:caddy "$restore_dir"
      rm -rf -- "$data_dir"
      mv -T -- "$restore_dir" "$data_dir"
      trap - EXIT
    fi

    install -o root -g root -m 0644 "$staging_dir/Caddyfile" /etc/caddy/Caddyfile
    runuser -u caddy -- env HOME=/var/lib/caddy caddy validate --config /etc/caddy/Caddyfile
    systemctl enable caddy.service
    ;;
  start)
    [[ $# -eq 1 ]] || fail "Usage: configure-proxy.sh start"
    systemctl start caddy.service
    ;;
  collect)
    [[ $# -eq 2 && -d "$staging_dir" ]] || fail "Usage: configure-proxy.sh collect STAGING_DIR"
    umask 077
    systemctl stop caddy.service
    trap 'systemctl start caddy.service' EXIT
    tar --exclude='./locks' -czf "$staging_dir/caddy-data.tar.gz" -C "$data_dir" .
    ;;
  *)
    fail "Usage: configure-proxy.sh {install STAGING_DIR|start|collect STAGING_DIR}"
    ;;
esac
