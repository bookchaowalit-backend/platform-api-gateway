#!/usr/bin/env python3
"""Write routes.json from gateway admission and the hub registry (SPEC-001 R1).

    python3 scripts/generate_routes.py --registry ../../../../bookchaowalit/.../online-systems.yaml

The registry supplies origins for systems admitted in assertion-status.json. It is read only
here, never by the running gateway. Admitted systems need an eligible online HTTPS origin.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SKIP_KINDS = {"web"}
# Not behind the JWT check: the gateway itself; identity (its /v1/token takes no bearer token,
# it issues them). ai-gateway is routed since 2026-11-04: it accepts identity tokens (ai-api);
# its static API keys still go to api.bookchaowalit.com directly.
SKIP_IDS = {"api-gateway", "identity"}
ID_RE = re.compile(r"[a-z][a-z0-9-]{1,62}")


def routes_from(systems: list[dict]) -> dict[str, str]:
    routes = {}
    for s in systems:
        url = s.get("url")
        if s.get("status") != "online" or s.get("kind") in SKIP_KINDS or s.get("id") in SKIP_IDS or not url:
            continue
        try:
            parts = urlsplit(url)
            parts.port  # noqa: B018 - raises ValueError for a malformed port
        except ValueError:
            continue
        if (parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/")
                or parts.query or parts.fragment or parts.username is not None or parts.password is not None):
            continue
        if not ID_RE.fullmatch(s["id"]):
            continue
        routes[s["id"]] = f"https://{parts.netloc}"
    return dict(sorted(routes.items()))


def load_registry(path: Path) -> list[dict]:
    try:
        import yaml  # local tooling only; the gateway runtime stays dependency-free
    except ImportError:
        sys.exit("PyYAML is needed to read the registry (pip install pyyaml)")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else next(v for v in data.values() if isinstance(v, list))


def admitted_systems(path: Path) -> set[str]:
    status = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(status, dict):
        raise TypeError("assertion inventory must be an object")
    routes, archived = status.get("routes"), status.get("archived", {})
    if not isinstance(routes, dict) or not routes or not isinstance(archived, dict):
        raise ValueError("assertion inventory needs active routes and an optional archived routes object")
    if overlap := routes.keys() & archived.keys():
        raise ValueError(f"routes listed as both active and archived: {', '.join(sorted(overlap))}")
    return set(routes)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--registry", type=Path, required=True)
    p.add_argument("--assertion-status", type=Path, default=ROOT / "assertion-status.json")
    p.add_argument("--out", type=Path, default=ROOT / "routes.json")
    args = p.parse_args(argv)
    try:
        admitted = admitted_systems(args.assertion_status)
        routes = routes_from([system for system in load_registry(args.registry) if system.get("id") in admitted])
        if missing := admitted - routes.keys():
            raise ValueError(f"admitted routes lack an eligible registry origin: {', '.join(sorted(missing))}")
        # Preserve the manually configured request and response limits for routes that remain active.
        try:
            previous = json.loads(args.out.read_text(encoding="utf-8"))
        except FileNotFoundError:
            previous = {}
        if not isinstance(previous, dict) or not isinstance(kept := previous.get("limits", {}), dict):
            raise TypeError("existing route table and its limits must be objects")
    except (OSError, TypeError, ValueError) as exc:
        p.error(str(exc))

    table: dict = {"version": 1, "routes": routes}
    if limits := {system: limit for system, limit in kept.items() if system in routes}:
        table["limits"] = limits
    args.out.write_text(json.dumps(table, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {len(routes)} routes to {args.out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
