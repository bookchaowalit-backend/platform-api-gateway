from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import unittest
from contextlib import ExitStack
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from book_api_gateway.config import ConfigError, GatewayConfig
from book_api_gateway.limiter import FixedWindowRateLimiter
from book_api_gateway.server import (
    GatewayRequestHandler,
    create_server,
    upstream_tcp_probe,
)


class RecordingUpstreamHandler(BaseHTTPRequestHandler):
    def _respond(self) -> None:
        if self.server.mode == "sleep":
            time.sleep(0.2)
        if self.server.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://example.com/unsafe")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.server.mode == "error":
            encoded = b'{"upstream_secret":"should-not-cross-boundary"}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return
        if self.server.mode == "no_content":
            self.send_response(204)
            self.end_headers()
            return
        if self.server.mode in {"short_content_length", "short_chunked", "complete_chunked", "close_delimited"}:
            self.protocol_version = "HTTP/1.1"
            encoded = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if self.server.mode == "short_content_length":
                self.send_header("Content-Length", str(len(encoded) + 8))
            elif self.server.mode in {"short_chunked", "complete_chunked"}:
                self.send_header("Transfer-Encoding", "chunked")
                encoded = b"%x\r\n%s\r\n" % (len(encoded), encoded)
                if self.server.mode == "complete_chunked":
                    encoded += b"0\r\n\r\n"
            self.end_headers()
            self.wfile.write(encoded)
            self.close_connection = True
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        record = {
            "method": self.command,
            "path": self.path,
            "body": body,
            "headers": {key.lower(): value for key, value in self.headers.items()},
        }
        self.server.records.append(record)
        payload = {
            "ok": True,
            "path": self.path,
            "request_id": self.headers.get("X-Request-ID"),
            "subject": self.headers.get("X-Authenticated-Subject"),
            "has_authorization": "authorization" in record["headers"],
        }
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except BrokenPipeError:
            pass

    def do_GET(self) -> None:
        self._respond()

    def do_POST(self) -> None:
        self._respond()

    def log_message(self, *_args: object) -> None:
        return


class RecordingUpstreamServer(ThreadingHTTPServer):
    """Own recording state per fixture and drain handlers before closing."""

    daemon_threads = False

    def __init__(self) -> None:
        self.records: list[dict] = []
        self.mode = "ok"
        super().__init__(("127.0.0.1", 0), RecordingUpstreamHandler)


def start_server(server: ThreadingHTTPServer) -> threading.Thread:
    # A short poll interval keeps shutdown() fast; the default 0.5 s poll made
    # teardown dominate the suite.
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return thread


def call(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, body: bytes | None = None):
    request = Request(url, method=method, headers=headers or {}, data=body)
    try:
        with urlopen(request, timeout=1.0) as response:
            return response.status, dict(response.headers), json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        try:
            return error.code, dict(error.headers), json.loads(error.read().decode("utf-8"))
        finally:
            error.close()


def raw_exchange(port: int, payload: bytes, *, wait: float = 0.3) -> bytes:
    """Send raw bytes on one connection and return everything the gateway writes."""

    with socket.create_connection(("127.0.0.1", port), timeout=1.0) as connection:
        connection.sendall(payload)
        time.sleep(wait)
        connection.settimeout(0.5)
        chunks: list[bytes] = []
        try:
            while True:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        except TimeoutError:
            pass
    return b"".join(chunks)


class GatewayTests(unittest.TestCase):
    token = "super-secret-token"

    def setUp(self) -> None:
        self.upstream = RecordingUpstreamServer()
        start_server(self.upstream)
        self.telemetry: list[dict] = []
        self.gateway: ThreadingHTTPServer | None = None

    def tearDown(self) -> None:
        if self.gateway is not None:
            self.gateway.shutdown()
            self.gateway.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()

    def start_gateway(self, *, rate_limit: int = 60, timeout: float = 0.2) -> str:
        config = GatewayConfig(
            api_token=self.token,
            upstream_base_url=f"http://127.0.0.1:{self.upstream.server_port}",
            upstream_timeout_seconds=timeout,
            rate_limit_per_minute=rate_limit,
        )
        self.gateway = create_server(config, telemetry_sink=self.telemetry.append)
        start_server(self.gateway)
        return f"http://127.0.0.1:{self.gateway.server_port}"

    def test_readyz_reports_ready_when_upstream_reachable(self) -> None:
        base_url = self.start_gateway()
        status, _headers, payload = call(f"{base_url}/readyz")

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["readiness_check"], "upstream_tcp")
        self.assertTrue(payload["upstream_reachable"])
        self.assertNotIn("route_table_ready", payload)
        self.assertEqual(self.upstream.records, [], "readiness must not send upstream HTTP requests")

    def test_readyz_is_503_when_upstream_down_but_healthz_stays_200(self) -> None:
        base_url = self.start_gateway()
        self.upstream.shutdown()
        self.upstream.server_close()

        status, _headers, payload = call(f"{base_url}/readyz")
        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "not_ready")
        self.assertFalse(payload["upstream_reachable"])
        self.assertNotIn("127.0.0.1", json.dumps(payload), "upstream address must not be disclosed")

        health_status, _headers, _payload = call(f"{base_url}/healthz")
        self.assertEqual(health_status, 200)

    def test_readyz_is_503_without_token(self) -> None:
        config = GatewayConfig(
            api_token="",
            upstream_base_url=f"http://127.0.0.1:{self.upstream.server_port}",
        )
        self.gateway = create_server(config, telemetry_sink=self.telemetry.append)
        start_server(self.gateway)
        status, _headers, payload = call(f"http://127.0.0.1:{self.gateway.server_port}/readyz")
        self.assertEqual(status, 503)
        self.assertFalse(payload["auth_configured"])

    def test_health_is_public_and_sets_request_id(self) -> None:
        base_url = self.start_gateway()
        status, headers, payload = call(f"{base_url}/healthz")

        self.assertEqual(status, 200)
        self.assertEqual(payload["contract"], "book-api-gateway.v1")
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(headers["X-Request-ID"])

    def test_api_requires_bearer_token_without_echoing_secret(self) -> None:
        base_url = self.start_gateway()

        status, _headers, payload = call(f"{base_url}/api/demo")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"], "authentication required")
        self.assertNotIn(self.token, json.dumps(payload))

        status, _headers, payload = call(
            f"{base_url}/api/demo", headers={"Authorization": "Bearer wrong-token"}
        )
        self.assertEqual(status, 401)
        self.assertNotIn(self.token, json.dumps(payload))

    def test_valid_request_routes_and_does_not_forward_authorization(self) -> None:
        base_url = self.start_gateway()
        status, _headers, payload = call(
            f"{base_url}/api/demo/hello",
            headers={"Authorization": f"Bearer {self.token}", "X-Request-ID": "req-123"},
        )

        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "/api/demo/hello")
        self.assertEqual(payload["request_id"], "req-123")
        self.assertFalse(payload["has_authorization"])
        self.assertTrue(payload["subject"].startswith("token:"))
        self.assertEqual(len(self.upstream.records), 1)

    def test_rate_limit_is_deterministic_per_subject(self) -> None:
        base_url = self.start_gateway(rate_limit=1)
        headers = {"Authorization": f"Bearer {self.token}"}

        self.assertEqual(call(f"{base_url}/api/demo/one", headers=headers)[0], 200)
        status, response_headers, payload = call(f"{base_url}/api/demo/two", headers=headers)

        self.assertEqual(status, 429)
        self.assertGreaterEqual(int(response_headers["Retry-After"]), 1)
        self.assertEqual(payload["error"], "rate limit exceeded")

    def test_repeated_bad_tokens_are_rate_limited(self) -> None:
        base_url = self.start_gateway()
        bad = {"Authorization": "Bearer wrong-guess"}
        for attempt in range(10):
            status, _headers, payload = call(f"{base_url}/api/demo/guess", headers=bad)
            self.assertEqual(status, 401, f"attempt {attempt + 1}")

        status, response_headers, payload = call(f"{base_url}/api/demo/guess", headers=bad)
        self.assertEqual(status, 429)
        self.assertGreaterEqual(int(response_headers["Retry-After"]), 1)
        self.assertEqual(payload["error"], "too many failed authentication attempts")

        # While the client is locked out even the right token is refused, so a
        # guesser cannot tell a hit from a miss.
        good = {"Authorization": f"Bearer {self.token}"}
        self.assertEqual(call(f"{base_url}/api/demo/guess", headers=good)[0], 429)
        self.assertEqual(self.upstream.records, [], "locked-out requests must not reach upstream")

    def test_valid_requests_do_not_count_as_auth_failures(self) -> None:
        base_url = self.start_gateway()
        good = {"Authorization": f"Bearer {self.token}"}
        for _ in range(15):
            self.assertEqual(call(f"{base_url}/api/demo/ok", headers=good)[0], 200)

    def test_upstream_timeout_returns_sanitized_504(self) -> None:
        self.upstream.mode = "sleep"
        base_url = self.start_gateway(timeout=0.05)
        headers = {"Authorization": f"Bearer {self.token}"}

        for _ in range(4):
            status, _headers, payload = call(f"{base_url}/api/demo/slow", headers=headers)
            self.assertEqual(status, 504)
            self.assertEqual(payload["error"], "upstream timeout")
            self.assertNotIn("Traceback", json.dumps(payload))

        self.upstream.mode = "ok"
        self.assertEqual(call(f"{base_url}/api/demo/ok", headers=headers)[0], 200)

    def test_truncated_upstream_response_is_a_bad_gateway(self) -> None:
        base_url = self.start_gateway()
        headers = {"Authorization": f"Bearer {self.token}", "X-Request-ID": "read-check"}

        for mode in ("short_content_length", "short_chunked"):
            with self.subTest(mode=mode):
                self.upstream.mode = mode
                status, response_headers, payload = call(f"{base_url}/api/demo/items", headers=headers)
                self.assertEqual(status, 502)
                self.assertEqual(response_headers["X-Request-ID"], "read-check")
                self.assertEqual(payload, {"error": "upstream response incomplete", "request_id": "read-check"})

        # Either a complete chunk stream or a response legitimately delimited by close can pass.
        for mode in ("complete_chunked", "close_delimited"):
            with self.subTest(mode=mode):
                self.upstream.mode = mode
                status, _, payload = call(f"{base_url}/api/demo/items", headers=headers)
                self.assertEqual((status, payload), (200, {"ok": True}))

        self.upstream.mode = "no_content"
        with urlopen(Request(f"{base_url}/api/demo/items", headers=headers), timeout=1.0) as response:
            self.assertEqual((response.status, response.read()), (204, b""))

    def test_upstream_failure_and_redirect_are_sanitized(self) -> None:
        self.upstream.mode = "error"
        base_url = self.start_gateway()
        headers = {"Authorization": f"Bearer {self.token}"}
        status, _headers, payload = call(f"{base_url}/api/demo/error", headers=headers)
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"], "upstream unavailable")
        self.assertNotIn("should-not-cross-boundary", json.dumps(payload))

        self.upstream.mode = "redirect"
        status, _headers, payload = call(f"{base_url}/api/demo/redirect", headers=headers)
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"], "upstream unavailable")

    def test_upstream_protocol_exception_returns_sanitized_502(self) -> None:
        base_url = self.start_gateway()
        headers = {"Authorization": f"Bearer {self.token}"}

        with mock.patch.object(self.gateway.gateway_state.opener, "open", side_effect=HTTPException("fixture")):
            status, _, payload = call(f"{base_url}/api/demo/items", headers=headers)

        self.assertEqual((status, payload["error"]), (502, "upstream unavailable"))

    def test_query_parameters_are_rejected_before_proxying(self) -> None:
        base_url = self.start_gateway()
        status, _headers, payload = call(
            f"{base_url}/api/demo?private=secret-value",
            headers={"Authorization": f"Bearer {self.token}"},
        )

        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "query parameters are not supported by the pilot")
        self.assertEqual(self.upstream.records, [])

    def test_missing_gateway_token_fails_closed(self) -> None:
        config = GatewayConfig(
            api_token="",
            upstream_base_url=f"http://127.0.0.1:{self.upstream.server_port}",
        )
        self.gateway = create_server(config, telemetry_sink=self.telemetry.append)
        start_server(self.gateway)
        base_url = f"http://127.0.0.1:{self.gateway.server_port}"
        status, _headers, payload = call(f"{base_url}/api/demo", headers={})

        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "gateway authentication unavailable")

    def test_telemetry_is_redacted(self) -> None:
        base_url = self.start_gateway()
        body = b"private-body"
        status, _headers, _payload = call(
            f"{base_url}/api/demo/private",
            method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "text/plain"},
            body=body,
        )

        self.assertEqual(status, 200)
        # Telemetry is emitted after the response is flushed, so the client can
        # observe the response first; wait briefly instead of racing the handler.
        deadline = time.monotonic() + 2.0
        while not self.telemetry and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.telemetry)
        event = self.telemetry[-1]
        self.assertEqual(event["event"], "request.completed")
        self.assertEqual(event["status"], 200)
        self.assertTrue(event["request_id"])
        self.assertTrue(event["subject_hash"].startswith("token:"))
        rendered = json.dumps(self.telemetry)
        self.assertNotIn(self.token, rendered)
        self.assertNotIn(body.decode(), rendered)

    def test_dot_segments_and_backslashes_cannot_escape_the_api_prefix(self) -> None:
        self.start_gateway()
        port = self.gateway.server_port
        for target in ("/api/../admin", "/api/demo/%2e%2e/%2E%2E/admin", "/api/./demo", "/api/demo\\..\\admin", "/api/demo%5c..%5cadmin"):
            with self.subTest(target=target):
                response = raw_exchange(
                    port,
                    f"GET {target} HTTP/1.1\r\nHost: gateway\r\nAuthorization: Bearer {self.token}\r\nConnection: close\r\n\r\n".encode(),
                )
                self.assertTrue(response.startswith(b"HTTP/1.1 400 "), response[:80])
                self.assertIn(b"invalid request path", response)
        self.assertEqual(self.upstream.records, [])

    def test_rejected_request_body_is_not_parsed_as_a_second_request(self) -> None:
        self.start_gateway()
        smuggled = b"GET /healthz HTTP/1.1\r\nHost: gateway\r\n\r\n"
        response = raw_exchange(
            self.gateway.server_port,
            b"POST /api/demo HTTP/1.1\r\nHost: gateway\r\nContent-Length: "
            + str(len(smuggled)).encode()
            + b"\r\n\r\n"
            + smuggled,
        )

        self.assertEqual(response.count(b"HTTP/1.1 "), 1, response)
        self.assertTrue(response.startswith(b"HTTP/1.1 401 "))
        self.assertIn(b"Connection: close", response)

    def test_chunked_request_bodies_are_rejected_without_proxying(self) -> None:
        self.start_gateway()
        response = raw_exchange(
            self.gateway.server_port,
            (
                "POST /api/demo HTTP/1.1\r\nHost: gateway\r\n"
                f"Authorization: Bearer {self.token}\r\nTransfer-Encoding: chunked\r\n\r\n"
                "5\r\nhello\r\n0\r\n\r\n"
            ).encode(),
        )

        self.assertEqual(response.count(b"HTTP/1.1 "), 1, response)
        self.assertTrue(response.startswith(b"HTTP/1.1 411 "))
        self.assertEqual(self.upstream.records, [])

    def test_ambiguous_content_length_is_rejected(self) -> None:
        self.start_gateway()
        for headers in ("Content-Length: 1\r\nContent-Length: 2\r\n", "Content-Length: +1\r\n"):
            with self.subTest(headers=headers):
                response = raw_exchange(
                    self.gateway.server_port,
                    (
                        "POST /api/demo HTTP/1.1\r\nHost: gateway\r\n"
                        f"Authorization: Bearer {self.token}\r\n{headers}\r\nxx"
                    ).encode(),
                )
                self.assertTrue(response.startswith(b"HTTP/1.1 400 "), response[:80])
                self.assertIn(b"invalid content length", response)
        self.assertEqual(self.upstream.records, [])

    def test_successful_requests_keep_the_connection_reusable(self) -> None:
        self.start_gateway()
        request = f"GET /api/demo HTTP/1.1\r\nHost: gateway\r\nAuthorization: Bearer {self.token}\r\n\r\n".encode()
        response = raw_exchange(self.gateway.server_port, request + request)

        self.assertEqual(response.count(b"HTTP/1.1 200 "), 2, response)
        self.assertEqual(len(self.upstream.records), 2)

    def test_server_header_does_not_disclose_runtime_version(self) -> None:
        base_url = self.start_gateway()
        _status, headers, _payload = call(f"{base_url}/healthz")

        self.assertEqual(headers["Server"], "book-api-gateway")
        self.assertNotIn("Python", json.dumps(headers))

    def test_upstream_base_url_rejects_credentials_and_non_allowlisted_hosts(self) -> None:
        with self.assertRaises(ConfigError):
            GatewayConfig(api_token=self.token, upstream_base_url="http://user:pass@127.0.0.1:9000")
        with self.assertRaises(ConfigError):
            GatewayConfig(api_token=self.token, upstream_base_url="http://example.com:9000")

    def test_upstream_timeout_must_be_finite(self) -> None:
        for raw in ("nan", "NaN", "inf", "-inf", "Infinity"):
            with (
                self.subTest(raw=raw),
                mock.patch.dict(os.environ, {"UPSTREAM_TIMEOUT_SECONDS": raw, "UPSTREAM_BASE_URL": "http://127.0.0.1:9000"}),
                self.assertRaises(ConfigError),
            ):
                GatewayConfig.from_env()
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ConfigError):
                GatewayConfig(api_token=self.token, upstream_timeout_seconds=value)

    def test_body_admission_responds_before_reading_when_pilot_capacity_is_full(self) -> None:
        base_url = self.start_gateway()
        state = self.gateway.gateway_state
        headers = {"Authorization": f"Bearer {self.token}"}
        with ExitStack() as slots:
            for _ in range(state.config.max_in_flight_per_system):
                self.assertIsNone(slots.enter_context(state.upstream_capacity.slot(None)))
            status, response_headers, payload = call(f"{base_url}/api/demo", method="POST", headers=headers, body=b"{}")
            self.assertEqual((status, payload["error"]), (503, "upstream capacity reached"))
            self.assertEqual(response_headers.get("Connection"), "close")
            self.assertEqual(response_headers.get("Retry-After"), "1")
            self.assertEqual(self.upstream.records, [])
            self.assertEqual(call(f"{base_url}/healthz")[0], 200)
        self.assertEqual(call(f"{base_url}/api/demo", method="POST", headers=headers, body=b"{}")[0], 200)
        self.assertEqual(self.upstream.records[-1]["body"], b"{}")

    def test_request_body_timeout_releases_admission_and_never_forwards(self) -> None:
        base_url = self.start_gateway()
        state = self.gateway.gateway_state
        headers = {"Authorization": f"Bearer {self.token}"}
        completed = threading.Event()
        state.telemetry_sink = lambda _event: completed.set()
        with ExitStack() as slots:
            for _ in range(state.config.max_in_flight_per_system - 1):
                self.assertIsNone(slots.enter_context(state.upstream_capacity.slot(None)))
            with mock.patch.object(GatewayRequestHandler, "_receive_body", side_effect=TimeoutError):
                status, response_headers, payload = call(f"{base_url}/api/demo", method="POST", headers=headers, body=b"{}")
            self.assertEqual((status, payload["error"]), (408, "request body timeout"))
            self.assertEqual(response_headers.get("Connection"), "close")
            self.assertEqual(self.upstream.records, [])
            self.assertTrue(completed.wait(timeout=1))
            self.assertEqual(call(f"{base_url}/api/demo", method="POST", headers=headers, body=b"{}")[0], 200)
            self.assertEqual(self.upstream.records[-1]["body"], b"{}")

    def test_request_body_deadline_covers_all_reads_and_restores_socket_timeout(self) -> None:
        handler = GatewayRequestHandler.__new__(GatewayRequestHandler)
        config = GatewayConfig(request_body_timeout_seconds=1)
        handler.server = SimpleNamespace(gateway_state=SimpleNamespace(config=config))
        handler.connection = mock.Mock()
        handler.connection.gettimeout.return_value = 7.0
        handler.rfile = mock.Mock()
        handler.rfile.read1.side_effect = [b"a", b"b"]

        with mock.patch("book_api_gateway.server.time") as clock:
            clock.monotonic.side_effect = [10.0, 10.0, 10.75, 11.0]
            with self.assertRaises(TimeoutError):
                handler._receive_body(3)
        self.assertEqual(handler.rfile.read1.call_args_list, [mock.call(3), mock.call(2)])
        self.assertEqual(handler.connection.settimeout.call_args_list, [mock.call(1.0), mock.call(0.25), mock.call(7.0)])

    def test_request_body_deadline_applies_to_socket_reads(self) -> None:
        handler = GatewayRequestHandler.__new__(GatewayRequestHandler)
        config = GatewayConfig(request_body_timeout_seconds=0.02)
        handler.server = SimpleNamespace(gateway_state=SimpleNamespace(config=config))
        reader, writer = socket.socketpair()
        with reader, writer, reader.makefile("rb") as stream:
            reader.settimeout(1)
            handler.connection = reader
            handler.rfile = stream
            with self.assertRaises(TimeoutError):
                handler._receive_body(1)
            self.assertEqual(reader.gettimeout(), 1)

    def test_request_body_timeout_configuration_must_be_positive_and_finite(self) -> None:
        with mock.patch.dict(os.environ, {"GATEWAY_REQUEST_BODY_TIMEOUT_SECONDS": "2.5"}, clear=True):
            self.assertEqual(GatewayConfig.from_env().request_body_timeout_seconds, 2.5)
        for raw in ("0", "-1", "inf", "nan", "unknown"):
            with (
                self.subTest(raw=raw),
                mock.patch.dict(os.environ, {"GATEWAY_REQUEST_BODY_TIMEOUT_SECONDS": raw}, clear=True),
                self.assertRaises(ConfigError),
            ):
                GatewayConfig.from_env()

    def test_upstream_capacity_configuration(self) -> None:
        with mock.patch.dict(os.environ, {"GATEWAY_MAX_IN_FLIGHT": "2"}, clear=True):
            config = GatewayConfig.from_env()
            self.assertEqual((config.max_in_flight, config.max_in_flight_per_system), (2, 2))
        for overrides in (
            {"GATEWAY_MAX_IN_FLIGHT": "0"},
            {"GATEWAY_MAX_IN_FLIGHT_PER_SYSTEM": "0"},
            {"GATEWAY_MAX_IN_FLIGHT": "2", "GATEWAY_MAX_IN_FLIGHT_PER_SYSTEM": "3"},
        ):
            with (
                self.subTest(overrides=overrides),
                mock.patch.dict(os.environ, overrides, clear=True),
                self.assertRaises(ConfigError),
            ):
                GatewayConfig.from_env()


class RecordingUpstreamIsolationTests(unittest.TestCase):
    def test_timed_out_request_cannot_record_into_next_fixture(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        original_respond = RecordingUpstreamHandler._respond

        def blocked_respond(handler) -> None:
            entered.set()
            try:
                if not release.wait(timeout=2.0):
                    raise RuntimeError("test did not release the upstream handler")
                original_respond(handler)
            finally:
                finished.set()

        previous = GatewayTests()
        previous.setUp()
        self.addCleanup(previous.tearDown)
        next_fixture = GatewayTests()
        try:
            with mock.patch.object(RecordingUpstreamHandler, "_respond", blocked_respond):
                base_url = previous.start_gateway(timeout=0.05)
                status, _headers, _payload = call(
                    f"{base_url}/api/demo/slow",
                    headers={"Authorization": f"Bearer {previous.token}"},
                )
                self.assertTrue(entered.wait(timeout=2.0))
                self.assertEqual(status, 504)
                # Advance to another fixture while the old upstream request is
                # still alive, then let its record append happen deterministically.
                next_fixture.setUp()
                self.addCleanup(next_fixture.tearDown)
                release.set()
                self.assertTrue(finished.wait(timeout=2.0))
                next_fixture.test_readyz_reports_ready_when_upstream_reachable()
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()


class UpstreamProbeTests(unittest.TestCase):
    def test_closed_port_is_unreachable(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.assertFalse(upstream_tcp_probe(f"http://127.0.0.1:{port}", 0.2))

    def test_listening_port_is_reachable(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            self.assertTrue(upstream_tcp_probe(f"http://127.0.0.1:{sock.getsockname()[1]}", 0.2))


class LimiterBoundTests(unittest.TestCase):
    def test_expired_windows_are_evicted(self) -> None:
        now = [0.0]
        limiter = FixedWindowRateLimiter(1, window_seconds=10, clock=lambda: now[0], max_keys=3)
        for key in ("a", "b", "c"):
            limiter.allow(key)
        now[0] = 11.0
        limiter.allow("d")
        self.assertEqual(len(limiter), 1)

    def test_active_windows_are_capped_oldest_first(self) -> None:
        now = [0.0]
        limiter = FixedWindowRateLimiter(1, window_seconds=60, clock=lambda: now[0], max_keys=2)
        for key in ("a", "b", "c"):
            now[0] += 1
            self.assertTrue(limiter.allow(key)[0])
        self.assertEqual(len(limiter), 2)
        # "a" was evicted, so its count restarts; "c" is still limited.
        self.assertTrue(limiter.allow("a")[0])
        self.assertFalse(limiter.allow("c")[0])

    def test_is_blocked_peeks_without_counting(self) -> None:
        now = [0.0]
        limiter = FixedWindowRateLimiter(2, window_seconds=60, clock=lambda: now[0])
        self.assertEqual(limiter.is_blocked("ip"), 0)
        limiter.allow("ip")
        self.assertEqual(limiter.is_blocked("ip"), 0, "one of two allowed")
        limiter.allow("ip")
        # is_blocked never adds to the count, so asking twice changes nothing.
        self.assertGreaterEqual(limiter.is_blocked("ip"), 1)
        self.assertGreaterEqual(limiter.is_blocked("ip"), 1)
        now[0] = 61.0
        self.assertEqual(limiter.is_blocked("ip"), 0)

    def test_rejects_non_positive_bound(self) -> None:
        with self.assertRaises(ValueError):
            FixedWindowRateLimiter(1, max_keys=0)

