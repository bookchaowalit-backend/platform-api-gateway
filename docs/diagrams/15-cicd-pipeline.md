# 15 — CI/CD pipeline

push และ pull request ใช้ workflow เดียว: `.github/workflows/ci.yml` (`CI`: job `contract`, `security`, `image`); `.github/workflows/check.yml` (`Check`) ใช้รัน scan ซ้ำด้วยมือเท่านั้น (`workflow_dispatch`) ทั้งคู่เรียก reusable workflows ของ `bookchaowalit/platform-ci-workflows` แบบ pin SHA (`ci-python.yml` @ `87dc5e1c`, v1.1.1) บน GitHub-hosted runners (public repo)
**ไม่มี CD job**: deploy เป็น Railway CLI upload ด้วยมือ (`railway up`, ดู [16](16-deployment.md))

```mermaid
flowchart TD
  T["Triggers: push any branch, pull_request, workflow_dispatch"] --> CI["ci.yml: concurrency ci-ref, cancel in progress"]
  CI --> C311["contract: ci-python, Python 3.11"]
  CI --> C312["contract: ci-python, Python 3.12"]
  CI --> SEC["security: security.yml"]
  CI --> IMG["image: image-scan.yml"]
  subgraph CP["ci-python steps"]
    S1["Checkout"] --> S2["Set up uv and Python"] --> S3["Install: true, stdlib only"] --> S4["Lint: Ruff"] --> S5["Test: bash scripts/check.sh"]
  end
  C311 --> CP
  C312 --> CP
  subgraph CHK["scripts/check.sh"]
    K1["check.py: contract vs schema, README and API.md"] --> K2["check_schema_pin.py"] --> K3["unittest discover tests"] --> K4["compileall src tests"]
  end
  S5 --> CHK
  subgraph SS["security jobs"]
    G1["gitleaks"]
    G2["semgrep"]
    G3["trivy-fs"]
    G4["osv-scanner"]
  end
  SEC --> SS
  CHK --> RES{"All green?"}
  SS --> RES
  IMG --> RES
  RES -.->|"no gate to deploy"| DEP["Manual: railway up git archive main"]
```

ตัวเลือกที่ปิดไว้ใน caller: `format-check: false` (follow-up ruff format), `typecheck-command: ""` (follow-up mypy)

สถานะจริง ณ 2026-11-03 16:28 UTC: 4 run ล่าสุดบน `main` **failure** ที่ขั้น Ruff — `scripts/assertion_key.py`: `EXE001 Shebang is present but file is not executable`, `RUF100 Unused noqa directive` (2 บรรทัด) ส่วน security jobs ผ่าน

Sources: `.github/workflows/ci.yml`, `.github/workflows/check.yml`, `scripts/check.sh`, platform-ci-workflows `.github/workflows/ci-python.yml` @ `87dc5e1c` (step names), `gh run list -R bookchaowalit-backend/platform-api-gateway`, `gh run view --log-failed` (latest main run)

## Open questions

- ต้องการให้ deploy รอ CI green หรือไม่ (ตอนนี้ deploy `e2bd3ba7` 16:21 UTC เกิดหลัง run แดงของ `e653535`/`8481507`)
