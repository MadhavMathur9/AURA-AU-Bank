-- AU-Guide core schema (Aurora PostgreSQL Serverless v2 / local pgvector)
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- 1. Index Versions (Blue-Green Rollback)
CREATE TABLE IF NOT EXISTS index_versions (
    version_id SERIAL PRIMARY KEY,
    status VARCHAR(20) NOT NULL CHECK (status IN ('building', 'active', 'archived', 'rolled_back')),
    created_at TIMESTAMPTZ DEFAULT NOW(),
    activated_at TIMESTAMPTZ,
    notes TEXT
);
-- At most one active version at any time.
CREATE UNIQUE INDEX IF NOT EXISTS uq_index_versions_single_active
    ON index_versions (status) WHERE status = 'active';

-- 2. Crawled Documents (HTML & 1-Hop PDFs)
CREATE TABLE IF NOT EXISTS documents (
    doc_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    index_version INT NOT NULL REFERENCES index_versions(version_id),
    canonical_url TEXT NOT NULL,
    source_url TEXT NOT NULL,
    doc_type VARCHAR(10) NOT NULL CHECK (doc_type IN ('html', 'pdf')),
    title TEXT,
    product_line VARCHAR(100),
    product_status VARCHAR(20) NOT NULL DEFAULT 'active' CHECK (product_status IN ('active', 'legacy')),
    effective_date DATE,
    content_hash CHAR(64) NOT NULL,
    http_status INT NOT NULL,
    last_crawled_at TIMESTAMPTZ DEFAULT NOW(),
    etag TEXT,
    last_modified TEXT,
    UNIQUE (index_version, canonical_url)
);

-- 3. Hierarchical Parent-Child Chunks
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    doc_id UUID NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    index_version INT NOT NULL REFERENCES index_versions(version_id),
    parent_chunk_id UUID REFERENCES chunks(chunk_id) ON DELETE CASCADE,
    is_parent BOOLEAN NOT NULL DEFAULT FALSE,
    heading_path TEXT,
    content TEXT NOT NULL,
    token_count INT NOT NULL,
    embedding VECTOR(1024),
    fts_vector TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('english', coalesce(heading_path, '') || ' ' || content)
    ) STORED,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS idx_chunks_fts ON chunks USING gin (fts_vector);
CREATE INDEX IF NOT EXISTS idx_chunks_trgm ON chunks USING gin (content gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_chunks_version_parent ON chunks (index_version, is_parent);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks (doc_id);

-- 4. Crawl Runs & Conflict/Stale Alerts
CREATE TABLE IF NOT EXISTS crawl_runs (
    run_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    trigger_type VARCHAR(20) NOT NULL CHECK (trigger_type IN ('scheduled_24h', 'manual_full', 'priority_url')),
    started_at TIMESTAMPTZ DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    status VARCHAR(20) NOT NULL,
    pages_discovered INT DEFAULT 0,
    pages_updated INT DEFAULT 0,
    pages_skipped_hash INT DEFAULT 0,
    failures_count INT DEFAULT 0,
    error_log JSONB DEFAULT '[]'::jsonb
);

CREATE TABLE IF NOT EXISTS conflict_alerts (
    alert_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    index_version INT NOT NULL REFERENCES index_versions(version_id),
    alert_type VARCHAR(30) NOT NULL CHECK (alert_type IN ('stale_404', 'outdated_tariff', 'numeric_conflict')),
    product_line VARCHAR(100),
    description TEXT NOT NULL,
    affected_urls JSONB NOT NULL,
    resolved BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- 5. Immutable Turn-Level Audit Ledger
CREATE TABLE IF NOT EXISTS audit_turns (
    turn_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    session_hash CHAR(64) NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    redacted_query TEXT NOT NULL,
    detected_language VARCHAR(15) NOT NULL,
    route_taken VARCHAR(30) NOT NULL,
    index_version INT NOT NULL,
    retrieved_chunk_ids UUID[] DEFAULT '{}',
    cited_urls TEXT[] DEFAULT '{}',
    prompt_version VARCHAR(30) NOT NULL,
    model_id VARCHAR(80) NOT NULL,
    guardrail_action VARCHAR(30) NOT NULL,
    grounding_score FLOAT,
    cache_hit BOOLEAN DEFAULT FALSE,
    latency_ms INT NOT NULL,
    response_hash CHAR(64) NOT NULL
);

CREATE OR REPLACE FUNCTION audit_turns_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_turns is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audit_turns_immutable ON audit_turns;
CREATE TRIGGER trg_audit_turns_immutable
    BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_turns
    FOR EACH STATEMENT EXECUTE FUNCTION audit_turns_immutable();

-- 6. Anonymized Content-Gap Analytics
CREATE TABLE IF NOT EXISTS content_gaps (
    gap_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    redacted_query TEXT NOT NULL,
    detected_intent VARCHAR(50),
    top_rerank_score FLOAT,
    trigger_reason VARCHAR(30) CHECK (trigger_reason IN ('low_confidence_refusal', 'negative_feedback', 'grounding_failed')),
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- Turn feedback (append-only; referenced by /v1/feedback)
CREATE TABLE IF NOT EXISTS turn_feedback (
    feedback_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    turn_id UUID NOT NULL,
    helpful BOOLEAN NOT NULL,
    reason VARCHAR(200),
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- 7. Versioned Widget & Runtime Config
CREATE TABLE IF NOT EXISTS widget_configs (
    config_version SERIAL PRIMARY KEY,
    is_active BOOLEAN DEFAULT FALSE,
    branding_json JSONB NOT NULL,
    starter_chips_json JSONB NOT NULL,
    confidence_threshold FLOAT NOT NULL DEFAULT 0.35,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

INSERT INTO widget_configs (is_active, branding_json, starter_chips_json, confidence_threshold)
SELECT TRUE,
       '{"primary": "#6D2077", "accent": "#F37021", "title": "AURA", "logo_text": "AU"}'::jsonb,
       '[{"label": "Savings account minimum balance", "query": "What is the minimum balance for AU savings accounts?"},
         {"label": "FD interest rates", "query": "What are the current fixed deposit interest rates?"},
         {"label": "Credit card charges", "query": "What are the charges on AU credit cards?"},
         {"label": "होम लोन ब्याज दर", "query": "AU होम लोन की ब्याज दर क्या है?"}]'::jsonb,
       0.35
WHERE NOT EXISTS (SELECT 1 FROM widget_configs);
