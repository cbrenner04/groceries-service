#!/usr/bin/env bash
set +x
set -euo pipefail

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

[[ $# -eq 2 && $EUID -eq 0 ]] ||
  fail "Usage: sudo install-monitoring.sh MONITORING_STACK ROOT_ONLY_AWS_CREDENTIALS_FILE"
stack=$1
credentials=$2
[[ "$stack" =~ ^groceries-monitoring-[a-z0-9-]{1,64}$ ]] || fail "Invalid monitoring stack name."
[[ -f "$credentials" && ! -L "$credentials" && "$(stat -c '%u:%a' -- "$credentials")" == 0:600 ]] ||
  fail "Use a root-owned mode 0600 AWS credentials file."
[[ -f /etc/groceries/runtime.env ]] || fail "Bootstrap the Groceries host first."

exec 9>/run/lock/groceries-monitoring.lock
flock 9
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
sender="$script_dir/send-monitoring.py"
if [[ -f "$script_dir/monitoring/send_monitoring.py" ]]; then
  sender="$script_dir/monitoring/send_monitoring.py"
fi
[[ -f "$sender" ]] || fail "Missing send-monitoring.py (or monitoring/send_monitoring.py)."
[[ -f "$script_dir/health-check.sh" ]] || fail "Missing health-check.sh."
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends python3-boto3
install -d -m 0755 /usr/local/libexec/groceries
install -m 0600 -- "$credentials" /etc/groceries/monitoring.credentials
install -m 0755 "$script_dir/health-check.sh" /usr/local/libexec/groceries/health-check

install -o root -g root -m 0644 "$sender" /usr/local/libexec/groceries/send-monitoring.py

cat > /etc/systemd/system/groceries-monitoring.service <<UNIT
[Unit]
Description=Forward redacted Groceries events to CloudWatch Logs
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
DynamicUser=yes
SupplementaryGroups=systemd-journal
StateDirectory=groceries-monitoring
StateDirectoryMode=0700
LoadCredential=aws:/etc/groceries/monitoring.credentials
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
TimeoutStartSec=25
ExecStart=/usr/bin/python3 -I /usr/local/libexec/groceries/send-monitoring.py $stack
UNIT

cat > /etc/systemd/system/groceries-monitoring.timer <<'UNIT'
[Unit]
Description=Collect redacted Groceries events every 30 seconds

[Timer]
OnBootSec=20s
OnUnitInactiveSec=30s
AccuracySec=1s

[Install]
WantedBy=timers.target
UNIT

cat > /etc/systemd/system/groceries-heartbeat.service <<'UNIT'
[Unit]
Description=Check Groceries Rails and PostgreSQL

[Service]
Type=oneshot
User=groceries
Group=groceries
EnvironmentFile=/etc/groceries/runtime.env
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
TimeoutStartSec=12
ExecStart=/usr/local/libexec/groceries/health-check
UNIT

cat > /etc/systemd/system/groceries-heartbeat.timer <<'UNIT'
[Unit]
Description=Check Groceries Rails and PostgreSQL every minute

[Timer]
OnBootSec=15s
OnUnitInactiveSec=55s
AccuracySec=1s

[Install]
WantedBy=timers.target
UNIT

chmod 0644 /etc/systemd/system/groceries-{monitoring,heartbeat}.{service,timer}
systemctl daemon-reload
systemctl start groceries-heartbeat.service
systemctl start groceries-monitoring.service
systemctl enable --now groceries-heartbeat.timer groceries-monitoring.timer
