#!/usr/bin/env bash
set +x
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
. "$script_dir/staging-dns.sh"

run_id=${1:-}
ip=${STAGING_IPV4:-}
bucket=${AWS_STAGING_TLS_BUCKET:-}
key=api-staging/caddy-data.tar.gz
[[ $# == 1 ]] || fail "Usage: install-staging-proxy.sh RUN_ID"
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]] || fail "Set AWS_STAGING_TLS_BUCKET from the staging access stack."
[[ "${AWS_STAGING_HOSTED_ZONE_ID:-}" =~ ^Z[A-Z0-9]+$ ]] || fail "Set AWS_STAGING_HOSTED_ZONE_ID."
read_staging_instance "$run_id" "$ip" false || fail "Could not confirm the staging host."

umask 077
work_dir=$(mktemp -d)
remote_dir=
cleanup() {
  if [[ -n "$remote_dir" ]]; then
    remote "sudo -n rm -rf -- $remote_dir" >/dev/null ||
      printf 'Could not clear the temporary proxy files on the disposable host.\n' >&2
  fi
  rm -rf -- "$work_dir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

listing=$(aws_json s3api list-objects-v2 --bucket "$bucket" --prefix "$key" --max-keys 1 --no-paginate)
if jq -e --arg key "$key" 'any(.Contents[]?; .Key == $key)' <<<"$listing" >/dev/null; then
  object=$(aws_json s3api get-object --bucket "$bucket" --key "$key" "$work_dir/restore.tar.gz")
  etag=$(jq -er '.ETag | select(type == "string" and length > 0)' <<<"$object")
  [[ -s "$work_dir/restore.tar.gz" ]] || fail "The stored staging TLS archive is empty."
  write_condition=(--if-match "$etag")
else
  jq -e '.KeyCount == 0 and .IsTruncated == false' <<<"$listing" >/dev/null ||
    fail "Could not confirm that the staging TLS object is absent."
  write_condition=(--if-none-match '*')
fi

aws_json lightsail get-instance-access-details --instance-name "groceries-staging-$run_id" \
  --protocol ssh >"$work_dir/access.json"
user=$(jq -er --arg ip "$ip" --arg name "groceries-staging-$run_id" '
  .accessDetails | select(.ipAddress == $ip and .instanceName == $name and .protocol == "ssh")
  | .username | select(test("\\A[a-z_][a-z0-9_-]*\\z"))
' "$work_dir/access.json")
jq -er '.accessDetails.privateKey | select(type == "string" and length > 0)' "$work_dir/access.json" >"$work_dir/key"
jq -er '.accessDetails.certKey | select(type == "string" and length > 0)' "$work_dir/access.json" >"$work_dir/key-cert.pub"
jq -er --arg ip "$ip" '
  [.accessDetails.hostKeys[]?
    | select((.algorithm | test("\\A(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521))\\z"))
      and (.publicKey | test("\\A[A-Za-z0-9+/]+={0,2}\\z")))
    | [$ip, .algorithm, .publicKey] | join(" ")]
  | select(length > 0) | .[]
' "$work_dir/access.json" >"$work_dir/known_hosts"
rm -- "$work_dir/access.json"

remote() {
  ssh -T -F /dev/null -i "$work_dir/key" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$work_dir/known_hosts" \
    -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=8 -o ServerAliveInterval=10 \
    -o ServerAliveCountMax=2 "$user@$ip" "$@"
}

remote_dir=$(remote 'sudo -n mktemp -d /run/groceries-staging-caddy.XXXXXXXX')
[[ "$remote_dir" =~ ^/run/groceries-staging-caddy\.[A-Za-z0-9]{8}$ ]] || {
  remote_dir=
  fail "Unexpected temporary directory from the staging host."
}
write_remote_file() {
  remote "sudo -n bash -c 'umask 077; cat > $remote_dir/$1'" <"$2"
}

write_remote_file Caddyfile "$script_dir/Caddyfile"
if [[ -f "$work_dir/restore.tar.gz" ]]; then
  write_remote_file restore.tar.gz "$work_dir/restore.tar.gz"
fi

remote "sudo -n bash -s -- $remote_dir" <<'HOST'
set -euo pipefail
staging_dir=$1
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && "$(dpkg --print-architecture)" == amd64 ]]

if ! dpkg-query -W -f='${Status}' caddy 2>/dev/null | grep -qx 'install ok installed'; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y --no-install-recommends caddy
fi
systemctl stop caddy.service

data_dir=/var/lib/caddy/.local/share/caddy
install -d -o caddy -g caddy -m 0700 "$data_dir"
if [[ -f "$staging_dir/restore.tar.gz" ]]; then
  restore_dir=$(mktemp -d "$(dirname -- "$data_dir")/restore.XXXXXXXX")
  trap 'rm -rf -- "$restore_dir"' EXIT
  python3 - "$staging_dir/restore.tar.gz" "$restore_dir" <<'PYTHON'
import sys
import tarfile
from pathlib import PurePosixPath

archive, destination = sys.argv[1:]
with tarfile.open(archive, "r:gz") as source:
    members = source.getmembers()
    if not members or not any(member.isfile() for member in members):
        sys.exit("The staging TLS archive has no files.")
    for member in members:
        path = PurePosixPath(member.name)
        if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
            sys.exit("The staging TLS archive contains an unsafe entry.")
    source.extractall(destination, members=members, filter="data")
PYTHON
  chmod -R u=rwX,go= "$restore_dir"
  chown -R caddy:caddy "$restore_dir"
  rm -rf -- "$data_dir"
  mv -T -- "$restore_dir" "$data_dir"
  trap - EXIT
fi

install -o root -g root -m 0644 "$staging_dir/Caddyfile" /etc/caddy/Caddyfile
runuser -u caddy -- env HOME=/var/lib/caddy caddy validate --config /etc/caddy/Caddyfile
systemctl enable caddy.service
HOST

"$script_dir/staging-dns.sh" publish "$run_id"
remote 'sudo -n systemctl start caddy.service'
"$script_dir/staging-dns.sh" verify "$run_id"

# Pause Caddy briefly to avoid racing a renewal while archiving account and certificate files.
remote "sudo -n bash -s -- $remote_dir" <<'HOST'
set -euo pipefail
umask 077
systemctl stop caddy.service
trap 'systemctl start caddy.service' EXIT
tar --exclude='./locks' -czf "$1/caddy-data.tar.gz" -C /var/lib/caddy/.local/share/caddy .
HOST
remote "sudo -n cat $remote_dir/caddy-data.tar.gz" >"$work_dir/caddy-data.tar.gz"
[[ -s "$work_dir/caddy-data.tar.gz" ]] || fail "Could not collect the staging TLS archive."

aws_json s3api put-object --bucket "$bucket" --key "$key" --body "$work_dir/caddy-data.tar.gz" \
  --server-side-encryption AES256 "${write_condition[@]}" >/dev/null
"$script_dir/staging-dns.sh" verify "$run_id"
printf 'Protected staging TLS state saved.\n'
