-- 0305 — run inbox ownership index.
-- Intent: bound the cross-run ownership check of agent inbox payloads.
-- Non-unique deliberately: older restores can contain ambiguous links, which
-- retention must detect and preserve instead of preventing the restore.

BEGIN;

CREATE INDEX IF NOT EXISTS idx_runs_inbox_message
    ON runs(inbox_message_id) WHERE inbox_message_id IS NOT NULL;

COMMIT;
