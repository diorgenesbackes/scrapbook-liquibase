LOCK TABLE scrapbook.processing_jobs IN ACCESS EXCLUSIVE MODE;
LOCK TABLE scrapbook.cleanup_jobs IN ACCESS EXCLUSIVE MODE;
LOCK TABLE scrapbook.audit_entries IN SHARE MODE;

DO $rollback$
DECLARE
    checkpoint jsonb := obj_description('scrapbook.foundation_signature()'::regprocedure::oid, 'pg_proc')::jsonb;
BEGIN
    IF checkpoint->>'generation' IS DISTINCT FROM 'f10-story-004-media-recovery'
        OR checkpoint->'signatures'->>'f10-story-004-media-recovery'
            IS DISTINCT FROM scrapbook.foundation_signature() THEN
        RAISE EXCEPTION 'Catálogo incompatível com a reversão da recuperação de mídias.';
    END IF;

    IF EXISTS (SELECT 1 FROM scrapbook.processing_jobs WHERE is_historical)
        OR EXISTS (SELECT 1 FROM scrapbook.cleanup_jobs WHERE artifact_version_id IS NOT NULL)
        OR EXISTS (
            SELECT 1 FROM scrapbook.audit_entries
            WHERE area = 'records' AND action IN ('media.history', 'media.redrive', 'media.reopen', 'media.cleanup')
        ) THEN
        RAISE EXCEPTION 'A reversão descartaria evidências ou configuração da recuperação de mídias.';
    END IF;
END;
$rollback$;

REVOKE UPDATE (state, attempt_count, next_attempt_at, completed_at, last_error_code, lease_token, lease_until,
    artifact_version_id, updated_at, version)
    ON TABLE scrapbook.cleanup_jobs FROM scrapbook_media_operator;

REVOKE UPDATE (state, deleted_at, updated_at, version)
    ON TABLE scrapbook.storage_objects FROM scrapbook_media_operator;

REVOKE UPDATE (state, error_code, updated_at, version)
    ON TABLE scrapbook.file_variants FROM scrapbook_media_operator;

REVOKE UPDATE (state, attempt_count, next_attempt_at, completed_at, last_error_code, lease_token, lease_until,
    confirmation_message_id, confirmation_correlation_id, confirmed_at, retry_cycle, updated_at, version)
    ON TABLE scrapbook.processing_jobs FROM scrapbook_media_operator;

REVOKE UPDATE (processing_state, updated_at, version)
    ON TABLE scrapbook.files FROM scrapbook_media_operator;

REVOKE INSERT ON TABLE
    scrapbook.processing_jobs,
    scrapbook.file_variants,
    scrapbook.processed_messages,
    scrapbook.cleanup_jobs,
    scrapbook.audit_entries
FROM scrapbook_media_operator;

REVOKE SELECT (id) ON TABLE scrapbook.events FROM scrapbook_media_operator;
REVOKE SELECT (id, records_events_id, format, state, confirmed_at) ON TABLE scrapbook.records FROM scrapbook_media_operator;
REVOKE SELECT (upload_sessions_records_id, upload_sessions_events_id, upload_sessions_idempotent_operations_id,
    state, terminal_at, request_correlation_id) ON TABLE scrapbook.upload_sessions FROM scrapbook_media_operator;
REVOKE SELECT (id, idempotent_operations_events_id, idempotent_operations_records_id, operation, state, completed_at)
    ON TABLE scrapbook.idempotent_operations FROM scrapbook_media_operator;

REVOKE SELECT ON TABLE
    scrapbook.files,
    scrapbook.storage_objects,
    scrapbook.file_variants,
    scrapbook.processing_jobs,
    scrapbook.processing_attempts,
    scrapbook.cleanup_jobs,
    scrapbook.outbox_messages,
    scrapbook.processed_messages
FROM scrapbook_media_operator;

REVOKE USAGE ON SCHEMA scrapbook FROM scrapbook_media_operator;

DROP INDEX scrapbook.ix_processing_jobs_historical_eligible;

ALTER TABLE scrapbook.cleanup_jobs
    DROP CONSTRAINT ck_cleanup_jobs_artifact_version,
    DROP COLUMN artifact_version_id;

ALTER TABLE scrapbook.processing_jobs DROP COLUMN is_historical;

SELECT scrapbook.checkpoint_catalog('f10-story-004-media-recovery', 'f10-story-001-media-preparation', TRUE);
