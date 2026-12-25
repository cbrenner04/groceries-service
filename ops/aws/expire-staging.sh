#!/usr/bin/env bash
set -euo pipefail

zone_id=${AWS_STAGING_HOSTED_ZONE_ID:-}
if [[ ! "$zone_id" =~ ^Z[A-Z0-9]+$ ]]; then
  printf 'Set AWS_STAGING_HOSTED_ZONE_ID to the hosted zone authorized for cleanup.\n' >&2
  exit 2
fi

record_name=api-staging.groceries-app.com.
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
aws_json() {
  aws "$@" --region us-east-1 --output json --no-cli-pager
}

expired=$(aws_json lightsail get-instances | jq -c '
  .instances[]
  | (.tags // [] | group_by(.key)
    | map(select(length == 1) | .[0] | {key, value}) | from_entries) as $tags
  | ($tags["groceries-run-id"] // "") as $run_id
  | ($tags["groceries-expires-at"] // "") as $expiry
  | select($tags["groceries-environment"] == "disposable-staging"
    and ($run_id | test("\\A[a-z0-9][a-z0-9-]{0,39}\\z"))
    and .name == ("groceries-staging-" + $run_id)
    and ($expiry | try (fromdateiso8601 as $deadline
      | ($deadline | todateiso8601) == $expiry and $deadline <= now) catch false))
  | {run_id: $run_id, name, arn, publicIpAddress, tags: (.tags | sort_by(.key))}
')

remove_owned_record() {
  local candidate=$1 name=$2 ip records change current
  ip=$(jq -r '.publicIpAddress // empty' <<<"$candidate") || return 1
  [[ -n "$ip" ]] || return 0

  records=$(aws_json route53 list-resource-record-sets --hosted-zone-id "$zone_id" \
    --start-record-name "$record_name" --start-record-type A --max-items 1) || return 1
  change=$(jq -c --arg name "$record_name" --arg ip "$ip" '
    .ResourceRecordSets[0]
    | select(.Name == $name and .Type == "A" and .SetIdentifier == null
      and .ResourceRecords == [{Value: $ip}])
    | {Changes: [{Action: "DELETE", ResourceRecordSet: .}]}
  ' <<<"$records") || return 1
  [[ -n "$change" ]] || return 0

  # Confirm the expired instance still holds this address before changing DNS.
  current=$(aws_json lightsail get-instance --instance-name "$name") || return 1
  jq -e --argjson candidate "$candidate" '
    .instance
    | .arn == $candidate.arn and .name == $candidate.name
      and .publicIpAddress == $candidate.publicIpAddress
      and (.tags | sort_by(.key)) == $candidate.tags
      and .isStaticIp == false
      and all(.hardware.disks[]?; .isSystemDisk == true)
  ' <<<"$current" >/dev/null || return 1

  # Route 53 requires an exact record match, including the address and TTL.
  aws_json route53 change-resource-record-sets --hosted-zone-id "$zone_id" \
    --change-batch "$change" >/dev/null
}

status=0
while IFS= read -r candidate; do
  [[ -n "$candidate" ]] || continue
  run_id=$(jq -r '.run_id' <<<"$candidate")
  name=$(jq -r '.name' <<<"$candidate")
  if remove_owned_record "$candidate" "$name" && "$script_dir/staging-host.sh" delete "$run_id"; then
    printf 'Cleaned up expired staging run %s.\n' "$run_id"
  else
    printf 'Cleanup failed for staging run %s. The next scheduled pass will retry.\n' "$run_id" >&2
    status=1
  fi
done <<<"$expired"
exit "$status"
