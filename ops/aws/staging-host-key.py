"""Write a Lightsail launch script with a short-lived host-key upload capability."""

import argparse
import json
from pathlib import Path

import boto3
from botocore.config import Config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bucket")
    parser.add_argument("object_key")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    client = boto3.client(
        "s3",
        region_name="us-east-1",
        endpoint_url="https://s3.us-east-1.amazonaws.com",
        config=Config(signature_version="s3v4"),
    )
    url = client.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": args.bucket,
            "Key": args.object_key,
            "IfNoneMatch": "*",
        },
        ExpiresIn=600,
    )
    args.output.write_text(
        """#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

key=/etc/ssh/ssh_host_ed25519_key
ssh-keygen -A
printf 'HostKey %s\\n' "$key" >/etc/ssh/sshd_config.d/60-groceries-staging-host-key.conf
install -d -o root -g root -m 0755 /run/sshd
/usr/sbin/sshd -t
systemctl reload-or-restart ssh.service

if ! curl -q --silent --fail --connect-timeout 5 --max-time 10 \\
  --retry 5 --retry-connrefused --retry-max-time 90 \\
  --header 'If-None-Match: *' --upload-file "$key.pub" --config - >/dev/null <<'CURL_CONFIG'
"""
        + f"url = {json.dumps(url)}\n"
        + """CURL_CONFIG
then
  printf 'The staging SSH host-key upload did not succeed.\\n' >&2
fi
""",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
