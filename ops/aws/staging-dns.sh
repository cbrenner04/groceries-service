#!/usr/bin/env bash
set -euo pipefail

record_name=api-staging.groceries-app.com.
staging_origin=https://staging.groceries-app.com

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

aws_json() {
  aws "$@" --region us-east-1 --output json --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 10
}

read_staging_instance() {
  local run_id=$1 ip=$2 allow_expired=$3 instance
  [[ "$run_id" =~ ^[a-z0-9][a-z0-9-]{0,39}$ ]] || fail "Invalid staging run ID."
  jq -en --arg ip "$ip" '
    $ip | test("\\A([0-9]{1,3}\\.){3}[0-9]{1,3}\\z")
    and (split(".") | all(.[]; tonumber <= 255 and (tonumber | tostring) == .))
  ' >/dev/null || fail "Set STAGING_IPV4 from the host creation result."

  if ! instance=$(aws_json lightsail get-instance --instance-name "groceries-staging-$run_id" 2>&1); then
    if [[ "$instance" == *"(NotFoundException)"* ]]; then
      return 3
    fi
    printf '%s\n' "$instance" >&2
    return 1
  fi
  jq -e --arg run_id "$run_id" --arg ip "$ip" --argjson allow_expired "$allow_expired" '
    .instance
    | (.tags // [] | group_by(.key)
      | map(select(length == 1) | .[0] | {key, value}) | from_entries) as $tags
    | ($tags["groceries-expires-at"] // "") as $expiry
    | ($expiry | fromdateiso8601) as $deadline
    | .name == ("groceries-staging-" + $run_id)
      and .publicIpAddress == $ip and .isStaticIp == false
      and all(.hardware.disks[]?; .isSystemDisk == true)
      and $tags["groceries-environment"] == "disposable-staging"
      and $tags["groceries-run-id"] == $run_id
      and ($deadline | todateiso8601) == $expiry
      and ($allow_expired or (.state.name == "running" and $deadline > now))
  ' <<<"$instance" >/dev/null || fail "Refusing DNS or TLS operation without a matching staging host."
}

read_record() {
  aws_json route53 list-resource-record-sets --hosted-zone-id "$zone_id" \
    --start-record-name "$record_name" --start-record-type A --max-items 1 |
    jq -c --arg name "$record_name" '
      .ResourceRecordSets[0] | select(.Name == $name and .Type == "A")'
}

owns_record() {
  jq -e --arg ip "$ip" '
    .SetIdentifier == null and .AliasTarget == null and .HealthCheckId == null
    and .ResourceRecords == [{Value: $ip}]
  ' >/dev/null <<<"$1"
}

change_record() {
  local batch
  batch=$(jq -cn --arg action "$1" --argjson record "$2" \
    '{Changes: [{Action: $action, ResourceRecordSet: $record}]}') || return 1
  aws_json route53 change-resource-record-sets --hosted-zone-id "$zone_id" \
    --change-batch "$batch" >/dev/null
}

wait_for_authoritative_dns() {
  local zone_name=${record_name#*.} records servers server answer attempt ready
  records=$(aws_json route53 list-resource-record-sets --hosted-zone-id "$zone_id" \
    --start-record-name "$zone_name" --start-record-type NS --max-items 1)
  servers=$(jq -er --arg name "$zone_name" '
    .ResourceRecordSets[0] | select(.Name == $name and .Type == "NS")
    | .ResourceRecords[] | .Value | select(test("\\A[a-zA-Z0-9.-]+\\.\\z"))
  ' <<<"$records") || fail "Could not find the staging zone's authoritative name servers."

  # Route 53 can list a change before the authoritative servers answer for it.
  for ((attempt = 0; attempt < 30; attempt++)); do
    ready=true
    while IFS= read -r server; do
      if ! answer=$(dig +time=2 +tries=1 +short +norecurse "@$server" "$record_name" A) ||
        [[ "$answer" != "$ip" ]]; then
        ready=false
        break
      fi
    done <<<"$servers"
    if [[ "$ready" == true ]]; then
      return 0
    fi
    sleep 3
  done
  fail "Timed out waiting for authoritative DNS for staging run $run_id."
}

publish_record() {
  local current desired attempt
  command -v dig >/dev/null || fail "Install dig on the staging runner before publishing DNS."
  current=$(read_record)
  if [[ -z "$current" ]]; then
    desired=$(jq -cn --arg name "$record_name" --arg ip "$ip" \
      '{Name: $name, Type: "A", TTL: 60, ResourceRecords: [{Value: $ip}]}')
    # A racing CREATE can win or the response can be lost. Confirm the exact value either way.
    change_record CREATE "$desired" || printf 'Checking DNS after an unsuccessful CREATE response.\n' >&2
  fi

  for ((attempt = 0; attempt < 15; attempt++)); do
    current=$(read_record)
    if [[ -n "$current" ]]; then
      owns_record "$current" || fail "Staging DNS already points to a different run."
      wait_for_authoritative_dns
      printf 'Route 53 points to staging run %s.\n' "$run_id"
      return 0
    fi
    sleep 2
  done
  fail "Timed out confirming the staging DNS record."
}

remove_record() {
  local current
  current=$(read_record)
  if [[ -z "$current" ]] || ! owns_record "$current"; then
    return 0
  fi
  # Route 53 compares the whole record. A replacement between read and delete is safe.
  read_staging_instance "$run_id" "$ip" true
  if ! change_record DELETE "$current"; then
    current=$(read_record)
    if [[ -n "$current" ]] && owns_record "$current"; then
      fail "Could not remove the staging DNS record."
    fi
  fi
}

response_has_header() {
  local name=$1 value=$2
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
  ' "$headers"
}

verify_https() (
  local host=${record_name%.} url="https://${record_name%.}/lists" attempt result
  local headers token tokens=(access-token expiry token-type uid client)
  local curl_args=(-q --noproxy '*' --silent --connect-timeout 3 --max-time 6 --output /dev/null)
  umask 077
  headers=$(mktemp)
  trap 'rm -f -- "$headers"' EXIT

  for ((attempt = 0; attempt < 60; attempt++)); do
    if result=$(curl "${curl_args[@]}" --resolve "$host:443:$ip" --write-out '%{http_code}' "$url") &&
       [[ "$result" == 401 ]] &&
       result=$(curl "${curl_args[@]}" --resolve "$host:80:$ip" --write-out '%{http_code} %{redirect_url}' \
         "http://$host/lists") && [[ "$result" == "308 $url" ]] &&
       result=$(curl "${curl_args[@]}" --ipv4 --header "Origin: $staging_origin" --dump-header "$headers" \
         --write-out '%{http_code} %{remote_ip}' "$url") && [[ "$result" == "401 $ip" ]]; then
      response_has_header Access-Control-Allow-Origin "$staging_origin" || fail "Missing staging CORS origin."
      for token in "${tokens[@]}"; do
        response_has_header Access-Control-Expose-Headers "$token" || fail "Missing CORS exposure for $token."
      done

      result=$(curl "${curl_args[@]}" --resolve "$host:443:$ip" --request OPTIONS --dump-header "$headers" \
        --header "Origin: $staging_origin" --header 'Access-Control-Request-Method: GET' \
        --header 'Access-Control-Request-Headers: access-token, expiry, token-type, uid, client, content-type' \
        --write-out '%{http_code}' "$url")
      [[ "$result" == 200 || "$result" == 204 ]] || fail "Staging preflight did not succeed."
      response_has_header Access-Control-Allow-Origin "$staging_origin" || fail "Preflight rejected the origin."
      response_has_header Access-Control-Allow-Methods GET || fail "Preflight rejected GET."
      for token in "${tokens[@]}" content-type; do
        response_has_header Access-Control-Allow-Headers "$token" || fail "Preflight rejected the $token header."
      done
      printf 'Trusted staging HTTPS and CORS verified for %s.\n' "$run_id"
      exit 0
    fi
    sleep 3
  done
  fail "Timed out waiting for staging DNS, trusted TLS and the protected API response."
)

main() {
  local zone_id=${AWS_STAGING_HOSTED_ZONE_ID:-} ip=${STAGING_IPV4:-} action=${1:-} run_id=${2:-} status
  [[ $# == 2 && "$action" =~ ^(publish|verify|remove)$ ]] ||
    fail "Usage: staging-dns.sh {publish|verify|remove} RUN_ID"
  [[ "$zone_id" =~ ^Z[A-Z0-9]+$ ]] || fail "Set AWS_STAGING_HOSTED_ZONE_ID to the staging hosted zone."
  case "$action" in
    remove)
      read_staging_instance "$run_id" "$ip" true || {
        status=$?
        [[ "$status" == 3 ]] && return 0
        return "$status"
      }
      remove_record
      ;;
    publish|verify)
      read_staging_instance "$run_id" "$ip" false || fail "Could not confirm the staging host."
      if [[ "$action" == publish ]]; then
        publish_record
      else
        verify_https
      fi
      ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
