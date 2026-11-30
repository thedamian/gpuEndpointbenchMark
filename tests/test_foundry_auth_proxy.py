import http.client
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "scripts" / "foundry-auth-proxy.py"
SPEC = importlib.util.spec_from_file_location("foundry_auth_proxy", SCRIPT)
assert SPEC and SPEC.loader
proxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proxy)

FAR_FUTURE = 4102444800


def az_result(token, expires_at=FAR_FUTURE, prefix=""):
    body = json.dumps({"accessToken": token, "expires_on": expires_at})
    return subprocess.CompletedProcess([], 0, stdout=prefix + body, stderr="")


def az_failure(message="Please run az login"):
    return subprocess.CompletedProcess([], 1, stdout="", stderr=message)


class TokenProviderTests(unittest.TestCase):
    def setUp(self):
        which = mock.patch.object(proxy.shutil, "which", return_value="C:/az.cmd")
        which.start()
        self.addCleanup(which.stop)
        run = mock.patch.object(proxy.subprocess, "run")
        self.run_az = run.start()
        self.addCleanup(run.stop)
        self.provider = proxy.AzureCliTokenProvider("scope", 300)

    def test_token_is_cached_until_refresh_margin(self):
        self.run_az.return_value = az_result("one")
        self.assertEqual(self.provider.get_token(), "one")
        self.assertEqual(self.provider.get_token(), "one")
        self.provider.refresh_if_due()
        self.run_az.assert_called_once()
        self.assertIn("--scope", self.run_az.call_args.args[0])

    def test_resolved_executable_is_used(self):
        # On Windows a bare "az" cannot be launched because it is az.cmd.
        self.run_az.return_value = az_result("one")
        self.provider.get_token()
        self.assertEqual(self.run_az.call_args.args[0][0], "C:/az.cmd")

    def test_az_cannot_prompt_or_upgrade_itself(self):
        self.run_az.return_value = az_result("one")
        self.provider.get_token()
        kwargs = self.run_az.call_args.kwargs
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["AZURE_AUTO-UPGRADE_ENABLE"], "no")

    def test_text_around_json_is_tolerated(self):
        self.run_az.return_value = az_result("one", prefix="Continue? (Y/n): ")
        self.assertEqual(self.provider.get_token(), "one")

    def test_background_refresh_inside_margin(self):
        self.run_az.side_effect = [az_result("old"), az_result("new")]
        self.provider.get_token()
        self.provider._expires_at = time.time() + 100
        # Requests keep using the valid token without waiting for az.
        self.assertEqual(self.provider.get_token(), "old")
        self.provider.refresh_if_due()
        self.assertEqual(self.provider.get_token(), "new")

    def test_background_thread_renews(self):
        self.run_az.side_effect = [az_result("old"), az_result("new")]
        self.provider.get_token()
        self.provider._expires_at = time.time() + 100
        self.provider._stop = mock.Mock()
        self.provider._stop.wait.side_effect = [False, True]
        self.provider.start()
        deadline = time.time() + 5
        while self.provider._token != "new" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.provider.get_token(), "new")

    def test_expired_token_is_replaced_on_request(self):
        self.run_az.side_effect = [az_result("old"), az_result("new")]
        self.provider.get_token()
        self.provider._expires_at = time.time() - 1
        self.assertEqual(self.provider.get_token(), "new")

    def test_failed_refresh_keeps_valid_token(self):
        self.run_az.side_effect = [az_result("old"), az_failure()]
        self.provider.get_token()
        self.provider._expires_at = time.time() + 100
        self.provider.refresh_if_due()
        self.assertEqual(self.provider.get_token(), "old")

    def test_unchanged_token_does_not_hammer_az(self):
        self.run_az.side_effect = lambda *a, **k: az_result("same", time.time() + 200)
        self.provider.get_token()
        for _ in range(20):
            self.provider.refresh_if_due()
            self.provider.get_token()
        self.assertEqual(self.run_az.call_count, 2)

    def test_rejected_token_is_renewed_once(self):
        self.run_az.side_effect = [az_result("old"), az_result("new")]
        old = self.provider.headers()
        self.assertTrue(self.provider.renew_rejected(old))
        # A second request holding the old token reuses that renewal.
        self.assertTrue(self.provider.renew_rejected(old))
        # The new one being rejected as well is a permission problem.
        self.assertFalse(self.provider.renew_rejected(self.provider.headers()))
        self.assertEqual(self.run_az.call_count, 2)

    def test_azure_cli_failure_is_explicit_and_shared(self):
        self.run_az.return_value = az_failure()
        for _ in range(3):
            with self.assertRaisesRegex(RuntimeError, "az login"):
                self.provider.get_token()
        self.run_az.assert_called_once()

    def test_timeout_is_a_runtime_error(self):
        self.run_az.side_effect = subprocess.TimeoutExpired("az", 60)
        with self.assertRaisesRegex(RuntimeError, "Unable to run"):
            self.provider.get_token()

    def test_tenant_is_passed(self):
        self.run_az.return_value = az_result("one")
        proxy.AzureCliTokenProvider("scope", 300, "my-tenant").get_token()
        self.assertIn("my-tenant", self.run_az.call_args.args[0])


class AuthSelectionTests(unittest.TestCase):
    local = proxy.parse_target("http://localhost:11434")
    foundry = proxy.parse_target("https://r.services.ai.azure.com/api/projects/p")

    def test_auto_mode(self):
        cases = [
            (self.local, None, "none"),
            (self.local, "", "none"),
            (self.local, "none", "none"),
            (self.local, "None", "none"),
            (self.local, "secret", "api-key"),
            (self.foundry, None, "azure-cli"),
            (self.foundry, "", "azure-cli"),
            (self.foundry, "secret", "api-key"),
            (self.foundry, "none", "none"),
        ]
        for target, key, expected in cases:
            with self.subTest(host=target.hostname, key=key):
                self.assertEqual(proxy.resolve_auth("auto", key, target), expected)

    def test_explicit_mode_wins(self):
        self.assertEqual(proxy.resolve_auth("azure-cli", "x", self.foundry), "azure-cli")
        with self.assertRaises(ValueError):
            proxy.resolve_auth("api-key", "none", self.foundry)

    def test_tokens_are_not_sent_to_lookalike_hosts(self):
        for host in (
            "evil-openai.azure.com.example.com",
            "vm.eastus.cloudapp.azure.com",
            "openai.azure.com.evil.net",
        ):
            target = proxy.parse_target(f"https://{host}/v1")
            self.assertEqual(proxy.resolve_auth("auto", None, target), "none")

    def test_scope_and_key_header(self):
        cases = [
            ("https://r.openai.azure.com", "https://ai.azure.com/.default", "api-key"),
            (
                "https://r.openai.azure.com/openai/deployments/d?api-version=1",
                "https://cognitiveservices.azure.com/.default",
                "api-key",
            ),
            (
                "https://e.eastus.inference.ml.azure.com/score",
                "https://ml.azure.com/.default",
                "bearer",
            ),
        ]
        for url, scope, header in cases:
            target = proxy.parse_target(url)
            self.assertEqual(proxy.default_scope(target), scope)
            self.assertEqual(proxy.default_key_header(target), header)
        self.assertEqual(proxy.default_key_header(self.local), "bearer")

    def test_hosted_api_uses_a_bearer_key_and_never_an_azure_token(self):
        target = proxy.parse_target("https://openrouter.ai/api/v1")
        self.assertEqual(proxy.resolve_auth("auto", "sk-or-x", target), "api-key")
        self.assertEqual(proxy.default_key_header(target), "bearer")
        self.assertEqual(proxy.resolve_auth("auto", None, target), "none")


class PathTests(unittest.TestCase):
    def test_every_endpoint_form(self):
        foundry = "https://r.services.ai.azure.com"
        aoai = "https://r.openai.azure.com"
        managed = "https://e.eastus.inference.ml.azure.com"
        chat = "/v1/chat/completions"
        cases = [
            ("http://localhost:11434", chat),
            ("http://localhost:11434/v1", chat),
            ("http://localhost:11434/v1/", chat),
            ("http://localhost:8000/v1/chat/completions", chat),
            ("https://openrouter.ai/api/v1", "/api/v1/chat/completions"),
            ("https://openrouter.ai/api/v1/chat/completions", "/api/v1/chat/completions"),
            (aoai, "/openai/v1/chat/completions"),
            (f"{aoai}/openai/v1/", "/openai/v1/chat/completions"),
            (f"{aoai}/openai/v1/chat/completions", "/openai/v1/chat/completions"),
            (foundry, "/openai/v1/chat/completions"),
            (f"{foundry}/api/projects/p", "/api/projects/p/openai/v1/chat/completions"),
            (
                f"{foundry}/api/projects/p/openai/v1",
                "/api/projects/p/openai/v1/chat/completions",
            ),
            (
                f"{foundry}/models?api-version=2024-05-01-preview",
                "/models/chat/completions?api-version=2024-05-01-preview",
            ),
            (
                f"{aoai}/openai/deployments/d/chat/completions?api-version=2024-10-21",
                "/openai/deployments/d/chat/completions?api-version=2024-10-21",
            ),
            (managed, chat),
            (f"{managed}/score", "/score"),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                target = proxy.parse_target(url)
                self.assertEqual(proxy.upstream_path(target, chat), expected)

    def test_missing_api_version_is_explained(self):
        for path in ("models", "openai/deployments/d"):
            with self.assertRaisesRegex(ValueError, "api-version"):
                proxy.parse_target(f"https://r.services.ai.azure.com/{path}")

    def test_plain_target_path_is_preserved(self):
        self.assertEqual(
            proxy.join_paths("/score", "/v1/chat/completions"),
            "/score/v1/chat/completions",
        )


class UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append((self.path, dict(self.headers), body))
        self.server.ports.add(self.client_address[1])
        self.server.respond(self)

    def log_message(self, fmt, *args):
        pass


def respond_json(handler, status=200, body=b"{}"):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class ForwardingTests(unittest.TestCase):
    def setUp(self):
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        self.upstream.requests = []
        self.upstream.ports = set()
        self.upstream.respond = respond_json
        self.serve(self.upstream)

    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def connect(self, credentials):
        target = f"http://127.0.0.1:{self.upstream.server_port}/openai/v1"
        forwarder = proxy.ProxyServer(("127.0.0.1", 0), target, credentials)
        self.serve(forwarder)
        connection = http.client.HTTPConnection(
            "127.0.0.1", forwarder.server_port, timeout=10
        )
        self.addCleanup(connection.close)
        return connection

    def post(self, connection, path="/v1/chat/completions", headers=None):
        connection.request("POST", path, body=b'{"model":"test"}', headers=headers or {})
        return connection.getresponse()

    def test_request_is_forwarded_with_credentials(self):
        connection = self.connect(
            proxy.StaticCredentials({"Authorization": "Bearer fresh"})
        )
        response = self.post(connection, "/v1/chat/completions?api-version=1")
        self.assertEqual((response.status, response.read()), (200, b"{}"))
        path, headers, body = self.upstream.requests[0]
        self.assertEqual(path, "/openai/v1/chat/completions?api-version=1")
        self.assertEqual(headers["Authorization"], "Bearer fresh")
        self.assertEqual(body, b'{"model":"test"}')

    def test_no_auth_strips_client_credentials(self):
        connection = self.connect(proxy.StaticCredentials())
        sent = {"Authorization": "Bearer none", "api-key": "none", "X-Api-Key": "none"}
        self.assertEqual(self.post(connection, headers=sent).status, 200)
        names = {name.lower() for name in self.upstream.requests[0][1]}
        self.assertFalse(names & proxy.CREDENTIAL_HEADERS)

    def test_client_credentials_do_not_override_api_key(self):
        connection = self.connect(proxy.StaticCredentials({"api-key": "real"}))
        self.post(connection, headers={"Authorization": "Bearer x", "API-KEY": "x"})
        headers = {k.lower(): v for k, v in self.upstream.requests[0][1].items()}
        self.assertEqual(headers["api-key"], "real")
        self.assertNotIn("authorization", headers)

    def test_401_is_retried_with_a_renewed_token(self):
        self.upstream.respond = lambda h: respond_json(
            h, 200 if h.headers["Authorization"] == "Bearer new" else 401
        )
        with (
            mock.patch.object(proxy.shutil, "which", return_value="az"),
            mock.patch.object(
                proxy.subprocess, "run", side_effect=[az_result("old"), az_result("new")]
            ),
        ):
            response = self.post(
                self.connect(proxy.AzureCliTokenProvider("scope", 300))
            )
        self.assertEqual(response.status, 200)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual(self.upstream.requests[1][2], b'{"model":"test"}')

    def test_api_key_401_is_passed_through(self):
        self.upstream.respond = lambda h: respond_json(h, 401, b"denied")
        response = self.post(self.connect(proxy.StaticCredentials({"api-key": "x"})))
        self.assertEqual((response.status, response.read()), (401, b"denied"))
        self.assertEqual(len(self.upstream.requests), 1)

    def test_streamed_chunks_arrive_immediately(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def respond(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"9\r\ndata: 1\n\n\r\n")
            release.wait(8)
            handler.wfile.write(b"9\r\ndata: 2\n\n\r\n0\r\n\r\n")

        self.upstream.respond = respond
        response = self.post(self.connect(proxy.StaticCredentials()))
        started = time.time()
        self.assertEqual(response.read1(100), b"data: 1\n\n")
        self.assertLess(time.time() - started, 4)
        release.set()
        self.assertEqual(response.read(), b"data: 2\n\n")

    def test_upstream_connection_is_reused(self):
        connection = self.connect(proxy.StaticCredentials())
        for _ in range(5):
            self.post(connection).read()
        self.assertEqual(len(self.upstream.ports), 1)

    def test_upstream_closing_an_idle_connection_is_recovered(self):
        def respond(handler):
            respond_json(handler)
            handler.close_connection = True  # without announcing it

        self.upstream.respond = respond
        connection = self.connect(proxy.StaticCredentials())
        for _ in range(3):
            response = self.post(connection)
            self.assertEqual((response.status, response.read()), (200, b"{}"))
            time.sleep(0.05)

    def test_truncated_response_is_not_reported_as_complete(self):
        def respond(handler):
            handler.send_response(200)
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"5\r\nhello\r\n")
            handler.close_connection = True

        self.upstream.respond = respond
        response = self.post(self.connect(proxy.StaticCredentials()))
        with self.assertRaises(http.client.IncompleteRead):
            response.read()

    def test_unreachable_upstream_is_502(self):
        connection = self.connect(proxy.StaticCredentials())
        with mock.patch.object(
            proxy.http.client, "HTTPConnection", side_effect=ConnectionRefusedError("no")
        ):
            self.assertEqual(self.post(connection).status, 502)


class CommandLineTests(unittest.TestCase):
    """Runs the real script as a process, with a real command behind it."""

    CHILD = (
        "import os,sys,urllib.request as r;"
        "u=sys.argv[sys.argv.index('--url')+1];"
        "assert 'ENDPOINT_API_KEY' not in os.environ;"
        "assert '--api-key' not in sys.argv;"
        "q=r.Request(u+'/v1/chat/completions',data=b'{}');"
        "print(r.urlopen(q).status);sys.exit(7)"
    )

    def setUp(self):
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        self.upstream.requests = []
        self.upstream.ports = set()
        self.upstream.respond = respond_json
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)

    def run_script(self, *child_args, proxy_args=(), **env):
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("ENDPOINT_", "FOUNDRY_"))
        }
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--target-url",
                f"http://127.0.0.1:{self.upstream.server_port}",
                "--listen-port",
                "0",
                *proxy_args,
                "--",
                sys.executable,
                "-c",
                self.CHILD,
                *child_args,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env={**clean, **env},
        )

    def received_authorization(self):
        return self.upstream.requests[-1][1].get("Authorization")

    def test_local_endpoint_key_variants(self):
        cases = [
            ((), {}, None),
            ((), {"ENDPOINT_API_KEY": ""}, None),
            ((), {"ENDPOINT_API_KEY": "none"}, None),
            (("--api-key", "none"), {}, None),
            (("--api-key=none",), {}, None),
            ((), {"ENDPOINT_API_KEY": "sk-1"}, "Bearer sk-1"),
            (("--api-key", "sk-2"), {}, "Bearer sk-2"),
        ]
        for args, env, expected in cases:
            with self.subTest(args=args, env=env):
                result = self.run_script(*args, **env)
                self.assertEqual(result.returncode, 7, result.stderr)
                self.assertEqual(self.received_authorization(), expected)
                self.assertNotIn("sk-", result.stderr)

    def test_api_key_header_can_be_chosen(self):
        self.run_script(
            ENDPOINT_API_KEY="sk-1", ENDPOINT_API_KEY_HEADER="api-key"
        )
        headers = {k.lower(): v for k, v in self.upstream.requests[-1][1].items()}
        self.assertEqual(headers.get("api-key"), "sk-1")
        self.assertNotIn("authorization", headers)

    def test_url_is_rejected(self):
        result = self.run_script("--url", "http://elsewhere")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.upstream.requests)

    def test_missing_azure_cli_fails_before_the_command_runs(self):
        result = self.run_script(
            proxy_args=("--auth", "azure-cli"), PATH=os.path.dirname(sys.executable)
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("was not found", result.stderr)
        self.assertFalse(self.upstream.requests)


if __name__ == "__main__":
    unittest.main()
