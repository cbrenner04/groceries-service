import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import boto3
from botocore.config import Config

APP = Path("/opt/groceries/current/app")
MAX_ENTRIES = 1000
RAILS_PREFIX = re.compile(
    r"^(?:[A-Z], \[[^\]]*\]\s+\w+ -- : )?(?:\[([0-9a-f-]{36})\] )?"
)
STATUS = re.compile(
    r"^method=[A-Z]+ path=\S+ format=\S* controller=\S+ action=\S+ status=(5[0-9]{2})(?:\s|$)"
)
EXCEPTION = re.compile(r"^(Errno::[A-Z0-9]+|[A-Z]\w*(?:::[A-Z]\w*)*(?:Error|Exception|Timeout|Fault)) \(")
CONSTANT_NAME = re.compile(r"[A-Z][A-Za-z0-9_]*(?:::[A-Z][A-Za-z0-9_]*)*")
ROUTING_ERROR = "ActionController::RoutingError"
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
    exception = EXCEPTION.match(line)
    if exception:
        name = exception[1]
        if name == ROUTING_ERROR:
            return {"event": "routing_error", "exception_class": name}
        traces.setdefault(request, {"frames": 0, "mail": False})
        payload = {"event": "rails_exception"}
        if len(name) <= 128 and CONSTANT_NAME.fullmatch(name):
            payload["exception_class"] = name
        return payload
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


def send(stack, state, credentials):
    cursor_file = state / "cursor"
    cursor = cursor_file.read_text().strip() if cursor_file.exists() else None
    events, last_cursor = collect(cursor)
    if events is None and cursor:
        events, last_cursor = collect(None)
    if events is None:
        raise RuntimeError("journal unavailable")
    if events:
        os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(credentials / "aws")
        os.environ["AWS_CONFIG_FILE"] = "/dev/null"
        os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
        os.environ["BOTO_CONFIG"] = "/dev/null"
        logs = boto3.Session(profile_name="default").client(
            "logs", region_name="us-east-1",
            config=Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2}),
        )
        response = logs.put_log_events(
            logGroupName="/groceries/monitoring/" + stack,
            logStreamName="host",
            logEvents=sorted(events, key=lambda event: event["timestamp"]),
        )
        if response.get("rejectedLogEventsInfo"):
            raise RuntimeError("CloudWatch rejected events")
    if last_cursor and last_cursor != cursor:
        pending = cursor_file.with_suffix(".pending")
        pending.write_text(last_cursor + "\n")
        pending.replace(cursor_file)


def main(argv):
    try:
        send(argv[0], Path(os.environ["STATE_DIRECTORY"]), Path(os.environ["CREDENTIALS_DIRECTORY"]))
    except Exception:
        print("Groceries monitor could not collect or send events.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
