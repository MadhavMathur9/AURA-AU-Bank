# Threat Model: AURA (AU-Guide)

## System Scope
AURA consists of a FastAPI backend (`backend/`), an async crawler/indexer (`crawler/`), shared utilities (`common/au_common/`), a Shadow-DOM `<au-ai-assistant>` widget (`widget/`), and a React operations dashboard (`admin-ui/`), backed by PostgreSQL (`pgvector`, FTS, `pg_trgm`) and Valkey. Test corpora and scripts (`demo_site/`, `real_snapshot/`, `eval/`) do not ship to production.

## Actors
- **Anonymous customer:** Unauthenticated visitor calling `/v1/query`, `/v1/voice/transcribe`, `/v1/feedback`, `/v1/widget-config`.
- **Crawled origin:** External web server or PDF source fetched by `crawler/`. Treated as untrusted for SSRF, resource amplification, and prompt injection.
- **Embedding host page:** Host website embedding `<au-ai-assistant>` with non-secret attributes (`api-base`, `mode`, `lang`).
- **Operations admin:** Authenticated bank operator calling `/v1/admin/*` via `admin-ui/` (Cognito JWT in `staging`/`prod`).

## Protected Assets
- **Credentials:** `OPENAI_API_KEY` (Secrets Manager `au-guide/openai-api-key`), AWS SSO/IAM credentials, `DATABASE_URL_RW`/`ADMIN`, `ADMIN_DEV_TOKEN`, `SESSION_HASH_SALT`.
- **Customer PII:** Card numbers, PAN, Aadhaar, OTP/PIN/CVV/passwords, phone, email, and UPI IDs in queries, feedback, transcripts, logs, and `audit_turns`.
- **Index & grounding integrity:** `documents`, `chunks`, `index_versions`, `widget_configs`, Valkey FAQ cache.
- **Compute & API budget:** OpenAI/Bedrock spend and backend/Postgres/Valkey availability.

## Enforced Controls
1. **Admin auth (`backend/app/security/auth.py`, `backend/app/config.py`):** `ADMIN_AUTH_MODE=dev` is rejected in `get_settings()` and `require_admin()` whenever `env.strip().lower() != "dev"`; `/docs` and `/openapi.json` are disabled outside `dev`; Cognito unknown-`kid` JWKS refreshes enforce a `60s` cooldown.
2. **Public API limits (`backend/app/main.py`, `backend/app/api/deps.py`):** ASGI `BodySizeLimitMiddleware` rejects oversized JSON/multipart payloads before parsing; `rate_limit_ip` runs ahead of body parsing; `X-Forwarded-For` is trusted only when the immediate peer matches `trusted_proxy_cidrs`. Public queries run under least-privilege `au_query_ro` (`002_roles.sql`), and `scripts/migrate.py` refuses dev password fallbacks outside local `dev`.
3. **PII & guardrails (`backend/app/security/pii_scrubber.py`, `backend/app/security/guardrails.py`, `backend/app/engine/pipeline.py`):** `scrub()` redacts credentials and PII before model calls, cache writes, `audit_turns`, and `turn_feedback`. Client-supplied `history` passes through `guardrails.check_input()`, drops client-authored `assistant` turns on fresh sessions, and escapes XML delimiters. `CitationVerifier` and `grounding_score()` verify numeric claims and citations prior to output.
4. **Crawler containment (`crawler/discover.py`, `crawler/fetcher.py`, `crawler/worker.py`, `crawler/parser_pdf.py`):** Custom `httpcore` network backend rejects private/loopback/link-local DNS answers and pins TCP connections to validated public IPs; headless JS rendering intercepts subresource routes against allowed hosts and public IPs; redirects block `http://` downgrades and `userinfo@`; gzip sitemaps (`10 MiB`), HTTP responses, PDF pages (`400`) / text (`1.5M` chars), chunk counts (`400`), `Crawl-delay` (`30s`), and `max_pages` are bounded; cross-URL canonicals verify reciprocity.
5. **Frontend isolation (`widget/`):** Shadow-DOM rendering uses Preact VNodes with zero `innerHTML`/`eval`, `safeHref` filtering, `SHA-384` SRI on CDN scripts, and `credentials: 'omit'`.
