# platform-api-gateway

`API Gateway` platform boundary for the Book Platform portfolio.

## Scope

This repository owns the `api-gateway` capability: routing, request identity, rate limiting, ingress policy.
Railway starts [the HTTP server](src/book_api_gateway/server.py) from this repository.
[The edge handler](src/book_api_gateway/edge.py) serves the production `/v1/*` surface
using the committed [route table](routes.json). The same server also supports the local
`/api/*` pilot.

## Edge gateway (SPEC-001)

`/v1/<system>/<path>` is the production ingress for the registry's services:
`https://gateway.bookchaowalit.com`, proxied by Cloudflare, on Railway (Singapore). It
rejects requests that did not come through Cloudflare (`X-Gateway-Edge`), verifies RS256
tokens from the trusted issuers (platform-identity, empire-platform, Solo Web) against their JWKS,
limits failed tokens per client IP and requests per subject, adds `X-Request-ID`, HSTS and
`nosniff`, and passes the caller's token through so each service keeps its own audience and
scope checks. `assertion-status.json` records which routes the gateway has admitted.
`scripts/generate_routes.py --registry <online-systems.yaml>` resolves those routes' origins from
the hub registry and writes `routes.json` for review and commit. The gateway reads the committed
table at runtime. Requirements and acceptance criteria:
[docs/specs/001-edge-gateway.md](docs/specs/001-edge-gateway.md); surface: [API.md](API.md).
Consumers move one at a time; the direct service URLs keep working until a cutover is recorded.
Services prove a request came through the gateway with SPEC-002
([docs/specs/002-gateway-assertion.md](docs/specs/002-gateway-assertion.md)); the state of each
route is in `assertion-status.json`. The production standard — route contract, onboarding
checklist, observability, key rotation, deploy (`scripts/deploy.sh` + `scripts/smoke.py`) and the
outage runbook — is [docs/specs/003-production-standard.md](docs/specs/003-production-standard.md).

## Boundary

- Owner: `bookchaowalit-backend`
- Repository: `platform-api-gateway`
- Target remote: `https://github.com/bookchaowalit-backend/platform-api-gateway.git` (Railway project `platform-api-gateway`, service `gateway`, CLI deploy of `git archive main`)
- Contract: `book-platform.contract.v1`
- Status: `pilot` (contract stage, as for the other live Book Platform services; the edge `/v1/` has been live since 2026-11-03 at `https://gateway.bookchaowalit.com`, and the pilot `/api/*` is unset in production)
- Data owner: the platform boundary identified in `contract.json`

The platform communicates through versioned API or event contracts. Gateways forward
requests to the owning service, which remains responsible for resource authorization
and data access.

## Local verification

Run from this repository:

```bash
bash scripts/check.sh
```

The check validates `contract.json` against
[`schema/book-platform.contract.v1.schema.json`](schema/book-platform.contract.v1.schema.json),
confirms that the README and [`API.md`](API.md) agree with the contract, and
runs the unit tests: routing/authentication behavior, path and request-body
hardening, rate limiting, upstream timeout handling, and telemetry redaction.
GitHub Actions runs the same command on every push and pull request
(`.github/workflows/ci.yml`), together with the security and image scans. Planned work is tracked in
[`docs/UPGRADE-PLAN.md`](docs/UPGRADE-PLAN.md).
It uses only loopback fixtures and does not claim deployment, provider
connectivity, data migration, or production readiness.

Gate evidence for BOO-147 (external providers, webhook signatures, idempotency
keys and privacy classes) is in
[`docs/gates/BOO-147-webhook-provider-map.md`](docs/gates/BOO-147-webhook-provider-map.md).
The map is `fixtures/gates/webhook-provider-map.json`, derived from the pinned
source snapshot `fixtures/gates/webhook-provider-sources.json` and enforced by
`tests/test_webhook_provider_map.py`.

`scripts/check_schema_pin.py` fails when the vendored schema no longer
matches the sha256 pinned in `schema/book-platform.contract.v1.schema.json.sha256`
(the canonical copy lives in `bookchaowalit-backend-core/contracts/`; change it
there first, then copy the schema and its pin here). Pass
`--canonical ../platform-backend-core` to also compare with a local checkout.
The contract lists the main runtime sources and the route table. The contract suite validates
that these paths resolve to files in this repository. The Docker image includes the full
`book_api_gateway` package.

The pilot exposes `GET /healthz` and authenticated `GET`/`POST /api/*` routes.
Set `BOOK_API_GATEWAY_TOKEN`, `UPSTREAM_BASE_URL`, and (when the upstream is
not loopback) `UPSTREAM_ALLOWED_HOSTS` before starting
`PYTHONPATH=src python3 -m book_api_gateway.server`.
With `SENTRY_DSN` set, unhandled exceptions and gateway-made 5xx responses also go to Sentry
through a standard-library sender that carries no request data
([ADR-0007](docs/diagrams/08-adr/ADR-0007-stdlib-sentry-reporter.md)); unset, nothing is sent.
The complete endpoint and security inventory is in [`API.md`](API.md).

## Migration gate

Before activating a remote or changing a consumer, add sanitized fixtures for
success, duplicate delivery, timeout and provider failure; prove tenant/privacy
isolation; compare the old and new contract; and rehearse rollback on a
disposable state store. Record the evidence in the parent platform registry.
The way back from the `/api/*` pilot to the control plane is in [`ROLLBACK.md`](ROLLBACK.md).
