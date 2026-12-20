-- Least-privilege roles. Passwords are injected by the migration runner from env
-- (AU_CRAWLER_RW_PASSWORD / AU_QUERY_RO_PASSWORD) via psql variables.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'au_crawler_rw') THEN
        CREATE ROLE au_crawler_rw LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'au_query_ro') THEN
        CREATE ROLE au_query_ro LOGIN;
    END IF;
END $$;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM au_query_ro;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM au_crawler_rw;

-- Crawler / admin write role: full DML on content tables, append-only on audit.
GRANT SELECT, INSERT, UPDATE, DELETE ON
    index_versions, documents, chunks, crawl_runs, conflict_alerts, widget_configs
    TO au_crawler_rw;
GRANT SELECT ON audit_turns, content_gaps, turn_feedback TO au_crawler_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO au_crawler_rw;

-- Public query role: read-only content, insert-only telemetry.
GRANT SELECT ON index_versions, documents, chunks, widget_configs TO au_query_ro;
GRANT INSERT ON audit_turns, content_gaps, turn_feedback TO au_query_ro;
-- Feedback needs to look up the redacted query of the rated turn (no raw PII stored).
GRANT SELECT (turn_id, redacted_query, route_taken) ON audit_turns TO au_query_ro;
