#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat >&2 <<'USAGE'
Usage:
  staging-host.sh create RUN_ID EXPIRES_AT SSH_IPV4_CIDR [nano_3_0|micro_3_0]
  staging-host.sh delete RUN_ID

RUN_ID must be unique per attempt, with 1–40 lowercase letters, digits or hyphens, starting with a letter or digit.
EXPIRES_AT must be in UTC (YYYY-MM-DDTHH:MM:SSZ).
SSH_IPV4_CIDR must be the automation runner's public IPv4 address with a /32 suffix.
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
  jq -e '(.operations // [.operation]) | length > 0 and all(.[]; .status and .status != "Failed")' >/dev/null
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
      --tags "${tags[@]}" | check_operation || fail "Create failed for run $run_id."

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
