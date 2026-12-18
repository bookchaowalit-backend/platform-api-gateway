"""ADR-0007: optional stdlib Sentry reporter. Fake opener only; no network."""

from __future__ import annotations

import base64
import json
import threading
import time
import unittest
from unittest import mock

import test_edge

from book_api_gateway import sentry
from book_api_gateway import server as gateway_server

PUBLIC_KEY = "ab" * 16
DSN = f"https://{PUBLIC_KEY}@sentry.test.invalid/42"


class FakeResponse:
    def __init__(self, status: int = 200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, *_args):
        return b'{"id":"x"}'

    def getcode(self):
        return self.status


class FakeOpener:
    """Records every request instead of sending it."""

    def __init__(self, status: int = 200, error: Exception | None = None):
        self.status = status
        self.error = error
        self.requests = []
        self.sent = threading.Event()

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        self.sent.set()
        if self.error is not None:
            raise self.error
        return FakeResponse(self.status)

    def envelopes(self):
        out = []
        for request, _timeout in self.requests:
            header, item, payload = request.data.split(b"\n")[:3]
            out.append((json.loads(header), json.loads(item), json.loads(payload)))
        return out


def reporter(opener, **kw):
    lines = kw.pop("lines", [])
    return sentry.from_env("platform-api-gateway", {"SENTRY_DSN": DSN, **kw.pop("env", {})}, opener=opener,
                           log=lines.append, **kw)


class DsnParsing(unittest.TestCase):
    def test_envelope_url_from_dsn(self):
        dsn = sentry.parse_dsn(DSN)
        self.assertEqual(dsn.envelope_url, "https://sentry.test.invalid/api/42/envelope/")
        self.assertEqual(dsn.public_key, PUBLIC_KEY)

    def test_port_and_path_prefix_are_kept(self):
        dsn = sentry.parse_dsn(f"https://{PUBLIC_KEY}@sentry.test.invalid:8443/prefix/7")
        self.assertEqual(dsn.envelope_url, "https://sentry.test.invalid:8443/prefix/api/7/envelope/")

    def test_bad_dsns_are_rejected_without_echoing_the_value(self):
        for value in ("not a url", f"http://{PUBLIC_KEY}@sentry.test.invalid/42",
                      "https://sentry.test.invalid/42", f"https://{PUBLIC_KEY}@sentry.test.invalid/",
                      f"https://{PUBLIC_KEY}@sentry.test.invalid/42?x=1"):
            with self.assertRaises(sentry.DsnError) as ctx:
                sentry.parse_dsn(value)
            self.assertNotIn(PUBLIC_KEY, str(ctx.exception))


class FromEnv(unittest.TestCase):
    def test_off_without_dsn_and_logs_nothing(self):
        lines = []
        self.assertIsNone(sentry.from_env("platform-api-gateway", {}, log=lines.append))
        self.assertIsNone(sentry.from_env("platform-api-gateway", {"SENTRY_DSN": "  "}, log=lines.append))
        self.assertEqual(lines, [])

    def test_enabled_logs_once_without_the_dsn(self):
        lines = []
        rep = reporter(FakeOpener(), lines=lines, env={"RAILWAY_ENVIRONMENT_NAME": "production",
                                                       "RAILWAY_GIT_COMMIT_SHA": "c0ffee"})
        self.assertIsNotNone(rep)
        self.assertEqual(lines, ["sentry: enabled for platform-api-gateway"])
        self.assertEqual((rep.environment, rep.release), ("production", "c0ffee"))

    def test_invalid_dsn_turns_reporting_off(self):
        lines = []
        bad = f"http://{PUBLIC_KEY}@sentry.test.invalid/42"
        self.assertIsNone(sentry.from_env("platform-api-gateway", {"SENTRY_DSN": bad}, log=lines.append))
        self.assertEqual(len(lines), 1)
        self.assertNotIn(PUBLIC_KEY, lines[0])


class Sending(unittest.TestCase):
    def raise_and_capture(self, rep, message):
        try:
            raise RuntimeError(message)
        except RuntimeError as exc:
            return rep.capture_exception(exc, tags={"route": "v1", "system": "habits", "status": 500})

    def test_envelope_shape_and_auth_header(self):
        opener = FakeOpener()
        rep = reporter(opener)
        self.assertTrue(self.raise_and_capture(rep, "boom"))
        (request, timeout), = opener.requests
        self.assertEqual(request.full_url, "https://sentry.test.invalid/api/42/envelope/")
        self.assertEqual(request.get_method(), "POST")
        self.assertLessEqual(timeout, 5)
        self.assertEqual(request.get_header("Content-type"), "application/x-sentry-envelope")
        self.assertEqual(
            request.get_header("X-sentry-auth"),
            f"Sentry sentry_version=7, sentry_key={PUBLIC_KEY}, sentry_client=platform-api-gateway/1.0",
        )
        (header, item, event), = opener.envelopes()
        self.assertEqual(header["event_id"], event["event_id"])
        self.assertEqual(item["type"], "event")
        self.assertEqual(item["length"], len(request.data.split(b"\n")[2]))
        self.assertEqual((event["platform"], event["level"]), ("python", "error"))
        value = event["exception"]["values"][0]
        self.assertEqual((value["type"], value["value"]), ("RuntimeError", "boom"))
        frame = value["stacktrace"]["frames"][-1]
        self.assertEqual(set(frame), {"filename", "function", "lineno", "in_app"})
        self.assertEqual(frame["function"], "raise_and_capture")
        self.assertEqual(event["tags"], {"service": "platform-api-gateway", "route": "v1", "system": "habits",
                                         "status": "500"})

    def test_failed_send_never_raises_and_is_logged_once(self):
        lines = []
        opener = FakeOpener(error=OSError("connection refused to sentry.test.invalid"))
        rep = reporter(opener, lines=lines)
        lines.clear()
        self.assertFalse(self.raise_and_capture(rep, "one"))
        self.assertFalse(self.raise_and_capture(rep, "two"))
        self.assertFalse(rep.capture_message("three"))
        self.assertEqual(len(opener.requests), 3)
        self.assertEqual(lines, ["sentry: send failed (OSError); event dropped, later failures are not logged"])

    def test_non_2xx_counts_as_failure(self):
        lines = []
        rep = reporter(FakeOpener(status=429), lines=lines)
        self.assertFalse(rep.capture_message("x"))
        self.assertIn("send failed", lines[-1])

    def test_rate_limit_drops_extra_events(self):
        opener = FakeOpener()
        now = [0.0]
        rep = sentry.SentryReporter(sentry.parse_dsn(DSN), "platform-api-gateway", opener=opener,
                                    max_per_minute=2, clock=lambda: now[0], log=lambda _l: None)
        self.assertEqual([rep.capture_message(str(i)) for i in range(3)], [True, True, False])
        now[0] = 61.0
        self.assertTrue(rep.capture_message("later"))
        self.assertEqual(len(opener.requests), 3)

    def test_background_send_does_not_block(self):
        opener = FakeOpener()
        rep = reporter(opener, background=True)
        self.assertTrue(rep.capture_message("x"))
        self.assertTrue(opener.sent.wait(2))


class Sanitizing(unittest.TestCase):
    # A JWT-shaped fake, built at runtime so no token-shaped literal sits in the source.
    TOKEN = ".".join(base64.urlsafe_b64encode(part).decode().rstrip("=")
                     for part in (b'{"alg":"RS256"}', b'{"sub":"user-1"}', b"fake-signature"))

    def test_request_values_are_removed_from_messages(self):
        text = (f"boom on /v1/habits/secret-path?q=private for 'user-1' Bearer {self.TOKEN} "
                "via https://habits.test.invalid/x?token=abc owner@example.com "
                "host habits.bookchaowalit.com id 0123456789abcdef0123 port 8443")
        clean = sentry.sanitize(text)
        for leaked in ("secret-path", "private", "user-1", self.TOKEN, "habits.test.invalid", "token=abc",
                       "owner@example.com", "bookchaowalit", "0123456789abcdef0123", "8443"):
            self.assertNotIn(leaked, clean)
        self.assertTrue(clean.startswith("boom on <path>"))

    def test_fixed_gateway_messages_survive(self):
        for text in ("gateway 502: upstream timeout", "token verification unavailable",
                     "upstream capacity reached", "Expecting value: line 1 column 1 (char 0)"):
            self.assertEqual(sentry.sanitize(text), text)

    def test_long_messages_are_cut(self):
        self.assertLessEqual(len(sentry.sanitize("word " * 200)), sentry.MAX_MESSAGE_CHARS)

    def test_frames_carry_no_locals_or_source(self):
        secret_local = "local-secret-value"  # noqa: F841 - must not appear in the event
        try:
            raise ValueError("x")
        except ValueError as exc:
            frames = sentry.stack_frames(exc)
        text = json.dumps(frames)
        self.assertNotIn("local-secret-value", text)
        self.assertNotIn("raise ValueError", text)
        self.assertTrue(all(set(f) == {"filename", "function", "lineno", "in_app"} for f in frames))


class GatewaySentry(unittest.TestCase):
    """Through a real gateway process (the test_edge harness): what reaches Sentry on a 5xx."""

    MASTER = None
    # Borrow the harness without inheriting (and so re-running) the Edge tests.
    setUpClass = classmethod(test_edge.Edge.setUpClass.__func__)
    tearDownClass = classmethod(test_edge.Edge.tearDownClass.__func__)
    call = test_edge.Edge.call
    good = test_edge.Edge.good

    def setUp(self):
        test_edge.Edge.setUp(self)
        self.opener = FakeOpener()
        self.gateway.gateway_state.error_reporter = reporter(self.opener)

    def tearDown(self):
        test_edge.Edge.tearDown(self)

    def wait_for_envelope(self, count=1):
        deadline = time.monotonic() + 2.0
        while len(self.opener.requests) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.opener.envelopes()

    def assert_no_request_data(self, token):
        text = b"".join(request.data for request, _t in self.opener.requests).decode()
        headers = json.dumps([dict(request.header_items()) for request, _t in self.opener.requests])
        for leaked in (token, "secret-path", "private", "user-1", "body-value", "Authorization",
                       "X-Gateway-Edge", "edge-secret-for-tests", "127.0.0.1"):
            self.assertNotIn(leaked, text)
            self.assertNotIn(leaked, headers)
        self.assertNotIn("subject_hash", text)

    def test_unhandled_exception_is_reported_without_request_data(self):
        token = self.good()

        def explode(handler, *_args):
            handler._system = "habits"
            raise RuntimeError(f"failed at {handler.path} for user-1 with Bearer {token}")

        with mock.patch.object(gateway_server, "handle_v1", side_effect=explode):
            status, _h, body = self.call("/v1/habits/secret-path?q=private", token=token, method="POST",
                                         body=b'{"v":"body-value"}', headers={"Content-Type": "application/json"})
        self.assertEqual(status, 500)
        self.assertNotIn(b"failed at", body)
        (_header, _item, event), = self.wait_for_envelope()
        value = event["exception"]["values"][0]
        self.assertEqual(value["type"], "RuntimeError")
        self.assertEqual(value["mechanism"], {"type": "generic", "handled": False})
        self.assertTrue(value["value"].startswith("failed at <path>"))
        self.assertEqual(event["tags"], {"service": "platform-api-gateway", "route": "v1", "system": "habits",
                                         "status": "500"})
        self.assertTrue(any(f["filename"] == "book_api_gateway/server.py" and f["in_app"]
                            for f in value["stacktrace"]["frames"]))
        self.assert_no_request_data(token)

    def test_gateway_5xx_is_reported_as_a_message(self):
        token = self.good()
        status, _h, _b = self.call("/v1/habits/garbage/secret-path?q=private", token=token)
        self.assertEqual(status, 502)
        (_header, _item, event), = self.wait_for_envelope()
        self.assertEqual(event["message"], {"formatted": "gateway 502: upstream unavailable"})
        self.assertEqual(event["fingerprint"], ["gateway-5xx", "v1", "habits", "502", "upstream unavailable"])
        self.assertNotIn("exception", event)
        self.assert_no_request_data(token)

    def test_success_and_4xx_send_nothing(self):
        token = self.good()
        self.assertEqual(self.call("/v1/habits/ok", token=token)[0], 200)
        self.assertEqual(self.call("/v1/habits/ok", token="bad")[0], 401)
        self.assertEqual(self.call("/v1/nope/x", token=token)[0], 404)
        time.sleep(0.1)
        self.assertEqual(self.opener.requests, [])

    def test_upstream_5xx_passed_through_is_not_reported(self):
        token = self.good()
        with mock.patch.object(gateway_server, "handle_v1",
                               side_effect=lambda h, *_a: h._send_bytes(503, b"{}", "rid")):
            self.assertEqual(self.call("/v1/habits/x", token=token)[0], 503)
        time.sleep(0.1)
        self.assertEqual(self.opener.requests, [])

    def test_reporter_failure_does_not_change_the_response(self):
        self.gateway.gateway_state.error_reporter = reporter(FakeOpener(error=OSError("down")))
        token = self.good()
        self.assertEqual(self.call("/v1/habits/garbage", token=token)[0], 502)
        self.assertEqual(self.call("/v1/habits/ok", token=token)[0], 200)


class MainWiring(unittest.TestCase):
    def test_main_passes_reporter_from_env(self):
        env = {"SENTRY_DSN": DSN, "BOOK_API_GATEWAY_TOKEN": "local-token-for-tests",
               "UPSTREAM_BASE_URL": "http://127.0.0.1:9", "GATEWAY_PORT": "0"}
        captured = {}

        def fake_create_server(config, **kw):
            captured.update(kw)
            raise KeyboardInterrupt

        with (
            mock.patch.dict("os.environ", env, clear=True),
            mock.patch.object(gateway_server, "create_server", side_effect=fake_create_server),
            mock.patch("sys.stderr") as err,
            self.assertRaises(KeyboardInterrupt),
        ):
            gateway_server.main()
        self.assertIsInstance(captured["error_reporter"], sentry.SentryReporter)
        self.assertTrue(captured["error_reporter"].background)
        written = "".join(call.args[0] for call in err.write.call_args_list)
        self.assertIn("sentry: enabled for platform-api-gateway", written)
        self.assertNotIn(PUBLIC_KEY, written)


if __name__ == "__main__":
    unittest.main()
