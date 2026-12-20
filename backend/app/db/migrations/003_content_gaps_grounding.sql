-- Allow grounding_failed trigger_reason in content_gaps on existing schemas.
DO $$
DECLARE
    cname TEXT;
BEGIN
    SELECT conname INTO cname
    FROM pg_constraint
    WHERE conrelid = 'content_gaps'::regclass
      AND contype = 'c'
      AND pg_get_constraintdef(oid) LIKE '%trigger_reason%';
    IF cname IS NOT NULL THEN
        EXECUTE format('ALTER TABLE content_gaps DROP CONSTRAINT %I', cname);
    END IF;
    ALTER TABLE content_gaps
        ADD CONSTRAINT content_gaps_trigger_reason_check
        CHECK (trigger_reason IN ('low_confidence_refusal', 'negative_feedback', 'grounding_failed'));
END $$;
