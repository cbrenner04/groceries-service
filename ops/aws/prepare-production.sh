#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

usage() {
  cat >&2 <<'USAGE'
Usage:
  prepare-production.sh STAGING_RUN_ID RELEASE_ARTIFACT_ID EXPECTED_COMMIT EXPECTED_SHA256

Required environment variables:
  PRODUCTION_HOSTED_ZONE_ID               Route 53 hosted zone ID for groceries-app.com
  PRODUCTION_KNOWN_HOSTS_FILE             Pinned Ed25519 known_hosts file for the static IP
  PRODUCTION_SECRETS_FILE                 Mode 0600 file with SECRET_KEY_BASE, SMTP_USERNAME, SMTP_PASSWORD
  PRODUCTION_MONITORING_CREDENTIALS_FILE  Mode 0600 AWS credentials file for monitoring SenderUser
  PRODUCTION_BACKUP_CREDENTIALS_FILE      Mode 0600 AWS credentials file for ProductionBackupUser

Optional environment variables:
  PRODUCTION_HOST_STACK                   Default: groceries-production-host
  PRODUCTION_MONITORING_STACK             Default: groceries-monitoring-production
  PRODUCTION_BACKUP_STACK                 Default: groceries-backup-storage
  GITHUB_REPOSITORY                       Default: cbrenner04/groceries-service
USAGE
  exit 2
}

[[ $# -eq 4 ]] || usage
staging_run_id=$1
release_artifact_id=$2
expected_commit=$3
expected_sha256=$4

host_stack=${PRODUCTION_HOST_STACK:-groceries-production-host}
monitoring_stack=${PRODUCTION_MONITORING_STACK:-groceries-monitoring-production}
backup_stack=${PRODUCTION_BACKUP_STACK:-groceries-backup-storage}
zone_id=${PRODUCTION_HOSTED_ZONE_ID:-}
known_hosts=${PRODUCTION_KNOWN_HOSTS_FILE:-}
secrets_file=${PRODUCTION_SECRETS_FILE:-}
monitoring_creds=${PRODUCTION_MONITORING_CREDENTIALS_FILE:-}
backup_creds=${PRODUCTION_BACKUP_CREDENTIALS_FILE:-}
github_repo=${GITHUB_REPOSITORY:-cbrenner04/groceries-service}

[[ "$staging_run_id" =~ ^[1-9][0-9]{0,29}-[1-9][0-9]{0,8}$ && ${#staging_run_id} -le 40 ]] ||
  fail "STAGING_RUN_ID must be the GitHub run ID and attempt joined by a hyphen."
[[ "$release_artifact_id" =~ ^[1-9][0-9]*$ ]] || fail "RELEASE_ARTIFACT_ID must be a numeric GitHub artifact ID."
[[ "$expected_commit" =~ ^[0-9a-f]{40}$ ]] || fail "EXPECTED_COMMIT must be a 40-character commit SHA."
[[ "$expected_sha256" =~ ^[0-9a-f]{64}$ ]] || fail "EXPECTED_SHA256 must be a 64-character SHA-256 hex digest."
[[ "$zone_id" =~ ^Z[A-Z0-9]+$ ]] || fail "Set PRODUCTION_HOSTED_ZONE_ID to the groceries-app.com hosted zone ID."
[[ "$monitoring_stack" =~ ^groceries-monitoring-[a-z0-9-]{1,64}$ ]] ||
  fail "PRODUCTION_MONITORING_STACK must match ^groceries-monitoring-[a-z0-9-]{1,64}$."
[[ "$github_repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "Invalid GITHUB_REPOSITORY."

for tool in aws gh jq ssh ssh-keygen curl dig python3; do
  command -v "$tool" >/dev/null || fail "Required command not found: $tool"
done

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
run_number=${staging_run_id%-*}
run_attempt=${staging_run_id##*-}
api_host=api.groceries-app.com
api_record="${api_host}."
prod_origins=(https://groceries-app.com https://www.groceries-app.com)
token_headers=(access-token expiry token-type uid client)

aws_json() {
  aws "$@" --region us-east-1 --output json --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 15
}

stack_output() {
  local stack=$1 key=$2
  aws_json cloudformation describe-stacks --stack-name "$stack" |
    jq -er --arg key "$key" '.Stacks[0].Outputs[] | select(.OutputKey == $key) | .OutputValue | select(length > 0)'
}

require_mode_0600() {
  python3 - "$1" "$2" <<'PYTHON'
import os
import stat
import sys

path, label = sys.argv[1:]
if not path or not os.path.exists(path) or os.path.islink(path):
    sys.exit(f"{label} must be an existing regular file.")
st = os.lstat(path)
if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
    sys.exit(f"{label} must be a regular file with mode 0600.")
PYTHON
}

[[ -f "$known_hosts" && ! -L "$known_hosts" ]] || fail "Set PRODUCTION_KNOWN_HOSTS_FILE to an existing regular file."
require_mode_0600 "$secrets_file" "PRODUCTION_SECRETS_FILE"
require_mode_0600 "$monitoring_creds" "PRODUCTION_MONITORING_CREDENTIALS_FILE"
require_mode_0600 "$backup_creds" "PRODUCTION_BACKUP_CREDENTIALS_FILE"

work_dir=$(mktemp -d)
remote_dir=
ssh_user=
static_ip=
cleanup() {
  if [[ -n "$remote_dir" && -n "$ssh_user" && -n "$static_ip" && -f "$work_dir/key" ]]; then
    remote "sudo -n rm -rf -- $remote_dir" >/dev/null 2>&1 ||
      printf 'Warning: could not remove temporary directory %s on %s.\n' "$remote_dir" "$static_ip" >&2
  fi
  rm -rf -- "$work_dir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Validate local production secrets and assemble /etc/groceries/runtime.env without printing secret values.
python3 - "$secrets_file" "$work_dir/runtime.env" "$monitoring_creds" "$backup_creds" <<'PYTHON'
import configparser
import re
import sys
from pathlib import Path

secrets_path, out_path, mon_path, bak_path = map(Path, sys.argv[1:])
forbidden = re.compile(
    r"^(?:SENTRY_|NEW_?RELIC_|NRCONFIG$|PAPERTRAIL_|STAGING_SMTP_|MAILGUN_|DATABASE_URL$|CLIENT_URL$|SMTP_ADDRESS$|SMTP_PORT$)",
    re.IGNORECASE,
)
allowed = {"SECRET_KEY_BASE", "SMTP_USERNAME", "SMTP_PASSWORD"}
values = {}

for raw_line in secrets_path.read_text(encoding="utf-8").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
        continue
    if "=" not in line:
        sys.exit("PRODUCTION_SECRETS_FILE contains a malformed line.")
    key, value = line.split("=", 1)
    key = key.strip()
    if forbidden.match(key):
        sys.exit(f"Forbidden setting in PRODUCTION_SECRETS_FILE: {key}")
    if key not in allowed:
        sys.exit(f"Unexpected setting in PRODUCTION_SECRETS_FILE: {key}")
    if key in values:
        sys.exit(f"Duplicate setting in PRODUCTION_SECRETS_FILE: {key}")
    if not value or any(ch.isspace() for ch in value):
        sys.exit(f"Setting {key} in PRODUCTION_SECRETS_FILE must be non-empty without whitespace.")
    values[key] = value

missing = sorted(allowed - values.keys())
if missing:
    sys.exit(f"PRODUCTION_SECRETS_FILE is missing: {', '.join(missing)}")
if len(values["SECRET_KEY_BASE"]) < 64:
    sys.exit("SECRET_KEY_BASE must be at least 64 characters.")

for label, cred_path in (("monitoring", mon_path), ("backup", bak_path)):
    parser = configparser.ConfigParser()
    parser.read(cred_path, encoding="utf-8")
    if "default" not in parser:
        sys.exit(f"The {label} AWS credentials file must define a [default] profile.")
    key_id = parser["default"].get("aws_access_key_id", "").strip()
    secret = parser["default"].get("aws_secret_access_key", "").strip()
    if not re.fullmatch(r"AKIA[A-Z0-9]{16}", key_id) or len(secret) < 20:
        sys.exit(f"The {label} AWS credentials file is missing valid static IAM access keys.")

lines = [
    "DATABASE_URL=postgresql:///groceries?host=/var/run/postgresql",
    "CLIENT_URL=https://groceries-app.com",
    f"SECRET_KEY_BASE={values['SECRET_KEY_BASE']}",
    "SMTP_ADDRESS=email-smtp.us-east-1.amazonaws.com",
    "SMTP_PORT=587",
    f"SMTP_USERNAME={values['SMTP_USERNAME']}",
    f"SMTP_PASSWORD={values['SMTP_PASSWORD']}",
]
out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PYTHON

# Step 2a: Match the staging run, attempt, release ID, commit and SHA-256 to a locally tested release.
printf 'Verifying staging run %s and release artifact %s...\n' "$staging_run_id" "$release_artifact_id"
run_json=$(gh api "repos/$github_repo/actions/runs/$run_number/attempts/$run_attempt") ||
  fail "Could not read GitHub Actions staging run $staging_run_id."
jq -e --arg run "$run_number" --arg attempt "$run_attempt" '
  (.id | tostring) == $run
  and (.run_attempt | tostring) == $attempt
  and .path == ".github/workflows/run-staging.yml"
  and .head_branch == "master"
  and .event == "workflow_dispatch"
  and .status == "completed"
  and .conclusion == "success"
' <<<"$run_json" >/dev/null ||
  fail "Staging run $staging_run_id is not a completed successful master run-staging workflow attempt. Repeat staging and local checks."

artifacts_json=$(gh api --paginate "repos/$github_repo/actions/runs/$run_number/artifacts?per_page=100" |
  jq -s '{artifacts: (map(.artifacts) | add // [])}')
conn_artifact_id=$(jq -er --arg name "staging-connection-$staging_run_id" '
  [.artifacts[] | select(.name == $name)]
  | select(length == 1 and .[0].expired == false)
  | .[0].id | tostring
' <<<"$artifacts_json") ||
  fail "Staging connection artifact staging-connection-$staging_run_id is missing or expired. Repeat staging and local checks."

gh api "repos/$github_repo/actions/artifacts/$conn_artifact_id/zip" >"$work_dir/connection.zip"
python3 - "$work_dir/connection.zip" "$work_dir/connection" <<'PYTHON'
import sys
import zipfile
from pathlib import Path, PurePosixPath

zip_path, dest = Path(sys.argv[1]), Path(sys.argv[2])
dest.mkdir(mode=0o700, parents=True, exist_ok=True)
with zipfile.ZipFile(zip_path) as archive:
    names = archive.namelist()
    if names != ["staging-connection.json"]:
        sys.exit("Unexpected contents in staging-connection artifact.")
    (dest / "staging-connection.json").write_bytes(archive.read("staging-connection.json"))
PYTHON

jq -e --arg run_id "$staging_run_id" --arg artifact_id "$release_artifact_id" \
  --arg commit "$expected_commit" --arg sha "$expected_sha256" '
  .run_id == $run_id
  and (.release_artifact_id | tostring) == $artifact_id
  and .service_commit == $commit
  and .release_sha256 == $sha
' "$work_dir/connection/staging-connection.json" >/dev/null ||
  fail "Staging connection metadata does not match the expected run, release artifact ID, commit and SHA-256. Repeat staging and local checks."

release_meta=$(gh api "repos/$github_repo/actions/artifacts/$release_artifact_id") ||
  fail "Release artifact $release_artifact_id could not be retrieved. Repeat staging and local checks."
jq -e --arg id "$release_artifact_id" --arg run "$run_number" '
  (.id | tostring) == $id
  and .expired == false
  and (.workflow_run.id | tostring) == $run
' <<<"$release_meta" >/dev/null ||
  fail "Release artifact $release_artifact_id is expired or does not belong to staging run $run_number. Repeat staging and local checks."

mkdir -m 0700 "$work_dir/release"
gh api "repos/$github_repo/actions/artifacts/$release_artifact_id/zip" >"$work_dir/release.zip"
python3 - "$work_dir/release.zip" "$work_dir/release" "$expected_commit" "$expected_sha256" <<'PYTHON'
import hashlib
import sys
import zipfile
from pathlib import Path, PurePosixPath

zip_path, dest, expected_commit, expected_sha = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
required = {"COMMIT", "release.tar.gz", "release.tar.gz.sha256"}
with zipfile.ZipFile(zip_path) as archive:
    members = archive.infolist()
    names = set()
    for info in members:
        p = PurePosixPath(info.filename)
        if info.is_dir() or p.is_absolute() or ".." in p.parts or len(p.parts) != 1:
            sys.exit(f"Unsafe entry in release artifact: {info.filename}")
        names.add(info.filename)
    if names != required:
        sys.exit(f"Unexpected release artifact contents: {sorted(names)}")
    for name in sorted(required):
        with archive.open(name) as src, (dest / name).open("wb") as dst:
            while chunk := src.read(1024 * 1024):
                dst.write(chunk)

commit = (dest / "COMMIT").read_text(encoding="utf-8").strip()
if commit != expected_commit:
    sys.exit("Release artifact COMMIT does not match expected commit.")
sha_line = (dest / "release.tar.gz.sha256").read_text(encoding="utf-8").strip()
if sha_line != f"{expected_sha}  release.tar.gz":
    sys.exit("Release artifact release.tar.gz.sha256 does not match expected digest.")
digest = hashlib.sha256()
with (dest / "release.tar.gz").open("rb") as handle:
    while chunk := handle.read(1024 * 1024):
        digest.update(chunk)
if digest.hexdigest() != expected_sha:
    sys.exit("Downloaded release.tar.gz SHA-256 mismatch. Repeat staging and local checks.")
PYTHON

prepared_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
jq -n \
  --arg run_id "$staging_run_id" \
  --arg run_number "$run_number" \
  --arg run_attempt "$run_attempt" \
  --arg release_artifact_id "$release_artifact_id" \
  --arg service_commit "$expected_commit" \
  --arg release_sha256 "$expected_sha256" \
  --arg prepared_at_utc "$prepared_at" \
  '{
    staging_run_id: $run_id,
    staging_run_number: $run_number,
    staging_run_attempt: $run_attempt,
    release_artifact_id: $release_artifact_id,
    service_commit: $service_commit,
    release_sha256: $release_sha256,
    prepared_at_utc: $prepared_at_utc
  }' >"$work_dir/release-identity.json"

printf 'Confirmed release identity: run=%s artifact=%s commit=%s sha256=%s\n' \
  "$staging_run_id" "$release_artifact_id" "$expected_commit" "$expected_sha256"

# Verify AWS stacks, Lightsail host, static IP, firewall, Route 53 DNS, and staging IAM isolation.
instance_name=$(stack_output "$host_stack" InstanceName) || fail "Missing InstanceName output on $host_stack."
instance_arn=$(stack_output "$host_stack" InstanceArn) || fail "Missing InstanceArn output on $host_stack."
static_ip_name=$(stack_output "$host_stack" StaticIpName) || fail "Missing StaticIpName output on $host_stack."
static_ip=$(stack_output "$host_stack" StaticIpAddress) || fail "Missing StaticIpAddress output on $host_stack."
stack_hostname=$(stack_output "$host_stack" ApiHostname) || fail "Missing ApiHostname output on $host_stack."
backup_bucket=$(stack_output "$backup_stack" ProductionBackupBucketName) ||
  fail "Missing ProductionBackupBucketName output on $backup_stack."
monitoring_log_group=$(stack_output "$monitoring_stack" LogGroup) ||
  fail "Missing LogGroup output on $monitoring_stack."

[[ "$instance_name" == groceries-production* && "$instance_name" != groceries-staging-* ]] ||
  fail "Refusing to target non-production instance name: $instance_name"
[[ "$stack_hostname" == "$api_host" ]] || fail "Unexpected ApiHostname output: $stack_hostname"
[[ "$backup_bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]] || fail "Invalid ProductionBackupBucketName."

instance_json=$(aws_json lightsail get-instance --instance-name "$instance_name")
static_ip_json=$(aws_json lightsail get-static-ip --static-ip-name "$static_ip_name")

jq -e --arg ip_name "$static_ip_name" --arg inst "$instance_name" --arg ip "$static_ip" '
  .staticIp
  | .name == $ip_name and .isAttached == true and .attachedTo == $inst and .ipAddress == $ip
' <<<"$static_ip_json" >/dev/null || fail "Production static IP is not attached to $instance_name."

jq -e --arg name "$instance_name" --arg ip "$static_ip" '
  .instance
  | (.tags // [] | group_by(.key)
    | map(select(length == 1) | .[0] | {key, value}) | from_entries) as $tags
  | .name == $name
    and .state.name == "running"
    and .blueprintId == "ubuntu_24_04"
    and .bundleId == "micro_3_0"
    and .isStaticIp == true
    and .publicIpAddress == $ip
    and $tags["groceries-environment"] == "production"
    and ($tags["groceries-run-id"] == null)
    and ($tags["groceries-expires-at"] == null)
    and (.networking.ports | type == "array")
    and (.networking.ports | map(.fromPort) | sort) == [22, 80, 443]
    and all(.networking.ports[];
      .protocol == "tcp"
      and .fromPort == .toPort
      and ((.ipv6Cidrs // []) | length == 0)
      and ((.cidrListAliases // []) | length == 0)
      and (
        if .fromPort == 22 then
          (.cidrs | length == 1)
          and (.cidrs[0] | test("^([0-9]{1,3}\\.){3}[0-9]{1,3}/32$"))
          and (.cidrs[0] != "0.0.0.0/0")
        else
          .cidrs == ["0.0.0.0/0"]
        end
      )
    )
' <<<"$instance_json" >/dev/null ||
  fail "Production Lightsail host failed identity, bundle, tag, static IP or firewall checks."

route53_record=$(aws_json route53 list-resource-record-sets --hosted-zone-id "$zone_id" \
  --start-record-name "$api_record" --start-record-type A --max-items 2)
jq -e --arg name "$api_record" --arg ip "$static_ip" '
  [.ResourceRecordSets[] | select(.Name == $name and (.Type == "A" or .Type == "AAAA" or .Type == "CNAME"))]
  | length == 1
  and .[0].Type == "A"
  and .[0].AliasTarget == null
  and .[0].ResourceRecords == [{Value: $ip}]
' <<<"$route53_record" >/dev/null ||
  fail "Route 53 record $api_record must be a single A record pointing to $static_ip."

ssh-keygen -F "$static_ip" -f "$known_hosts" >/dev/null ||
  fail "PRODUCTION_KNOWN_HOSTS_FILE has no pinned SSH host key for $static_ip."
awk -v ip="$static_ip" '$1 == ip && $2 == "ssh-ed25519" { found = 1 } END { exit !found }' "$known_hosts" ||
  fail "PRODUCTION_KNOWN_HOSTS_FILE must pin an ssh-ed25519 host key for $static_ip."

# Verify staging IAM roles cannot control this production host or its Route 53 record.
account_id=$(aws_json sts get-caller-identity | jq -er '.Account')
for staging_role in groceries-staging-deploy groceries-staging-cleanup; do
  role_arn="arn:aws:iam::${account_id}:role/${staging_role}"
  if aws_json iam get-role --role-name "$staging_role" >/dev/null 2>&1; then
    sim_ls=$(aws_json iam simulate-principal-policy \
      --policy-source-arn "$role_arn" \
      --action-names lightsail:DeleteInstance lightsail:GetInstanceAccessDetails \
        lightsail:PutInstancePublicPorts lightsail:TagResource \
      --resource-arns "$instance_arn" \
      --context-entries '[
        {"ContextKeyName":"aws:RequestedRegion","ContextKeyValues":["us-east-1"],"ContextKeyType":"string"},
        {"ContextKeyName":"aws:ResourceTag/groceries-environment","ContextKeyValues":["production"],"ContextKeyType":"string"}
      ]')
    jq -e 'all(.EvaluationResults[]; .EvalDecision != "allowed")' <<<"$sim_ls" >/dev/null ||
      fail "Staging role $staging_role unexpectedly has Lightsail permissions on $instance_arn."

    sim_r53=$(aws_json iam simulate-principal-policy \
      --policy-source-arn "$role_arn" \
      --action-names route53:ChangeResourceRecordSets \
      --resource-arns "arn:aws:route53:::hostedzone/${zone_id}" \
      --context-entries '[
        {"ContextKeyName":"route53:ChangeResourceRecordSetsNormalizedRecordNames","ContextKeyValues":["api.groceries-app.com"],"ContextKeyType":"stringList"},
        {"ContextKeyName":"route53:ChangeResourceRecordSetsRecordTypes","ContextKeyValues":["A"],"ContextKeyType":"stringList"},
        {"ContextKeyName":"route53:ChangeResourceRecordSetsActions","ContextKeyValues":["CREATE","DELETE","UPSERT"],"ContextKeyType":"stringList"}
      ]')
    jq -e 'all(.EvaluationResults[]; .EvalDecision != "allowed")' <<<"$sim_r53" >/dev/null ||
      fail "Staging role $staging_role unexpectedly has Route 53 write permissions on $api_host."
  fi
done
printf 'Verified production host tags, firewall, DNS and staging IAM isolation.\n'

# Fetch short-lived Lightsail SSH access details.
aws_json lightsail get-instance-access-details --instance-name "$instance_name" \
  --protocol ssh >"$work_dir/access.json"
ssh_user=$(jq -er --arg ip "$static_ip" --arg name "$instance_name" '
  .accessDetails | select(.ipAddress == $ip and .instanceName == $name and .protocol == "ssh")
  | .username | select(test("\\A[a-z_][a-z0-9_-]*\\z"))
' "$work_dir/access.json")
jq -er '.accessDetails.privateKey | select(type == "string" and length > 0)' "$work_dir/access.json" >"$work_dir/key"
jq -er '.accessDetails.certKey | select(type == "string" and length > 0)' "$work_dir/access.json" >"$work_dir/key-cert.pub"
chmod 600 "$work_dir/key"
rm -f -- "$work_dir/access.json"

remote() {
  ssh -T -F /dev/null -i "$work_dir/key" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$known_hosts" -o HostKeyAlgorithms=ssh-ed25519 \
    -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=15 -o ServerAliveInterval=10 \
    -o ServerAliveCountMax=3 "$ssh_user@$static_ip" "$@"
}

remote_dir=$(remote 'sudo -n mktemp -d /run/groceries-prepare.XXXXXXXX')
[[ "$remote_dir" =~ ^/run/groceries-prepare\.[A-Za-z0-9]{8}$ ]] || {
  remote_dir=
  fail "Unexpected temporary directory from production host."
}

upload_file() {
  local local_path=$1 remote_name=$2
  remote "sudo -n bash -c 'umask 077; cat > $remote_dir/$remote_name'" <"$local_path"
}

cat >"$work_dir/backup.env" <<EOF
BACKUP_ENVIRONMENT=production
BACKUP_BUCKET=$backup_bucket
EOF

cat >"$work_dir/Caddyfile" <<'CADDY'
api.groceries-app.com {
	@allowed_origin header_regexp Origin ^https://(www\.)?groceries-app\.com$
	@allowed_preflight {
		method OPTIONS
		header_regexp Origin ^https://(www\.)?groceries-app\.com$
	}

	header Vary Origin
	header @allowed_origin Access-Control-Allow-Origin {http.request.header.Origin}
	header @allowed_origin Access-Control-Expose-Headers "access-token, expiry, token-type, uid, client"

	handle @allowed_preflight {
		header Access-Control-Allow-Methods "GET, POST, PATCH, PUT, DELETE, OPTIONS"
		header Access-Control-Allow-Headers "access-token, expiry, token-type, uid, client, content-type"
		respond "" 204
	}

	handle {
		header Content-Type "application/json"
		header Cache-Control "no-store"
		header Retry-After "300"
		respond `{"error":"Service temporarily unavailable for maintenance"}` 503
	}
}
CADDY

printf 'Transferring verified release, host automation and production secrets over pinned SSH...\n'
upload_file "$work_dir/release/release.tar.gz" release.tar.gz
upload_file "$work_dir/release/COMMIT" COMMIT
upload_file "$work_dir/release/release.tar.gz.sha256" release.tar.gz.sha256
upload_file "$work_dir/runtime.env" runtime.env
upload_file "$work_dir/release-identity.json" release-identity.json
upload_file "$monitoring_creds" monitoring.credentials
upload_file "$backup_creds" backup.credentials
upload_file "$work_dir/backup.env" backup.env
upload_file "$work_dir/Caddyfile" Caddyfile

for repo_file in \
  bootstrap-host.sh \
  install-release.sh \
  groceries.service \
  install-monitoring.sh \
  health-check.sh \
  backup-db.sh \
  groceries-backup.service \
  groceries-backup.timer; do
  upload_file "$script_dir/$repo_file" "$repo_file"
done
upload_file "$script_dir/backup/storage.py" backup-storage.py
upload_file "$script_dir/monitoring/send_monitoring.py" send-monitoring.py

# Step 2b, Step 3 (host side) & Step 4a: Bootstrap, install release, configure maintenance HTTPS,
# install monitoring and backup scheduling, and check local isolation on the host.
printf 'Installing production runtime, release, maintenance HTTPS, monitoring and backups...\n'
remote "sudo -n bash -s -- $remote_dir $expected_commit $expected_sha256 $monitoring_stack" <<'HOST'
set +x
set -euo pipefail

work=$1
commit=$2
checksum=$3
monitoring_stack=$4

. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && "$(dpkg --print-architecture)" == amd64 ]] || {
  printf 'Production host must be Ubuntu 24.04 x86-64.\n' >&2
  exit 1
}

cd "$work"
chmod 0755 bootstrap-host.sh install-release.sh install-monitoring.sh health-check.sh backup-db.sh
chmod 0600 runtime.env monitoring.credentials backup.credentials backup.env

# Pre-install production runtime.env so bootstrap-host.sh preserves SECRET_KEY_BASE and SES SMTP settings.
install -d -o root -g root -m 0700 /etc/groceries
install -o root -g root -m 0600 "$work/runtime.env" /etc/groceries/runtime.env
install -o root -g root -m 0644 "$work/release-identity.json" /etc/groceries/release-identity.json

./bootstrap-host.sh groceries

# Create the empty production database owned by the unprivileged local groceries role if absent.
runuser -u postgres -- env -i /usr/lib/postgresql/17/bin/psql --no-psqlrc --no-password \
  --host /var/run/postgresql --port 5432 --username postgres --dbname postgres --quiet \
  --set ON_ERROR_STOP=1 <<'SQL'
SELECT current_setting('listen_addresses') = 'localhost'
   AND EXISTS (SELECT FROM pg_roles
               WHERE rolname = 'groceries' AND rolcanlogin AND rolinherit
                 AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
   AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = 'groceries'::regrole)
   AND NOT EXISTS (SELECT FROM pg_database
                   WHERE datname = 'groceries'
                     AND (datdba <> 'groceries'::regrole OR datistemplate OR NOT datallowconn))
   AS safe_destination
\gset
\if :safe_destination
SELECT 'CREATE DATABASE groceries OWNER groceries TEMPLATE template0'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'groceries')
\gexec
\else
\echo 'The local listener, production role or database ownership is unsafe.'
SELECT 1 / 0;
\endif
SQL

./install-release.sh "$work" "$commit" "$checksum"

# Ensure automatic security updates and Caddy are installed.
export DEBIAN_FRONTEND=noninteractive
missing_pkgs=()
for pkg in caddy unattended-upgrades; do
  if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -qx 'install ok installed'; then
    missing_pkgs+=("$pkg")
  fi
done
if [[ ${#missing_pkgs[@]} -gt 0 ]]; then
  apt-get update
  apt-get install -y --no-install-recommends "${missing_pkgs[@]}"
fi
systemctl enable --now unattended-upgrades.service >/dev/null 2>&1 || true

install -d -o caddy -g caddy -m 0700 /var/lib/caddy/.local/share/caddy
install -o root -g root -m 0644 "$work/Caddyfile" /etc/caddy/Caddyfile
runuser -u caddy -- env HOME=/var/lib/caddy caddy validate --config /etc/caddy/Caddyfile
systemctl enable caddy.service
systemctl reload-or-restart caddy.service

# Install CloudWatch monitoring and heartbeat units.
./install-monitoring.sh "$monitoring_stack" "$work/monitoring.credentials"

# Install backup command, systemd units, environment and credentials.
install -d -m 0755 /usr/local/libexec/groceries
install -o root -g root -m 0644 "$work/backup-storage.py" /usr/local/libexec/groceries/backup-storage.py
install -o root -g root -m 0755 "$work/backup-db.sh" /usr/local/libexec/groceries/backup-db
install -o root -g root -m 0644 "$work/groceries-backup.service" /etc/systemd/system/groceries-backup.service
install -o root -g root -m 0644 "$work/groceries-backup.timer" /etc/systemd/system/groceries-backup.timer
install -o root -g root -m 0600 "$work/backup.env" /etc/groceries/backup.env
install -o root -g root -m 0600 "$work/backup.credentials" /etc/groceries/backup.credentials
systemctl daemon-reload
systemd-analyze verify /etc/systemd/system/groceries-backup.service /etc/systemd/system/groceries-backup.timer

# Verify S3 backup credentials without uploading a synthetic archive for an empty pre-cutover DB.
backup_check_err=$(mktemp)
trap 'rm -f -- "$backup_check_err"' EXIT
if /usr/local/libexec/groceries/backup-db check >/dev/null 2>"$backup_check_err"; then
  systemctl enable --now groceries-backup.timer
  printf 'Backup schedule active (verified quarterly backup already present).\n'
elif grep -Fq 'Missed quarterly backup: no verified quarterly copies found' "$backup_check_err"; then
  systemctl disable --now groceries-backup.timer >/dev/null 2>&1 || true
  printf 'Backup S3 credentials verified; groceries-backup.timer staged until first post-cutover quarterly backup.\n'
else
  cat "$backup_check_err" >&2
  exit 1
fi
rm -f -- "$backup_check_err"
trap - EXIT

# Verify local isolation, services, loopback-only bindings, release symlink, Rails CORS and SES STARTTLS.
for unit in postgresql@17-main.service groceries.service caddy.service groceries-heartbeat.timer groceries-monitoring.timer; do
  systemctl is-active --quiet "$unit" || { printf 'Unit not active: %s\n' "$unit" >&2; exit 1; }
  systemctl is-enabled --quiet "$unit" || { printf 'Unit not enabled: %s\n' "$unit" >&2; exit 1; }
done

[[ "$(readlink -f /opt/groceries/current)" == "/opt/groceries/releases/$commit" ]] || {
  printf 'Current release symlink does not point to %s.\n' "$commit" >&2
  exit 1
}
[[ "$(</opt/groceries/current/COMMIT)" == "$commit" && "$(</opt/groceries/current/SHA256)" == "$checksum" ]] || {
  printf 'Installed release COMMIT/SHA256 metadata mismatch.\n' >&2
  exit 1
}

python3 - <<'PYTHON'
import subprocess
import sys

out = subprocess.check_output(["ss", "-H", "-lnt"], text=True)
found = {3300: False, 5432: False}
for line in out.splitlines():
    parts = line.split()
    if len(parts) < 4:
        continue
    local = parts[3]
    host, _, port_str = local.rpartition(":")
    if not port_str.isdigit():
        continue
    port = int(port_str)
    if port in found:
        if host not in {"127.0.0.1", "[::1]", "::1"}:
            sys.exit(f"Port {port} is listening on non-loopback address: {local}")
        found[port] = True
for port, seen in found.items():
    if not seen:
        sys.exit(f"Expected loopback listener on port {port} was not found.")
PYTHON

table_count=$(runuser -u groceries -- psql --no-psqlrc --no-password --host /var/run/postgresql \
  --dbname groceries --tuples-only --no-align --command \
  "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")
printf 'Local PostgreSQL groceries database reachable over peer socket (%s public tables).\n' "$table_count"

# Verify local Puma enforces auth and Rails CORS for production origins while rejecting untrusted origins.
headers=$(mktemp)
trap 'rm -f -- "$headers"' EXIT
for origin in https://groceries-app.com https://www.groceries-app.com; do
  code=$(curl -q --noproxy '*' --silent --max-time 5 --output /dev/null --dump-header "$headers" \
    --header 'X-Forwarded-Proto: https' --header "Origin: $origin" \
    --write-out '%{http_code}' http://127.0.0.1:3300/lists)
  [[ "$code" == 401 ]] || { printf 'Local Puma returned %s instead of 401.\n' "$code" >&2; exit 1; }
  grep -Fqi "access-control-allow-origin: $origin" "$headers" || {
    printf 'Local Puma missing CORS allow-origin for %s.\n' "$origin" >&2
    exit 1
  }
done
code=$(curl -q --noproxy '*' --silent --max-time 5 --output /dev/null --dump-header "$headers" \
  --header 'X-Forwarded-Proto: https' --header 'Origin: https://untrusted.example' \
  --write-out '%{http_code}' http://127.0.0.1:3300/lists)
[[ "$code" == 401 ]] || { printf 'Local Puma returned %s for untrusted origin.\n' "$code" >&2; exit 1; }
if grep -qi '^access-control-allow-origin:' "$headers"; then
  printf 'Local Puma unexpectedly allowed untrusted origin.\n' >&2
  exit 1
fi
rm -f -- "$headers"
trap - EXIT

# Verify SES SMTP STARTTLS certificate and hostname verification from the production host.
openssl s_client -starttls smtp -connect email-smtp.us-east-1.amazonaws.com:587 \
  -servername email-smtp.us-east-1.amazonaws.com \
  -verify_hostname email-smtp.us-east-1.amazonaws.com \
  -verify_return_error </dev/null >/dev/null 2>&1 || {
  printf 'SES SMTP STARTTLS verification failed from the production host.\n' >&2
  exit 1
}

systemctl start groceries-heartbeat.service
systemctl start groceries-monitoring.service
HOST

# External DNS, HTTPS, maintenance response, CORS, closed-port and CloudWatch heartbeat verification.
response_has_header() {
  local file=$1 name=$2 value=$3
  awk -v name="$name" -v value="$value" '
    { sub(/\r$/, "") }
    index(tolower($0), tolower(name) ":") == 1 {
      field = substr($0, length(name) + 2)
      count = split(field, items, ",")
      for (i = 1; i <= count; i++) {
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", items[i])
        if (tolower(items[i]) == tolower(value)) found = 1
      }
    }
    END { exit !found }
  ' "$file"
}

printf 'Verifying public DNS, trusted TLS, maintenance 503 and production CORS on https://%s...\n' "$api_host"
verify_external_https() {
  local url="https://${api_host}/lists" attempt result headers="$work_dir/https-headers" origin token
  local curl_args=(-q --noproxy '*' --silent --connect-timeout 3 --max-time 8 --output /dev/null)

  for ((attempt = 0; attempt < 60; attempt++)); do
    if answer=$(dig +time=2 +tries=1 +short "$api_record" A) && [[ "$answer" == "$static_ip" ]] &&
       result=$(curl "${curl_args[@]}" --resolve "$api_host:443:$static_ip" --write-out '%{http_code}' "$url") &&
       [[ "$result" == 503 ]] &&
       result=$(curl "${curl_args[@]}" --resolve "$api_host:80:$static_ip" --write-out '%{http_code} %{redirect_url}' \
         "http://${api_host}/lists") && [[ "$result" == "308 $url" ]]; then

      for origin in "${prod_origins[@]}"; do
        result=$(curl "${curl_args[@]}" --ipv4 --header "Origin: $origin" --dump-header "$headers" \
          --write-out '%{http_code} %{remote_ip}' "$url")
        [[ "$result" == "503 $static_ip" ]] || fail "Expected 503 from $static_ip for $origin, got: $result"
        response_has_header "$headers" Access-Control-Allow-Origin "$origin" ||
          fail "Missing Access-Control-Allow-Origin for $origin."
        for token in "${token_headers[@]}"; do
          response_has_header "$headers" Access-Control-Expose-Headers "$token" ||
            fail "Missing Access-Control-Expose-Headers for $token ($origin)."
        done

        result=$(curl "${curl_args[@]}" --ipv4 --request OPTIONS --dump-header "$headers" \
          --header "Origin: $origin" --header 'Access-Control-Request-Method: GET' \
          --header 'Access-Control-Request-Headers: access-token, expiry, token-type, uid, client, content-type' \
          --write-out '%{http_code} %{remote_ip}' "$url")
        [[ "$result" == "204 $static_ip" ]] || fail "Expected 204 preflight from $static_ip for $origin, got: $result"
        response_has_header "$headers" Access-Control-Allow-Origin "$origin" ||
          fail "Preflight missing Access-Control-Allow-Origin for $origin."
        response_has_header "$headers" Access-Control-Allow-Methods GET ||
          fail "Preflight rejected GET for $origin."
        for token in "${token_headers[@]}" content-type; do
          response_has_header "$headers" Access-Control-Allow-Headers "$token" ||
            fail "Preflight missing Access-Control-Allow-Headers for $token ($origin)."
        done
      done

      result=$(curl "${curl_args[@]}" --ipv4 --header 'Origin: https://untrusted.example' \
        --dump-header "$headers" --write-out '%{http_code} %{remote_ip}' "$url")
      [[ "$result" == "503 $static_ip" ]] || fail "Unexpected response for untrusted origin: $result"
      if grep -qi '^access-control-allow-origin:' "$headers"; then
        fail "Public HTTPS maintenance response allowed an untrusted origin."
      fi
      return 0
    fi
    sleep 3
  done
  fail "Timed out waiting for DNS, trusted TLS, maintenance 503 and CORS verification on https://$api_host."
}
verify_external_https

# Confirm Puma (3300) and PostgreSQL (5432) are not publicly reachable on the static IP.
python3 - "$static_ip" <<'PYTHON'
import socket
import sys

ip = sys.argv[1]
for port in (3300, 5432):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(3.0)
    try:
        sock.connect((ip, port))
    except OSError:
        pass
    else:
        sys.exit(f"Port {port} on {ip} accepted a public TCP connection.")
    finally:
        sock.close()
PYTHON

# Confirm CloudWatch Logs received a heartbeat from the production host.
heartbeat_found=false
for ((attempt = 0; attempt < 15; attempt++)); do
  events_json=$(aws_json logs get-log-events --log-group-name "$monitoring_log_group" \
    --log-stream-name host --limit 10 --no-start-from-head)
  if jq -e 'any(.events[]?; .message == "{\"event\": \"heartbeat\"}")' <<<"$events_json" >/dev/null; then
    heartbeat_found=true
    break
  fi
  sleep 2
done
[[ "$heartbeat_found" == true ]] || fail "No heartbeat event observed in CloudWatch log group $monitoring_log_group."

cat <<SUMMARY
Production host preparation complete:
  Instance:          $instance_name (micro_3_0, Ubuntu 24.04)
  Static IP:         $static_ip ($static_ip_name)
  API hostname:      https://$api_host (maintenance 503, trusted TLS, production CORS verified)
  Staging run:       $staging_run_id
  Release artifact:  $release_artifact_id
  Service commit:    $expected_commit
  Release SHA-256:   $expected_sha256
  Monitoring stack:  $monitoring_stack (heartbeats verified in $monitoring_log_group)
  Backup bucket:     $backup_bucket (credentials verified)
  Isolation:         ports 3300 and 5432 loopback-only and unreachable publicly; staging IAM roles denied
SUMMARY
