import http.client
import importlib.util
import json
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "scripts" / "foundry-auth-proxy.py"
SPEC = importlib.util.spec_from_file_location("foundry_auth_proxy", SCRIPT)
assert SPEC and SPEC.loader
proxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proxy)


class TokenProviderTests(unittest.TestCase):
    def response(self, token, expires_at):
        return subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"accessToken": token, "expires_on": expires_at}),
            stderr="",
        )

    @mock.patch.object(proxy.subprocess, "run")
    def test_token_is_cached_until_refresh_margin(self, run):
        run.return_value = self.response("token-one", 4102444800)
        provider = proxy.AzureCliTokenProvider("scope", 300)

        self.assertEqual(provider.get_token(), "token-one")
        self.assertEqual(provider.get_token(), "token-one")

        run.assert_called_once()
        self.assertIn("--scope", run.call_args.args[0])

    @mock.patch.object(proxy.subprocess, "run")
    def test_token_is_refreshed_inside_margin(self, run):
        run.side_effect = [
            self.response("old", 4102444800),
            self.response("new", 4102444800),
        ]
        provider = proxy.AzureCliTokenProvider("scope", 300)
        self.assertEqual(provider.get_token(), "old")

        provider._expires_at = proxy.time.time() + 100
        self.assertEqual(provider.get_token(), "new")
        self.assertEqual(run.call_count, 2)

    @mock.patch.object(proxy.subprocess, "run")
    def test_azure_cli_failure_is_explicit(self, run):
        run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="Please run az login"
        )
        provider = proxy.AzureCliTokenProvider("scope", 300)

        with self.assertRaisesRegex(RuntimeError, "az login"):
            provider.get_token()


class PathTests(unittest.TestCase):
    def test_aiperf_v1_path_is_not_duplicated(self):
        self.assertEqual(
            proxy.join_paths(
                "/api/projects/demo/openai/v1",
                "/v1/chat/completions",
            ),
            "/api/projects/demo/openai/v1/chat/completions",
        )

    def test_plain_target_path_is_preserved(self):
        self.assertEqual(
            proxy.join_paths("/score", "/v1/chat/completions"),
            "/score/v1/chat/completions",
        )


class ForwardingTests(unittest.TestCase):
    def setUp(self):
        test_case = self

        class UpstreamHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                test_case.received = {
                    "authorization": self.headers.get("Authorization"),
                    "path": self.path,
                    "body": self.rfile.read(length),
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, fmt, *args):
                pass

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        self.upstream_thread = threading.Thread(
            target=self.upstream.serve_forever, daemon=True
        )
        self.upstream_thread.start()

        token_provider = mock.Mock()
        token_provider.get_token.return_value = "fresh-token"
        target = f"http://127.0.0.1:{self.upstream.server_port}/openai/v1"
        self.forwarder = proxy.ProxyServer(
            ("127.0.0.1", 0), target, token_provider
        )
        self.forwarder_thread = threading.Thread(
            target=self.forwarder.serve_forever, daemon=True
        )
        self.forwarder_thread.start()

    def tearDown(self):
        self.forwarder.shutdown()
        self.forwarder.server_close()
        self.forwarder_thread.join()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join()

    def test_request_is_forwarded_with_current_token(self):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.forwarder.server_port, timeout=5
        )
        connection.request(
            "POST",
            "/v1/chat/completions?api-version=1",
            body=b'{"model":"test"}',
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()

        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(), b"{}")
        self.assertEqual(self.received["authorization"], "Bearer fresh-token")
        self.assertEqual(
            self.received["path"],
            "/openai/v1/chat/completions?api-version=1",
        )
        self.assertEqual(self.received["body"], b'{"model":"test"}')
        connection.close()


if __name__ == "__main__":
    unittest.main()
