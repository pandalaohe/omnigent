"""Run Bitwarden's SDK with TLS tunnels restricted to the configured endpoints."""

from __future__ import annotations

import base64
import hmac
import json
import os
import secrets
import select
import socket
import socketserver
import subprocess
import sys
from contextlib import suppress
from threading import Thread
from time import monotonic
from typing import cast
from urllib.parse import urlsplit

_MAX_TUNNEL_BYTES = 2_097_152
_MAX_PROXY_HEADER = 4096
_SDK_VERSION = "2.1.0"
_CLOUD_REGIONS = {
    "https://vault.bitwarden.com": "bitwarden.com",
    "https://vault.bitwarden.eu": "bitwarden.eu",
}


def _endpoints(base_url: str) -> tuple[str, str]:
    region = _CLOUD_REGIONS.get(base_url)
    if region:
        return f"https://api.{region}", f"https://identity.{region}"
    return f"{base_url}/api", f"{base_url}/identity"


class _DestinationTunnel(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, endpoints: tuple[str, str], deadline: float) -> None:
        self.destinations: dict[bytes, tuple[str, int]] = {}
        for endpoint in endpoints:
            source = urlsplit(endpoint)
            assert source.hostname is not None
            host = f"[{source.hostname}]" if ":" in source.hostname else source.hostname
            port = source.port or 443
            self.destinations[f"{host}:{port}".encode("ascii")] = (source.hostname, port)
        self.password = secrets.token_urlsafe(24)
        self.authorization = b"basic " + base64.b64encode(f"sdk:{self.password}".encode())
        self.deadline = deadline
        super().__init__(("127.0.0.1", 0), _Connect)

    def handle_error(self, request: object, client_address: object) -> None:
        # Transport failures can include provider data, so never report them raw.
        pass


class _Connect(socketserver.BaseRequestHandler):
    request: socket.socket

    def handle(self) -> None:
        with suppress(OSError):
            self._serve()

    def _serve(self) -> None:
        client = self.request
        server = cast(_DestinationTunnel, self.server)
        client.settimeout(max(0.01, min(2.0, server.deadline - monotonic())))
        header = bytearray()
        while b"\r\n\r\n" not in header and len(header) < _MAX_PROXY_HEADER:
            incoming = client.recv(_MAX_PROXY_HEADER - len(header))
            if not incoming:
                return
            header.extend(incoming)
        headers, separator, trailing = bytes(header).partition(b"\r\n\r\n")
        if not separator or trailing:
            return
        request_line, *lines = headers.split(b"\r\n")
        fields = request_line.split()
        auth = [
            value.strip()
            for line in lines
            for key, mark, value in (line.partition(b":"),)
            if mark and key.lower() == b"proxy-authorization"
        ]
        if (
            len(fields) != 3
            or fields[0] != b"CONNECT"
            or fields[1].lower() not in server.destinations
            or len(auth) != 1
            or not hmac.compare_digest(auth[0][:6].lower() + auth[0][6:], server.authorization)
        ):
            client.sendall(
                b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            return
        remaining = server.deadline - monotonic()
        if remaining <= 0:
            return
        with socket.create_connection(
            server.destinations[fields[1].lower()], timeout=remaining
        ) as upstream:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            peers = {client: upstream, upstream: client}
            transmitted = 0
            while (remaining := server.deadline - monotonic()) > 0:
                ready, _, _ = select.select(list(peers), [], [], remaining)
                for sender in ready:
                    data = sender.recv(16_384)
                    transmitted += len(data)
                    if not data or transmitted > _MAX_TUNNEL_BYTES:
                        return
                    peer = peers[sender]
                    peer.settimeout(max(0.01, server.deadline - monotonic()))
                    peer.sendall(data)


def sdk_operation(
    base_url: str, organization_id: str, token: str, item_id: str | None, deadline: float
) -> dict[str, object]:
    """Send credentials by pipe and restrict the pinned SDK to the selected endpoints."""
    timeout = deadline - monotonic()
    if timeout <= 0:
        return {"error": "timeout"}
    api, identity = _endpoints(base_url)
    with _DestinationTunnel((api, identity), deadline) as server:
        listener = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        listener.start()
        try:
            result = subprocess.run(
                [sys.executable, "-I", __file__],
                input=json.dumps(
                    {
                        "api": api,
                        "identity": identity,
                        "organization_id": organization_id,
                        "token": token,
                        "item_id": item_id,
                        "proxy": f"http://sdk:{server.password}@127.0.0.1:{server.server_address[1]}",
                    }
                ).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={},
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"error": "timeout"}
        except OSError:
            return {"error": "unavailable"}
        finally:
            server.shutdown()
            listener.join()
    if result.returncode or len(result.stdout) > _MAX_TUNNEL_BYTES:
        return {"error": "unavailable"}
    try:
        output = json.loads(result.stdout)
        return output if isinstance(output, dict) else {"error": "unavailable"}
    except ValueError:
        return {"error": "unavailable"}


def _sdk_error(message: object) -> str:
    if not isinstance(message, str):
        return "unavailable"
    lowered = message.casefold()
    for indicator, code in (
        ("429", "rate_limited"),
        ("rate limit", "rate_limited"),
        ("401", "unauthorized"),
        ("403", "unauthorized"),
        ("invalid_client", "unauthorized"),
        ("404", "not_found"),
        ("timed out", "timeout"),
    ):
        if indicator in lowered:
            return code
    return "unavailable"


def _worker() -> dict[str, object]:
    from importlib.metadata import version

    if version("bitwarden-sdk") != _SDK_VERSION:
        return {"error": "unavailable"}
    from bitwarden_sdk import BitwardenClient, DeviceType, client_settings_from_dict

    request = json.loads(sys.stdin.buffer.read(20_000))
    proxy = request["proxy"]
    # Replace the helper's empty environment before initializing any SDK client.
    for variable in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        os.environ[variable] = proxy
    settings = client_settings_from_dict(
        {
            "apiUrl": request["api"],
            "identityUrl": request["identity"],
            "userAgent": "Omnigent",
            "deviceType": DeviceType.SDK,
        }
    )
    client = BitwardenClient(settings)
    try:
        login = client.auth().login_access_token(request["token"])
    except Exception as exc:  # noqa: BLE001 - map the SDK error inside the isolated process
        return {"error": _sdk_error(str(exc))}
    if not login.success:
        return {"error": _sdk_error(login.error_message)}
    item_id = request["item_id"]
    if item_id is None:
        try:
            response = client.secrets().list(request["organization_id"])
        except Exception as exc:  # noqa: BLE001 - map the SDK error inside the isolated process
            return {"error": _sdk_error(str(exc))}
        if not response.success or response.data is None:
            return {"error": _sdk_error(response.error_message)}
        return {
            "items": [
                {
                    "id": str(entry.id),
                    "organization_id": str(entry.organization_id),
                    "project_ids": [str(project) for project in entry.project_ids],
                    "key": entry.key,
                }
                for entry in response.data.data
            ]
        }
    try:
        response = client.secrets().get(item_id)
    except Exception as exc:  # noqa: BLE001 - map the SDK error inside the isolated process
        return {"error": _sdk_error(str(exc))}
    if not response.success or response.data is None:
        return {"error": _sdk_error(response.error_message)}
    item = response.data
    return {
        "item": {
            "id": str(item.id),
            "organization_id": str(item.organization_id),
            "project_id": str(item.project_id) if item.project_id else None,
            "value": item.value,
        }
    }


if __name__ == "__main__":
    try:
        reply = _worker()
    except Exception:  # noqa: BLE001 - the subprocess emits a closed status
        reply = {"error": "unavailable"}
    sys.stdout.buffer.write(json.dumps(reply).encode())
