"""Rules of the gateway that hold for any input, checked on hundreds of generated ones.

Standard library only, like the service (ADR-0001): each case draws from a
``random.Random`` seeded with its number, so a failure names the case that made it.
"""

from __future__ import annotations

import base64
import json
import math
import random
import string
import unittest
from urllib.parse import quote, urlsplit

from jwt_fixtures import TestKey, claims

from book_api_gateway import assertion
from book_api_gateway.edge import _rewrite_location, unsafe_path
from book_api_gateway.jwt_verify import (
    SKEW_SECONDS,
    IssuerKeys,
    TokenError,
    TokenVerifier,
    rs256_valid,
)
from book_api_gateway.limiter import FixedWindowRateLimiter, UpstreamCapacity
from book_api_gateway.routes import Route, match

ISS = "https://issuer.test"
CASES = 500
URL_CHARS = string.ascii_letters + string.digits + "-._~!$&'()*+,;=:@%/?#[]\\ "


def cases(count: int = CASES):
    for number in range(count):
        yield number, random.Random(number)


def word(rng: random.Random, alphabet: str = string.printable, low: int = 0, high: int = 40) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(low, high)))


def different(rng: random.Random, value: str | bytes):
    """The value changed in one place."""
    position = rng.randrange(len(value) + 1)
    if isinstance(value, bytes):
        return value[:position] + bytes([rng.randrange(256)]) + value[position:]
    return value[:position] + rng.choice(string.ascii_letters) + value[position:]


class Assertion(unittest.TestCase):
    """SPEC-002: an assertion proves exactly one request, to one system, for one minute."""

    def request(self, rng: random.Random) -> dict:
        return {
            "system": word(rng, string.ascii_lowercase + "-", 1, 20),
            "method": rng.choice(["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]),
            "target": "/" + word(rng, URL_CHARS),
            "authorization": "Bearer " + word(rng, string.ascii_letters + "._-"),
            "content_type": word(rng, string.ascii_lowercase + "/+-"),
            "body": rng.randbytes(rng.randint(0, 64)),
        }

    def sign(self, master: bytes, request: dict, iat: int, request_id: str) -> str:
        key = assertion.system_key(master, request["system"])
        return assertion.sign(key, request["system"], request["method"], request["target"], iat, request_id,
                              request["authorization"], request["content_type"], request["body"])

    def verify(self, master: bytes, request: dict, header: str, now: float) -> str:
        key = assertion.system_key(master, request["system"])
        return assertion.verify(key, request["system"], header, request["method"], request["target"],
                                request["authorization"], now, request["content_type"], request["body"])

    def test_it_holds_for_the_signed_request_only_and_only_in_time(self):
        for number, rng in cases():
            with self.subTest(case=number):
                master, request = rng.randbytes(32), self.request(rng)
                iat = rng.randrange(1, 10**10)
                header = self.sign(master, request, iat, word(rng, string.ascii_letters + ".:-_", 1, 100))
                skew = rng.randint(-200, 200)
                expected = "valid" if abs(skew) <= assertion.MAX_SKEW_SECONDS else "invalid"
                self.assertEqual(self.verify(master, request, header, iat + skew), expected)
                name = rng.choice(sorted(request))
                if name == "method":
                    changed = rng.choice([m for m in ["GET", "POST", "DELETE"] if m != request[name]])
                else:
                    changed = different(rng, request[name])
                self.assertEqual(self.verify(master, {**request, name: changed}, header, iat), "invalid", name)
                self.assertEqual(self.verify(rng.randbytes(32), request, header, iat), "invalid")

    def test_no_change_of_the_header_passes(self):
        for number, rng in cases():
            with self.subTest(case=number):
                master, request = rng.randbytes(32), self.request(rng)
                header = self.sign(master, request, 1_800_000_000, "req-1")
                position = rng.randrange(len(header))
                other = rng.choice([c for c in string.ascii_letters + string.digits + "-_." if c != header[position]])
                for changed in (header[:position] + other + header[position + 1:],
                                header[:position] + header[position + 1:], different(rng, header),
                                word(rng, high=80)):
                    self.assertNotEqual(self.verify(master, request, changed, 1_800_000_000), "valid", changed)


class Tokens(unittest.TestCase):
    """SPEC-001 R3: only an unchanged JWT of a trusted issuer, inside its times."""

    @classmethod
    def setUpClass(cls):
        key = cls.key = TestKey("k1")
        cls.verifier = TokenVerifier({ISS: IssuerKeys(ISS + "/jwks", fetch=lambda _url: {"keys": [key.jwk()]})})

    def test_times_are_held_to_the_allowed_skew(self):
        now = 1_800_000_000
        for number, rng in cases(150):
            with self.subTest(case=number):
                exp, nbf, iat = (now + rng.choice([-1, 1]) * rng.choice([0, 59, 60, 61, rng.randrange(10**6)])
                                 for _ in range(3))
                jwt = self.key.sign(claims(exp=exp, nbf=nbf, iat=iat, sub=f"user-{number}"))
                if exp > now - SKEW_SECONDS and max(nbf, iat) <= now + SKEW_SECONDS:
                    self.assertEqual(self.verifier.verify(jwt, now).subject, f"user-{number}")
                else:
                    with self.assertRaises(TokenError):
                        self.verifier.verify(jwt, now)

    def test_a_jwt_changed_anywhere_is_refused(self):
        head, body, signature = self.key.sign(claims()).split(".")
        raw = base64.urlsafe_b64decode(signature + "==")
        for number, rng in cases():
            with self.subTest(case=number):
                parts = [head, body, signature]
                which = rng.randrange(3)
                if which == 2:  # flip one bit of the signature itself
                    position = rng.randrange(len(raw))
                    flipped = raw[:position] + bytes([raw[position] ^ (1 << rng.randrange(8))]) + raw[position + 1:]
                    parts[2] = base64.urlsafe_b64encode(flipped).decode().rstrip("=")
                else:  # change a claim or a header field and keep the old signature
                    value = json.loads(base64.urlsafe_b64decode(parts[which] + "=="))
                    value[rng.choice(["sub", "aud", "exp", "kid", "x"])] = rng.choice(
                        [word(rng, low=1), rng.randrange(10**12)])
                    parts[which] = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
                with self.assertRaises(TokenError):
                    self.verifier.verify(".".join(parts))

    def test_junk_is_refused_and_never_raises_anything_else(self):
        def part(rng: random.Random) -> str:
            value = rng.choice([
                word(rng, string.printable + "é๑\x00"),
                json.dumps(rng.choice([None, 1, [], "x", {"alg": "RS256", "kid": rng.choice([1, [], {}, "k1", None])},
                                       {"iss": rng.choice([ISS, 1, [ISS], {}, None]), "exp": "soon"}])),
                '{"alg":"RS256","exp":' + "9" * rng.randrange(1, 6000) + "}",
                "[" * rng.randrange(1, 5000),
            ])
            if rng.random() < 0.7:
                return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")
            return value

        good = self.key.sign(claims()).split(".")
        for number, rng in cases(1000):
            with self.subTest(case=number):
                parts = [part(rng) if rng.random() < 0.6 else kept for kept in good]
                if parts == good:
                    parts[2] = part(rng)
                junk = ".".join(parts) if rng.random() < 0.9 else word(rng, high=200)
                with self.assertRaises(TokenError):
                    self.verifier.verify(junk)

    def test_a_signature_of_the_wrong_size_or_value_is_never_accepted(self):
        for number, rng in cases():
            with self.subTest(case=number):
                n = rng.getrandbits(2048) | (1 << 2047) | 1
                too_big = (n + rng.randrange((1 << 2048) - n)).to_bytes(256, "big")
                wrong_size = rng.randbytes(rng.choice([0, 1, 255, 257, 512]))
                for signature in (too_big, wrong_size):
                    self.assertFalse(rs256_valid(rng.randbytes(20), signature, n, 65537))
                # a modulus too small to hold the padding and the digest signs nothing
                small = rng.getrandbits(400) | (1 << 399) | 1
                self.assertFalse(rs256_valid(b"message", bytes(50), small, 65537))

    def test_only_rsa_rs256_keys_of_2048_bits_or_more_are_trusted(self):
        other = TestKey("k2")
        for number, rng in cases(100):
            with self.subTest(case=number):
                unfit = rng.choice([
                    {**other.jwk(), "kty": rng.choice(["EC", "oct", "OKP", "AAA", "ZZZ"])},
                    {**other.jwk(), "alg": rng.choice(["RS384", "RS512", "HS256", "PS256", "none"])},
                    {**other.jwk(), "n": base64.urlsafe_b64encode(rng.randbytes(rng.choice([128, 255]))).decode()},
                ])
                keys = IssuerKeys(ISS + "/jwks", fetch=lambda _url, unfit=unfit: {"keys": [unfit, self.key.jwk()]})
                verifier = TokenVerifier({ISS: keys})
                self.assertEqual(verifier.verify(self.key.sign(claims())).subject, "user-1")
                with self.assertRaises(TokenError):
                    verifier.verify(other.sign(claims()))

    def test_the_subject_is_a_non_empty_text(self):
        for sub in (None, "", 0, 7, True, ["user-1"], {"id": "user-1"}):
            with self.subTest(sub=sub), self.assertRaises(TokenError):
                self.verifier.verify(self.key.sign(claims(sub=sub)))


class Limits(unittest.TestCase):
    def test_a_limiter_without_a_positive_limit_window_and_bound_is_refused(self):
        for number, rng in cases(100):
            with self.subTest(case=number):
                good = {"limit": rng.randint(1, 9), "window_seconds": 1.0, "max_keys": rng.randint(1, 9)}
                name = rng.choice(sorted(good))
                with self.assertRaises(ValueError):
                    FixedWindowRateLimiter(**{**good, name: rng.choice([0, -1, -rng.randrange(1, 10**6)])})

    def test_no_key_passes_more_than_the_limit_in_a_window(self):
        for number, rng in cases():
            with self.subTest(case=number):
                limit, window = rng.randint(1, 5), rng.choice([1.0, 10.0, 60.0])
                now = [0.0]
                limiter = FixedWindowRateLimiter(limit, window_seconds=window, clock=lambda now=now: now[0])
                model: dict[str, list] = {}  # key -> [start of its window, admitted in it]
                for _ in range(60):
                    now[0] += rng.choice([0.0, 0.25, window / 2, window, window * 3])
                    key = rng.choice("abc")
                    start, count = model.get(key, (now[0], 0))
                    if now[0] - start >= window:
                        start, count = now[0], 0
                    left = 0 if count < limit else max(1, math.ceil(window - (now[0] - start)))
                    self.assertEqual(limiter.is_blocked(key), left)
                    self.assertEqual(limiter.allow(key), (not left, left))
                    model[key] = [start, count + (not left)]

    def test_memory_stays_bounded_and_eviction_blocks_nobody_early(self):
        for number, rng in cases(200):
            with self.subTest(case=number):
                max_keys, now = rng.randint(1, 6), [0.0]
                limiter = FixedWindowRateLimiter(2, window_seconds=10, clock=lambda now=now: now[0], max_keys=max_keys)
                seen: dict[str, list[float]] = {}
                for _ in range(80):
                    now[0] += rng.choice([0.0, 1.0, 11.0])
                    key = f"k{rng.randrange(15)}"
                    recent = [t for t in seen.get(key, []) if now[0] - t < 10]
                    allowed, _ = limiter.allow(key)
                    if len(recent) < 2:
                        self.assertTrue(allowed, "refused below its limit")
                    if allowed:
                        seen[key] = [*recent, now[0]]
                    self.assertLessEqual(len(limiter), max_keys)

    def test_upstream_slots_are_never_over_given_and_all_come_back(self):
        for number, rng in cases():
            with self.subTest(case=number):
                limit, per_system = rng.randint(1, 5), rng.randint(1, 4)
                capacity = UpstreamCapacity(limit, per_system)
                held: list[tuple] = []
                for _ in range(40):
                    if held and rng.random() < 0.4:
                        held.pop(rng.randrange(len(held)))[1].__exit__(None, None, None)
                        continue
                    system = rng.choice(["a", "b", "c", None])
                    slot = capacity.slot(system)
                    refused = slot.__enter__()
                    mine = sum(1 for s, _ in held if s == system)
                    expected = "global" if len(held) >= limit else "system" if mine >= per_system else None
                    self.assertEqual(refused, expected)
                    if refused is None:
                        held.append((system, slot))
                    else:
                        slot.__exit__(None, None, None)
                for _, slot in held:
                    slot.__exit__(None, None, None)
                self.assertEqual((capacity._active, capacity._by_system), (0, {}))


class Paths(unittest.TestCase):
    """SPEC-001: a request never leaves the route it named."""

    ROUTE = Route("habits", "https://habits.example.test", "habits.example.test")

    def test_a_dot_segment_is_refused_however_it_is_written(self):
        for number, rng in cases():
            with self.subTest(case=number):
                segments = [word(rng, string.ascii_letters + "-_", 0, 8) for _ in range(rng.randint(0, 5))]
                dot = "".join(rng.choice([".", "%2e", "%2E"]) for _ in range(rng.randint(1, 2)))
                segments.insert(rng.randint(0, len(segments)), dot)
                slash = rng.choice(["/", "%2f", "%2F", "\\", "%5c"])
                self.assertTrue(unsafe_path("/v1/habits/" + slash.join(segments)))

    def test_an_accepted_path_stays_on_its_route(self):
        for number, rng in cases(2000):
            with self.subTest(case=number):
                path = "/v1/habits" + rng.choice(["", "/"]) + word(rng, URL_CHARS)
                found = None if unsafe_path(path) else match({"habits": self.ROUTE}, path)
                if found is None:
                    continue
                route, rest = found
                self.assertTrue(rest.startswith("/"))
                sent = urlsplit(route.base_url + rest)
                self.assertEqual((sent.hostname, sent.netloc), (route.host, route.host))

    def test_a_redirect_is_rewritten_into_the_route_or_dropped(self):
        ours = self.ROUTE.host
        hosts = [ours, ours.upper() + ":443", ours + ":80", ours + ".evil.test", "evil.test",
                 "evil.test@" + ours, ours + "@evil.test", "[bad", ours + ":x"]
        for number, rng in cases(2000):
            with self.subTest(case=number):
                rest = "/".join(quote(word(rng, high=8)) for _ in range(rng.randint(0, 3)))
                location = rng.choice(["", "https://", "http://", "//", "HTTPS://", "ftp://"])
                location += rng.choice(hosts) if location else ""
                location += rng.choice(["", "/", "//evil.test/", "?q=", "../", "/../"]) + rest
                out = _rewrite_location(location, self.ROUTE, self.ROUTE.base_url + "/a/b")
                if out is None:
                    continue
                self.assertTrue(out.startswith("/v1/habits/"), f"{location!r} -> {out!r}")


if __name__ == "__main__":
    unittest.main()
