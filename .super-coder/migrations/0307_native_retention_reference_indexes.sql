-- 0307 — native retention reference indexes.
-- Exact reference lookups must not scan unrelated turns under the retirement
-- transaction. Add covering lookup indexes; preserve existing ledger rows.
BEGIN;

CREATE INDEX IF NOT EXISTS idx_native_retention_chat_ref
    ON conversations(harness, harness_session_ref, conversation_id)
    WHERE harness_session_ref IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_native_retention_run_before
    ON conversation_runs(harness_session_before, conversation_id)
    WHERE harness_session_before IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_native_retention_run_after
    ON conversation_runs(harness_session_after, conversation_id)
    WHERE harness_session_after IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_native_retention_retired_ref
    ON conversation_retired_sessions(session_ref, conversation_id);

CREATE INDEX IF NOT EXISTS idx_native_retention_agent_ref
    ON run_agents(harness, session_ref)
    WHERE session_ref IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_native_retention_chat_busy
    ON conversation_runs(conversation_id)
    WHERE state IN ('leased','starting','running') OR process_pid IS NOT NULL;

COMMIT;
