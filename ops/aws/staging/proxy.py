from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ops.aws import cli
from ops.aws.lib import firewall, lightsail, route53, ssh
from ops.aws.staging import host

TLS_OBJECT_KEY = "api-staging/caddy-data.tar.gz"
STAGING_HOST = "api-staging.groceries-app.com"
STAGING_URL = f"https://{STAGING_HOST}/lists"
STAGING_HTTP_URL = f"http://{STAGING_HOST}/lists"
STAGING_ORIGIN = "https://staging.groceries-app.com"
CORS_EXPOSED_TOKENS = ("access-token", "expiry", "token-type", "uid", "client")
CORS_ALLOW_HEADERS = (*CORS_EXPOSED_TOKENS, "content-type")

_REMOTE_PROXY_TEMPLATE = "/run/groceries-staging-caddy.XXXXXXXX"


class ProxyError(Exception):
    """Staging HTTPS proxy configuration, TLS state or verification failure."""


@dataclass(frozen=True)
class TlsState:
    archive_bytes: bytes | None
    etag: str | None

    @property
    def write_condition(self) -> dict[str, str]:
        if self.etag is not None:
            return {"IfMatch": self.etag}
        return {"IfNoneMatch": "*"}


@dataclass(frozen=True)
class HttpProbeResult:
    status_code: int
    redirect_url: str = ""
    remote_ip: str = ""
    headers: tuple[tuple[str, str], ...] = ()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_header_lines(raw_headers: str) -> tuple[tuple[str, str], ...]:
    parsed: list[tuple[str, str]] = []
    for raw_line in raw_headers.splitlines():
        line = raw_line.rstrip("\r")
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        name = name.strip()
        if name:
            parsed.append((name, value.strip()))
    return tuple(parsed)


def response_has_header_token(
    headers: Sequence[tuple[str, str]],
    name: str,
    expected_value: str,
) -> bool:
    target_name = name.lower()
    target_value = expected_value.lower()
    for header_name, header_value in headers:
        if header_name.lower() != target_name:
            continue
        for item in header_value.split(","):
            if item.strip().lower() == target_value:
                return True
    return False


def default_resolve_a(
    record_name: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> list[str]:
    try:
        result = runner(
            ["dig", "+time=2", "+tries=1", "+short", record_name, "A"],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ProxyError("Install dig on the staging runner before publishing DNS.") from exc
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def default_http_probe(
    method: str,
    url: str,
    *,
    resolve_host_port_ip: tuple[str, int, str] | None = None,
    ipv4_only: bool = False,
    request_headers: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> HttpProbeResult:
    with tempfile.NamedTemporaryFile(prefix="groceries-headers-", delete=False) as header_file:
        header_path = Path(header_file.name)
    try:
        os.chmod(header_path, 0o600)
        cmd = [
            "curl",
            "-q",
            "--noproxy",
            "*",
            "--silent",
            "--connect-timeout",
            "3",
            "--max-time",
            "6",
            "--output",
            os.devnull,
            "--dump-header",
            str(header_path),
            "--write-out",
            "%{http_code}\t%{redirect_url}\t%{remote_ip}",
        ]
        if method != "GET":
            cmd.extend(["--request", method])
        if resolve_host_port_ip is not None:
            r_host, r_port, r_ip = resolve_host_port_ip
            cmd.extend(["--resolve", f"{r_host}:{r_port}:{r_ip}"])
        if ipv4_only:
            cmd.append("--ipv4")
        if request_headers:
            for key, value in request_headers.items():
                cmd.extend(["--header", f"{key}: {value}"])
        cmd.append(url)

        try:
            result = runner(cmd, shell=False, capture_output=True, text=True, check=False)
        except OSError as exc:
            raise ProxyError(f"Could not invoke curl for HTTPS verification: {exc}") from exc

        if result.returncode != 0:
            return HttpProbeResult(status_code=0)

        parts = result.stdout.split("\t")
        if len(parts) != 3 or not parts[0].isdigit():
            return HttpProbeResult(status_code=0)

        raw_headers = header_path.read_text(encoding="utf-8", errors="replace") if header_path.exists() else ""
        return HttpProbeResult(
            status_code=int(parts[0]),
            redirect_url=parts[1],
            remote_ip=parts[2],
            headers=parse_header_lines(raw_headers),
        )
    finally:
        if header_path.exists():
            header_path.unlink()


def download_tls_state(s3_client: Any, bucket: str, key: str = TLS_OBJECT_KEY) -> TlsState:
    try:
        listing = s3_client.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
    except (ClientError, BotoCoreError) as exc:
        raise ProxyError("Could not list staging TLS state in S3.") from exc

    if not isinstance(listing, Mapping):
        raise ProxyError("Malformed S3 listing response for staging TLS state.")

    contents = listing.get("Contents") or []
    if any(isinstance(entry, Mapping) and entry.get("Key") == key for entry in contents):
        try:
            obj = s3_client.get_object(Bucket=bucket, Key=key)
            etag = obj.get("ETag")
            data = obj["Body"].read()
        except (ClientError, BotoCoreError, KeyError, AttributeError, OSError) as exc:
            raise ProxyError("Could not download the stored staging TLS archive.") from exc
        if not isinstance(etag, str) or not etag:
            raise ProxyError("Stored staging TLS archive is missing an ETag.")
        if not data:
            raise ProxyError("The stored staging TLS archive is empty.")
        return TlsState(archive_bytes=bytes(data), etag=etag)

    if listing.get("KeyCount", 0) != 0 or listing.get("IsTruncated") is not False:
        raise ProxyError("Could not confirm that the staging TLS object is absent.")
    return TlsState(archive_bytes=None, etag=None)


def upload_tls_state(
    s3_client: Any,
    bucket: str,
    archive_bytes: bytes,
    *,
    etag: str | None,
    key: str = TLS_OBJECT_KEY,
) -> None:
    if not archive_bytes:
        raise ProxyError("Refusing to upload an empty staging TLS archive.")

    params: dict[str, Any] = {
        "Bucket": bucket,
        "Key": key,
        "Body": archive_bytes,
        "ServerSideEncryption": "AES256",
    }
    if etag is not None:
        params["IfMatch"] = etag
    else:
        params["IfNoneMatch"] = "*"

    try:
        s3_client.put_object(**params)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", "ClientError"))
        raise ProxyError(f"Conditional staging TLS state save failed ({code}).") from exc
    except BotoCoreError as exc:
        raise ProxyError("Transport failure saving staging TLS state to S3.") from exc


def verify_https_and_cors(
    expected_ip: str,
    *,
    run_id: str,
    prober: Callable[..., HttpProbeResult] = default_http_probe,
    max_attempts: int = 60,
    poll_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1.")
    try:
        validated_ip = firewall.validate_public_ipv4(expected_ip)
    except firewall.FirewallValidationError as exc:
        raise ProxyError("Expected staging IPv4 is invalid for HTTPS verification.") from exc

    for attempt in range(max_attempts):
        pinned_https = prober("GET", STAGING_URL, resolve_host_port_ip=(STAGING_HOST, 443, validated_ip))
        if pinned_https.status_code == 401:
            redirect = prober("GET", STAGING_HTTP_URL, resolve_host_port_ip=(STAGING_HOST, 80, validated_ip))
            if redirect.status_code == 308 and redirect.redirect_url == STAGING_URL:
                live = prober(
                    "GET",
                    STAGING_URL,
                    ipv4_only=True,
                    request_headers={"Origin": STAGING_ORIGIN},
                )
                if live.status_code == 401 and live.remote_ip == validated_ip:
                    if not response_has_header_token(live.headers, "Access-Control-Allow-Origin", STAGING_ORIGIN):
                        raise ProxyError("Missing staging CORS origin.")
                    for token in CORS_EXPOSED_TOKENS:
                        if not response_has_header_token(live.headers, "Access-Control-Expose-Headers", token):
                            raise ProxyError(f"Missing CORS exposure for {token}.")

                    preflight = prober(
                        "OPTIONS",
                        STAGING_URL,
                        resolve_host_port_ip=(STAGING_HOST, 443, validated_ip),
                        request_headers={
                            "Origin": STAGING_ORIGIN,
                            "Access-Control-Request-Method": "GET",
                            "Access-Control-Request-Headers": ", ".join(CORS_ALLOW_HEADERS),
                        },
                    )
                    if preflight.status_code not in (200, 204):
                        raise ProxyError("Staging preflight did not succeed.")
                    if not response_has_header_token(preflight.headers, "Access-Control-Allow-Origin", STAGING_ORIGIN):
                        raise ProxyError("Preflight rejected the origin.")
                    if not response_has_header_token(preflight.headers, "Access-Control-Allow-Methods", "GET"):
                        raise ProxyError("Preflight rejected GET.")
                    for token in CORS_ALLOW_HEADERS:
                        if not response_has_header_token(preflight.headers, "Access-Control-Allow-Headers", token):
                            raise ProxyError(f"Preflight rejected the {token} header.")
                    return

        if attempt + 1 < max_attempts:
            sleep(poll_interval)

    raise ProxyError(f"Timed out waiting for staging DNS, trusted TLS and the protected API response for {run_id}.")


def publish_staging_proxy(
    lightsail_client: Any,
    route53_client: Any,
    s3_client: Any,
    *,
    run_id: str,
    ip: str,
    host_key: str,
    hosted_zone_id: str,
    tls_bucket: str,
    ssh_session: ssh.SshSession | None = None,
    ops_aws_dir: Path = host.AWS_DIR,
    resolve_a: Callable[[str], Sequence[str]] | None = None,
    prober: Callable[..., HttpProbeResult] = default_http_probe,
    ssh_runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    now: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
    temp_parent: Path | None = None,
) -> None:
    try:
        validated_ip = firewall.validate_public_ipv4(ip)
        validated_zone = route53.validate_hosted_zone_id(hosted_zone_id)
        validated_bucket = host.validate_bucket_name(tls_bucket, "AWS_STAGING_TLS_BUCKET")
        instance_name = host.instance_name_for_run(run_id, github_run_attempt=False)
    except (firewall.FirewallError, route53.Route53Error, host.StagingHostError, lightsail.LightsailError) as exc:
        raise ProxyError(str(exc)) from exc

    caddyfile = ops_aws_dir / "Caddyfile"
    configure_script = ops_aws_dir / "host" / "configure-proxy.sh"
    restore_helper = ops_aws_dir / "host" / "restore_tls.py"
    for required in (caddyfile, configure_script, restore_helper):
        if not required.is_file():
            raise ProxyError(f"Missing required proxy host file: {required.name}")

    try:
        lookup = lightsail.get_instance(lightsail_client, instance_name)
        if lookup.status != lightsail.InstanceLookupStatus.FOUND or lookup.instance is None:
            raise ProxyError("Could not confirm the staging host before proxy publication.")
        ownership = lightsail.extract_staging_ownership(
            lookup.instance,
            expected_run_id=run_id,
            require_running=True,
            require_unexpired=True,
            now=now(),
        )
        if ownership.public_ip != validated_ip:
            raise ProxyError("Staging host IPv4 does not match expected address.")
    except lightsail.LightsailError as exc:
        raise ProxyError(f"Could not confirm the staging host: {exc}") from exc

    tls_state = download_tls_state(s3_client, validated_bucket)
    resolver = resolve_a if resolve_a is not None else default_resolve_a

    session_cm = (
        nullcontext(ssh_session)
        if ssh_session is not None
        else ssh.open_ssh_session(
            lightsail_client,
            instance_name=instance_name,
            expected_ip=validated_ip,
            host_key=host_key,
            connect_timeout=8,
            server_alive_interval=10,
            server_alive_count_max=2,
            temp_parent=temp_parent,
            runner=ssh_runner,
        )
    )

    try:
        with tempfile.TemporaryDirectory(
            prefix="groceries-proxy-",
            dir=str(temp_parent) if temp_parent else None,
        ) as local_tmp_str:
            os.chmod(local_tmp_str, 0o700)
            local_tmp = Path(local_tmp_str)

            with session_cm as session:
                remote_dir = session.make_remote_temp_dir(_REMOTE_PROXY_TEMPLATE, sudo=True)
                try:
                    session.upload_file(caddyfile, remote_dir, "Caddyfile", sudo=True)
                    session.upload_file(configure_script, remote_dir, "configure-proxy.sh", sudo=True)
                    session.upload_file(restore_helper, remote_dir, "restore_tls.py", sudo=True)
                    if tls_state.archive_bytes is not None:
                        restore_local = local_tmp / "restore.tar.gz"
                        restore_local.write_bytes(tls_state.archive_bytes)
                        os.chmod(restore_local, 0o600)
                        session.upload_file(restore_local, remote_dir, "restore.tar.gz", sudo=True)

                    session.run(["sudo", "-n", "bash", f"{remote_dir}/configure-proxy.sh", "install", remote_dir])

                    try:
                        _, change_id = route53.create_a_record(
                            route53_client,
                            validated_zone,
                            validated_ip,
                            sleep=sleep,
                        )
                        route53.wait_for_propagation(
                            route53_client,
                            change_id,
                            expected_ipv4=validated_ip,
                            resolve_a=resolver,
                            sleep=sleep,
                        )
                    except route53.Route53Error as exc:
                        raise ProxyError(f"Staging DNS publication failed: {exc}") from exc

                    session.run(["sudo", "-n", "bash", f"{remote_dir}/configure-proxy.sh", "start"])
                    verify_https_and_cors(validated_ip, run_id=run_id, prober=prober, sleep=sleep)

                    try:
                        session.run(["sudo", "-n", "bash", f"{remote_dir}/configure-proxy.sh", "collect", remote_dir])
                    except ssh.SshError as exc:
                        try:
                            session.run(
                                ["sudo", "-n", "bash", f"{remote_dir}/configure-proxy.sh", "start"],
                                check=False,
                            )
                        except ssh.SshError:
                            pass
                        raise ProxyError(f"Could not collect the staging TLS archive: {exc}") from exc

                    archive_result = session.run(
                        ["sudo", "-n", "cat", f"{remote_dir}/caddy-data.tar.gz"],
                        input_bytes=b"",
                    )
                    collected_bytes = archive_result.stdout
                    if not isinstance(collected_bytes, (bytes, bytearray)) or not collected_bytes:
                        raise ProxyError("Could not collect the staging TLS archive.")

                    upload_tls_state(
                        s3_client,
                        validated_bucket,
                        bytes(collected_bytes),
                        etag=tls_state.etag,
                    )
                    verify_https_and_cors(validated_ip, run_id=run_id, prober=prober, sleep=sleep)
                finally:
                    try:
                        session.remove_remote_dir(remote_dir, sudo=True, check=False)
                    except ssh.SshError:
                        sys.stderr.write("Could not clear the temporary proxy files on the disposable host.\n")
    except ssh.SshError as exc:
        raise ProxyError(f"SSH proxy configuration failed: {exc}") from exc


def handle_dns(args: argparse.Namespace) -> int:
    removing = args.dns_action == "remove"
    try:
        zone = route53.validate_hosted_zone_id(os.environ.get("AWS_STAGING_HOSTED_ZONE_ID", ""))
        ip = firewall.validate_public_ipv4(os.environ.get("STAGING_IPV4", ""))
        name = host.instance_name_for_run(args.run_id)
        ls = lightsail.make_lightsail_client()
        lookup = lightsail.get_instance(ls, name)
        if lookup.instance is None:
            if removing:
                return cli.EXIT_OK
            raise ProxyError("Could not confirm the staging host.")

        expected = lightsail.extract_staging_ownership(
            lookup.instance, expected_run_id=args.run_id, require_running=not removing, require_unexpired=not removing,
        )
        if expected.public_ip != ip:
            raise ProxyError("Refusing DNS or TLS operation without a matching staging host.")

        if args.dns_action == "verify":
            verify_https_and_cors(ip, run_id=args.run_id)
            print(f"Trusted staging HTTPS and CORS verified for {args.run_id}.")
            return cli.EXIT_OK

        dns = route53.make_route53_client()
        if removing:
            route53.delete_owned_a_record(dns, zone, ip, revalidate=lambda: host.revalidate_staging_host(ls, expected))
        else:
            if shutil.which("dig") is None:
                raise ProxyError("Install dig on the staging runner before publishing DNS.")
            _, change_id = route53.create_a_record(dns, zone, ip)
            route53.wait_for_propagation(dns, change_id, expected_ipv4=ip, resolve_a=default_resolve_a)
            print(f"Route 53 points to staging run {args.run_id}.")
    except (firewall.FirewallError, lightsail.LightsailError, route53.Route53Error, ProxyError) as exc:
        raise cli.CliError(str(exc)) from exc
    return cli.EXIT_OK
