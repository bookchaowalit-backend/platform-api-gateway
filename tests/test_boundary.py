"""BOO-475: internal/external boundary evidence for /v1/<system>/, end to end through a real gateway.

Synthetic fixtures only (throwaway RSA keys made at run time, a local recording upstream). Each test
states one boundary property the BOO-475 review relies on:

- unauthenticated or wrongly issued requests fail closed with the safe error shape, before any upstream;
- audience and tenant are NOT decided here (ADR-0003): the token passes through and the upstream decides;
- the rate limit is per issuer+subject, so one caller cannot exhaust another's budget;
- X-Request-ID is validated, echoed and propagated; an unsafe value is replaced, never forwarded;
- an upstream that times out or is unreachable is contained to its own route;
- a signing key the issuer withdraws stops working once the JWKS is refreshed (at most KEYS_TTL_SECONDS).
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from jwt_fixtures import TestKey, claims
from test_edge import SECRET, Upstream

from book_api_gateway.config import GatewayConfig
from book_api_gateway.edge import EdgeSettings
from book_api_gateway.jwt_verify import KEYS_TTL_SECONDS, IssuerKeys, TokenVerifier
from book_api_gateway.routes import Route
from book_api_gateway.server import create_server

ISS = "https://issuer.test"
GENERATED_ID = re.compile(r"[0-9a-f]{32}")
SYNTHETIC = "synthetic-" + "value"  # never a real credential; built so no literal looks like one


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):  # the timed-out client hung up: expected, not noise
        pass


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Boundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = TestKey("k1")
        cls.rotated = TestKey("k2")
        cls.upstream = QuietServer(("127.0.0.1", 0), Upstream)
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
        self.published = [self.key, self.rotated]  # the issuer's JWKS; a test withdraws a key from it
        self.keys = IssuerKeys(ISS + "/jwks", fetch=lambda _u: {"keys": [k.jwk() for k in self.published]})
        base = f"http://127.0.0.1:{self.upstream.server_port}"
        edge = EdgeSettings(
            routes={"habits": Route("habits", base, "127.0.0.1"),
                    "tasks": Route("tasks", base, "127.0.0.1"),
                    "down": Route("down", f"http://127.0.0.1:{_closed_port()}", "127.0.0.1")},
            verifier=TokenVerifier({ISS: self.keys}),
            edge_secret=SECRET,
            subject_limit_per_minute=3,
            failure_limit_per_minute=50,  # keep the per-IP lock out of the way of the 401 cases
            upstream_timeout_seconds=0.4,
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            self.gateway = create_server(GatewayConfig.from_env(), telemetry_sink=lambda _e: None, edge=edge)
        threading.Thread(target=self.gateway.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.gateway.server_port}"

    def tearDown(self):
        for _, release in self.upstream.holds.values():
            release.set()
        self.gateway.shutdown()
        self.gateway.server_close()

    def call(self, path, *, token=None, headers=None, method="GET"):
        h = {"X-Gateway-Edge": SECRET, **(headers or {})}
        if token:
            h["Authorization"] = f"Bearer {token}"
        try:
            with urlopen(Request(self.base + path, method=method, headers=h), timeout=5) as r:
                return r.status, r.headers, r.read()
        except HTTPError as e:
            try:
                return e.code, e.headers, e.read()
            finally:
                e.close()

    def token(self, key=None, **kw):
        return (key or self.key).sign(claims(issuer=ISS, **kw))

    def assert_safe_error(self, status, headers, body, code, message):
        """The one error shape the gateway emits: {"error", "request_id"}, the id equal to the header."""
        self.assertEqual(status, code)
        self.assertEqual(json.loads(body), {"error": message, "request_id": headers["X-Request-ID"]})
        self.assertEqual(headers["Cache-Control"], "no-store")

    # --- authentication fails closed -------------------------------------------------------------

    def test_unauthenticated_requests_fail_closed_before_the_upstream(self):
        basic = base64.b64encode(f"{SYNTHETIC}:{SYNTHETIC}".encode()).decode()
        cases = {
            "no credentials": {},
            "basic scheme": {"Authorization": "Basic " + basic},
            "empty bearer": {"Authorization": "Bearer "},
            "a customer API key header is not a credential here": {"X-API-Key": SYNTHETIC},
            "opaque bearer": {"Authorization": "Bearer " + SYNTHETIC},
        }
        for name, headers in cases.items():
            with self.subTest(name):
                status, h, body = self.call("/v1/habits/items", headers=headers)
                self.assert_safe_error(status, h, body, 401, "authentication required")
                self.assertEqual(h["WWW-Authenticate"], "Bearer")
        self.assertEqual(self.upstream.records, [])

    def test_wrong_issuer_key_or_claims_fail_closed(self):
        now = int(time.time())
        stranger = TestKey("k1")  # same kid as the trusted key, different key: a forgery
        cases = {
            "untrusted issuer": self.key.sign(claims(issuer="https://other-issuer.test")),
            "forged signature": stranger.sign(claims(issuer=ISS)),
            "expired": self.token(exp=now - 120),
            "not yet valid": self.token(nbf=now + 600),
            "no audience": self.token(aud=None),
            "no subject": self.token(sub=None),
            "alg none": self.key.sign(claims(issuer=ISS), header={"alg": "none"}),
        }
        for name, token in cases.items():
            with self.subTest(name):
                status, h, body = self.call("/v1/habits/items", token=token)
                self.assert_safe_error(status, h, body, 401, "authentication required")
        self.assertEqual(self.upstream.records, [])

    def test_audience_and_tenant_are_left_to_the_upstream(self):
        """ADR-0003: the edge checks signature, iss, exp, sub and that aud is present, then forwards the token.

        A token minted for another audience or another workspace still reaches the upstream unchanged;
        the upstream (cell or platform PDP) must refuse it. This pins the boundary so a change is deliberate.
        """
        token = self.token(aud="some-other-api", workspace="tenant-b")
        self.assertEqual(self.call("/v1/habits/items", token=token)[0], 200)
        [rec] = self.upstream.records
        self.assertEqual(rec["headers"]["authorization"], f"Bearer {token}")

    # --- rate limit -------------------------------------------------------------------------------

    def test_rate_limit_is_per_subject_and_does_not_spill_over(self):
        alice, bob = self.token(sub="alice"), self.token(sub="bob")
        codes = [self.call("/v1/habits/x", token=alice)[0] for _ in range(3)]
        self.assertEqual(codes, [200, 200, 200])
        status, h, body = self.call("/v1/habits/x", token=alice)
        self.assert_safe_error(status, h, body, 429, "rate limit exceeded")
        self.assertTrue(1 <= int(h["Retry-After"]) <= 60)
        self.assertEqual(self.call("/v1/tasks/x", token=alice)[0], 429)  # one budget per caller, across routes
        self.assertEqual(self.call("/v1/habits/x", token=bob)[0], 200)  # another caller is unaffected
        # A fresh token for the same subject shares the budget: the key is issuer+sub, not the token.
        self.assertEqual(self.call("/v1/habits/x", token=self.token(sub="alice"))[0], 429)

    # --- correlation id ---------------------------------------------------------------------------

    def test_request_id_is_validated_echoed_and_propagated(self):
        good = "boo475-ok:1.a_b"
        status, h, _ = self.call("/v1/habits/items", token=self.token(sub="rid"), headers={"X-Request-ID": good})
        self.assertEqual((status, h["X-Request-ID"]), (200, good))
        self.assertEqual(self.upstream.records[-1]["headers"]["x-request-id"], good)

        for i, bad in enumerate(("has space", "<script>", "-leading-dash", "x" * 129)):
            with self.subTest(bad=bad):
                status, h, _ = self.call("/v1/habits/items", token=self.token(sub=f"rid-{i}"),
                                         headers={"X-Request-ID": bad})
                self.assertEqual(status, 200)
                self.assertRegex(h["X-Request-ID"], GENERATED_ID)
                self.assertEqual(self.upstream.records[-1]["headers"]["x-request-id"], h["X-Request-ID"])

        status, h, body = self.call("/v1/habits/items", headers={"X-Request-ID": "boo475-denied"})
        self.assertEqual((status, h["X-Request-ID"], json.loads(body)["request_id"]),
                         (401, "boo475-denied", "boo475-denied"))

    # --- failure containment ----------------------------------------------------------------------

    def test_upstream_timeout_is_contained_to_its_route(self):
        entered, release = threading.Event(), threading.Event()
        self.upstream.holds["/slow"] = (entered, release)
        try:
            status, h, body = self.call("/v1/habits/slow", token=self.token(sub="a"))
            self.assert_safe_error(status, h, body, 504, "upstream timeout")
            self.assertNotIn(b"127.0.0.1", body)
            # the slow upstream still holds its connection; another route answers normally
            self.assertEqual(self.call("/v1/tasks/items", token=self.token(sub="b"))[0], 200)
            self.assertEqual(self.call("/healthz")[0], 200)
        finally:
            release.set()

    def test_unreachable_upstream_is_contained_to_its_route(self):
        status, h, body = self.call("/v1/down/items", token=self.token(sub="a"))
        self.assert_safe_error(status, h, body, 502, "upstream unavailable")
        self.assertNotIn(b"127.0.0.1", body)
        self.assertEqual(self.call("/v1/habits/items", token=self.token(sub="b"))[0], 200)

    def test_upstream_error_status_passes_through_unchanged(self):
        status, _, body = self.call("/v1/habits/missing", token=self.token())
        self.assertEqual((status, json.loads(body)["status"]), (404, 404))

    # --- revocation -------------------------------------------------------------------------------

    def test_withdrawn_signing_key_is_rejected_after_the_jwks_refresh(self):
        token = self.token(key=self.rotated, sub="rotating")
        self.assertEqual(self.call("/v1/habits/items", token=token)[0], 200)
        self.published.remove(self.rotated)
        # Within the cache window the old key is still trusted: revocation latency is bounded by the TTL.
        self.assertEqual(self.call("/v1/habits/items", token=token)[0], 200)
        self.keys._loaded_at -= KEYS_TTL_SECONDS + 1  # simulate the TTL passing
        self.keys._attempted_at -= KEYS_TTL_SECONDS + 1
        status, h, body = self.call("/v1/habits/items", token=token)
        self.assert_safe_error(status, h, body, 401, "authentication required")
        self.assertEqual(self.call("/v1/habits/items", token=self.token(sub="still-ok"))[0], 200)


if __name__ == "__main__":
    unittest.main()
