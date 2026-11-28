#!/usr/bin/env python3
"""Forward local AIPerf traffic to Foundry with a refreshed Azure CLI token."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def parse_expiry(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise ValueError("Azure CLI token response has no valid expires_on value")
    try:
        return float(value)
    except ValueError:
        normalized = value.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).timestamp()


class AzureCliTokenProvider:
    def __init__(self, scope: str, refresh_margin_seconds: int) -> None:
        self.scope = scope
        self.refresh_margin_seconds = refresh_margin_seconds
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def get_token(self) -> str:
        now = time.time()
        if self._token and now < self._expires_at - self.refresh_margin_seconds:
            return self._token

        with self._lock:
            now = time.time()
            if self._token and now < self._expires_at - self.refresh_margin_seconds:
                return self._token

            result = subprocess.run(
                [
                    "az",
                    "account",
                    "get-access-token",
                    "--scope",
                    self.scope,
                    "--output",
                    "json",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip()
                raise RuntimeError(
                    f"Unable to obtain an Azure access token with `az account "
                    f"get-access-token`: {detail}"
                )

            try:
                response = json.loads(result.stdout)
                token = response.get("accessToken") or response.get("access_token")
                expiry = response.get("expires_on") or response.get("expiresOn")
                if not token or not expiry:
                    raise ValueError("missing access token or expiry")
                expires_at = parse_expiry(expiry)
            except (AttributeError, json.JSONDecodeError, ValueError) as exc:
                raise RuntimeError(f"Azure CLI returned an invalid token response: {exc}") from exc

            if expires_at <= time.time() + 30:
                raise RuntimeError("Azure CLI returned a token that is already expiring")

            self._token = token
            self._expires_at = expires_at
            return token


def join_paths(base_path: str, request_path: str) -> str:
    base = base_path.rstrip("/")
    request = request_path
    if request == "/":
        return base or "/"
    if base.endswith("/v1") and request.startswith("/v1/"):
        request = request.removeprefix("/v1")
    return f"{base}/{request.lstrip('/')}"


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        target: str,
        token_provider: AzureCliTokenProvider,
    ) -> None:
        super().__init__(address, ProxyHandler)
        parsed = urlsplit(target)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("--target-url must be an http(s) URL")
        if parsed.username or parsed.password:
            raise ValueError("--target-url must not contain credentials")
        self.target = parsed
        self.token_provider = token_provider


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ProxyServer

    def do_GET(self) -> None:
        self._forward()

    def do_POST(self) -> None:
        self._forward()

    def do_PUT(self) -> None:
        self._forward()

    def do_PATCH(self) -> None:
        self._forward()

    def do_DELETE(self) -> None:
        self._forward()

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    def _send_error_without_html(self, status: int, message: str) -> None:
        body = (message + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _forward(self) -> None:
        if self.path == "/__proxy_health":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError
            body = self.rfile.read(length) if length else None
            token = self.server.token_provider.get_token()

            target = self.server.target
            connection_class = (
                http.client.HTTPSConnection
                if target.scheme == "https"
                else http.client.HTTPConnection
            )
            connection = connection_class(target.hostname, target.port, timeout=300)

            request_path = urlsplit(self.path)
            path = join_paths(target.path, request_path.path)
            query = request_path.query or target.query
            if target.query and request_path.query:
                query = f"{target.query}&{request_path.query}"
            if query:
                path = f"{path}?{query}"

            headers = {
                name: value
                for name, value in self.headers.items()
                if name.lower() not in HOP_BY_HOP_HEADERS
                and name.lower() not in {"host", "authorization", "api-key"}
            }
            headers["Host"] = target.netloc
            headers["Authorization"] = f"Bearer {token}"

            connection.request(self.command, path, body=body, headers=headers)
            response = connection.getresponse()
            self.send_response(response.status, response.reason)
            for name, value in response.getheaders():
                if name.lower() not in HOP_BY_HOP_HEADERS | {"content-length"}:
                    self.send_header(name, value)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(f"{len(chunk):X}\r\n".encode())
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            connection.close()
        except (http.client.HTTPException, OSError, RuntimeError, ValueError) as exc:
            self.close_connection = True
            self._send_error_without_html(502, f"Foundry proxy failed: {exc}")
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target-url", required=True)
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, default=18080)
    parser.add_argument("--scope", default="https://ai.azure.com/.default")
    parser.add_argument("--refresh-margin-seconds", type=int, default=300)
    args = parser.parse_args()

    if args.listen_host != "127.0.0.1":
        parser.error("--listen-host must be 127.0.0.1")
    if not 1 <= args.listen_port <= 65535:
        parser.error("--listen-port must be between 1 and 65535")
    if args.refresh_margin_seconds < 30:
        parser.error("--refresh-margin-seconds must be at least 30")

    provider = AzureCliTokenProvider(args.scope, args.refresh_margin_seconds)
    server = ProxyServer(
        (args.listen_host, args.listen_port),
        args.target_url.rstrip("/"),
        provider,
    )
    print(
        f"Foundry auth proxy listening on "
        f"http://{args.listen_host}:{args.listen_port}",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
