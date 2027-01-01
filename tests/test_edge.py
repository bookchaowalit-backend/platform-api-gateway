"""SPEC-001 AC1–AC6: /v1/<system>/… through a real gateway process to a recording upstream."""

from __future__ import annotations

import gzip
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from jwt_fixtures import TestKey, claims

from book_api_gateway.config import GatewayConfig
from book_api_gateway.edge import EdgeSettings
from book_api_gateway.jwt_verify import IssuerKeys, TokenVerifier
from book_api_gateway.routes import Route
from book_api_gateway.server import create_server

ISS = "https://issuer.test"
SECRET = "edge-secret-for-tests"
MIB = 1024 * 1024
DOCS_LIMIT = 3 * MIB  # a route with its own body limit above the 1 MiB default


class Upstream(BaseHTTPRequestHandler):
    def _respond(self):
        if self.path.startswith("/not-modified"):
            self.send_response(304)
            self.send_header("ETag", '"v1"')
            self.send_header("Content-Length", "1234")  # the representation's length, no body
            self.end_headers()
            return
        if self.path.startswith("/garbage"):
            self.wfile.write(b"NOT-HTTP\r\n\r\n")  # a broken status line
            self.close_connection = True
            return
        if self.path.startswith("/reset"):
            import socket
            import struct

            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x" * 10)
            self.wfile.flush()
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.connection.close()  # RST mid-body
            self.close_connection = True
            return
        if self.path.startswith("/short"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b'{"partial":')  # then the connection closes
            self.close_connection = True
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        if self.path.startswith("/big?n="):
            payload = b"x" * int(self.path.split("=", 1)[1])
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.server.records.append({"method": self.command, "path": self.path, "body": body,
                                    "headers": {k.lower(): v for k, v in self.headers.items()}})
        if hold := self.server.holds.get(self.path):
            entered, release = hold
            entered.set()
            release.wait(timeout=2)
        if self.path.startswith("/list") and self.headers.get("Accept-Encoding") == "gzip":
            payload = gzip.compress(b'{"items":[]}')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        status = 404 if self.path.startswith("/missing") else 201 if self.command == "POST" else 200
        payload = json.dumps({"path": self.path, "status": status}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("ETag", '"v1"')
        self.send_header("Set-Cookie", "upstream=1")
        if self.path.startswith("/moved"):
            self.send_header("Location", "/items/2")
        elif self.path.startswith("/rel/"):
            self.send_header("Location", "next")  # relative to /rel/
        elif self.path.startswith("/port"):
            host = f"127.0.0.1:{self.server.server_port}".upper()
            self.send_header("Location", f"HTTP://{host}/items/3?x=1")
        elif self.path.startswith("/away"):
            self.send_header("Location", "https://elsewhere.example/x")
        elif self.path.startswith("/broken"):
            self.send_header("Location", "http://[::1/x")  # invalid IPv6 literal
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_HEAD(self):
        self.server.records.append({"method": "HEAD", "path": self.path, "body": b"", "headers": {}})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "1234")
        self.end_headers()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _respond

    def log_message(self, *_a):
        return


class Edge(unittest.TestCase):
    MASTER: bytes | None = None  # SignedEdge in test_assertion.py runs every test here with SPEC-002 on
    @classmethod
    def setUpClass(cls):
        cls.key = TestKey("k1")
        cls.other = TestKey("k1")
        cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        cls.upstream.records = []
        cls.upstream.holds = {}
        threading.Thread(target=cls.upstream.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.upstream.shutdown()
        cls.upstream.server_close()

    def setUp(self):
        self.upstream.records.clear()
        self.upstream.holds.clear()
        self.events = []
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        keys = IssuerKeys(ISS + "/jwks", fetch=lambda _u: {"keys": [self.key.jwk()]})
        edge = EdgeSettings(
            routes={"habits": Route("habits", base, "127.0.0.1"),
                    "docs": Route("docs", base, "127.0.0.1", max_body_bytes=DOCS_LIMIT),
                    "tasks": Route("tasks", base, "127.0.0.1")},
            verifier=TokenVerifier({ISS: keys}),
            edge_secret=SECRET,
            subject_limit_per_minute=5,
            failure_limit_per_minute=3,
            upstream_timeout_seconds=2.0,
            assertion_master=self.MASTER,
        )
        with mock.patch.dict(os.environ, {"GATEWAY_MAX_IN_FLIGHT": "2", "GATEWAY_MAX_IN_FLIGHT_PER_SYSTEM": "1"},
                             clear=True):
            self.gateway = create_server(GatewayConfig.from_env(), telemetry_sink=self.events.append, edge=edge)
        threading.Thread(target=self.gateway.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.gateway.server_port}"

    def tearDown(self):
        self.gateway.shutdown()
        self.gateway.server_close()

    def call(self, path, *, token=None, method="GET", body=None, edge=True, headers=None):
        h = dict(headers or {})
        if edge:
            h["X-Gateway-Edge"] = SECRET
        if token:
            h["Authorization"] = f"Bearer {token}"
        req = Request(self.base + path, method=method, data=body, headers=h)
        try:
            with urlopen(req, timeout=3) as r:
                return r.status, r.headers, r.read()
        except HTTPError as e:
            try:
                return e.code, e.headers, e.read()
            finally:
                e.close()

    def good(self, **kw):
        return self.key.sign(claims(issuer=ISS, **kw))

    def test_upstream_capacity_isolated_by_system_and_bounded_per_process(self):
        habits_entered, docs_entered, release = (threading.Event() for _ in range(3))
        self.upstream.holds.update({"/habits-job": (habits_entered, release), "/docs-job": (docs_entered, release)})
        token = self.good()

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.call, "/v1/habits/habits-job", token=token)
            try:
                self.assertTrue(habits_entered.wait(timeout=1))
                status, headers, body = self.call("/v1/habits/openapi.json")
                self.assertEqual(status, 503)
                self.assertEqual(headers["Retry-After"], "1")
                self.assertEqual(json.loads(body)["error"], "upstream capacity reached")
                status, headers, _ = self.call("/v1/habits/save", token=token, method="POST", body=b"{}")
                self.assertEqual(status, 503)
                self.assertEqual(headers.get("Connection"), "close")
                self.assertEqual(self.call("/v1/docs/item", token=token)[0], 200)

                second = workers.submit(self.call, "/v1/docs/docs-job", token=token)
                self.assertTrue(docs_entered.wait(timeout=1))
                self.assertEqual(self.call("/v1/tasks/list", token=token)[0], 503)
                self.assertEqual(self.call("/healthz", edge=False)[0], 200)
                self.assertEqual(self.call("/readyz", edge=False)[0], 200)
                self.assertCountEqual([row["path"] for row in self.upstream.records], ["/habits-job", "/item", "/docs-job"])
            finally:
                release.set()
            self.assertEqual(first.result(timeout=2)[0], 200)
            self.assertEqual(second.result(timeout=2)[0], 200)

        self.assertEqual(self.call("/v1/habits/openapi.json")[0], 200)
        deadline = time.monotonic() + 1
        while sum("overload_scope" in event for event in self.events) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertCountEqual([event["overload_scope"] for event in self.events if "overload_scope" in event],
                              ["system", "system", "global"])

    def test_ac1_valid_token_reaches_upstream_unchanged(self):
        token = self.good()
        status, headers, body = self.call("/v1/habits/items?day=2026-11-03", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["path"], "/items?day=2026-11-03")
        [rec] = self.upstream.records
        self.assertEqual(rec["headers"]["authorization"], f"Bearer {token}")
        self.assertEqual(rec["headers"]["x-request-id"], headers["X-Request-ID"])
        self.assertNotIn("x-gateway-edge", rec["headers"])
        self.assertEqual(headers["ETag"], '"v1"')
        self.assertIsNone(headers.get("Set-Cookie"))

    def test_a_compressed_answer_is_passed_on_only_to_a_caller_that_takes_it(self):
        for accept in ("gzip", "br, GZIP;q=0.5", "*;q=1, identity;q=0"):
            _, headers, body = self.call("/v1/tasks/list", token=self.good(), headers={"Accept-Encoding": accept})
            self.assertEqual((headers["Content-Encoding"], headers["Vary"]), ("gzip", "Accept-Encoding"))
            self.assertEqual(int(headers["Content-Length"]), len(body))
            self.assertEqual(json.loads(gzip.decompress(body)), {"items": []})
        for accept in ("identity", "gzip;q=0, *"):
            _, headers, body = self.call("/v1/tasks/list", token=self.good(), headers={"Accept-Encoding": accept})
            self.assertIsNone(headers.get("Content-Encoding"))
            self.assertEqual(json.loads(body)["path"], "/list")

    def test_ac1_upstream_errors_and_bodies_pass_through(self):
        status, _, body = self.call("/v1/habits/missing", token=self.good())
        self.assertEqual((status, json.loads(body)["status"]), (404, 404))
        status, _, _ = self.call("/v1/habits/items", token=self.good(), method="POST", body=b'{"a":1}',
                                 headers={"Content-Type": "application/json", "Idempotency-Key": "k-1",
                                          "X-Empire-Channel": "cli", "X-Correlation-Id": "c-1", "Cookie": "s=1",
                                          "X-Workspace-Authorization": "Bearer caller-jwt"})
        self.assertEqual(status, 201)
        rec = self.upstream.records[-1]
        self.assertEqual((rec["body"], rec["headers"]["idempotency-key"]), (b'{"a":1}', "k-1"))
        self.assertEqual((rec["headers"]["x-empire-channel"], rec["headers"]["x-correlation-id"]), ("cli", "c-1"))
        self.assertEqual(rec["headers"]["x-workspace-authorization"], "Bearer caller-jwt")
        self.assertNotIn("cookie", rec["headers"])

    def test_location_is_rewritten_to_the_gateway_path(self):
        _, headers, _ = self.call("/v1/habits/moved", token=self.good())
        self.assertEqual(headers["Location"], "/v1/habits/items/2")
        _, headers, _ = self.call("/v1/habits/rel/item", token=self.good())
        self.assertEqual(headers["Location"], "/v1/habits/rel/next")
        _, headers, _ = self.call("/v1/habits/port", token=self.good())
        self.assertEqual(headers["Location"], "/v1/habits/items/3?x=1")
        _, headers, _ = self.call("/v1/habits/away", token=self.good())
        self.assertIsNone(headers.get("Location"))
        status, headers, _ = self.call("/v1/habits/broken", token=self.good())
        self.assertEqual(status, 200)  # the response still comes back, without the bad Location
        self.assertIsNone(headers.get("Location"))

    def test_largest_accepted_token_is_forwarded(self):
        # Size the token so "Bearer " + token is over 8192 while the token itself is accepted.
        pad = 5600
        token = self.good(pad="p" * pad)
        while len(token) <= 8192 - 7 or len(token) > 8192:
            pad += 1 if len(token) <= 8192 - 7 else -1
            token = self.good(pad="p" * pad)
        self.assertGreater(len("Bearer " + token), 8192)
        status, _, _ = self.call("/v1/habits/items", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream.records[-1]["headers"]["authorization"], f"Bearer {token}")

    def test_route_body_limit_raises_the_default_for_that_route_only(self):
        big = b"y" * (2 * MIB)
        self.assertRefusedUnforwarded("/v1/habits/items", big)
        status, _, _ = self.call("/v1/docs/items", token=self.good(), method="POST", body=big)
        self.assertEqual(status, 201)
        self.assertEqual(self.upstream.records[-1]["body"], big)
        self.assertRefusedUnforwarded("/v1/docs/items", b"z" * (DOCS_LIMIT + 1))

    def assertRefusedUnforwarded(self, path, body):
        """413, or the connection cut while the client still sends: the gateway answers before reading."""
        before = len(self.upstream.records)
        try:
            status, _, _ = self.call(path, token=self.good(), method="POST", body=body)
        except (URLError, ConnectionError):
            status = 413
        self.assertEqual(status, 413)
        self.assertEqual(len(self.upstream.records), before)

    def test_route_body_limit_also_caps_the_response(self):
        status, _, _ = self.call(f"/v1/habits/big?n={2 * MIB}", token=self.good())
        self.assertEqual(status, 502)
        status, _, body = self.call(f"/v1/docs/big?n={2 * MIB}", token=self.good())
        self.assertEqual((status, len(body)), (200, 2 * MIB))
        status, _, _ = self.call(f"/v1/docs/big?n={DOCS_LIMIT + 1}", token=self.good())
        self.assertEqual(status, 502)

    def test_not_modified_passes_through(self):
        status, headers, body = self.call("/v1/habits/not-modified", token=self.good(),
                                          headers={"If-None-Match": '"v1"'})
        self.assertEqual((status, headers["ETag"], body), (304, '"v1"', b""))

    def test_protocol_and_reset_errors_are_502_not_500_or_504(self):
        for path in ("/v1/habits/garbage", "/v1/habits/reset"):
            with self.subTest(path):
                self.assertEqual(self.call(path, token=self.good())[0], 502)

    def test_truncated_upstream_answer_is_502(self):
        status, _, body = self.call("/v1/habits/short", token=self.good())
        self.assertEqual((status, json.loads(body)["error"]), (502, "upstream response incomplete"))

    def test_head_keeps_the_upstream_length(self):
        status, headers, body = self.call("/v1/habits/items", token=self.good(), method="HEAD")
        self.assertEqual((status, headers["Content-Length"], body), (200, "1234", b""))

    def test_ac2_bad_tokens_never_reach_upstream(self):
        bad = (None, "junk", self.other.sign(claims(issuer=ISS)), self.key.sign(claims(issuer="https://evil")),
               self.good(exp=1))
        for i, token in enumerate(bad):  # one client IP each, so the failure lock stays out of the way
            with self.subTest(case=i):
                status, headers, _ = self.call("/v1/habits/items", token=token,
                                               headers={"CF-Connecting-IP": f"198.51.100.{i}"})
                self.assertEqual(status, 401)
                self.assertEqual(headers["WWW-Authenticate"], "Bearer")
        self.assertEqual(self.upstream.records, [])

    def test_openapi_is_the_only_tokenless_path(self):
        status, _, _ = self.call("/v1/habits/openapi.json", headers={"Authorization": "Bearer junk"})
        self.assertEqual(status, 200)
        rec = self.upstream.records[-1]
        self.assertEqual(rec["path"], "/openapi.json")
        self.assertNotIn("authorization", rec["headers"])  # never forwarded on the public path
        self.assertEqual(self.call("/v1/habits/openapi.json", method="POST", body=b"{}")[0], 401)
        self.assertEqual(self.call("/v1/habits/x/openapi.json")[0], 401)
        self.assertEqual(self.call("/v1/habits/openapi.json", edge=False)[0], 403)

    def test_ac3_direct_access_is_refused(self):
        status, _, body = self.call("/v1/habits/items", token=self.good(), edge=False)
        self.assertEqual((status, json.loads(body)["error"]), (403, "direct access not allowed"))
        status, _, _ = self.call("/v1/habits/items", token=self.good(), headers={"X-Gateway-Edge": "wrong"},
                                 edge=False)
        self.assertEqual(status, 403)
        self.assertEqual(self.call("/healthz", edge=False)[0], 200)

    def test_edge_readiness_uses_only_the_route_table(self):
        state = self.gateway.gateway_state
        state.upstream_probe = lambda: self.fail("edge readiness must not probe the pilot")
        assert state.edge is not None
        for ready in (True, False):
            with self.subTest(ready=ready):
                if not ready:
                    state.edge.routes.clear()
                status, headers, body = self.call("/readyz", edge=False)
                payload = json.loads(body)
                self.assertEqual(status, 200 if ready else 503)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(payload["readiness_check"], "route_table")
                self.assertIs(payload["route_table_ready"], ready)
                self.assertIs(payload["upstream_reachable"], ready)
        self.assertEqual(self.call("/healthz", edge=False)[0], 200)
        self.assertEqual(self.upstream.records, [])

    def test_ac4_unknown_system_and_unsafe_paths(self):
        self.assertEqual(self.call("/v1/nope/x", token=self.good())[0], 404)
        for path in ("/v1/habits/../admin", "/v1/habits/%2e%2e/admin", "/v1/habits/a%2fb", "/v1/habits/a%00"):
            with self.subTest(path):
                self.assertEqual(self.call(path, token=self.good())[0], 400)
        self.assertEqual(self.upstream.records, [])

    def test_ac5_failed_tokens_lock_the_ip(self):
        for _ in range(3):
            self.assertEqual(self.call("/v1/habits/x", token="junk")[0], 401)
        self.assertEqual(self.call("/v1/habits/x", token=self.good())[0], 429)

    def test_ac5_subject_limit(self):
        token = self.good()
        codes = [self.call("/v1/habits/x", token=token)[0] for _ in range(6)]
        self.assertEqual(codes, [200] * 5 + [429])

    def test_ac5_client_ip_comes_from_cloudflare_only_with_the_edge_secret(self):
        for i in range(3):
            self.call("/v1/habits/x", token="junk", headers={"CF-Connecting-IP": f"203.0.113.{i}"})
        # three different client IPs: none of them is locked yet
        self.assertEqual(self.call("/v1/habits/x", token=self.good(),
                                   headers={"CF-Connecting-IP": "203.0.113.9"})[0], 200)

    def test_ac6_security_headers_everywhere(self):
        for path, token in (("/v1/habits/x", self.good()), ("/v1/habits/x", None), ("/v1/nope", self.good()),
                            ("/healthz", None)):
            with self.subTest(path):
                _, headers, _ = self.call(path, token=token)
                self.assertEqual(headers["Strict-Transport-Security"], "max-age=31536000")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertTrue(headers["X-Request-ID"])

    def test_spec002_assertion_only_with_a_master_key(self):
        # AC5 here (MASTER None); SignedEdge runs the same test with signing on.
        self.call("/v1/habits/items", token=self.good())
        sent = self.upstream.records[-1]["headers"].get("x-gateway-assertion")
        self.assertEqual(sent is not None, self.MASTER is not None)

    def test_telemetry_never_carries_token_or_path_tail(self):
        token = self.good()
        self.events.clear()
        self.call("/v1/habits/secret-path?q=private", token=token)
        # Telemetry is emitted after the response is flushed; wait instead of racing the handler.
        deadline = time.monotonic() + 2.0
        while not self.events and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.events)
        event = self.events[-1]
        self.assertEqual((event["route"], event["system"], event["status"]), ("v1", "habits", 200))
        text = json.dumps(event)
        for leaked in (token, "secret-path", "private", "user-1"):
            self.assertNotIn(leaked, text)


if __name__ == "__main__":
    unittest.main()
