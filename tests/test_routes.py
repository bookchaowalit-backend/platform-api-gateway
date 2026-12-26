"""SPEC-001 R1 / AC4 / AC7: generated route table and matching."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest import mock

from book_api_gateway.routes import RouteError, load_routes, match

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("generate_routes", ROOT / "scripts" / "generate_routes.py")
generate_routes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generate_routes)


class Generate(unittest.TestCase):  # AC7
    def test_regeneration_uses_the_assertion_inventory_and_retains_limits(self):
        eligible = {"status": "online", "kind": "service"}
        systems = [
            {**eligible, "id": "habits", "url": "https://habits.example"},
            {**eligible, "id": "new-service", "url": "https://new.example"},
            {**eligible, "id": "old-service", "url": "https://old.example"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "assertion-status.json").write_text(json.dumps({"routes": {"habits": {}}, "archived": {"old-service": {}}}))
            output = root / "routes.json"
            limits = {"habits": {"max_body_bytes": 1024}}
            output.write_text(json.dumps({"version": 1, "routes": {"habits": "https://previous.example"}, "limits": limits}))
            with mock.patch.object(generate_routes, "ROOT", root), mock.patch.object(generate_routes, "load_registry", return_value=systems):
                self.assertEqual(generate_routes.main(["--registry", "unused.yaml"]), 0)
            self.assertEqual(json.loads(output.read_text()), {
                "version": 1, "routes": {"habits": "https://habits.example"}, "limits": limits,
            })

    def test_regeneration_keeps_existing_table_when_an_admitted_route_is_not_eligible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "assertion-status.json").write_text(json.dumps({"routes": {"habits": {}}}))
            output = root / "routes.json"
            original = '{"version":1,"routes":{"habits":"https://existing.example"}}\n'
            output.write_text(original)
            with (
                mock.patch.object(generate_routes, "ROOT", root),
                mock.patch.object(generate_routes, "load_registry", return_value=[]),
                redirect_stderr(StringIO()) as errors,
                self.assertRaises(SystemExit),
            ):
                generate_routes.main(["--registry", "unused.yaml"])
            self.assertIn("habits", errors.getvalue())
            self.assertEqual(output.read_text(), original)

    def test_only_online_https_services(self):
        systems = [
            {"id": "habits", "status": "online", "kind": "cell", "url": "https://habits-api.up.railway.app"},
            {"id": "owner-web", "status": "online", "kind": "web", "url": "https://owner.example"},
            {"id": "staged", "status": "staged", "kind": "service", "url": "https://s.example"},
            {"id": "plain", "status": "online", "kind": "cell", "url": "http://plain.example"},
            {"id": "pathy", "status": "online", "kind": "cell", "url": "https://p.example/api"},
            {"id": "with-user", "status": "online", "kind": "cell", "url": "https://test@host.example"},
            {"id": "with-fragment", "status": "online", "kind": "cell", "url": "https://host.example/#docs"},
            {"id": "invalid-port", "status": "online", "kind": "cell", "url": "https://host.example:invalid"},
            {"id": "api-gateway", "status": "online", "kind": "platform", "url": "https://gateway.example"},
            {"id": "identity", "status": "online", "kind": "service", "url": "https://id.example"},
            {"id": "ai-gateway", "status": "online", "kind": "service", "url": "https://ai.example"},
            {"id": "cron", "status": "online", "kind": "cron"},
        ]
        self.assertEqual(generate_routes.routes_from(systems), {
            "habits": "https://habits-api.up.railway.app", "ai-gateway": "https://ai.example"})

    def test_committed_table_is_valid(self):
        routes = load_routes()
        self.assertGreater(len(routes), 30)
        self.assertIn("ai-gateway", routes)  # identity tokens (ai-api) since 2026-11-04
        for skipped in ("api-gateway", "identity"):
            self.assertNotIn(skipped, routes)
        self.assertTrue(all(r.base_url.startswith("https://") for r in routes.values()))


class Load(unittest.TestCase):
    def write(self, routes):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "routes.json"
        path.write_text(json.dumps({"routes": routes}))
        return path

    def test_rejects_unsafe_entries(self):
        for bad in ({"x": "https://a.example"}, {"ok-id": "http://a.example"}, {"ok-id": "https://u@a.example"},
                    {"ok-id": "https://a.example/path"}, {"ok-id": "https://a.example:99999"},
                    {"ok-id": "https://a.example:port"}, {}):
            with self.subTest(bad), self.assertRaises(RouteError):
                load_routes(self.write(bad))


class Limits(unittest.TestCase):
    def write(self, table):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "routes.json"
        path.write_text(json.dumps(table))
        return path

    def test_limit_applies_to_its_route_only(self):
        routes = load_routes(self.write({"routes": {"docs": "https://d.example", "habits": "https://h.example"},
                                         "limits": {"docs": {"max_body_bytes": 16 * 1024 * 1024}}}))
        self.assertEqual(routes["docs"].max_body_bytes, 16 * 1024 * 1024)
        self.assertIsNone(routes["habits"].max_body_bytes)

    def test_rejects_bad_limits(self):
        routes = {"docs": "https://d.example"}
        for limits in ([], {"docs": 5}, {"docs": {"max_body_bytes": 0}}, {"docs": {"max_body_bytes": True}},
                       {"docs": {"max_body_bytes": 16 * 1024 * 1024 + 1}}, {"docs": {"max_body_bytes": 5, "x": 1}},
                       {"nope": {"max_body_bytes": 5}}):
            with self.subTest(limits), self.assertRaises(RouteError):
                load_routes(self.write({"routes": routes, "limits": limits}))


class Match(unittest.TestCase):  # AC4 (unknown system)
    def setUp(self):
        self.routes = load_routes(self.write({"habits": "https://h.example"}))

    write = Load.write

    def test_match(self):
        route, rest = match(self.routes, "/v1/habits/v1/habits/today")
        self.assertEqual((route.system, rest), ("habits", "/v1/habits/today"))
        self.assertEqual(match(self.routes, "/v1/habits")[1], "/")
        self.assertIsNone(match(self.routes, "/v1/unknown/x"))


if __name__ == "__main__":
    unittest.main()


class Redirects(unittest.TestCase):
    def test_same_upstream_spellings_are_kept_and_others_dropped(self):
        from book_api_gateway.edge import _rewrite_location
        from book_api_gateway.routes import Route

        route = Route("habits", "https://h.example", "h.example")
        req = "https://h.example/v1/items/1"
        cases = {
            "/v1/items/2": "/v1/habits/v1/items/2",
            "next": "/v1/habits/v1/items/next",
            "HTTPS://H.EXAMPLE:443/a?b=1": "/v1/habits/a?b=1",
            "https://h.example": "/v1/habits/",
            "https://h.example:8443/a": None,
            "http://h.example/a": None,
            "https://evil.example/a": None,
            "//evil.example/a": None,
        }
        for location, expected in cases.items():
            with self.subTest(location):
                self.assertEqual(_rewrite_location(location, route, req), expected)
