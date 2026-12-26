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
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends python3-boto3
install -d -m 0755 /usr/local/libexec/groceries
install -m 0600 -- "$credentials" /etc/groceries/monitoring.credentials
install -m 0755 "$script_dir/health-check.sh" /usr/local/libexec/groceries/health-check

cat > /usr/local/libexec/groceries/send-monitoring.py <<'PYTHON'
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import boto3
from botocore.config import Config

STATE = Path(os.environ["STATE_DIRECTORY"])
CREDENTIALS = Path(os.environ["CREDENTIALS_DIRECTORY"])
APP = Path("/opt/groceries/current/app")
MAX_ENTRIES = 1000
RAILS_PREFIX = re.compile(
    r"^(?:[A-Z], \[[^\]]*\]\s+\w+ -- : )?(?:\[([0-9a-f-]{36})\] )?"
)
STATUS = re.compile(
    r"^method=[A-Z]+ path=\S+ format=\S* controller=\S+ action=\S+ status=(5[0-9]{2})(?:\s|$)"
)
EXCEPTION = re.compile(r"^(?:Errno::[A-Z0-9]+|[A-Z]\w*(?:::[A-Z]\w*)*(?:Error|Exception|Timeout|Fault)) \(")
SMTP_EXCEPTION = re.compile(r"^(?:Caused by: )?Net::SMTP\w+ \(")
FAILED_DELIVERY = re.compile(r"^Failed delivery of mail .*? error_class=\S+ error_message=")
FRAME = re.compile(
    r"^\s*(?:/opt/groceries/(?:current|releases/[0-9a-f]{40})/app/)?"
    r"((?:app|lib)/(?:[a-z0-9_]+/)*[a-z0-9_]+\.rb):([1-9][0-9]{0,5})(?::in .*)?$"
)
MAIL_FRAME = re.compile(
    r"^\s*(?:actionmailer \([0-9.]+\) lib/action_mailer/|"
    r"[^\s]+/(?:actionmailer-[0-9.]+/lib/action_mailer/|net-smtp-[0-9.]+/lib/net/smtp\.rb:[0-9]+:))"
)
BACKUP_FAILURE = "d9b373ed55a64feb8242e02dbe79a49c"


def event(entry, traces):
    message = entry.get("MESSAGE")
    if not isinstance(message, str):
        return None

    unit = entry.get("_SYSTEMD_UNIT")
    if unit == "groceries-heartbeat.service":
        if message == "heartbeat_ok":
            return {"event": "heartbeat"}
        return None

    if (
        entry.get("_PID") == "1"
        and entry.get("UNIT") == "groceries-backup.service"
        and entry.get("MESSAGE_ID") == BACKUP_FAILURE
    ):
        return {"event": "backup_failure"}

    if unit != "groceries.service":
        return None

    prefix = RAILS_PREFIX.match(message)
    line = message[prefix.end():]
    request = (entry.get("_PID"), prefix[1])
    status = STATUS.match(line)
    if status:
        return {"event": "server_error", "status": int(status[1])}
    if FAILED_DELIVERY.match(line) or SMTP_EXCEPTION.match(line):
        trace = traces.setdefault(request, {"frames": 0, "mail": False})
        if not trace["mail"]:
            trace["mail"] = True
            return {"event": "mail_failure"}
        return None
    if EXCEPTION.match(line):
        traces.setdefault(request, {"frames": 0, "mail": False})
        return {"event": "rails_exception"}
    trace = traces.get(request)
    if trace:
        if not trace["mail"] and MAIL_FRAME.match(line):
            trace["mail"] = True
            return {"event": "mail_failure"}
        frame = FRAME.fullmatch(line)
        if trace["frames"] < 5 and frame and (APP / frame[1]).is_file():
            trace["frames"] += 1
            return {"event": "backtrace", "file": frame[1], "line": int(frame[2])}
    return None


def collect(cursor):
    command = ["/usr/bin/journalctl", "--no-pager", "--quiet", "--output=json"]
    if cursor:
        command.extend(["--after-cursor", cursor])
    else:
        command.append("--since=-15 minutes")
    command.extend([
        "_SYSTEMD_UNIT=groceries.service", "+",
        "_SYSTEMD_UNIT=groceries-heartbeat.service", "+",
        "_PID=1", "UNIT=groceries-backup.service",
    ])

    events = []
    last_cursor = cursor
    traces = {}
    oldest = int(time.time() * 1000) - 15 * 60_000
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as journal:
        for index, record in enumerate(journal.stdout, start=1):
            entry = json.loads(record)
            last_cursor = entry["__CURSOR"]
            timestamp = int(entry["__REALTIME_TIMESTAMP"]) // 1000
            payload = event(entry, traces)
            if payload and timestamp >= oldest:
                events.append({"timestamp": timestamp, "message": json.dumps(payload)})
            if index == MAX_ENTRIES:
                journal.terminate()
                journal.wait()
                break
        else:
            if journal.wait() != 0:
                return None, cursor
    return events, last_cursor


def send():
    cursor_file = STATE / "cursor"
    cursor = cursor_file.read_text().strip() if cursor_file.exists() else None
    events, last_cursor = collect(cursor)
    if events is None and cursor:
        events, last_cursor = collect(None)
    if events is None:
        raise RuntimeError("journal unavailable")
    if events:
        os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(CREDENTIALS / "aws")
        os.environ["AWS_CONFIG_FILE"] = "/dev/null"
        os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
        os.environ["BOTO_CONFIG"] = "/dev/null"
        logs = boto3.Session(profile_name="default").client(
            "logs", region_name="us-east-1",
            config=Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2}),
        )
        response = logs.put_log_events(
            logGroupName="/groceries/monitoring/" + sys.argv[1],
            logStreamName="host",
            logEvents=sorted(events, key=lambda event: event["timestamp"]),
        )
        if response.get("rejectedLogEventsInfo"):
            raise RuntimeError("CloudWatch rejected events")
    if last_cursor and last_cursor != cursor:
        pending = cursor_file.with_suffix(".pending")
        pending.write_text(last_cursor + "\n")
        pending.replace(cursor_file)


if __name__ == "__main__":
    try:
        send()
    except Exception:
        print("Groceries monitor could not collect or send events.", file=sys.stderr)
        sys.exit(1)
PYTHON
chmod 0644 /usr/local/libexec/groceries/send-monitoring.py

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
