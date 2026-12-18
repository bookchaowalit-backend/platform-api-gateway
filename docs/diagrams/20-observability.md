# 20 — Observability

```mermaid
flowchart LR
  REQ["Every request"] --> EV["request.completed JSON on stdout"]
  REQ -->|"unhandled exception or gateway-made 5xx, SENTRY_DSN set"| SEN["Sentry project platform-api-gateway"]
  EV --> RL["Railway logs"]
  CFG["Startup config error"] --> ERR["stderr: configuration error, exit 2"]
  ERR --> RL
  UPT["platform-uptime-worker, target api-gateway, hourly, group own"] -->|"GET /healthz"| GW["Gateway"]
  UPT -->|"down"| TG["Telegram via book_noti_bot"]
  RH["Railway healthcheck /healthz, deploy activation only"] -->|"fail"| NA["New deployment not activated, old stays live"]
  PX["Process exits or crashes"] --> RS["Restart ON_FAILURE, max 3"]
  HANG["Process hangs but stays up"] -.->|"no automatic restart"| UPT
  SVC["Services in report mode"] --> GA["gateway_assertion result log, in service"]
```

| Signal | Content | Watched by |
|---|---|---|
| `request.completed` | method, route (`healthz`/`readyz`/`api`/`v1`/`other`), system, status, latency_ms, request_id, subject_hash | Railway logs, manual search (no alert) |
| `/healthz` | `status`, `auth_configured` | uptime worker hourly (sleeping set) + Railway healthcheck |
| `/readyz` | `upstream_reachable` = route table loaded (edge mode) | ไม่มีผู้เฝ้า |
| Sentry (ADR-0007, when `SENTRY_DSN` is set) | unhandled exception: type, sanitized message, frames (file, function, line); gateway-made 5xx: `gateway <status>: <fixed error>`; tags route, system, status; never token, header, query, path tail, body or subject | Sentry project `platform-api-gateway` (org `personal-yu0`) |
| PostHog / metrics / traces | none | — |
| SPEC-002 report log | `gateway_assertion result=valid, missing or invalid` | อยู่ใน service (habits) ไม่ใช่ repo นี้ |

Sources: `src/book_api_gateway/server.py` (`_default_telemetry`, `_handle_request`, `_report_error`, `_route_class`, `main`), `src/book_api_gateway/sentry.py`, `.railway/railway.ts`, `PRODUCT.md` (Sentry), platform-uptime-worker `src/targets.ts` (line 84-85), `docs/specs/002-gateway-assertion.md` R5, ops record: prod-baseline-monitoring-backups (2026-11-03) (Telegram via book_noti_bot), ops record: api-gateway-edge (2026-11-03)

## Open questions

- ไม่มี alert จากอัตรา 429 ใน logs; 5xx ไป Sentry เมื่อตั้ง `SENTRY_DSN` (alert rule ใน Sentry ยังไม่ได้ตั้ง)
- ไม่มี heartbeat สำหรับ JWKS fetch failure (503 จะเห็นใน logs เท่านั้น)
