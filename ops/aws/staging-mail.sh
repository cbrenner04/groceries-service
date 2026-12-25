#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

# Run after staging bootstrap. Root can inspect captured messages under
# /var/lib/groceries-staging-mail/maildir/new on the disposable host.
[[ $# -eq 0 && $EUID -eq 0 ]] || fail "Usage: sudo staging-mail.sh"
exec 8>/run/lock/groceries-bootstrap.lock
flock 8
exec 9>/run/lock/groceries-install-release.lock
flock 9

database_setting=$(grep '^DATABASE_URL=' /etc/groceries/runtime.env)
staging_database='^DATABASE_URL=postgresql:///groceries_staging_[a-z0-9][a-z0-9_]{0,39}\?host=/var/run/postgresql$'
[[ "$database_setting" =~ $staging_database ]] || fail "A local disposable staging database is required."

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends python3-aiosmtpd

cat > /etc/systemd/system/groceries-staging-mail.service <<'UNIT'
[Unit]
Description=Groceries disposable staging mail sink

[Service]
DynamicUser=yes
StateDirectory=groceries-staging-mail
StateDirectoryMode=0700
UMask=0077
IPAddressDeny=any
IPAddressAllow=localhost
ExecStart=/usr/bin/python3 -m aiosmtpd -n -l 127.0.0.1:1025 -c aiosmtpd.handlers.Mailbox /var/lib/groceries-staging-mail/maildir
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable groceries-staging-mail.service
systemctl restart groceries-staging-mail.service

# Verify the SMTP listener before enabling delivery in Rails.
for ((attempt = 0; attempt < 15; attempt++)); do
  if python3 -I -c 'import smtplib; smtplib.SMTP("127.0.0.1", 1025, timeout=1).quit()' 2>/dev/null; then
    break
  fi
  sleep 1
done
((attempt < 15)) || fail "The staging mail sink did not become ready."

drop_in=/etc/systemd/system/groceries.service.d
install -d -m 0755 "$drop_in"
cat > "$drop_in/staging-mail.conf" <<'UNIT'
[Unit]
Requires=groceries-staging-mail.service
After=groceries-staging-mail.service

[Service]
Environment=STAGING_SMTP_ADDRESS=127.0.0.1 STAGING_SMTP_PORT=1025
UNIT
systemctl daemon-reload
if systemctl is-active --quiet groceries.service; then
  systemctl restart groceries.service
fi
