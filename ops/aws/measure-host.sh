#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

# Measure idle, concurrent API + local feature suite, and maintenance peaks on a
# retained disposable AWS staging host (Lightsail nano_3_0 or micro_3_0).
#
# Usage:
#   ops/aws/measure-host.sh {idle|workload|maintenance|all} RUN_ID
#
# Optional environment variables:
#   FEATURES_DIR      Path to local groceries_features checkout (runs list create + share specs during workload)
#   WORKLOAD_WORKERS  Concurrent synthetic API worker pairs (default: 6)
#   WORKLOAD_ROUNDS   Rounds per worker pair (default: 4)
#   IDLE_SECONDS      Idle sampling duration in seconds (default: 15)
#   SYNTHETIC_DB_MB   Target synthetic DB size in MiB for maintenance backup/upgrade rehearsal (default: 20)

REPOSITORY=cbrenner04/groceries-service
API_HOST=api-staging.groceries-app.com
API_URL="https://${API_HOST}"
FRONTEND_URL=https://staging.groceries-app.com

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

aws_json() {
  aws "$@" --region us-east-1 --output json --no-cli-pager --cli-connect-timeout 5 --cli-read-timeout 15
}

gh_json() {
  gh api --hostname github.com "repos/${REPOSITORY}${1:+/$1}"
}

action=${1:-}
run_id=${2:-}
[[ $# -eq 2 && "$action" =~ ^(idle|workload|maintenance|all)$ ]] ||
  fail "Usage: measure-host.sh {idle|workload|maintenance|all} RUN_ID"
[[ "$run_id" =~ ^[1-9][0-9]{0,29}-[1-9][0-9]{0,8}$ && ${#run_id} -le 40 ]] ||
  fail "RUN_ID must be a GitHub Actions run ID and attempt joined by a hyphen."

for cmd in aws gh jq dig ssh scp curl python3; do
  command -v "$cmd" >/dev/null || fail "Required command not found: $cmd"
done

WORKLOAD_WORKERS=${WORKLOAD_WORKERS:-6}
WORKLOAD_ROUNDS=${WORKLOAD_ROUNDS:-4}
IDLE_SECONDS=${IDLE_SECONDS:-15}
SYNTHETIC_DB_MB=${SYNTHETIC_DB_MB:-20}
[[ "$WORKLOAD_WORKERS" =~ ^[1-9][0-9]*$ && "$WORKLOAD_ROUNDS" =~ ^[1-9][0-9]*$ ]] ||
  fail "WORKLOAD_WORKERS and WORKLOAD_ROUNDS must be positive integers."
[[ "$IDLE_SECONDS" =~ ^[1-9][0-9]*$ && "$SYNTHETIC_DB_MB" =~ ^[1-9][0-9]*$ ]] ||
  fail "IDLE_SECONDS and SYNTHETIC_DB_MB must be positive integers."

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
name="groceries-staging-${run_id}"
db_name="groceries_staging_${run_id//-/_}"
gh_run=${run_id%-*}
gh_attempt=${run_id#*-}

work_dir=$(mktemp -d)
remote_dir=
cleanup() {
  local status=$?
  if [[ -n "$remote_dir" && -f "$work_dir/key" && -f "$work_dir/known_hosts" ]]; then
    remote "sudo -n rm -rf -- '$remote_dir'" >/dev/null 2>&1 || true
  fi
  rm -rf -- "$work_dir"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

verify_target() {
  local instance dns_records dns_ip default_branch workflow_id attempt_json conn_file
  instance=$(aws_json lightsail get-instance --instance-name "$name") ||
    fail "Could not read Lightsail instance $name."
  jq -e --arg name "$name" --arg run_id "$run_id" '
    .instance
    | (.tags // [] | group_by(.key)
      | map(select(length == 1) | .[0] | {key, value}) | from_entries) as $tags
    | ($tags["groceries-expires-at"] // "") as $expiry
    | ($expiry | fromdateiso8601) as $deadline
    | .name == $name
      and .state.name == "running"
      and .isStaticIp == false
      and all(.hardware.disks[]?; .isSystemDisk == true)
      and $tags["groceries-environment"] == "disposable-staging"
      and $tags["groceries-run-id"] == $run_id
      and ($deadline | todateiso8601) == $expiry
      and $deadline > now
      and all(.networking.ports[]?; (5432 < .fromPort) or (5432 > .toPort))
  ' <<<"$instance" >/dev/null || fail "Refusing target without valid disposable staging ownership, expiry or private DB."

  ip=$(jq -er '.instance.publicIpAddress' <<<"$instance")
  bundle_id=$(jq -er '.instance.bundleId' <<<"$instance")
  cpu_count=$(jq -er '.instance.hardware.cpuCount' <<<"$instance")
  ram_gb=$(jq -er '.instance.hardware.ramSizeInGb' <<<"$instance")
  disk_gb=$(jq -er '.instance.hardware.disks[0].sizeInGb' <<<"$instance")
  expiry=$(jq -er '.instance.tags[] | select(.key == "groceries-expires-at") | .value' <<<"$instance")

  dns_records=$(printf '%s\n%s\n' \
    "$(dig +short +time=3 +tries=2 "${API_HOST}." A)" \
    "$(dig +short +time=3 +tries=2 "${API_HOST}." AAAA)" | awk 'NF')
  [[ "$dns_records" == "$ip" ]] ||
    fail "DNS for $API_HOST ($dns_records) does not match $name ($ip)."

  default_branch=$(gh_json "" | jq -er '.default_branch')
  workflow_id=$(gh_json "actions/workflows/run-staging.yml" | jq -er '.id')
  attempt_json=$(gh_json "actions/runs/${gh_run}/attempts/${gh_attempt}")
  jq -e --argjson run "$gh_run" --argjson attempt "$gh_attempt" --argjson wf "$workflow_id" \
    --arg branch "$default_branch" --arg repo "$REPOSITORY" '
    .id == $run and .run_attempt == $attempt and .workflow_id == $wf
      and .head_branch == $branch and .path == ".github/workflows/run-staging.yml"
      and .event == "workflow_dispatch" and .status == "completed" and .conclusion == "success"
      and .head_repository.full_name == $repo
  ' <<<"$attempt_json" >/dev/null ||
    fail "Run $run_id is not a successful Run AWS staging attempt from $default_branch."

  gh run download "$gh_run" --repo "github.com/${REPOSITORY}" \
    --name "staging-connection-${run_id}" --dir "$work_dir/conn" >/dev/null ||
    fail "Could not download staging-connection-${run_id} artifact."
  conn_file="$work_dir/conn/staging-connection.json"
  jq -e --arg run_id "$run_id" --arg ip "$ip" --arg expiry "$expiry" \
    --arg api "$API_URL" --arg fe "$FRONTEND_URL" '
    .run_id == $run_id and .ipv4 == $ip and .expiry == $expiry
      and .api_url == $api and .frontend_url == $fe
      and (.service_commit | test("^[0-9a-f]{40}$"))
      and (.release_sha256 | test("^[0-9a-f]{64}$"))
      and ((.release_artifact_id | tostring) | test("^[1-9][0-9]*$"))
      and (.ssh_host_key | test("^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}$"))
  ' "$conn_file" >/dev/null || fail "Connection artifact metadata or SSH pin mismatch."

  service_commit=$(jq -er '.service_commit' "$conn_file")
  release_artifact_id=$(jq -er '.release_artifact_id | tostring' "$conn_file")
  release_sha256=$(jq -er '.release_sha256' "$conn_file")
  ssh_host_key=$(jq -er '.ssh_host_key' "$conn_file")

  printf '%s %s\n' "$ip" "$ssh_host_key" >"$work_dir/known_hosts"
  chmod 0600 "$work_dir/known_hosts"

  aws_json lightsail get-instance-access-details --instance-name "$name" --protocol ssh >"$work_dir/access.json"
  ssh_user=$(jq -er --arg ip "$ip" --arg name "$name" '
    .accessDetails | select(.ipAddress == $ip and .instanceName == $name and .protocol == "ssh")
    | .username | select(test("^[a-z_][a-z0-9_-]*$"))
  ' "$work_dir/access.json")
  jq -er '.accessDetails.privateKey | select(type == "string" and length > 0)' "$work_dir/access.json" >"$work_dir/key"
  jq -er '.accessDetails.certKey | select(type == "string" and length > 0)' "$work_dir/access.json" >"$work_dir/key-cert.pub"
  chmod 0600 "$work_dir/key"
  rm -f "$work_dir/access.json"
}

remote() {
  ssh -T -F /dev/null -i "$work_dir/key" -o IdentityAgent=none -o IdentitiesOnly=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$work_dir/known_hosts" -o HostKeyAlgorithms=ssh-ed25519 \
    -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=10 -o ServerAliveInterval=10 \
    -o ServerAliveCountMax=3 "${ssh_user}@${ip}" "$@"
}

scp_remote() {
  scp -F /dev/null -i "$work_dir/key" -o IdentityAgent=none -o IdentitiesOnly=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$work_dir/known_hosts" -o HostKeyAlgorithms=ssh-ed25519 \
    -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=10 "$@"
}

install_remote_sampler() {
  remote_dir=$(remote 'sudo -n mktemp -d /run/groceries-sizing.XXXXXXXX')
  [[ "$remote_dir" =~ ^/run/groceries-sizing\.[A-Za-z0-9]{8}$ ]] || {
    remote_dir=
    fail "Unexpected remote temp directory."
  }
  remote "sudo -n chmod 0755 '$remote_dir'"
  remote "sudo -n bash -c 'cat > $remote_dir/sampler.py && chmod 0755 $remote_dir/sampler.py'" <<'PYTHON'
#!/usr/bin/env python3
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import time

out_path = sys.argv[1]
db_name = sys.argv[2]
stop_requested = False

def handle_signal(_signum, _frame):
    global stop_requested
    stop_requested = True

signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)

OOM_RE = re.compile(r"(Out of memory|oom-kill|Killed process|invoked oom-killer)", re.I)
STATUS_5XX_RE = re.compile(r"\bstatus=5[0-9]{2}(?:\s|$)")

def read_meminfo():
    vals = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as fh:
        for line in fh:
            k, v = line.split(":", 1)
            vals[k] = int(v.strip().split()[0])
    return vals

def read_vmstat():
    vals = {"pswpin": 0, "pswpout": 0}
    with open("/proc/vmstat", "r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) == 2 and parts[0] in vals:
                vals[parts[0]] = int(parts[1])
    return vals

def count_oom():
    try:
        out = subprocess.check_output(
            ["/usr/bin/journalctl", "-k", "--no-pager", "--quiet"],
            stderr=subprocess.DEVNULL, text=True, timeout=5
        )
        return sum(1 for line in out.splitlines() if OOM_RE.search(line))
    except Exception:
        return -1

def count_5xx_since(since_epoch):
    try:
        out = subprocess.check_output(
            ["/usr/bin/journalctl", "-u", "groceries.service", "--no-pager", "--quiet",
             "--since", f"@{int(since_epoch)}"],
            stderr=subprocess.DEVNULL, text=True, timeout=5
        )
        return sum(1 for line in out.splitlines() if STATUS_5XX_RE.search(line))
    except Exception:
        return -1

def disk_root():
    out = subprocess.check_output(["/bin/df", "-Pm", "/"], text=True, timeout=5).splitlines()[1].split()
    return {"total_mib": int(out[1]), "used_mib": int(out[2]), "avail_mib": int(out[3]), "use_pct": out[4]}

def db_size_mib():
    try:
        out = subprocess.check_output(
            ["/usr/sbin/runuser", "-u", "postgres", "--", "/usr/lib/postgresql/17/bin/psql",
             "--no-psqlrc", "--host", "/var/run/postgresql", "--dbname", db_name,
             "-Atc", "SELECT round(pg_database_size(current_database()) / 1048576.0, 2)"],
            stderr=subprocess.DEVNULL, text=True, timeout=5
        ).strip()
        return float(out)
    except Exception:
        return None

def service_rss_mib():
    buckets = {"puma": 0, "postgres": 0, "caddy": 0, "staging_mail": 0, "monitoring": 0, "other_ruby": 0, "pg_tools": 0}
    try:
        out = subprocess.check_output(["/bin/ps", "-eo", "rss=,args="], text=True, timeout=5)
    except Exception:
        return buckets
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        rss_kb, cmd = int(parts[0]), parts[1]
        if "puma" in cmd:
            buckets["puma"] += rss_kb
        elif "postgres:" in cmd or "/usr/lib/postgresql/17/bin/postgres" in cmd:
            buckets["postgres"] += rss_kb
        elif "/usr/bin/caddy" in cmd:
            buckets["caddy"] += rss_kb
        elif "aiosmtpd" in cmd:
            buckets["staging_mail"] += rss_kb
        elif "send-monitoring.py" in cmd or "health-check" in cmd:
            buckets["monitoring"] += rss_kb
        elif "pg_dump" in cmd or "pg_restore" in cmd:
            buckets["pg_tools"] += rss_kb
        elif "/opt/groceries/" in cmd and "ruby" in cmd:
            buckets["other_ruby"] += rss_kb
    return {k: round(v / 1024.0, 1) for k, v in buckets.items()}

start_ts = time.time()
oom_start = count_oom()
vm_start = read_vmstat()
vm_prev = dict(vm_start)
mem_avails = []
swap_used_peak = 0.0
load_max = 0.0
rss_peaks = {}
swap_active_secs = 0
swap_consec = 0
swap_consec_max = 0
mem_total_mib = 0.0
swap_total_mib = 0.0

while not stop_requested:
    m = read_meminfo()
    vm = read_vmstat()
    mem_total_mib = round(m["MemTotal"] / 1024.0, 1)
    avail = round(m["MemAvailable"] / 1024.0, 1)
    swap_total_mib = round(m.get("SwapTotal", 0) / 1024.0, 1)
    swap_used = round((m.get("SwapTotal", 0) - m.get("SwapFree", 0)) / 1024.0, 1)
    mem_avails.append(avail)
    if swap_used > swap_used_peak:
        swap_used_peak = swap_used
    if (vm["pswpin"] - vm_prev["pswpin"] > 0) or (vm["pswpout"] - vm_prev["pswpout"] > 0):
        swap_active_secs += 1
        swap_consec += 1
        if swap_consec > swap_consec_max:
            swap_consec_max = swap_consec
    else:
        swap_consec = 0
    vm_prev = vm
    load1 = os.getloadavg()[0]
    if load1 > load_max:
        load_max = load1
    for k, v in service_rss_mib().items():
        if v > rss_peaks.get(k, 0.0):
            rss_peaks[k] = v
    time.sleep(1)

vm_end = read_vmstat()
oom_end = count_oom()
result = {
    "duration_s": round(time.time() - start_ts, 1),
    "samples": len(mem_avails),
    "mem_total_mib": mem_total_mib,
    "mem_avail_min_mib": min(mem_avails) if mem_avails else None,
    "mem_avail_median_mib": round(statistics.median(mem_avails), 1) if mem_avails else None,
    "mem_avail_end_mib": mem_avails[-1] if mem_avails else None,
    "swap_total_mib": swap_total_mib,
    "swap_used_peak_mib": swap_used_peak,
    "pswpin_delta": vm_end["pswpin"] - vm_start["pswpin"],
    "pswpout_delta": vm_end["pswpout"] - vm_start["pswpout"],
    "swap_active_seconds": swap_active_secs,
    "swap_max_consecutive_seconds": swap_consec_max,
    "oom_events_delta": (oom_end - oom_start) if (oom_start >= 0 and oom_end >= 0) else -1,
    "http_5xx_count": count_5xx_since(start_ts),
    "load_1m_max": round(load_max, 2),
    "service_rss_peak_mib": rss_peaks,
    "disk_root": disk_root(),
    "db_size_mib": db_size_mib(),
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(result, fh)
PYTHON
}

start_sampler() {
  local phase=$1
  remote "sudo -n bash -c '
    rm -f $remote_dir/${phase}.json $remote_dir/${phase}.pid
    nohup python3 -I $remote_dir/sampler.py $remote_dir/${phase}.json $db_name </dev/null >/dev/null 2>&1 &
    echo \$! > $remote_dir/${phase}.pid
  '"
  sleep 2
}

stop_sampler() {
  local phase=$1
  remote "sudo -n bash -c '
    pid=\$(cat $remote_dir/${phase}.pid 2>/dev/null || true)
    if [[ -n \"\$pid\" ]] && kill -0 \"\$pid\" 2>/dev/null; then
      kill -TERM \"\$pid\" 2>/dev/null || true
      for ((i=0; i<30; i++)); do
        kill -0 \"\$pid\" 2>/dev/null || break
        sleep 0.5
      done
    fi
    cat $remote_dir/${phase}.json
  '"
}

probe_https_latency() {
  local count=${1:-10}
  python3 - "$API_URL/lists" "$count" <<'PYTHON'
import json
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.request

url, count = sys.argv[1], int(sys.argv[2])
ctx = ssl.create_default_context()
latencies = []
statuses = {}
errors = 0
for _ in range(count):
    req = urllib.request.Request(url, method="GET")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            code = resp.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except Exception:
        errors += 1
        continue
    latencies.append((time.monotonic() - t0) * 1000.0)
    statuses[str(code)] = statuses.get(str(code), 0) + 1

latencies.sort()
p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else None
print(json.dumps({
    "requests": count,
    "statuses": statuses,
    "transport_errors": errors,
    "min_ms": round(min(latencies), 1) if latencies else None,
    "p50_ms": round(statistics.median(latencies), 1) if latencies else None,
    "p95_ms": round(p95, 1) if p95 is not None else None,
    "max_ms": round(max(latencies), 1) if latencies else None,
}))
PYTHON
}

seed_sizing_users() {
  local count=$1 password=$2
  remote "sudo -n bash -c 'cat > $remote_dir/seed_users.rb && chmod 0644 $remote_dir/seed_users.rb'" <<'RUBY'
require "json"
count = Integer(ARGV[0])
password = $stdin.gets.to_s.chomp
abort "Missing synthetic password" if password.empty?
pairs = Array.new(count) do |i|
  pair = %w[owner partner].map do |role|
    email = "sizing-#{i}-#{role}@sizing.invalid"
    user = User.find_by(email: email) || User.create!(
      email: email, uid: email, password: password, password_confirmation: password, is_test_account: false
    )
    if role == "partner" && user.accepted_lists[:not_completed_lists].empty?
      cfg = user.list_item_configurations.active.first
      list = List.create!(name: "Sizing baseline #{i}", owner: user, list_item_configuration_id: cfg.id)
      UsersList.create!(user: user, list: list, has_accepted: true, permissions: "write")
    end
    { id: user.id, email: user.email }
  end
  { owner: pair[0], partner: pair[1] }
end
puts JSON.generate(pairs)
RUBY
  printf '%s\n' "$password" | remote "sudo -n runuser -u groceries -- env -i \
    PATH=/opt/groceries/current/ruby/bin:/usr/bin:/bin RAILS_ENV=production RAILS_LOG_LEVEL=error \
    DATABASE_URL='postgresql:///${db_name}?host=/var/run/postgresql' \
    SECRET_KEY_BASE=\$(openssl rand -hex 64) BOOTSNAP_CACHE_DIR=/var/cache/groceries \
    bash -c 'cd /opt/groceries/current/app && /opt/groceries/current/ruby/bin/bundle exec ruby bin/rails runner $remote_dir/seed_users.rb $count'"
}

cleanup_sizing_data() {
  remote "sudo -n runuser -u postgres -- /usr/lib/postgresql/17/bin/psql --no-psqlrc \
    --host /var/run/postgresql --dbname '$db_name' --set ON_ERROR_STOP=1 --quiet" <<'SQL'
BEGIN;
DELETE FROM list_item_fields WHERE user_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid');
DELETE FROM list_item_fields WHERE list_item_id IN (
  SELECT id FROM list_items WHERE user_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid')
);
DELETE FROM list_items WHERE user_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid')
  OR list_id IN (SELECT id FROM lists WHERE owner_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid'));
DELETE FROM categories WHERE list_id IN (
  SELECT id FROM lists WHERE owner_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid')
);
DELETE FROM users_lists WHERE user_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid')
  OR list_id IN (SELECT id FROM lists WHERE owner_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid'));
DELETE FROM lists WHERE owner_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid');
DELETE FROM list_item_field_configurations WHERE list_item_configuration_id IN (
  SELECT id FROM list_item_configurations WHERE user_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid')
);
DELETE FROM list_item_configurations WHERE user_id IN (SELECT id FROM users WHERE email LIKE '%@sizing.invalid');
DELETE FROM users WHERE email LIKE '%@sizing.invalid';
COMMIT;
SQL
}

run_api_workload() {
  local pairs_file=$1 password_file=$2 rounds=$3
  python3 - "$API_URL" "$rounds" "$pairs_file" "$password_file" <<'PYTHON'
import concurrent.futures
import json
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.request

api_url = sys.argv[1]
rounds = int(sys.argv[2])
with open(sys.argv[3], "r", encoding="utf-8") as fh:
    pairs = json.load(fh)
with open(sys.argv[4], "r", encoding="utf-8") as fh:
    password = fh.read().strip()
ctx = ssl.create_default_context()
TOKEN_HEADERS = ("access-token", "client", "uid", "expiry", "token-type")

class Client:
    def __init__(self):
        self.headers = {}
        self.latencies = []
        self.statuses = {}
        self.errors = []

    def request(self, method, path, body=None):
        req_headers = {"Accept": "application/json", **self.headers}
        data = None
        if body is not None:
            req_headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{api_url}{path}", data=data, headers=req_headers, method=method)
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
                raw = resp.read().decode("utf-8")
                code = resp.status
                hdrs = resp.headers
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            code = exc.code
            hdrs = exc.headers
        except Exception as exc:
            self.errors.append(f"{method} {path}: {type(exc).__name__}")
            return None, None
        self.latencies.append((time.monotonic() - t0) * 1000.0)
        self.statuses[str(code)] = self.statuses.get(str(code), 0) + 1
        if hdrs and hdrs.get("access-token"):
            for k in TOKEN_HEADERS:
                v = hdrs.get(k)
                if v:
                    self.headers[k] = v
        payload = None
        if raw:
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = raw
        if code >= 400:
            self.errors.append(f"{method} {path}: HTTP {code}")
        return code, payload

def run_pair(idx, pair):
    owner = Client()
    partner = Client()
    owner.request("POST", "/auth/sign_in", {"email": pair["owner"]["email"], "password": password})
    partner.request("POST", "/auth/sign_in", {"email": pair["partner"]["email"], "password": password})
    _, configs = owner.request("GET", "/list_item_configurations")
    config_id = configs[0]["id"] if isinstance(configs, list) and configs else None

    for r in range(rounds):
        owner.request("GET", "/lists")
        code, created = owner.request("POST", "/lists", {
            "list": {"name": f"Sizing {idx}-{r}", "list_item_configuration_id": config_id}
        })
        if code not in (200, 201) or not isinstance(created, dict):
            continue
        list_id = created["id"]
        owner.request("GET", f"/lists/{list_id}")
        _, item = owner.request("POST", f"/lists/{list_id}/list_items", {"list_item": {"category": "Produce"}})
        if isinstance(item, dict) and item.get("id"):
            owner.request("PUT", f"/lists/{list_id}/list_items/{item['id']}", {"list_item": {"completed": True}})
        owner.request("PUT", f"/lists/{list_id}", {"list": {"name": f"Sizing {idx}-{r} updated"}})
        owner.request("GET", f"/lists/{list_id}/users_lists")
        _, share = owner.request("POST", f"/lists/{list_id}/users_lists", {
            "users_list": {"user_id": pair["partner"]["id"], "list_id": list_id, "permissions": "write"}
        })
        partner.request("GET", "/lists")
        if isinstance(share, dict) and share.get("id"):
            partner.request("PUT", f"/lists/{list_id}/users_lists/{share['id']}", {
                "users_list": {"has_accepted": "true"}
            })
            partner.request("GET", f"/lists/{list_id}")
        owner.request("DELETE", f"/lists/{list_id}")

    return owner, partner

latencies = []
statuses = {}
errors = []
t0 = time.monotonic()
with concurrent.futures.ThreadPoolExecutor(max_workers=len(pairs)) as pool:
    futs = [pool.submit(run_pair, i, pair) for i, pair in enumerate(pairs)]
    for fut in concurrent.futures.as_completed(futs):
        for client in fut.result():
            latencies.extend(client.latencies)
            for k, v in client.statuses.items():
                statuses[k] = statuses.get(k, 0) + v
            errors.extend(client.errors)

latencies.sort()
p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else None
http_5xx = sum(v for k, v in statuses.items() if k.startswith("5"))
print(json.dumps({
    "workers": len(pairs),
    "rounds": rounds,
    "duration_s": round(time.monotonic() - t0, 1),
    "total_requests": len(latencies),
    "statuses": statuses,
    "http_5xx": http_5xx,
    "error_count": len(errors),
    "sample_errors": errors[:5],
    "min_ms": round(min(latencies), 1) if latencies else None,
    "p50_ms": round(statistics.median(latencies), 1) if latencies else None,
    "p95_ms": round(p95, 1) if p95 is not None else None,
    "max_ms": round(max(latencies), 1) if latencies else None,
}))
PYTHON
}

phase_idle() {
  local sampler_json latency_json
  start_sampler idle
  sleep "$IDLE_SECONDS"
  latency_json=$(probe_https_latency 10)
  sampler_json=$(stop_sampler idle)
  jq -n --argjson host "$sampler_json" --argjson https "$latency_json" \
    '{host: $host, baseline_https: $https}'
}

phase_workload() {
  local password sampler_json api_json features_json='null'
  local features_commit= features_status=0 features_cmd=
  password=$(openssl rand -hex 24)
  printf '%s\n' "$password" >"$work_dir/password"
  chmod 0600 "$work_dir/password"
  seed_sizing_users "$WORKLOAD_WORKERS" "$password" >"$work_dir/pairs.json" ||
    fail "Could not seed synthetic sizing users."
  [[ -s "$work_dir/pairs.json" ]] || fail "Synthetic sizing user list is empty."
  chmod 0600 "$work_dir/pairs.json"

  start_sampler workload
  if [[ -n "${FEATURES_DIR:-}" ]]; then
    [[ -d "$FEATURES_DIR" ]] || fail "FEATURES_DIR does not exist: $FEATURES_DIR"
    features_commit=$(git -C "$FEATURES_DIR" rev-parse HEAD)
    features_cmd=${FEATURES_CMD:-"HEADLESS=true ENV=staging bundle exec rspec spec/features/lists/lists_spec.rb:37 spec/features/lists/lists_spec.rb:94 spec/features/lists/lists_spec.rb:113"}

    run_api_workload "$work_dir/pairs.json" "$work_dir/password" "$WORKLOAD_ROUNDS" >"$work_dir/api.json" &
    api_pid=$!

    set +e
    bash -lc 'cd "$1" && eval "$2"' _ "$FEATURES_DIR" "$features_cmd" >"$work_dir/rspec.log" 2>&1
    features_status=$?
    wait "$api_pid"
    api_status=$?
    set -e

    if [[ "$features_status" -ne 0 ]]; then
      tail -n 40 "$work_dir/rspec.log" >&2
    fi

    [[ "$api_status" -eq 0 ]] || fail "API workload process failed."
    api_json=$(<"$work_dir/api.json")
    features_summary=$(grep -E '[0-9]+ examples?, [0-9]+ failures?' "$work_dir/rspec.log" | tail -n 1 || true)
    features_json=$(jq -n --arg commit "$features_commit" --arg cmd "$features_cmd" \
      --argjson exit_status "$features_status" --arg summary "$features_summary" \
      '{feature_commit: $commit, command: $cmd, exit_status: $exit_status, summary: $summary}')
  else
    api_json=$(run_api_workload "$work_dir/pairs.json" "$work_dir/password" "$WORKLOAD_ROUNDS")
  fi

  sampler_json=$(stop_sampler workload)
  cleanup_sizing_data >/dev/null

  jq -n --argjson host "$sampler_json" --argjson api "$api_json" --argjson features "$features_json" \
    '{host: $host, api_workload: $api, local_features: $features}'
}

seed_maintenance_data() {
  local target_mb=$1
  remote "sudo -n runuser -u postgres -- /usr/lib/postgresql/17/bin/psql --no-psqlrc \
    --host /var/run/postgresql --dbname '$db_name' --set ON_ERROR_STOP=1 --quiet" <<SQL
BEGIN;
SET LOCAL sizing.target_mb = '${target_mb}';
DO \$\$
DECLARE
  v_user_id uuid := gen_random_uuid();
  v_cfg_id uuid := gen_random_uuid();
  v_fc_id uuid := gen_random_uuid();
  v_list_id uuid := gen_random_uuid();
  v_db_mb numeric;
  v_target numeric := current_setting('sizing.target_mb')::numeric;
  v_batch int := 0;
BEGIN
  INSERT INTO users (id, email, encrypted_password, uid, provider, is_test_account, created_at, updated_at)
  VALUES (v_user_id, 'sizing-maint@sizing.invalid', '\$2a\$04\$sizingplaceholderhash0000000000000000000000000000000',
          'sizing-maint@sizing.invalid', 'email', false, now(), now());
  INSERT INTO list_item_configurations (id, name, user_id, created_at, updated_at)
  VALUES (v_cfg_id, 'sizing maintenance template', v_user_id, now(), now());
  INSERT INTO list_item_field_configurations (id, label, data_type, position, "primary", list_item_configuration_id, created_at, updated_at)
  VALUES (v_fc_id, 'product', 'free_text', 1, true, v_cfg_id, now(), now());
  INSERT INTO lists (id, name, owner_id, list_item_configuration_id, completed, refreshed, created_at, updated_at)
  VALUES (v_list_id, 'sizing maintenance list', v_user_id, v_cfg_id, false, false, now(), now());
  INSERT INTO users_lists (id, user_id, list_id, has_accepted, permissions)
  VALUES (gen_random_uuid(), v_user_id, v_list_id, true, 'write');

  LOOP
    SELECT pg_database_size(current_database()) / 1048576.0 INTO v_db_mb;
    EXIT WHEN v_db_mb >= v_target OR v_batch >= 40;
    WITH new_items AS (
      INSERT INTO list_items (id, user_id, list_id, completed, refreshed, category, created_at, updated_at)
      SELECT gen_random_uuid(), v_user_id, v_list_id, false, false, 'Sizing', now(), now()
      FROM generate_series(1, 1000)
      RETURNING id
    )
    INSERT INTO list_item_fields (id, user_id, list_item_id, list_item_field_configuration_id, data, created_at, updated_at)
    SELECT gen_random_uuid(), v_user_id, id, v_fc_id, 'synthetic item ' || md5(id::text) || ' ' || repeat('x', 96), now(), now()
    FROM new_items;
    v_batch := v_batch + 1;
  END LOOP;
END \$\$;
COMMIT;
ANALYZE;
SQL
}

phase_maintenance() {
  local mon_json backup_json release_json restart_json upgrade_json
  local mon_present backup_present release_dir

  cleanup_sizing_data >/dev/null
  seed_maintenance_data "$SYNTHETIC_DB_MB" >/dev/null

  # 1. Monitoring
  mon_present=$(remote 'systemctl cat groceries-monitoring.service >/dev/null 2>&1 && echo true || echo false')
  start_sampler maint_monitoring
  if [[ "$mon_present" == true ]]; then
    remote 'sudo -n systemctl start groceries-heartbeat.service && sudo -n systemctl start groceries-monitoring.service' >/dev/null
  else
    remote "sudo -n runuser -u groceries -- env DATABASE_URL='postgresql:///${db_name}?host=/var/run/postgresql' bash -s" <"$script_dir/health-check.sh" >/dev/null
  fi
  sleep 2
  mon_json=$(jq -n --argjson installed "$mon_present" --argjson host "$(stop_sampler maint_monitoring)" \
    '{monitoring_installed: $installed, host: $host}')

  # 2. Backup
  backup_present=$(remote 'sudo -n bash -c "test -x /usr/local/libexec/groceries/backup-db && test -f /etc/groceries/backup.env" && echo true || echo false')
  start_sampler maint_backup
  if [[ "$backup_present" == true ]]; then
    backup_note=$(remote "sudo -n /usr/local/libexec/groceries/backup-db manual sizing-${run_id}" 2>&1 | tail -n 1)
  else
    backup_note=$(remote "sudo -n bash -c '
      install -d -o groceries -g groceries -m 0700 $remote_dir/dumps
      dump=$remote_dir/dumps/manual.dump
      runuser -u groceries -- /usr/lib/postgresql/17/bin/pg_dump --format=custom --compress=6 --no-owner --no-acl \
        --host=/var/run/postgresql --port=5432 --dbname=$db_name --file=\"\$dump\"
      entries=\$(/usr/lib/postgresql/17/bin/pg_restore --list \"\$dump\" | grep -Ec \"^[0-9]+; \")
      size=\$(stat -c %s \"\$dump\")
      rm -f \"\$dump\"
      printf \"local pg_dump %s bytes, %s TOC entries\" \"\$size\" \"\$entries\"
    '")
  fi
  sleep 2
  backup_json=$(jq -n --argjson s3_backup_installed "$backup_present" --arg note "$backup_note" \
    --argjson host "$(stop_sampler maint_backup)" \
    '{s3_backup_installed: $s3_backup_installed, note: $note, host: $host}')

  # 3. Release install (download verified artifact, measure extract + install-release.sh)
  release_dir="$work_dir/release"
  mkdir -p "$release_dir"
  gh api --hostname github.com "repos/${REPOSITORY}/actions/artifacts/${release_artifact_id}/zip" >"$work_dir/release.zip"
  python3 - "$work_dir/release.zip" "$release_dir" <<'PYTHON'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as zf:
    zf.extractall(sys.argv[2])
PYTHON
  remote "sudo -n mkdir -p $remote_dir/release && sudo -n chown ${ssh_user}:${ssh_user} $remote_dir/release"
  scp_remote "$release_dir/release.tar.gz" "$release_dir/COMMIT" "$release_dir/release.tar.gz.sha256" \
    "$script_dir/install-release.sh" "$script_dir/groceries.service" "${ssh_user}@${ip}:${remote_dir}/release/" >/dev/null

  start_sampler maint_release
  remote "sudo -n bash -s -- $remote_dir/release $service_commit $release_sha256" >/dev/null <<'HOST'
set -euo pipefail
rdir=$1 commit=$2 sha=$3
chmod 0755 "$rdir/install-release.sh"
unpack=$(mktemp -d /opt/groceries/.sizing-extract.XXXXXX)
trap 'rm -rf -- "$unpack"' EXIT
(cd "$rdir" && printf '%s  release.tar.gz\n' "$sha" | sha256sum --check --strict >/dev/null)
tar -xzf "$rdir/release.tar.gz" --no-same-owner --no-same-permissions -C "$unpack"
rm -rf -- "$unpack"
trap - EXIT
"$rdir/install-release.sh" "$rdir" "$commit" "$sha"
HOST
  sleep 2
  release_json=$(jq -n --argjson host "$(stop_sampler maint_release)" '{host: $host}')

  # 4. Restart
  start_sampler maint_restart
  restart_s=$(remote 'sudo -n bash -c "
    t0=\$(date +%s%3N)
    systemctl restart groceries.service
    for ((i=0; i<45; i++)); do
      if systemctl is-active --quiet groceries.service && curl --fail --silent --max-time 2 -o /dev/null --head http://127.0.0.1:3300/; then
        t1=\$(date +%s%3N)
        printf \"%s\" \$((t1 - t0))
        exit 0
      fi
      sleep 1
    done
    exit 1
  "')
  restart_https=$(probe_https_latency 5)
  sleep 2
  restart_json=$(jq -n --argjson restart_ms "$restart_s" --argjson https "$restart_https" \
    --argjson host "$(stop_sampler maint_restart)" \
    '{restart_ms: $restart_ms, post_restart_https: $https, host: $host}')

  # 5. Database upgrade rehearsal (pg_dump + createdb + pg_restore + ANALYZE + count check + concurrent rails db:migrate:status + dropdb)
  upgrade_db="groceries_sizing_upg_${run_id//-/_}"
  start_sampler maint_upgrade
  upgrade_note=$(remote "sudo -n bash -s -- $remote_dir $db_name $upgrade_db" <<'HOST'
set -euo pipefail
rdir=$1 src_db=$2 dst_db=$3
install -d -o groceries -g groceries -m 0700 "$rdir/dumps"
dump="$rdir/dumps/upgrade.dump"
cleanup_upg() {
  rm -f -- "$dump"
  runuser -u postgres -- /usr/lib/postgresql/17/bin/psql --no-psqlrc --host /var/run/postgresql \
    --dbname postgres -c "DROP DATABASE IF EXISTS \"$dst_db\"" >/dev/null 2>&1 || true
}
trap cleanup_upg EXIT
runuser -u groceries -- /usr/lib/postgresql/17/bin/pg_dump --format=custom --compress=6 --no-owner --no-acl \
  --host=/var/run/postgresql --port=5432 --dbname="$src_db" --file="$dump"
runuser -u postgres -- /usr/lib/postgresql/17/bin/psql --no-psqlrc --host /var/run/postgresql \
  --dbname postgres --set ON_ERROR_STOP=1 --quiet \
  -c "DROP DATABASE IF EXISTS \"$dst_db\"" \
  -c "CREATE DATABASE \"$dst_db\" OWNER groceries TEMPLATE template0"
runuser -u groceries -- /usr/lib/postgresql/17/bin/pg_restore --no-owner --no-acl --single-transaction \
  --host=/var/run/postgresql --port=5432 --dbname="$dst_db" "$dump"
runuser -u postgres -- /usr/lib/postgresql/17/bin/psql --no-psqlrc --host /var/run/postgresql \
  --dbname "$dst_db" --set ON_ERROR_STOP=1 --quiet -c "ANALYZE"
src_rows=$(runuser -u postgres -- /usr/lib/postgresql/17/bin/psql --no-psqlrc --host /var/run/postgresql \
  --dbname "$src_db" -Atc "SELECT count(*) FROM list_items")
dst_rows=$(runuser -u postgres -- /usr/lib/postgresql/17/bin/psql --no-psqlrc --host /var/run/postgresql \
  --dbname "$dst_db" -Atc "SELECT count(*) FROM list_items")
view_ok=$(runuser -u postgres -- /usr/lib/postgresql/17/bin/psql --no-psqlrc --host /var/run/postgresql \
  --dbname "$dst_db" -Atc "SELECT count(*) FROM active_lists")
[[ "$src_rows" == "$dst_rows" ]] || { echo "Row count mismatch ($src_rows != $dst_rows)" >&2; exit 1; }
migrations=$(runuser -u groceries -- env -i PATH=/opt/groceries/current/ruby/bin:/usr/bin:/bin \
  RAILS_ENV=production RAILS_LOG_LEVEL=error \
  DATABASE_URL="postgresql:///${dst_db}?host=/var/run/postgresql" \
  SECRET_KEY_BASE="$(openssl rand -hex 64)" BOOTSNAP_CACHE_DIR=/var/cache/groceries \
  bash -c 'cd /opt/groceries/current/app && /opt/groceries/current/ruby/bin/bundle exec ruby bin/rails db:migrate:status' \
  | grep -c '^ *up ')
printf 'restored %s list_items, active_lists=%s, %s migrations up' "$dst_rows" "$view_ok" "$migrations"
HOST
)
  sleep 2
  upgrade_json=$(jq -n --arg note "$upgrade_note" --argjson host "$(stop_sampler maint_upgrade)" \
    '{note: $note, host: $host}')

  cleanup_sizing_data >/dev/null

  jq -n --argjson monitoring "$mon_json" --argjson backup "$backup_json" \
    --argjson release_install "$release_json" --argjson restart "$restart_json" \
    --argjson db_upgrade_rehearsal "$upgrade_json" \
    '{monitoring: $monitoring, backup: $backup, release_install: $release_install, restart: $restart, db_upgrade_rehearsal: $db_upgrade_rehearsal}'
}

verify_target
install_remote_sampler

meta_json=$(jq -n --arg run_id "$run_id" --arg bundle "$bundle_id" --argjson vcpu "$cpu_count" \
  --argjson ram_gb "$ram_gb" --argjson disk_gb "$disk_gb" --arg commit "$service_commit" \
  --arg release_id "$release_artifact_id" --arg release_sha256 "$release_sha256" \
  '{run_id: $run_id, bundle_id: $bundle, vcpu: $vcpu, ram_gb: $ram_gb, disk_gb: $disk_gb,
    service_commit: $commit, release_artifact_id: $release_id, release_sha256: $release_sha256}')

case "$action" in
  idle)
    jq -n --argjson target "$meta_json" --argjson idle "$(phase_idle)" '{target: $target, idle: $idle}'
    ;;
  workload)
    jq -n --argjson target "$meta_json" --argjson workload "$(phase_workload)" '{target: $target, workload: $workload}'
    ;;
  maintenance)
    jq -n --argjson target "$meta_json" --argjson maintenance "$(phase_maintenance)" \
      '{target: $target, maintenance: $maintenance}'
    ;;
  all)
    idle_out=$(phase_idle)
    workload_out=$(phase_workload)
    maint_out=$(phase_maintenance)
    jq -n --argjson target "$meta_json" --argjson idle "$idle_out" \
      --argjson workload "$workload_out" --argjson maintenance "$maint_out" \
      '{
        target: $target,
        idle: $idle,
        workload: $workload,
        maintenance: $maintenance,
        summary: {
          min_mem_avail_mib: ([
            $idle.host.mem_avail_min_mib,
            $workload.host.mem_avail_min_mib,
            $maintenance.monitoring.host.mem_avail_min_mib,
            $maintenance.backup.host.mem_avail_min_mib,
            $maintenance.release_install.host.mem_avail_min_mib,
            $maintenance.restart.host.mem_avail_min_mib,
            $maintenance.db_upgrade_rehearsal.host.mem_avail_min_mib
          ] | map(select(. != null)) | min),
          max_consecutive_swap_seconds: ([
            $idle.host.swap_max_consecutive_seconds,
            $workload.host.swap_max_consecutive_seconds,
            $maintenance.monitoring.host.swap_max_consecutive_seconds,
            $maintenance.backup.host.swap_max_consecutive_seconds,
            $maintenance.release_install.host.swap_max_consecutive_seconds,
            $maintenance.restart.host.swap_max_consecutive_seconds,
            $maintenance.db_upgrade_rehearsal.host.swap_max_consecutive_seconds
          ] | max),
          total_oom_events: ([
            $idle.host.oom_events_delta,
            $workload.host.oom_events_delta,
            $maintenance.monitoring.host.oom_events_delta,
            $maintenance.backup.host.oom_events_delta,
            $maintenance.release_install.host.oom_events_delta,
            $maintenance.restart.host.oom_events_delta,
            $maintenance.db_upgrade_rehearsal.host.oom_events_delta
          ] | add),
          total_http_5xx: ([
            $idle.host.http_5xx_count,
            $workload.host.http_5xx_count,
            $workload.api_workload.http_5xx,
            $maintenance.monitoring.host.http_5xx_count,
            $maintenance.backup.host.http_5xx_count,
            $maintenance.release_install.host.http_5xx_count,
            $maintenance.restart.host.http_5xx_count,
            $maintenance.db_upgrade_rehearsal.host.http_5xx_count
          ] | add)
        }
      }'
    ;;
esac
