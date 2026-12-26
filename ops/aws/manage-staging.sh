#!/usr/bin/env bash
set +x
set -euo pipefail

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

aws_json() {
  aws "$@" --region us-east-1 --output json --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 10
}

public_ipv4() {
  python3 - "$1" <<'PYTHON'
import ipaddress
import sys

try:
    address = ipaddress.IPv4Address(sys.argv[1])
except ValueError:
    raise SystemExit(1)
if not address.is_global or address.is_multicast or address.is_reserved:
    raise SystemExit(1)
PYTHON
}

read_instance() {
  local result
  if result=$(aws_json lightsail get-instance --instance-name "$name" 2>&1); then
    printf '%s\n' "$result"
  elif [[ "$result" == *"(NotFoundException)"* ]]; then
    return 3
  else
    fail "Could not read the Lightsail host for run $run_id."
  fi
}

instance_identity() {
  jq -ce --arg name "$name" --arg run_id "$run_id" --arg action "$action" '
    .instance
    | (.tags // [] | group_by(.key)
      | map(select(length == 1) | .[0] | {key, value}) | from_entries) as $tags
    | $tags["groceries-expires-at"] as $expiry
    | ($expiry | fromdateiso8601) as $deadline
    | select(.name == $name and (.arn | type == "string" and length > 0)
        and $tags["groceries-environment"] == "disposable-staging"
        and $tags["groceries-run-id"] == $run_id and ($deadline | todateiso8601) == $expiry
        and .isStaticIp == false and all(.hardware.disks[]?; .isSystemDisk == true)
        and ($action == "stop" or (.state.name == "running" and $deadline > now)))
    | {arn, ip: .publicIpAddress, expiry: $expiry}
  ' <<<"$1" 2>/dev/null
}

confirm_instance() {
  if current=$(read_instance); then
    [[ "$(instance_identity "$current")" == "$identity" ]] ||
      fail "Host ownership, address, attachments or expiry changed for run $run_id."
  else
    return "$?"
  fi
}

read_dns() {
  aws_json route53 list-resource-record-sets --hosted-zone-id "$zone_id" \
    --start-record-name "$record_name" --start-record-type A --max-items 2 |
    jq -er --arg name "$record_name" '
      [.ResourceRecordSets[] | select(.Name == $name and (.Type == "A" or .Type == "AAAA" or .Type == "CNAME"))]
      | if length == 0 then "__absent__"
        elif length == 1 then .[0]
          | select(.Type == "A" and keys == ["Name", "ResourceRecords", "TTL", "Type"]
              and (.ResourceRecords | length == 1))
          | .ResourceRecords[0].Value | select(type == "string" and length > 0)
        else empty end
    '
}

confirm_dns() {
  dns=$(read_dns) || fail "Could not confirm an unambiguous staging DNS record for run $run_id."
}

action=${1:-}
run_id=${2:-}
operator_ipv4=${3:-}
zone_id=${AWS_STAGING_HOSTED_ZONE_ID:-}
record_name=api-staging.groceries-app.com.
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

[[ "$run_id" =~ ^[1-9][0-9]{0,29}-[1-9][0-9]{0,8}$ && ${#run_id} -le 40 ]] ||
  fail "Use the GitHub run ID and attempt, joined by a hyphen."
[[ "$zone_id" =~ ^Z[A-Z0-9]+$ ]] || fail "Set AWS_STAGING_HOSTED_ZONE_ID to the staging hosted zone."
case "$action:$#" in
  authorize:3)
    public_ipv4 "$operator_ipv4" || fail "Authorize requires one routable public IPv4 address."
    ;;
  stop:2) ;;
  *) fail "Usage: manage-staging.sh authorize RUN_ID IPV4 | stop RUN_ID" ;;
esac

name="groceries-staging-$run_id"
if instance=$(read_instance); then
  identity=$(instance_identity "$instance") ||
    fail "Refusing to manage a host without matching staging ownership, attachments and expiry."
else
  [[ $? == 3 && "$action" == stop ]] || fail "No active staging host exists for run $run_id."
  printf 'Staging host for run %s is already absent.\n' "$run_id"
  exit 0
fi

ip=$(jq -er '.ip' <<<"$identity") || fail "Staging run $run_id has no public address."
public_ipv4 "$ip" || fail "Staging run $run_id has an invalid public address."
confirm_dns

firewall_rules() {
  jq -ce '
    .instance.networking.ports
    | select(type == "array")
    | map({fromPort, toPort, protocol, cidrs: (.cidrs // [] | sort),
           ipv6Cidrs: (.ipv6Cidrs // [] | sort), cidrListAliases: (.cidrListAliases // [] | sort)})
    | sort_by(.fromPort)
  ' <<<"$1"
}

wait_for_operations() {
  local ids id operation attempt
  ids=$(jq -er '
    (.operations // [.operation])
    | select(length > 0 and all(.[]; (.id | type == "string" and length > 0)))
    | .[].id
  ' <<<"$1") || return 1
  while IFS= read -r id; do
    for ((attempt = 0; attempt < 60; attempt++)); do
      operation=$(aws_json lightsail get-operation --operation-id "$id" 2>/dev/null) || return 1
      if jq -e '.operation.isTerminal == true' <<<"$operation" >/dev/null; then
        jq -e '.operation.status | IN("Succeeded", "Completed")' <<<"$operation" >/dev/null || return 1
        break
      fi
      sleep 3
    done
    ((attempt < 60)) || return 1
  done <<<"$ids"
}

authorize() {
  local rules desired port_infos response attempt
  [[ "$dns" == "$ip" ]] || fail "Staging DNS no longer points to run $run_id."
  confirm_instance || fail "Staging run $run_id disappeared before authorization."
  rules=$(firewall_rules "$current") || fail "Could not read the staging firewall."
  desired=$(jq -ce --arg cidr "$operator_ipv4/32" '
    select(all(.[]; .protocol == "tcp" and .fromPort == .toPort)
      and (map(.fromPort) | IN([80, 443], [22, 80, 443]))
      and all(.[] | select(.fromPort != 22); (.cidrs | index("0.0.0.0/0")) != null))
    | map(select(.fromPort != 22))
    | [{fromPort: 22, toPort: 22, protocol: "tcp", cidrs: [$cidr], ipv6Cidrs: [], cidrListAliases: []}] + .
  ' <<<"$rules") || fail "Refusing to replace unexpected staging firewall rules."

  if [[ "$rules" == "$desired" ]]; then
    printf 'SSH access for staging run %s is already authorized.\n' "$run_id"
    return
  fi

  port_infos=$(jq -c 'map(with_entries(select(.value != [])))' <<<"$desired")
  # Recheck DNS before the firewall mutation. Expiry cleanup can run independently.
  confirm_dns
  [[ "$dns" == "$ip" ]] || fail "Staging DNS changed before authorization for run $run_id."
  confirm_instance || fail "Staging run $run_id disappeared before authorization."
  [[ "$(firewall_rules "$current")" == "$rules" ]] || fail "The staging firewall changed. Retry authorization."
  response=$(aws_json lightsail put-instance-public-ports --instance-name "$name" --port-infos "$port_infos" \
    2>/dev/null) || fail "Could not update the staging firewall. Retry authorization."
  wait_for_operations "$response" || fail "Could not confirm a successful Lightsail firewall operation. Retry authorization."

  for ((attempt = 0; attempt < 20; attempt++)); do
    confirm_instance || fail "Staging run $run_id disappeared before SSH access was verified."
    confirm_dns
    [[ "$dns" == "$ip" ]] || fail "Staging DNS changed before SSH access was verified."
    if [[ "$(firewall_rules "$current")" == "$desired" ]]; then
      printf 'Verified SSH access for staging run %s.\n' "$run_id"
      return
    fi
    sleep 3
  done
  fail "Could not verify the intended staging firewall. Retry authorization."
}

stop() {
  if [[ "$dns" == "$ip" ]]; then
    confirm_instance || fail "Staging run $run_id disappeared before DNS removal. Check cleanup and retry."
    STAGING_IPV4=$ip "$script_dir/staging-dns.sh" remove "$run_id" ||
      fail "Could not remove staging DNS for run $run_id. Retry stop."
    confirm_dns
  fi
  # An absent record also permits retry after a successful DNS removal and failed host deletion.
  [[ "$dns" == __absent__ ]] || fail "Staging DNS still points to a host. Refusing to delete run $run_id."
  if confirm_instance; then
    "$script_dir/staging-host.sh" delete "$run_id" ||
      fail "Staging DNS is absent, but host deletion for run $run_id could not be confirmed. Retry stop."
  elif [[ $? != 3 ]]; then
    fail "Staging DNS is absent, but host ownership could not be confirmed. Retry stop."
  fi
  printf 'Stopped staging run %s and confirmed DNS removal.\n' "$run_id"
}

"$action"
