"""Rollback rehearsal for ROLLBACK.md, on loopback with synthetic tokens.

The control plane here is a stand-in for infra/api/server.ts: it has its own Bearer guard and accepts
query strings. It is not the real server and proves nothing about that server's responses.
"""

from __future__ import annotations

import json
import os
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.error import URLError

from test_gateway import call, start_server

from book_api_gateway.config import ConfigError, GatewayConfig
from book_api_gateway.server import create_server

GATEWAY_AUTH = {"Authorization": "Bearer test-gateway"}
CONTROL_PLANE_AUTH = {"Authorization": "Bearer test-control-plane"}
PATH = "/api/integrations/health"


class NamedServiceHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.paths.append(self.path)
        required = self.server.authorization
        allowed = required is None or self.headers.get("Authorization") == required
        encoded = json.dumps({"served_by": self.server.name}).encode()
        self.send_response(200 if allowed else 401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_args: object) -> None:
        return


class NamedService(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, name: str, authorization: str | None = None) -> None:
        self.name = name
        self.authorization = authorization
        self.paths: list[str] = []
        super().__init__(("127.0.0.1", 0), NamedServiceHandler)


class RollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        # urllib reads this on every request, in the client and in the gateway: loopback never uses a proxy.
        self.enterContext(mock.patch.dict(os.environ, {"no_proxy": "*"}))

    def start(self, server: ThreadingHTTPServer) -> str:
        start_server(server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def start_gateway(self, upstream: str, port: int = 0) -> str:
        """Start a gateway the way a restart does: from the environment ROLLBACK.md documents."""
        env = {"BOOK_API_GATEWAY_TOKEN": "test-gateway", "UPSTREAM_BASE_URL": upstream}
        with mock.patch.dict(os.environ, env, clear=True):
            config = GatewayConfig.from_env()
        self.gateway = create_server(config, port=port, telemetry_sink=lambda _event: None)
        return self.start(self.gateway)

    def test_consumer_bypasses_a_stopped_gateway(self) -> None:
        control_plane = NamedService("control-plane", CONTROL_PLANE_AUTH["Authorization"])
        control_url = self.start(control_plane)
        gateway = create_server(
            GatewayConfig(api_token="test-gateway", upstream_base_url=control_url),
            telemetry_sink=lambda _event: None,
        )
        gateway_url = f"http://127.0.0.1:{gateway.server_port}"
        gateway.server_close()
        with self.assertRaises(URLError):
            call(gateway_url + PATH, headers=GATEWAY_AUTH)

        # The consumer changes its base URL and its token; the path stays, and queries work again.
        status, _headers, payload = call(f"{control_url}{PATH}?limit=1", headers=CONTROL_PLANE_AUTH)

        self.assertEqual((status, payload["served_by"]), (200, "control-plane"))
        self.assertEqual(control_plane.paths, [f"{PATH}?limit=1"])

    def test_upstream_setting_forwards_to_the_control_plane(self) -> None:
        new_service = NamedService("new-service")
        control_plane = NamedService("control-plane")
        consumer_url = self.start_gateway(self.start(new_service)) + PATH
        self.assertEqual(call(consumer_url, headers=GATEWAY_AUTH)[2]["served_by"], "new-service")

        port = self.gateway.server_port
        self.gateway.shutdown()
        self.gateway.server_close()
        self.start_gateway(self.start(control_plane), port=port)
        status, _headers, payload = call(consumer_url, headers=GATEWAY_AUTH)

        self.assertEqual((status, payload["served_by"]), (200, "control-plane"))
        self.assertEqual(control_plane.paths, [PATH])
        self.assertEqual(new_service.paths, [PATH], "the replaced upstream must get no traffic after the switch")

    def test_forwarding_cannot_reach_token_guarded_control_plane_routes(self) -> None:
        # The gateway never forwards Authorization, so these routes need the bypass.
        control_plane = NamedService("control-plane", CONTROL_PLANE_AUTH["Authorization"])
        gateway_url = self.start_gateway(self.start(control_plane))

        status, _headers, payload = call(gateway_url + PATH, headers=GATEWAY_AUTH)

        self.assertEqual((status, payload["error"]), (502, "upstream unavailable"))
        self.assertEqual(control_plane.paths, [PATH])

    def test_control_plane_host_must_be_allow_listed(self) -> None:
        remote, loopback = "https://control-plane.example", "http://127.0.0.1:9000"
        for url, hosts, accepted in (
            (remote, "", False),
            (remote, "control-plane.example", True),
            (loopback, "", True),
            (loopback, "new-service.example", False),  # an explicit list replaces the loopback default
            (loopback, "new-service.example,127.0.0.1", True),
        ):
            env = {"UPSTREAM_BASE_URL": url, "UPSTREAM_ALLOWED_HOSTS": hosts}
            with self.subTest(url=url, hosts=hosts), mock.patch.dict(os.environ, env, clear=True):
                if accepted:
                    self.assertEqual(GatewayConfig.from_env().upstream_base_url, url)
                else:
                    with self.assertRaises(ConfigError):
                        GatewayConfig.from_env()


if __name__ == "__main__":
    unittest.main()
