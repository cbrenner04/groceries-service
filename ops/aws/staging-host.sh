#!/usr/bin/env bash
set +x
set -euo pipefail

usage() {
  cat >&2 <<'USAGE'
Usage:
  staging-host.sh create RUN_ID EXPIRES_AT SSH_IPV4_CIDR [nano_3_0|micro_3_0]
  staging-host.sh delete RUN_ID

RUN_ID must be unique per attempt, with 1–40 lowercase letters, digits or hyphens, starting with a letter or digit.
EXPIRES_AT must be in UTC (YYYY-MM-DDTHH:MM:SSZ).
SSH_IPV4_CIDR must be the automation runner's public IPv4 address with a /32 suffix.
Create requires AWS_STAGING_HOST_KEY_BUCKET and an unused STAGING_KNOWN_HOSTS_FILE path.
USAGE
  exit 2
}

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

lightsail() {
  aws lightsail --region us-east-1 --output json --no-cli-pager "$@"
}

# Only the AWS not-found error is treated as absence. An authorization or network
# failure must never be reported as a successful cleanup.
read_instance() {
  local result
  if result=$(lightsail get-instance --instance-name "$name" 2>&1); then
    printf '%s\n' "$result"
  elif [[ "$result" == *"(NotFoundException)"* ]]; then
    return 3
  else
    printf '%s\n' "$result" >&2
    return 1
  fi
}

check_operation() {
  local payload ids id status attempt
  payload=$(cat)
  ids=$(jq -r '(.operations // [.operation])[]?.id // empty' <<<"$payload")
  [[ -n "$ids" ]] || fail "Lightsail response did not include an operation."
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    for ((attempt = 0; attempt < 60; attempt++)); do
      status=$(aws lightsail get-operation --region us-east-1 --output text --no-cli-pager \
        --operation-id "$id" --query 'operation.status')
      case "$status" in
        Succeeded) break ;;
        Failed|Error|Canceled|Cancelled) fail "Lightsail operation $id ended with status $status." ;;
        *) sleep 3 ;;
      esac
    done
    [[ "$status" == Succeeded ]] || fail "Timed out waiting for Lightsail operation $id."
  done <<<"$ids"
}

enroll_host_key() {
  local ip=$1 listing public_key current deadline=$((SECONDS + 300))
  while ((SECONDS < deadline)); do
    listing=$(aws s3api list-objects-v2 --region us-east-1 --no-cli-pager --output json \
      --cli-connect-timeout 5 --cli-read-timeout 10 --no-paginate --max-keys 1 \
      --bucket "$bucket" --prefix "$object_key")
    if jq -e --arg key "$object_key" '
      any(.Contents[]?; .Key == $key and .Size > 0 and .Size <= 512)
    ' <<<"$listing" >/dev/null; then
      aws s3api get-object --region us-east-1 --no-cli-pager --output json \
        --cli-connect-timeout 5 --cli-read-timeout 10 --bucket "$bucket" --key "$object_key" \
        "$enrollment_dir/host-key.pub" >/dev/null
      public_key=$(cut -d ' ' -f1,2 "$enrollment_dir/host-key.pub")
      [[ "$public_key" =~ ^ssh-ed25519\ [A-Za-z0-9+/]+={0,2}$ ]] &&
        ssh-keygen -lf "$enrollment_dir/host-key.pub" >/dev/null 2>&1 ||
        fail "Invalid SSH host-key enrollment for run $run_id."
      current=$(read_instance) || fail "Could not confirm run $run_id after SSH enrollment."
      jq -e --arg name "$name" --arg ip "$ip" --arg run_id "$run_id" --arg expiry "$expiry" '
        .instance
        | .name == $name and .state.name == "running" and .publicIpAddress == $ip
          and ([.tags[] | select(.key == "groceries-environment").value] == ["disposable-staging"])
          and ([.tags[] | select(.key == "groceries-run-id").value] == [$run_id])
          and ([.tags[] | select(.key == "groceries-expires-at").value] == [$expiry])
          and ($expiry | fromdateiso8601) > now
      ' <<<"$current" >/dev/null || fail "Host identity changed during SSH enrollment for run $run_id."
      (set -C; printf '%s %s\n' "$ip" "$public_key" >"$known_hosts") ||
        fail "Could not write the SSH pin for run $run_id."
      return 0
    fi
    jq -e '.KeyCount == 0 and .IsTruncated == false' <<<"$listing" >/dev/null ||
      fail "Unexpected SSH enrollment object for run $run_id."
    sleep 3
  done
  fail "Timed out waiting for SSH host-key enrollment for run $run_id."
}

action=${1:-}
run_id=${2:-}
[[ "$run_id" =~ ^[a-z0-9][a-z0-9-]{0,39}$ ]] || usage
name="groceries-staging-$run_id"

case "$action" in
  create)
    [[ $# -eq 4 || $# -eq 5 ]] || usage
    expiry=$3
    ssh_cidr=$4
    bundle=${5:-nano_3_0}
    bucket=${AWS_STAGING_HOST_KEY_BUCKET:-}
    known_hosts=${STAGING_KNOWN_HOSTS_FILE:-}
    [[ "$bundle" == nano_3_0 || "$bundle" == micro_3_0 ]] || usage
    jq -en --arg expiry "$expiry" '
      ($expiry | fromdateiso8601) as $deadline
      | ($deadline | todateiso8601) == $expiry and $deadline > now
    ' >/dev/null || fail "Expiry must be a future UTC timestamp."
    jq -en --arg cidr "$ssh_cidr" '
      $cidr | test("^([0-9]{1,3}\\.){3}[0-9]{1,3}/32$")
      and (split("/")[0] | split(".")
        | all(.[]; tonumber <= 255 and (tonumber | tostring) == .))
    ' >/dev/null || fail "SSH ingress requires a single IPv4 /32."

    [[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]] ||
      fail "Set AWS_STAGING_HOST_KEY_BUCKET from the staging access stack."
    [[ -n "$known_hosts" && ! -e "$known_hosts" && ! -L "$known_hosts" &&
      -d "$(dirname -- "$known_hosts")" ]] || fail "Set STAGING_KNOWN_HOSTS_FILE to an unused path."
    umask 077
    enrollment_dir=$(mktemp -d)
    trap 'rm -rf -- "$enrollment_dir"' EXIT
    script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
    object_key="ssh-host-keys/$run_id/$(openssl rand -hex 16)"
    python3 "$script_dir/staging-host-key.py" "$bucket" "$object_key" "$enrollment_dir/launch.sh"

    # Record the run before making a request that could succeed even if the
    # caller loses the response.
    printf 'Provisioning Lightsail run %s, expiring at %s\n' "$run_id" "$expiry" >&2
    tags=(
      key=groceries-environment,value=disposable-staging
      "key=groceries-run-id,value=$run_id"
      "key=groceries-expires-at,value=$expiry"
    )
    lightsail create-instances --instance-names "$name" --availability-zone us-east-1a \
      --blueprint-id ubuntu_24_04 --bundle-id "$bundle" --ip-address-type ipv4 \
      --tags "${tags[@]}" --user-data "file://$enrollment_dir/launch.sh" |
      check_operation || fail "Create failed for run $run_id."

    for ((attempt = 0; attempt < 60; attempt++)); do
      if instance=$(read_instance); then
        if metadata=$(jq -e --arg run_id "$run_id" --arg expiry "$expiry" '
          .instance
          | select(.state.name == "running" and (.publicIpAddress // "") != "")
          | {instance_id: (.arn | split("/") | last), ip: .publicIpAddress, expiry: $expiry, run_id: $run_id}
        ' <<<"$instance"); then
          # Lightsail rejects firewall changes while the instance is pending.
          lightsail put-instance-public-ports --instance-name "$name" --port-infos \
            "fromPort=22,toPort=22,protocol=tcp,cidrs=$ssh_cidr" \
            'fromPort=80,toPort=80,protocol=tcp,cidrs=0.0.0.0/0' \
            'fromPort=443,toPort=443,protocol=tcp,cidrs=0.0.0.0/0' \
            | check_operation || fail "Firewall update failed for run $run_id."
          enroll_host_key "$(jq -r '.ip' <<<"$metadata")"
          printf '%s\n' "$metadata"
          exit 0
        fi
      elif [[ $? -ne 3 ]]; then
        fail "Failed to look up run $run_id."
      fi
      sleep 3
    done
    fail "Timed out waiting for run $run_id."
    ;;
  delete)
    [[ $# -eq 2 ]] || usage
    if instance=$(read_instance); then
      jq -e --arg name "$name" --arg run_id "$run_id" '
        .instance
        | (.tags // [] | group_by(.key)
          | map(select(length == 1) | .[0] | {key, value}) | from_entries) as $tags
        | .name == $name
          and $tags["groceries-environment"] == "disposable-staging"
          and $tags["groceries-run-id"] == $run_id
          and ($tags["groceries-expires-at"] | try (fromdateiso8601 | type == "number") catch false)
          and .isStaticIp == false
          and all(.hardware.disks[]?; .isSystemDisk == true)
      ' <<<"$instance" >/dev/null || fail "Refusing to delete $name. Check ownership tags and attached resources."
    elif [[ $? -eq 3 ]]; then
      exit 0
    else
      fail "Failed to look up run $run_id."
    fi

    # The instance owns its bundled system disk and dynamic public address.
    if ! result=$(lightsail delete-instance --instance-name "$name" 2>&1); then
      [[ "$result" == *"(NotFoundException)"* ]] && exit 0
      fail "$result"
    fi
    check_operation <<<"$result" || fail "Deletion failed for run $run_id."

    for ((attempt = 0; attempt < 60; attempt++)); do
      if instance=$(read_instance); then
        sleep 3
      elif [[ $? -eq 3 ]]; then
        exit 0
      else
        fail "Failed to verify deletion of run $run_id."
      fi
    done
    fail "Timed out waiting for deletion of run $run_id."
    ;;
  *) usage ;;
esac
