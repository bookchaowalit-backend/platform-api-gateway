# ADR-0007 Optional Sentry error reporting with a stdlib sender

- Status: accepted (proposed in the `feat/sentry-optional` PR, 2026-12-18)
- Supersedes: [ADR-0005](ADR-0005-stdout-telemetry-no-sentry.md)

## Context
ADR-0005 ไม่ใช้ Sentry เพราะ ADR-0001 (stdlib only) และ R7 (ไม่มี exception text ใน telemetry); ผลคือไม่มี alert หรือ stack trace รวมศูนย์ของ 5xx, ดูได้แค่ Railway logs ด้วยมือ; owner agent ขอ error tracking ใน Sentry (org `personal-yu0`, project `platform-api-gateway` มีอยู่แล้ว)

## Decision
- คง ADR-0001: ไม่ใส่ `sentry-sdk`; `src/book_api_gateway/sentry.py` parse `SENTRY_DSN` แล้ว POST envelope หนึ่งอัน ต่อ event ไป `https://<host>/api/<project_id>/envelope/` ด้วย `urllib` (`X-Sentry-Auth: Sentry sentry_version=7, sentry_key=<public key>, sentry_client=platform-api-gateway/1.0`), timeout 2 s, ส่งใน background thread, ไม่เกิน 30 event ต่อนาที
- ไม่มี `SENTRY_DSN` = ปิด; มี = log `sentry: enabled for platform-api-gateway` ครั้งเดียวตอน start (stderr ตามบรรทัด `listening`); DSN ผิดรูป = ปิดและ log หนึ่งบรรทัดโดยไม่พิมพ์ค่า
- ส่งเมื่อ: exception ที่หลุดจาก `_dispatch` (500 `gateway error`) และ 5xx ที่ gateway สร้างเอง (`_error`, เช่น 502 `upstream unavailable`, 503, 504); 5xx ที่ upstream ตอบแล้ว gateway ส่งต่อไม่ส่ง (เป็น error ของ service นั้น)
- เนื้อ event: exception type, message ที่ sanitize แล้ว (URL, path, query, ค่าใน quote, email, host, คำที่ปนตัวอักษรกับตัวเลข, ตัวเลข 4 หลักขึ้นไป ถูกแทน), stack frame แค่ filename/function/lineno (ไม่มี local variable, ไม่มี source line), level, `platform: python`, environment (`SENTRY_ENVIRONMENT` หรือ `RAILWAY_ENVIRONMENT_NAME`), release (`SENTRY_RELEASE` หรือ `RAILWAY_GIT_COMMIT_SHA`), tag `route`/`system`/`status`; ไม่มีอะไรจาก request: token, header, query, path tail, body, subject hash, client IP
- ส่งไม่สำเร็จ = log `sentry: send failed (<type>)` ครั้งแรกครั้งเดียวแล้วทิ้ง; ไม่ raise, ไม่เปลี่ยน response
- `request.completed` บน stdout (ADR-0005) ยังเหมือนเดิม; Sentry เป็นช่องทางเพิ่ม ไม่ใช่แทน

## Evidence
- `src/book_api_gateway/sentry.py`, `src/book_api_gateway/server.py` (`_report_error`, `_error`, `main`)
- `tests/test_sentry.py`: DSN parsing, envelope และ auth header, fake opener (ไม่มี network), send ล้ม log ครั้งเดียว, rate limit, sanitize, ผ่าน gateway จริง: 500 และ 502 ไม่มี token/path tail/query/body/subject/edge secret ใน envelope (เทียบ `tests/test_edge.py` `test_telemetry_never_carries_token_or_path_tail`)

## Consequences
- ต้องตั้ง Railway variable `SENTRY_DSN` ของ service `gateway` (project `platform-api-gateway`) หลัง merge; ไม่ตั้ง = พฤติกรรมเดิม
- message ที่ sanitize เป็น best effort: ค่าที่เป็นตัวอักษรล้วนและไม่อยู่ใน quote/path อาจหลุดได้; โค้ด gateway เองไม่ใส่ค่า request ใน exception message
- traffic ออกใหม่หนึ่งปลายทาง (Sentry ingest) จาก gateway
