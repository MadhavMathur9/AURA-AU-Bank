# AURA (AU-Guide) API & Module Contracts (v1)

All JSON is UTF-8. Public endpoints are CORS-allowlisted; admin endpoints require
`Authorization: Bearer <Cognito JWT>` (or `ADMIN_DEV_TOKEN` when `ADMIN_AUTH_MODE=dev`).

## Public

### `POST /v1/query` → `text/event-stream`
Request:
```json
{ "session_id": "opaque-client-uuid", "query": "<=1000 chars",
  "language_pref": "auto | en | hi-Deva | hi-Latn",
  "history": [{ "role": "user|assistant", "content": "..." }] }
```
SSE events (each `event: <name>\ndata: <json>\n\n`), in order:

| event | data |
|---|---|
| `meta` | `{ turn_id, route, detected_language, cache_hit, pii_warning: string\|null, ai_generation_enabled }` |
| `token` | `{ text }` (repeated; markdown, may contain tables; citation markers rendered as `[1]`, `[2]` ...) |
| `citation` | `{ index, chunk_id, url, title, heading_path, effective_date }` |
| `chips` | `{ kind: "suitability"\|"support", chips: [{ id, label, query?, url? }] }` |
| `done` | `{ turn_id, latency_ms, refusal: bool, grounded: bool }` |
| `error` | `{ code, message }` (terminal) |

Routes: `SINGLE_INFO`, `MULTI_HOP_COMPARE`, `SECURE_ESCALATION`, `OUT_OF_SCOPE`,
plus `KILL_SWITCH_SEARCH`, `LOW_CONFIDENCE` (refusal) and `GUARDRAIL_BLOCKED` in `meta.route`/audit.

### `POST /v1/voice/transcribe` (multipart, field `audio`, webm/opus ≤ 60 s, ≤ 2 MB)
→ `{ "transcript": "...", "detected_language": "en|hi-Deva|hi-Latn", "pii_masked": bool }`

### `POST /v1/feedback`
`{ "turn_id": "uuid", "helpful": bool, "reason": "optional <=200 chars" }` → `{ "ok": true }`

### `GET /v1/widget-config`
```json
{ "config_version": 1,
  "branding": { "primary": "#6D2077", "accent": "#F37021", "title": "AURA", "logo_text": "AU" },
  "starter_chips": [{ "label": "...", "query": "..." }],
  "ai_generation_enabled": true,
  "support_links": [{ "label": "...", "url": "https://..." }],
  "disclaimer": "..." }
```

## Admin (`/v1/admin/*`, JWT protected)

| Method & path | Body | Response |
|---|---|---|
| `GET /v1/admin/crawl/status` | – | `{ active_index_version, versions: [...], runs: [...] }` |
| `POST /v1/admin/crawl/trigger` | `{ "max_pages"?: int }` | `{ status: "started" }` |
| `POST /v1/admin/reindex-url` | `{ "url": "https://www.au.bank.in/..." }` | `{ status, url, doc_id, chunks, elapsed_ms, cache_invalidated }` |
| `POST /v1/admin/index/rollback` | `{ "target_version"?: int }` | `{ active_index_version, previous }` |
| `GET /v1/admin/kill-switch` | – | `{ ai_generation_enabled }` |
| `PUT /v1/admin/kill-switch` | `{ "ai_generation_enabled": bool }` | `{ ai_generation_enabled }` |
| `GET /v1/admin/content-gaps?limit=100` | – | `{ items: [content_gaps rows] }` |
| `GET /v1/admin/conflicts?resolved=false` | – | `{ items: [conflict_alerts rows] }` |
| `POST /v1/admin/conflicts/{alert_id}/resolve` | – | `{ ok: true }` |

## Crawler ↔ Backend (Python)

```python
# crawler/indexer.py
async def reindex_single_url(pool: asyncpg.Pool, url: str, embedder) -> dict
    # -> {"status": "updated"|"unchanged"|"removed"|"failed", "url", "doc_id", "chunks", "product_line"}
# crawler/worker.py
async def run_full_crawl(pool: asyncpg.Pool, trigger_type: str = "manual_full",
                         max_pages: int | None = None, embedder=None) -> str  # run_id
```
`pool` is an `asyncpg` pool connected as `au_crawler_rw`. Embeddings are produced by
`au_common.embeddings.get_embedder()` and stored as pgvector text literals.

## Widget DOM events (no raw user text)
`au_ai_citation_clicked {turn_id, index, url}`, `au_ai_escalated {turn_id, route}`,
`au_ai_language_switched {from, to}` dispatched on the `<au-ai-assistant>` host
with `bubbles: true, composed: true`.
