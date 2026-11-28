-- Evolui a F10-STORY-001 para distinguir o histórico e habilitar a recuperação operacional.
-- Requer a role provisionada no bootstrap. A coluna usa a constante false para os trabalhos existentes.
-- O índice é criado na mesma transação do ALTER, sob lock da tabela. Reversão em rollback/002-media-recovery.sql.
ALTER TABLE scrapbook.processing_jobs
    ADD COLUMN is_historical boolean NOT NULL DEFAULT FALSE;

ALTER TABLE scrapbook.cleanup_jobs
    ADD COLUMN artifact_version_id text,
    ADD CONSTRAINT ck_cleanup_jobs_artifact_version CHECK (
        artifact_version_id IS NULL OR (action = 'delete_object' AND btrim(artifact_version_id) NOT IN ('', 'null'))
    );

CREATE INDEX ix_processing_jobs_historical_eligible
    ON scrapbook.processing_jobs (kind, is_historical, next_attempt_at, id)
    WHERE confirmed_at IS NOT NULL AND state IN ('pending', 'reconciling', 'running');

GRANT USAGE ON SCHEMA scrapbook TO scrapbook_media_operator;

GRANT SELECT (id) ON TABLE scrapbook.events TO scrapbook_media_operator;
GRANT SELECT (id, records_events_id, format, state, confirmed_at) ON TABLE scrapbook.records TO scrapbook_media_operator;
GRANT SELECT (upload_sessions_records_id, upload_sessions_events_id, upload_sessions_idempotent_operations_id,
    state, terminal_at, request_correlation_id) ON TABLE scrapbook.upload_sessions TO scrapbook_media_operator;
GRANT SELECT (id, idempotent_operations_events_id, idempotent_operations_records_id, operation, state, completed_at)
    ON TABLE scrapbook.idempotent_operations TO scrapbook_media_operator;

GRANT SELECT ON TABLE
    scrapbook.files,
    scrapbook.storage_objects,
    scrapbook.file_variants,
    scrapbook.processing_jobs,
    scrapbook.processing_attempts,
    scrapbook.cleanup_jobs,
    scrapbook.outbox_messages,
    scrapbook.processed_messages
TO scrapbook_media_operator;

GRANT INSERT ON TABLE
    scrapbook.processing_jobs,
    scrapbook.file_variants,
    scrapbook.processed_messages,
    scrapbook.cleanup_jobs,
    scrapbook.audit_entries
TO scrapbook_media_operator;

GRANT UPDATE (processing_state, updated_at, version)
    ON TABLE scrapbook.files TO scrapbook_media_operator;

GRANT UPDATE (state, attempt_count, next_attempt_at, completed_at, last_error_code, lease_token, lease_until,
    confirmation_message_id, confirmation_correlation_id, confirmed_at, retry_cycle, updated_at, version)
    ON TABLE scrapbook.processing_jobs TO scrapbook_media_operator;

GRANT UPDATE (state, error_code, updated_at, version)
    ON TABLE scrapbook.file_variants TO scrapbook_media_operator;

GRANT UPDATE (state, deleted_at, updated_at, version)
    ON TABLE scrapbook.storage_objects TO scrapbook_media_operator;

GRANT UPDATE (state, attempt_count, next_attempt_at, completed_at, last_error_code, lease_token, lease_until,
    artifact_version_id, updated_at, version)
    ON TABLE scrapbook.cleanup_jobs TO scrapbook_media_operator;

SELECT scrapbook.checkpoint_catalog('f10-story-001-media-preparation', 'f10-story-004-media-recovery');
