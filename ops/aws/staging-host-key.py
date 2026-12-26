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
        """#!/bin/bash
set -eu
python3 - <<'PUBLISH_KEY'
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

"""
        + f"url = {json.dumps(url)}\n"
        + """
ssh_directory = Path("/etc/ssh")
key = ssh_directory / "ssh_host_ed25519_key"
public_key_file = key.with_suffix(".pub")
with tempfile.TemporaryDirectory(dir=ssh_directory) as directory:
    new_key = Path(directory) / "host-key"
    subprocess.run(
        ["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(new_key)],
        check=True,
    )
    new_key.replace(key)
    new_key.with_suffix(".pub").replace(public_key_file)

config_directory = ssh_directory / "sshd_config.d"
config_directory.mkdir(mode=0o755, exist_ok=True)
(config_directory / "00-groceries-staging-host-key.conf").write_text(f"HostKey {key}\\n")

public_key = public_key_file.read_bytes()
request = Request(url, data=public_key, headers={"If-None-Match": "*"}, method="PUT")
for attempt in range(6):
    try:
        with urlopen(request, timeout=10):
            break
    except HTTPError as error:
        if error.code == 412:
            break  # A prior attempt already registered this boot's key.
        if error.code != 409 and error.code < 500:
            raise SystemExit(f"Enrollment upload rejected with HTTP {error.code}.") from None
    except (TimeoutError, URLError):
        pass
    time.sleep(3)
else:
    raise SystemExit("The staging SSH host-key upload did not succeed.")

Path("/run/sshd").mkdir(mode=0o755, exist_ok=True)
subprocess.run(["/usr/sbin/sshd", "-t"], check=True)
subprocess.run(["/usr/bin/systemctl", "reload-or-restart", "ssh.service"], check=True, timeout=20)
PUBLISH_KEY
""",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
