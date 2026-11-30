#!/usr/bin/env python3
"""Local authentication proxy for benchmarking OpenAI-compatible endpoints.

Forwards local traffic to a target and supplies the target's credentials:

  none       no credentials (local LLM servers)
  api-key    a static key
  azure-cli  a short-lived Entra token from `az`, renewed while running

Give a command after `--` to run it with `--url <proxy>` appended. Without a
command the proxy runs until it is interrupted.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import SplitResult, parse_qs, urlsplit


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
CREDENTIAL_HEADERS = {"authorization", "api-key", "x-api-key"}

# Exact service suffixes on purpose: anyone can own a host under a broader
# suffix such as .cloudapp.azure.com, and must never be sent an Entra token
# unless the user asks for it with --auth azure-cli.
RESOURCE_SUFFIXES = tuple(
    f".{service}.azure.{tld}"
    for service in ("openai", "cognitiveservices", "services.ai")
    for tld in ("com", "us")
)
MANAGED_COMPUTE_SUFFIXES = (".inference.ml.azure.com", ".inference.ml.azure.us")
SERVERLESS_SUFFIXES = (".models.ai.azure.com",)

OPERATION_SUFFIXES = (
    "/chat/completions",
    "/completions",
    "/embeddings",
    "/responses",
)
NO_KEY_VALUES = {"none", "null", "no"}
TOKEN_USABLE_SECONDS = 30
RETRY_SECONDS = 30


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# --- Target handling ---------------------------------------------------------


def is_foundry_host(host: str | None) -> bool:
    return (host or "").lower().endswith(
        RESOURCE_SUFFIXES + MANAGED_COMPUTE_SUFFIXES + SERVERLESS_SUFFIXES
    )


def is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def needs_api_version(path: str) -> bool:
    return path == "/models" or path.startswith("/openai/deployments/")


def parse_target(url: str) -> SplitResult:
    """Validate a target URL and reduce any Foundry URL form to a base URL."""
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("--target-url must be an http(s) URL")
    if parsed.username or parsed.password:
        raise ValueError("--target-url must not contain credentials")

    path = parsed.path.rstrip("/")
    # The Foundry portal shows full operation URLs; AIPerf adds the operation.
    for suffix in OPERATION_SUFFIXES:
        if path.endswith(suffix):
            path = path.removesuffix(suffix)
            break

    if parsed.hostname.lower().endswith(RESOURCE_SUFFIXES):
        is_project = path.startswith("/api/projects/") and path.count("/") == 3
        if path in {"", "/openai"} or is_project:
            path = f"{path.removesuffix('/openai')}/openai/v1"
        if needs_api_version(path) and "api-version" not in parse_qs(parsed.query):
            raise ValueError(
                f"{path} needs an API version; append ?api-version=... to the URL"
            )
    return parsed._replace(path=path, fragment="")


def join_paths(base_path: str, request_path: str) -> str:
    base = base_path.rstrip("/")
    request = request_path
    if request == "/":
        return base or "/"
    drop_version = base.endswith("/v1") or needs_api_version(base)
    if drop_version and request.startswith("/v1/"):
        request = request.removeprefix("/v1")
    return f"{base}/{request.lstrip('/')}"


def upstream_path(target: SplitResult, raw_request_path: str) -> str:
    request = urlsplit(raw_request_path)
    host = (target.hostname or "").lower()
    if target.path == "/score" and host.endswith(MANAGED_COMPUTE_SUFFIXES):
        path = target.path
    else:
        path = join_paths(target.path, request.path)
    query = "&".join(part for part in (target.query, request.query) if part)
    return f"{path}?{query}" if query else path


def default_scope(target: SplitResult) -> str:
    host = (target.hostname or "").lower()
    if host.endswith(MANAGED_COMPUTE_SUFFIXES + SERVERLESS_SUFFIXES):
        return "https://ml.azure.com/.default"
    if needs_api_version(target.path):
        return "https://cognitiveservices.azure.com/.default"
    return "https://ai.azure.com/.default"


def default_key_header(target: SplitResult) -> str:
    host = (target.hostname or "").lower()
    return "api-key" if host.endswith(RESOURCE_SUFFIXES) else "bearer"


def resolve_auth(mode: str, api_key: str | None, target: SplitResult) -> str:
    """Pick the auth mode. An explicit "none" key always means no credentials."""
    key = (api_key or "").strip()
    if mode != "auto":
        if mode == "api-key" and (not key or key.lower() in NO_KEY_VALUES):
            raise ValueError("--auth api-key needs a key (set ENDPOINT_API_KEY)")
        return mode
    if key.lower() in NO_KEY_VALUES:
        return "none"
    if key:
        return "api-key"
    return "azure-cli" if is_foundry_host(target.hostname) else "none"


# --- Credentials -------------------------------------------------------------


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


def azure_cli_environment() -> dict[str, str]:
    """Stop `az` from upgrading itself during a benchmark."""
    env = dict(os.environ)
    name = "AZURE_AUTO-UPGRADE_ENABLE"
    env[name] = "no"
    if env.get("WSL_DISTRO_NAME"):  # `az` may be the Windows CLI
        env["WSLENV"] = ":".join(filter(None, (env.get("WSLENV"), f"{name}/w")))
    return env


class StaticCredentials:
    """No credentials, or an API key that does not expire."""

    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self._headers = headers or {}

    def headers(self) -> dict[str, str]:
        return dict(self._headers)

    def renew_rejected(self, headers: dict[str, str]) -> bool:
        return False


class AzureCliTokenProvider:
    """Caches an Azure CLI token and renews it before it expires.

    Renewal happens on a background thread, so it adds no latency to
    benchmarked requests. A request only waits when there is no usable token.
    """

    def __init__(
        self, scope: str, refresh_margin_seconds: int, tenant: str | None = None
    ) -> None:
        self.scope = scope
        self.refresh_margin_seconds = refresh_margin_seconds
        self.tenant = tenant
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()
        self._next_attempt = 0.0
        self._next_forced = 0.0
        self._failure: tuple[float, str] | None = None
        self._stop = threading.Event()

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.get_token()}"}

    def _usable_token(self) -> str | None:
        token = self._token
        if token and time.time() < self._expires_at - TOKEN_USABLE_SECONDS:
            return token
        return None

    def get_token(self) -> str:
        token = self._usable_token()
        if token:
            return token
        with self._lock:
            token = self._usable_token()
            if token:
                return token
            # Queued requests share one failure rather than each running az.
            if self._failure and time.time() < self._failure[0] + 5:
                raise RuntimeError(self._failure[1])
            return self._fetch()

    def refresh_if_due(self) -> None:
        """Renew inside the margin; keep the current token if that fails."""
        now = time.time()
        if now < self._expires_at - self.refresh_margin_seconds or now < self._next_attempt:
            return
        with self._lock:
            # `az` returns its own cached token until shortly before expiry, so
            # an attempt may change nothing. Pace them instead of hammering az.
            self._next_attempt = time.time() + RETRY_SECONDS
            before = self._token
            try:
                self._fetch()
            except RuntimeError as exc:
                log(f"Token renewal failed, will retry: {exc}")
                return
            if self._token != before:
                self._next_attempt = 0.0
                log("Renewed the Azure token")

    def renew_rejected(self, headers: dict[str, str]) -> bool:
        """Handle a 401. Returns True when there is a different token to try."""
        with self._lock:
            if headers.get("Authorization") != f"Bearer {self._token}":
                return True
            if time.time() < self._next_forced:
                return False
            self._next_forced = time.time() + RETRY_SECONDS
            before = self._token
            try:
                self._fetch()
            except RuntimeError as exc:
                log(f"Token renewal after a 401 failed: {exc}")
                return False
            return self._token != before

    def start(self) -> None:
        # Short ticks on the wall clock, so a suspended laptop catches up.
        def run() -> None:
            while not self._stop.wait(5):
                self.refresh_if_due()

        threading.Thread(target=run, name="token-refresh", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _fetch(self) -> str:
        """Fetch and store a token. The caller holds the lock."""
        try:
            token, expires_at = self._run_azure_cli()
        except RuntimeError as exc:
            self._failure = (time.time(), str(exc))
            raise
        self._token, self._expires_at, self._failure = token, expires_at, None
        return token

    def _run_azure_cli(self) -> tuple[str, float]:
        az = shutil.which("az")  # resolves az.cmd on Windows
        if not az:
            raise RuntimeError(
                "Azure CLI (az) was not found on PATH; install it and run `az login`"
            )
        command = [az, "account", "get-access-token", "--scope", self.scope]
        if self.tenant:
            command += ["--tenant", self.tenant]
        try:
            result = subprocess.run(
                [*command, "--output", "json"],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
                env=azure_cli_environment(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Unable to run the Azure CLI: {exc}") from exc
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(
                f"Unable to obtain an Azure access token with `az account "
                f"get-access-token`: {detail}"
            )

        try:
            # Tolerate text such as an upgrade prompt around the JSON.
            start = result.stdout.index("{")
            response, _ = json.JSONDecoder().raw_decode(result.stdout, start)
            token = response.get("accessToken") or response.get("access_token")
            expiry = response.get("expires_on") or response.get("expiresOn")
            if not token or not expiry:
                raise ValueError("missing access token or expiry")
            expires_at = parse_expiry(expiry)
        except ValueError as exc:
            raise RuntimeError(f"Azure CLI returned an invalid token response: {exc}") from exc

        if expires_at <= time.time() + TOKEN_USABLE_SECONDS:
            raise RuntimeError("Azure CLI returned a token that is already expiring")
        return token, expires_at


# --- Proxy -------------------------------------------------------------------


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 1024
    # On Windows this option would let two proxies share a port silently.
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        address: tuple[str, int],
        target: str,
        credentials: StaticCredentials | AzureCliTokenProvider,
        upstream_timeout: float = 600,
    ) -> None:
        self.target = parse_target(target)
        self.credentials = credentials
        self.upstream_timeout = upstream_timeout
        super().__init__(address, ProxyHandler)

    def server_bind(self) -> None:
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request: object, client_address: object) -> None:
        # Clients closing idle connections is normal, not worth a traceback.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    server: ProxyServer

    # One handler serves one client connection, so holding one upstream
    # connection here gives the client's connection reuse to the upstream.
    _upstream: http.client.HTTPConnection | None = None

    def do_GET(self) -> None:
        self._forward()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

    def finish(self) -> None:
        self._close_upstream()
        super().finish()

    def log_request(self, code: object = "-", size: object = "-") -> None:
        # Logging every success would add work to each measured request.
        if not isinstance(code, int) or code >= 400:
            super().log_request(code, size)

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    def _send_plain(self, status: int, message: str) -> None:
        body = (message + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _close_upstream(self) -> None:
        if self._upstream:
            self._upstream.close()
            self._upstream = None

    def _connect(self) -> http.client.HTTPConnection:
        target = self.server.target
        connection_class = (
            http.client.HTTPSConnection
            if target.scheme == "https"
            else http.client.HTTPConnection
        )
        timeout = self.server.upstream_timeout
        if target.hostname == "localhost" and target.scheme == "http":
            # Windows spends 2s failing over from ::1 for servers that only
            # listen on IPv4, as most do, so try IPv4 first.
            connection = connection_class("127.0.0.1", target.port, timeout=timeout)
            try:
                connection.connect()
                return connection
            except OSError:
                connection.close()
        return connection_class(target.hostname, target.port, timeout=timeout)

    def _send_upstream(
        self, path: str, body: bytes | None, headers: dict[str, str]
    ) -> http.client.HTTPResponse:
        reused = self._upstream is not None and self._upstream.sock is not None
        if self._upstream is None:
            self._upstream = self._connect()
        try:
            self._upstream.request(self.command, path, body=body, headers=headers)
            return self._upstream.getresponse()
        except ConnectionError:  # includes http.client.RemoteDisconnected
            # Only a kept-alive connection the upstream had already closed is
            # worth replaying; a fresh one failing is a real error.
            self._close_upstream()
            if not reused:
                raise
            self._upstream = self._connect()
            self._upstream.request(self.command, path, body=body, headers=headers)
            return self._upstream.getresponse()

    def _forward(self) -> None:
        if self.path == "/__proxy_health":
            self._send_plain(200, "ok")
            return

        try:
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                self._send_plain(411, "The proxy needs a Content-Length request body")
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError("invalid Content-Length")
            body = self.rfile.read(length) if length else None

            path = upstream_path(self.server.target, self.path)
            base_headers = {
                name: value
                for name, value in self.headers.items()
                if name.lower() not in HOP_BY_HOP_HEADERS | CREDENTIAL_HEADERS | {"host"}
            }
            base_headers["Host"] = self.server.target.netloc

            auth = self.server.credentials.headers()
            response = self._send_upstream(path, body, {**base_headers, **auth})
            if response.status == 401 and self.server.credentials.renew_rejected(auth):
                response.read()
                auth = self.server.credentials.headers()
                response = self._send_upstream(path, body, {**base_headers, **auth})
        except (http.client.HTTPException, OSError, RuntimeError, ValueError) as exc:
            self._close_upstream()
            self.close_connection = True
            try:
                self._send_plain(502, f"Auth proxy failed: {exc}")
            except OSError:
                pass
            return

        try:
            self._relay(response)
        except (http.client.HTTPException, OSError) as exc:
            # The response has started, so dropping the connection is the only
            # way left to tell the client it is incomplete.
            self.close_connection = True
            self._close_upstream()
            self.log_message("response aborted: %s", exc)

    def _relay(self, response: http.client.HTTPResponse) -> None:
        self.send_response(response.status, response.reason)
        for name, value in response.getheaders():
            if name.lower() not in HOP_BY_HOP_HEADERS | {"content-length", "date", "server"}:
                self.send_header(name, value)
        has_body = response.status >= 200 and response.status not in {204, 304}
        remaining = response.length
        chunked = has_body and remaining is None
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        elif has_body:
            self.send_header("Content-Length", str(remaining))
        self.end_headers()

        # read1 hands over bytes as they arrive. read(n) would wait for n bytes
        # and destroy time-to-first-token on streamed responses.
        while has_body and (chunk := response.read1(64 * 1024)):
            if chunked:
                chunk = b"%X\r\n%b\r\n" % (len(chunk), chunk)
            else:
                remaining -= len(chunk)
            self.wfile.write(chunk)
        if has_body and not chunked and remaining:
            raise http.client.IncompleteRead(b"", remaining)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
        response.close()


# --- Command line ------------------------------------------------------------


def take_option(args: list[str], name: str) -> tuple[str | None, list[str]]:
    """Remove `name VALUE` / `name=VALUE` from args; return the last value."""
    value, rest, index = None, [], 0
    while index < len(args):
        if args[index] == name:
            if index + 1 == len(args):
                raise ValueError(f"{name} needs a value")
            value = args[index + 1]
            index += 2
        elif args[index].startswith(f"{name}="):
            value = args[index].partition("=")[2]
            index += 1
        else:
            rest.append(args[index])
            index += 1
    return value, rest


def run_command(command: list[str], proxy_url: str) -> int:
    executable = shutil.which(command[0])
    if not executable:
        log(f"Command not found: {command[0]}")
        return 127
    env = {k: v for k, v in os.environ.items() if k != "ENDPOINT_API_KEY"}
    child = subprocess.Popen([executable, *command[1:], "--url", proxy_url], env=env)
    signal.signal(signal.SIGTERM, lambda *_: child.terminate())
    while True:
        try:
            code = child.wait()
            return code if code >= 0 else 128 - code
        except KeyboardInterrupt:
            continue  # Ctrl+C reached the child too; let it finish its report.


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1 :]

    env = os.environ.get
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--target-url", required=True)
    parser.add_argument(
        "--auth",
        choices=("auto", "none", "api-key", "azure-cli"),
        default=env("ENDPOINT_AUTH") or "auto",
        help="auto: a key means api-key; otherwise azure-cli for Foundry, none elsewhere",
    )
    parser.add_argument(
        "--api-key", help='API key, or "none"; prefer the ENDPOINT_API_KEY variable'
    )
    parser.add_argument(
        "--api-key-header",
        choices=("auto", "api-key", "bearer"),
        default=env("ENDPOINT_API_KEY_HEADER") or "auto",
    )
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument(
        "--listen-port", type=int, default=env("FOUNDRY_PROXY_PORT") or 18080
    )
    parser.add_argument("--scope", default=env("FOUNDRY_TOKEN_SCOPE") or None)
    parser.add_argument("--tenant", default=env("FOUNDRY_TENANT") or None)
    parser.add_argument(
        "--refresh-margin-seconds",
        type=int,
        default=env("FOUNDRY_TOKEN_REFRESH_MARGIN_SECONDS") or 300,
    )
    parser.add_argument(
        "--upstream-timeout-seconds",
        type=float,
        default=env("ENDPOINT_TIMEOUT_SECONDS") or 600,
    )
    args = parser.parse_args(argv)

    if args.listen_host != "127.0.0.1":
        parser.error("--listen-host must be 127.0.0.1")
    if not 0 <= args.listen_port <= 65535:
        parser.error("--listen-port must be between 0 and 65535")
    if args.refresh_margin_seconds < 30:
        parser.error("--refresh-margin-seconds must be at least 30")
    for arg in command:
        if arg in {"--url", "-u"} or arg.startswith("--url="):
            parser.error("do not pass --url or -u; the proxy supplies its own URL")

    try:
        # AIPerf's own --api-key works too; the proxy applies it instead.
        command_key, command = take_option(command, "--api-key")
        api_key = next(
            (k for k in (args.api_key, command_key, env("ENDPOINT_API_KEY")) if k is not None),
            None,
        )
        target = parse_target(args.target_url)
        auth = resolve_auth(args.auth, api_key, target)
    except ValueError as exc:
        parser.error(str(exc))

    credentials: StaticCredentials | AzureCliTokenProvider = StaticCredentials()
    detail = ""
    if auth == "api-key":
        key = (api_key or "").strip()
        header = args.api_key_header
        if header == "auto":
            header = default_key_header(target)
        credentials = StaticCredentials(
            {"api-key": key} if header == "api-key" else {"Authorization": f"Bearer {key}"}
        )
        detail = f" ({header} header)"
    elif auth == "azure-cli":
        if target.scheme != "https" and not is_loopback(target.hostname):
            parser.error("--auth azure-cli needs an https target")
        scope = args.scope or default_scope(target)
        credentials = AzureCliTokenProvider(scope, args.refresh_margin_seconds, args.tenant)
        detail = f" (scope {scope})"
        try:
            credentials.get_token()  # fail now, not on the first request
        except RuntimeError as exc:
            log(str(exc))
            return 1
        credentials.start()

    try:
        server = ProxyServer(
            (args.listen_host, args.listen_port),
            args.target_url,
            credentials,
            args.upstream_timeout_seconds,
        )
    except OSError as exc:
        log(f"Cannot listen on port {args.listen_port}: {exc}")
        return 1
    proxy_url = f"http://{args.listen_host}:{server.server_port}"
    log(f"Auth proxy {proxy_url} -> {target.geturl()}; auth: {auth}{detail}")

    try:
        if command:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                return run_command(command, proxy_url)
            finally:
                server.shutdown()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if isinstance(credentials, AzureCliTokenProvider):
            credentials.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
