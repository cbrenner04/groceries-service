import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sys

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

KEEP_QUARTERLY = 4
MAX_QUARTERLY_AGE = timedelta(days=95)
FUTURE_SKEW = timedelta(minutes=5)
QUARTER_MONTHS = (1, 4, 7, 10)
CHUNK_SIZE = 1024 * 1024
HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
QUARTER_RE = re.compile(r"^[0-9]{4}-Q[1-4]$")


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def parse_utc(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("invalid timestamp")
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    return parsed.replace(tzinfo=timezone.utc)


def format_utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def quarter_of(dt):
    return f"{dt.year}-Q{(dt.month - 1) // 3 + 1}"


def s3_client():
    client = boto3.Session(profile_name="default").client(
        "s3",
        region_name="us-east-1",
        endpoint_url="https://s3.us-east-1.amazonaws.com",
        config=Config(
            signature_version="s3v4",
            connect_timeout=10,
            read_timeout=60,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )

    def add_if_none_match(request, **_kwargs):
        request.headers["If-None-Match"] = "*"

    client.meta.events.register("before-sign.s3.PutObject", add_if_none_match)
    return client


def sha256_file(path):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest(), base64.b64encode(digest.digest()).decode("ascii")


def sha256_bytes(data):
    digest = hashlib.sha256(data)
    return digest.hexdigest(), base64.b64encode(digest.digest()).decode("ascii")


def verify_archive_head(s3, bucket, key, expected_size, expected_sha256_hex):
    expected_b64 = base64.b64encode(bytes.fromhex(expected_sha256_hex)).decode("ascii")
    head = s3.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
    return (
        head.get("ServerSideEncryption") == "AES256"
        and head.get("ContentLength") == expected_size
        and head.get("ChecksumSHA256") == expected_b64
    )


def verify_archive_readback(s3, bucket, key, expected_size, expected_sha256_hex):
    if not verify_archive_head(s3, bucket, key, expected_size, expected_sha256_hex):
        return False
    response = s3.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    digest = hashlib.sha256()
    size = 0
    try:
        while True:
            chunk = body.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    finally:
        body.close()
    return size == expected_size and digest.hexdigest() == expected_sha256_hex


def list_verified_quarterly(s3, bucket, environment):
    verified = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix="quarterly/"):
        for item in page.get("Contents", []):
            key = item["Key"]
            if not key.endswith(".verified.json"):
                continue
            try:
                response = s3.get_object(Bucket=bucket, Key=key)
                raw = response["Body"].read()
                manifest = json.loads(raw.decode("utf-8"))
                archive_key = manifest["archive_key"]
                size_bytes = manifest["size_bytes"]
                sha256_hex = manifest["sha256"]
                quarter = manifest["quarter"]
                created_at = parse_utc(manifest["created_at"])
                if (
                    manifest.get("version") != 1
                    or manifest.get("mode") != "quarterly"
                    or manifest.get("environment") != environment
                    or not isinstance(archive_key, str)
                    or not archive_key.startswith("quarterly/")
                    or not archive_key.endswith(".dump")
                    or not isinstance(size_bytes, int)
                    or size_bytes <= 0
                    or not isinstance(sha256_hex, str)
                    or not HEX_SHA256.fullmatch(sha256_hex)
                    or not isinstance(quarter, str)
                    or not QUARTER_RE.fullmatch(quarter)
                ):
                    continue
                if not verify_archive_head(s3, bucket, archive_key, size_bytes, sha256_hex):
                    continue
            except (KeyError, TypeError, ValueError, json.JSONDecodeError, ClientError):
                continue
            verified.append({
                "manifest_key": key,
                "archive_key": archive_key,
                "created_at": created_at,
                "quarter": quarter,
            })
    verified.sort(key=lambda entry: (entry["created_at"], entry["manifest_key"]))
    return verified


def check_freshness(verified, now):
    current_quarter = quarter_of(now)
    if not verified:
        return False, f"Missed quarterly backup: no verified quarterly copies found for {current_quarter}."
    latest = verified[-1]
    age = now - latest["created_at"]
    if latest["quarter"] != current_quarter:
        return (
            False,
            f"Missed quarterly backup: latest verified copy is {latest['quarter']} "
            f"({format_utc(latest['created_at'])}), expected {current_quarter}.",
        )
    if age < -FUTURE_SKEW:
        return False, f"Invalid quarterly backup timestamp in the future: {format_utc(latest['created_at'])}."
    if age > MAX_QUARTERLY_AGE:
        return (
            False,
            f"Missed quarterly backup: latest verified copy ({format_utc(latest['created_at'])}) "
            f"exceeds maximum age of {MAX_QUARTERLY_AGE.days} days.",
        )
    return (
        True,
        f"Verified quarterly backup current ({latest['quarter']}, "
        f"{len(verified)} verified quarterly copies retained).",
    )


def plan_scheduled(bucket, environment):
    s3 = s3_client()
    now = utc_now()
    current_quarter = quarter_of(now)
    verified = list_verified_quarterly(s3, bucket, environment)
    if now.month in QUARTER_MONTHS and now.day == 1:
        if any(entry["quarter"] == current_quarter for entry in verified):
            ok, message = check_freshness(verified, now)
            if ok:
                print(message)
                return 0
            print(message, file=sys.stderr)
            return 1
        return 20
    ok, message = check_freshness(verified, now)
    if ok:
        print(message)
        return 0
    print(message, file=sys.stderr)
    return 1


def run_check(bucket, environment):
    s3 = s3_client()
    now = utc_now()
    verified = list_verified_quarterly(s3, bucket, environment)
    ok, message = check_freshness(verified, now)
    if ok:
        print(message)
        return 0
    print(message, file=sys.stderr)
    return 1


def upload_and_verify(bucket, environment, mode, dump_path, toc_entries, label, timestamp_override):
    s3 = s3_client()
    created_at = parse_utc(timestamp_override) if timestamp_override else utc_now()
    stamp = created_at.strftime("%Y%m%dT%H%M%SZ")
    suffix = secrets.token_hex(4)
    if mode == "manual" and label:
        stem = f"{mode}/{stamp}-{label}-{suffix}"
    else:
        stem = f"{mode}/{stamp}-{suffix}"
    archive_key = f"{stem}.dump"
    manifest_key = f"{stem}.verified.json"

    size_bytes, sha256_hex, sha256_b64 = sha256_file(dump_path)
    with dump_path.open("rb") as handle:
        s3.put_object(
            Bucket=bucket,
            Key=archive_key,
            Body=handle,
            ServerSideEncryption="AES256",
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=sha256_b64,
            Metadata={
                "backup-mode": mode,
                "backup-environment": environment,
                "backup-sha256": sha256_hex,
            },
        )

    if not verify_archive_readback(s3, bucket, archive_key, size_bytes, sha256_hex):
        print("Uploaded backup archive failed S3 verification.", file=sys.stderr)
        return 1

    manifest = {
        "version": 1,
        "mode": mode,
        "environment": environment,
        "created_at": format_utc(created_at),
        "archive_key": archive_key,
        "size_bytes": size_bytes,
        "sha256": sha256_hex,
        "pg_dump_format": "custom",
        "toc_entries": toc_entries,
    }
    if mode == "quarterly":
        manifest["quarter"] = quarter_of(created_at)
    elif label:
        manifest["label"] = label

    manifest_bytes = (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8")
    manifest_sha256_hex, manifest_sha256_b64 = sha256_bytes(manifest_bytes)
    s3.put_object(
        Bucket=bucket,
        Key=manifest_key,
        Body=manifest_bytes,
        ContentType="application/json",
        ServerSideEncryption="AES256",
        ChecksumAlgorithm="SHA256",
        ChecksumSHA256=manifest_sha256_b64,
    )
    if not verify_archive_head(s3, bucket, manifest_key, len(manifest_bytes), manifest_sha256_hex):
        print("Uploaded backup verification manifest failed S3 head check.", file=sys.stderr)
        return 1

    expired = 0
    retained = None
    if mode == "quarterly":
        verified = list_verified_quarterly(s3, bucket, environment)
        if not any(entry["manifest_key"] == manifest_key for entry in verified):
            print("New quarterly backup did not appear in verified S3 listing; skipping rotation.", file=sys.stderr)
            return 1
        if len(verified) > KEEP_QUARTERLY:
            to_expire = verified[:-KEEP_QUARTERLY]
            for entry in to_expire:
                s3.delete_object(Bucket=bucket, Key=entry["manifest_key"])
                s3.delete_object(Bucket=bucket, Key=entry["archive_key"])
                expired += 1
        retained = min(len(verified), KEEP_QUARTERLY)
        print(
            f"Verified {mode} backup {archive_key} ({size_bytes} bytes, sha256={sha256_hex[:12]}..., "
            f"{retained} verified quarterly copies retained, {expired} expired)."
        )
    else:
        print(f"Verified {mode} backup {archive_key} ({size_bytes} bytes, sha256={sha256_hex[:12]}...).")
    return 0


def main():
    action = sys.argv[1]
    try:
        if action == "plan-scheduled":
            return plan_scheduled(sys.argv[2], sys.argv[3])
        if action == "check":
            return run_check(sys.argv[2], sys.argv[3])
        if action == "upload":
            return upload_and_verify(
                bucket=sys.argv[2],
                environment=sys.argv[3],
                mode=sys.argv[4],
                dump_path=Path(sys.argv[5]),
                toc_entries=int(sys.argv[6]),
                label=sys.argv[7],
                timestamp_override=sys.argv[8],
            )
        print(f"Unknown backup action: {action}", file=sys.stderr)
        return 1
    except (BotoCoreError, ClientError, OSError, ValueError) as exc:
        print(f"Backup storage operation failed: {type(exc).__name__}.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
