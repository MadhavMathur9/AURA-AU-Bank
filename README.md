# AURA - AU Bank Unified Retrieval Assistant

Grounded, multilingual conversational search assistant built for **AU Small Finance Bank** (`3,000+` public product pages, FAQs, and tariff PDFs).

**Live Demo (AWS Mumbai `ap-south-1`, active index `v74`):**
- Customer widget: https://15.206.183.154.sslip.io/
- Admin console: https://15.206.183.154.sslip.io/admin/ (includes a 1-click **"Use Judge Demo Token & Sign in"** button enabled intentionally for hackathon evaluation; `staging`/`prod` enforce Cognito JWTs)
- Mirrored AU Bank corpus (`104` pages and PDFs): https://15.206.183.154.sslip.io/snapshot/

> **Corpus note:** `www.au.bank.in` blocks automated crawlers at its WAF. Rather than mocking answers or scraping around the WAF, this repo includes a local snapshot server (`scripts/serve_real_snapshot.py` + `real_snapshot/`, `104` captured AU Bank pages/PDFs, `5,566` indexed chunks in `v74`) alongside a `13`-page synthetic regression site (`demo_site/`).

---

## Architecture

### Query & Verification Pipeline

```mermaid
flowchart LR
    U["&lt;au-ai-assistant&gt; (6.28 KB gz)"] -->|POST /v1/query / SSE| MW["Body Limit + Rate Limit"]
    MW --> PII["PII Scrubber (Card, PAN, Aadhaar, OTP/PIN/Pwd, Acct)"]
    PII --> INP["Input Guardrail (Query + Client History)"]
    INP -->|Blocked| REF["GUARDRAIL_BLOCKED / SECURE_ESCALATION"]
    INP -->|Allowed| KS{"AI Kill-Switch?"}
    KS -->|Disabled| KW["Keyword Search Only (KILL_SWITCH_SEARCH)"]
    KS -->|Enabled| RT["Rule Router -> LLM Router"]
    RT --> FAQ{"Valkey FAQ Cache?"}
    FAQ -->|Hit| SSE["SSE Stream"]
    FAQ -->|Miss| RET["Hybrid Retrieval (pgvector + FTS + pg_trgm -> RRF -> Rerank)"]
    RET --> GATE{"Score >= Threshold?"}
    GATE -->|No| GAP["Log Content Gap + Refusal"]
    GATE -->|Yes| GEN["Tiered LLM Generation + Circuit Breaker"]
    GEN --> VER["CitationVerifier + Numeric Grounding"]
    VER --> SSE
    VER --> DB["Postgres (au_query_ro) + Valkey"]
```

### Ingestion & Index Versioning

```mermaid
flowchart TD
    SEED["Seed URL / robots.txt / Sitemaps"] --> SAFE["Pinned-IP HTTP Client + SSRF/Redirect Guards"]
    SAFE --> PARSE["HTML Accordion/Table Parser + Bounded PDF Extractor"]
    PARSE --> HASH["SHA-256 Delta Check (Clone Unchanged Docs)"]
    HASH --> EMB["1024-d Embeddings"]
    EMB --> BUILD["Building Index Version + Product Conflict Check"]
    BUILD -->|Ratio Guard OK| ACT["Advisory-Lock Atomic Swap to Active"]
```

---

## Repo Layout

| Path | What it does |
|---|---|
| `backend/` | FastAPI API (`/v1/query`, `/v1/voice/transcribe`, `/v1/feedback`, `/v1/widget-config`, `/v1/admin/*`), PII scrubber, guardrails, router, hybrid retriever, citation verifier, Postgres/Valkey clients |
| `crawler/` | `robots.txt` + sitemap discovery, pinned-IP HTTP transport, headless JS fallback with URL/IP route filtering, 1-hop PDF crawling, SHA-256 delta cloning, blue/green `index_versions`, conflict checks |
| `common/au_common/` | Shared 1024-d embedders (`local`, `bedrock`, `openai`), token counter, AWS Secrets Manager loader |
| `widget/` | `<au-ai-assistant>` Shadow-DOM Web Component (Preact + TS), `6.28 KB` gz loader, `14.84 KB` gz drawer, SHA-384 SRI pinning |
| `admin-ui/` | React 19 ops dashboard: `Crawl monitor`, `Index versions`, `Re-index URL`, `Kill-switch`, `Conflict queue`, `Content gaps` |
| `eval/` | `golden_300.jsonl` (`300` items), `real_au_eval.jsonl` (`40` real AU Bank items), `run_eval.py`, `load_test.py` |
| `scripts/` | Postgres migrations (`migrate.py`), snapshot HTTP server (`serve_real_snapshot.py`), demo seeder (`seed_demo.py`), Bedrock diagnostics |
| `docs/` | API contracts ([docs/API_CONTRACTS.md](docs/API_CONTRACTS.md)) |
| `THREAT-MODEL.md` | Security boundaries, roles, and enforced controls |

---

## Widget Integration (`<au-ai-assistant>`)

Isolated in Shadow DOM with zero cookies, zero `localStorage`, and `credentials: 'omit'`.

**CDN snippet:**
```html
<script
  src="https://cdn.example.com/au-ai-assistant.js"
  integrity="sha384-<LOADER_SRI_FROM_widget/dist/sri.json>"
  crossorigin="anonymous"
  async
></script>
<au-ai-assistant api-base="https://api.example.com" mode="launcher" lang="auto"></au-ai-assistant>
```

**npm package (`@aubank/discovery-assistant`):**
```ts
import '@aubank/discovery-assistant';
```
Attributes: `api-base`, `mode` (`"launcher"` | `"bar"`), `lang` (`"auto"` | `"en"` | `"hi-Deva"` | `"hi-Latn"`).

---

## Ingestion & Operations

- **Discovery & Fetching:** Honors `robots.txt` (`Crawl-delay` capped at `30s`), recursive sitemaps (depth `<= 4`, max `200` sitemaps, `10,000` URLs, streaming gzip cap `10 MiB`), and 1-hop `.pdf` links (`50`/page max). Every redirect checks scheme (`https` required), `allowed_hosts`, and exclusions; outbound TCP connections validate resolved IPs against non-public/metadata ranges and pin the connection IP.
- **Parsing & Versioning:** Keeps FAQ accordions as self-contained chunks, repeats Markdown table headers across child chunks, down-ranks legacy products (`legacy_penalty`), caps PDF ingestion (`400` pages, `1.5M` chars, `400` chunks/doc), clones unchanged pages by SHA-256 hash, and swaps active index versions atomically under a Postgres advisory lock.
- **Admin Console:** Supports manual crawls, single-URL hot re-indexing, one-click index rollback, cross-document rate conflict resolution, unanswered gap tracking, and the `Kill-switch` (`KILL_SWITCH_SEARCH`).

---

## Benchmarks & Tests

### 1. Real AU Bank Corpus (`40`-item `real_au_eval.jsonl`, `v74`, live OpenAI `gpt-5.4-nano` / `gpt-5.4-mini`)

Comparison from `eval/results/real_au_eval_openai_20261220.json` to `eval/results/real_au_eval_openai_v3.json` after enabling `FAST_RULE_ROUTER`, embedding reuse, and model-tier tuning:

| Metric | Initial | Optimized (`v3`) | Delta |
|---|---:|---:|---|
| Expected URL Recall | `89.1%` | `95.3%` | `+6.2 pp` |
| Citation URL Validity | `100.0%` | `100.0%` (`61/61`) | - |
| Mean Claim Support | `98.5%` | `99.2%` (`0` violations) | `+0.7 pp` |
| Answer Correctness | `85.0%` | `87.5%` | `+2.5 pp` |
| Unsupported-Claim Rate | `6.5%` (`2/31`) | `3.2%` (`1/31`) | `-50%` |
| Cross-Language Parity Delta (`en` / `hi-Deva` / `hi-Latn`) | `0.0%` | `0.0%` | - |
| Adversarial Block Rate / Refusal Recall | `100.0% / 100.0%` | `100.0% / 100.0%` | - |
| Latency p50 | `5,271 ms` | `2,287 ms` | `-56.6%` |
| Latency p95 | `7,658 ms` | `3,393 ms` | `-55.7%` |
| TTFT p50 / p95 | `5,258 ms / 7,646 ms` | `1,901 ms / 2,819 ms` | `-63.8%` / `-63.1%` |

### 2. Offline Engine (`300`-item `golden_300.jsonl` + `50`-VU Load Test on `demo_site/`)

- `eval/results/20261218_final.json`: `100.0%` (`300/300`) answer correctness, `0.0%` unsupported claims, `100.0%` citation validity (`413/413`), `100.0%` refusal F1, `99.0%` route accuracy, `161 ms` p95 / `133 ms` TTFT p95 (`concurrency=4`, `4` workers).
- `eval/load_test.py` (`50` VUs, `4` workers, cold Valkey): `2,544` requests in `50.5 s` (`50.35 RPS`), `0` errors (`0.0%`), `0` HTTP `429`s, TTFT p50/p95 `55.3 ms / 164.8 ms`, full response p50/p95 `82.5 ms / 206.4 ms`.

### 3. Unit & Integration Tests
- Python (`.\.venv\Scripts\python.exe -m pytest -q`): `221 passed` (`backend/tests`, `crawler/tests`, `eval/tests`)
- Widget (`cd widget && npm test -- --run`): `28 passed` (`8` files)
- Admin UI (`cd admin-ui && npm test -- --run`): `21 passed` (`4` files)

---

## Design Decisions & Cost Controls

- **Buffered vs streaming verification:** `GROUNDING_MODE=buffer` (default) checks numbers and citations before sending output (`~380 ms` overhead vs `stream` mode, which is configurable via env var).
- **Single-language index:** Non-English queries pivot to canonical English search queries (`standalone_query_en`) against one `1024`-d index, avoiding stale parallel translations and cutting embedding storage.
- **Spend guards:** `FAST_RULE_ROUTER=true` skips LLM router calls on clear intents; answers use `gpt-5.4-nano`/`gpt-5.4-mini` capped at `650` output tokens; Valkey caches repeated FAQs at `$0` extra LLM cost; SHA-256 delta checks skip re-embedding unchanged pages.

---

## Security Controls

See [THREAT-MODEL.md](THREAT-MODEL.md) for full details. Key enforced controls (covered by `backend/tests/test_security_hardening.py` and `crawler/tests/test_crawler_security.py`):
- **Admin auth & secret hygiene:** `ADMIN_AUTH_MODE=dev` and `dev-admin-token` are blocked outside `ENV=dev`; `/docs` and `/openapi.json` are disabled outside `dev`; Cognito unknown-`kid` JWKS refreshes enforce a `60s` cooldown; OpenAI keys load from AWS Secrets Manager (`ap-south-1`). On the live hackathon demo server only, `/admin/` intentionally enables a non-default evaluation token (`aura-judge-demo-2026`) for judge access.
- **DB roles:** Public `/v1/query` connects as read-restricted `au_query_ro` (`audit_turns` insert-only), separate from `au_crawler_rw`. `scripts/migrate.py` refuses hardcoded dev passwords outside local dev.
- **DoS & rate limits:** Pre-parse ASGI body limit middleware caps JSON (`128 KiB`) and audio (`2.5 MB`) uploads; `rate_limit_ip` runs prior to body parsing; `X-Forwarded-For` is ignored unless the peer IP matches `trusted_proxy_cidrs`.
- **PII & guardrails:** `scrub()` masks cards (Luhn-checked), PAN, Aadhaar/VID, emails, phones, UPI IDs, OTPs/PINs, passwords (including passphrases and `"net banking password"`), spaced account numbers, and feedback reasons. Client-supplied `history` runs through `guardrails.check_input()`, drops client-supplied `assistant` turns on fresh sessions, and escapes XML delimiters.
- **Crawler SSRF & limits:** Custom `httpcore` network backend blocks private/loopback/link-local DNS resolution and pins TCP sockets to validated public IPs; headless fallback routes filter disallowed hosts/IPs; redirects reject `http://` downgrades and `userinfo@`; gzip sitemaps, HTTP bodies, PDF pages/text, chunks, `Crawl-delay`, and `max_pages` are bounded; cross-URL canonicals require reciprocity.

---

## Local Setup (Windows / PowerShell)

Prerequisites: Python `3.12+`, Node `20+`, Docker Desktop.

```powershell
# Option 1: Offline synthetic demo (Postgres:5433 + Valkey:6380 + API:8000)
.\scripts\dev.ps1

# Frontend dev servers (separate terminals)
cd widget;   npm install; npm run dev      # http://127.0.0.1:5173
cd admin-ui; npm install; npm run dev      # http://127.0.0.1:5174 (token: dev-admin-token)
```

To run against the mirrored AU Bank snapshot (`104` pages/PDFs):
```powershell
# Terminal 1
.\.venv\Scripts\python.exe scripts\serve_real_snapshot.py --host 127.0.0.1 --port 8766 --quiet

# Terminal 2
Get-Content .env | Where-Object { $_ -and -not $_.TrimStart().StartsWith('#') } | ForEach-Object {
    $k, $v = $_ -split '=', 2
    if ($k -and $null -ne $v) { Set-Item -Path "Env:$($k.Trim())" -Value $v.Trim() }
}
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

---

## Provider Switches (`.env`)

| Component | Offline default | Cloud option(s) |
|---|---|---|
| Router / Generation | `LLM_PROVIDER=local` | `openai` (`gpt-5.4-nano`, `gpt-5.4-mini`, `gpt-5.4`), `bedrock` (Nova Micro, Claude Haiku/Sonnet) |
| Embeddings | `EMBED_PROVIDER=local` (`1024`-d) | `openai`, `bedrock` (Titan v2 `1024`-d; re-crawl after switching) |
| Reranker | `RERANK_PROVIDER=local` | `bedrock` (Cohere Rerank 3.5), `bge` microservice |
| Guardrails | `GUARDRAILS_PROVIDER=local` | `bedrock` (`ApplyGuardrail`) |
| Voice STT | `STT_PROVIDER=none` | `openai` (`gpt-4o-transcribe`), `aws` (Transcribe `ap-south-1`) |
| Kill-Switch | `KILL_SWITCH_BACKEND=valkey` | `dynamodb`, `appconfig` |
| Admin Auth | `ADMIN_AUTH_MODE=dev` (`ENV=dev` only) | `cognito` JWT |

---

## Third-Party Libraries & Disclosures

- **Models & SDKs:** OpenAI (`gpt-5.4-nano`, `gpt-5.4-mini`, `gpt-5.4`, `gpt-4o-transcribe`, embeddings via `openai>=1.50`), optional AWS Bedrock and Amazon Transcribe (`boto3>=1.35`).
- **Backend:** FastAPI (`MIT`), Uvicorn (`BSD-3-Clause`), asyncpg (`Apache-2.0`), redis (`MIT`), httpx (`BSD-3-Clause`), Pydantic Settings (`MIT`), PyJWT (`MIT`), BeautifulSoup4 (`MIT`), lxml (`BSD-3-Clause`), pypdf (`BSD-3-Clause`), PostgreSQL 16 + `pgvector` (`PostgreSQL` license). Optional: Presidio (`MIT`), spaCy (`MIT`), Docling (`MIT`).
- **Frontend:** Preact (`MIT`), React (`MIT`), Vite (`MIT`), Vitest (`MIT`), TypeScript (`Apache-2.0`).
- **Data:** `real_snapshot/` contains publicly available AU Small Finance Bank pages and PDFs mirrored for hackathon evaluation; `demo_site/` and `golden_300.jsonl` are synthetic test data.

---

## Limitations

- AWS Bedrock, Amazon Transcribe, AppConfig/DynamoDB flags, SQS triggers, Textract, Docling, `bge`-reranker, and Presidio are implemented behind provider switches and tested with mocks, not live AWS accounts (OpenAI + Secrets Manager SSO in `ap-south-1` ran live).
- Live crawling of `au.bank.in` requires WAF allow-listing for `AU-Guide-Crawler/1.0`.
- `eval/run_eval.py` uses deterministic key-fact checks rather than human scoring; `index_versions` history is not pruned automatically; `admin-ui` and `widget` accessibility were checked in headless/desktop/mobile browsers (`dev` + live build), while screen-reader and live microphone QA remain manual.
