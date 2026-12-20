-- Expire content in place: message IDs, event sequence numbers, run and wake
-- references remain durable. A redaction is a one-way exception to the usual
-- immutable-content triggers, and leaves a timestamp for restart and audit.
BEGIN;

ALTER TABLE conversation_messages ADD COLUMN content_expired_at TEXT;
ALTER TABLE conversation_events ADD COLUMN content_expired_at TEXT;
ALTER TABLE conversations ADD COLUMN title_created_at TEXT;
ALTER TABLE conversations ADD COLUMN session_bound_at TEXT;
ALTER TABLE conversations ADD COLUMN retired_through_sequence INTEGER NOT NULL DEFAULT 0
    CHECK (retired_through_sequence>=0);
ALTER TABLE conversation_runs ADD COLUMN errors_expired_at TEXT;

-- Legacy titles may have been renamed much later than chat creation.
UPDATE conversations
SET title_created_at=COALESCE((
    SELECT e.created_at FROM conversation_events e
    WHERE e.conversation_id=conversations.conversation_id
      AND e.event_type IN ('conversation.created','conversation.renamed','conversation.updated')
      AND json_type(e.payload,'$.title')='text'
    ORDER BY e.sequence DESC LIMIT 1
),created_at)
WHERE title IS NOT NULL;

-- A chat may have been created long before its first native dispatch.
-- Anchor its native content to the earliest matching trigger when available.
UPDATE conversations SET session_bound_at=COALESCE((
    SELECT m.created_at FROM conversation_runs r
    JOIN conversation_messages m ON m.message_id=r.trigger_message_id
    WHERE r.conversation_id=conversations.conversation_id AND
      (r.harness_session_before=conversations.harness_session_ref
       OR r.harness_session_after=conversations.harness_session_ref)
    ORDER BY COALESCE(julianday(m.created_at),0),r.run_id LIMIT 1
),created_at)
WHERE harness_session_ref IS NOT NULL;

CREATE TRIGGER trg_conversations_retention_insert
AFTER INSERT ON conversations
WHEN (NEW.title IS NOT NULL AND NEW.title_created_at IS NULL)
  OR (NEW.harness_session_ref IS NOT NULL AND NEW.session_bound_at IS NULL)
BEGIN
  UPDATE conversations SET
    title_created_at=CASE WHEN NEW.title IS NOT NULL
      THEN COALESCE(NEW.title_created_at,NEW.created_at) END,
    session_bound_at=CASE WHEN NEW.harness_session_ref IS NOT NULL
      THEN COALESCE(NEW.session_bound_at,NEW.created_at) END
  WHERE conversation_id=NEW.conversation_id;
END;

CREATE TRIGGER trg_conversations_title_age
AFTER UPDATE OF title ON conversations
WHEN NEW.title IS NOT OLD.title
BEGIN
  UPDATE conversations SET title_created_at=
    CASE WHEN NEW.title IS NOT NULL THEN datetime('now') END
  WHERE conversation_id=NEW.conversation_id;
END;

CREATE TRIGGER trg_conversations_session_age
AFTER UPDATE OF harness_session_ref ON conversations
WHEN NEW.harness_session_ref IS NOT OLD.harness_session_ref
BEGIN
  UPDATE conversations SET session_bound_at=
    CASE WHEN NEW.harness_session_ref IS NOT NULL THEN
      CASE WHEN NEW.session_bound_at IS NOT OLD.session_bound_at
        THEN NEW.session_bound_at ELSE NEW.last_activity_at END
    END
  WHERE conversation_id=NEW.conversation_id;
END;

-- Native cleanup consumes this ownership evidence and the existing run refs
-- and transcript paths. No native content is copied here.
CREATE TABLE conversation_retired_sessions (
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
    session_ref TEXT NOT NULL,
    retired_at TEXT NOT NULL,
    PRIMARY KEY (conversation_id,session_ref)
);

-- Upload records keep the creation clock even when an agent changes mtime.
-- The short-lived sweep fence is runtime coordination, not snapshot state.
CREATE TABLE conversation_upload_records (
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
    filename_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (conversation_id,filename_hash)
);
CREATE TABLE conversation_upload_sweeps (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(conversation_id)
);

CREATE INDEX idx_retention_messages ON conversation_messages(
    COALESCE(julianday(created_at),0),message_id
) WHERE content_expired_at IS NULL;
CREATE INDEX idx_retention_events ON conversation_events(
    COALESCE(julianday(created_at),0),event_id
) WHERE content_expired_at IS NULL;
CREATE INDEX idx_retention_titles ON conversations(
    COALESCE(julianday(title_created_at),julianday(created_at),0),conversation_id
) WHERE title IS NOT NULL;
CREATE INDEX idx_retention_sessions ON conversations(
    COALESCE(julianday(session_bound_at),julianday(created_at),0),conversation_id
) WHERE harness_session_ref IS NOT NULL;
CREATE INDEX idx_retention_boot ON conversation_boot_snapshots(
    COALESCE(julianday(bound_at),0),conversation_id
);
CREATE INDEX idx_retention_run_errors ON conversation_runs(
    COALESCE(julianday(ended_at),0),run_id
) WHERE errors_expired_at IS NULL AND (error_detail IS NOT NULL OR error_code IS NOT NULL) AND ended_at IS NOT NULL;
CREATE INDEX idx_retention_outbox_errors ON conversation_outbox(
    COALESCE(julianday(COALESCE(dispatched_at,created_at)),0),outbox_id
) WHERE last_error IS NOT NULL;
CREATE INDEX idx_retention_steer_details ON conversation_steers(
    COALESCE(julianday(COALESCE(resolved_at,created_at)),0),message_id
) WHERE detail IS NOT NULL;
CREATE INDEX idx_retention_wake_receipts ON engine_wake_receipts(conversation_message_id);

DROP TRIGGER trg_conversation_messages_immutable;
CREATE TRIGGER trg_conversation_messages_immutable
BEFORE UPDATE OF message_id, conversation_id, sender_kind, sender_ref, message_kind,
    idempotency_key, request_hash, caused_by_message_id, created_at
ON conversation_messages
BEGIN
  SELECT RAISE(ABORT, 'conversation message identity and content are immutable');
END;

CREATE TRIGGER trg_conversation_messages_expire
BEFORE UPDATE OF body,content_expired_at ON conversation_messages
WHEN NOT (
    OLD.content_expired_at IS NULL AND NEW.content_expired_at IS NOT NULL
    AND COALESCE(julianday(NEW.content_expired_at)>=COALESCE(julianday(OLD.created_at),0)+30,0)
    AND NEW.body='[Expired conversation content]'
    AND NEW.state IN ('completed','failed','cancelled')
)
BEGIN
  SELECT RAISE(ABORT, 'conversation message identity and content are immutable');
END;

-- Explicit allowlist of structural evidence. Arbitrary nested objects, keys,
-- error strings, command lines and native payloads can contain transcript text.
-- Usage counts and process identities remain available to existing consumers.
CREATE VIEW conversation_retention_event_metadata AS
SELECT e.event_id,
  json_patch(
    (SELECT json_group_object(key,CASE WHEN key='requested_at' AND type='text'
        THEN datetime(value) ELSE value END) FROM json_each(e.payload)
     WHERE
       (type IN ('integer','real','true','false') AND key IN (
         'message_id','request_message_id','queue_position','run_id','exit_code',
         'shell_id','route_contract_version','attempt','version',
         'context_tokens','context_window','tokens_before','tokens_after','trigger_tokens',
         'requested_at','pid','start_ticks','process_group_id','indeterminate',
         'omitted','root_alive','still_running','reconciled','proven','starred'
       ))
       OR (type='text' AND (
         (key='requested_at' AND datetime(value) IS NOT NULL)
         OR (key='scope' AND value IN ('request','turn','subagent','compaction'))
         OR (key='cause' AND value IN ('operator','threshold','idle','harness'))
         OR (key='trigger' AND value IN ('auto','manual','unknown'))
         OR (key='segment' AND value IN ('answer','reasoning'))
         OR (key='queue_state' AND value IN ('accepted','queued','running','completed','failed','cancelled'))
         OR (key='outcome' AND value IN ('succeeded','failed','cancelled','unknown'))
         OR (key IN ('state','status') AND value IN ('idle','queued','running','waiting','error','closed',
                'completed','failed','cancelled','succeeded','unknown','interrupted','leased','starting'))
         OR (key='interrupt_evidence' AND value IN ('native','operator'))
       ))),
    CASE
      WHEN e.event_type='assistant.delta' THEN json_object('text','')
      WHEN e.event_type='usage' THEN json_object(
        'tokens', json((SELECT json_group_object(key,value)
          FROM json_each(e.payload,'$.tokens')
          WHERE type IN ('integer','real') AND key IN (
            'totalTokens','total_tokens','total','inputTokens','input_tokens','input',
            'outputTokens','output_tokens','output','cachedInputTokens','cached_input_tokens',
            'cache_read_input_tokens','cache_creation_input_tokens','cache_read_tokens',
            'cache_write_tokens','inputOther','inputCacheRead','inputCacheCreation',
            'reasoningOutputTokens','reasoningTokens','reasoning_tokens','reasoning','cache_read','cache_write',
            'total_cost_usd','cost','cacheRead','cacheWrite'
          ))),
        'split', json((SELECT json_group_object(key,value)
          FROM json_each(e.payload,'$.split')
          WHERE type IN ('integer','real') AND key IN ('input','cache_read','cache_write','output')))
      )
      WHEN e.event_type IN ('run.process.snapshot','run.process.ended') THEN json_object(
        'observed_at',datetime(json_extract(e.payload,'$.observed_at')),
        CASE e.event_type WHEN 'run.process.snapshot' THEN 'processes' ELSE 'children' END,
        json((SELECT json_group_array(json_object(
          'pid',CAST(json_extract(p.value,'$.pid') AS INTEGER),
          'start_ticks',CAST(json_extract(p.value,'$.start_ticks') AS INTEGER),
          'ppid',CAST(json_extract(p.value,'$.ppid') AS INTEGER),
          'process_group_id',CAST(json_extract(p.value,'$.process_group_id') AS INTEGER),
          'age_s',CAST(json_extract(p.value,'$.age_s') AS REAL)
        )) FROM (
          SELECT value FROM json_each(e.payload,CASE e.event_type WHEN 'run.process.snapshot'
            THEN '$.processes' ELSE '$.children' END)
          WHERE type='object' LIMIT 128
        ) p))
      )
      ELSE '{}'
    END
  ) AS payload
FROM conversation_events e;

DROP TRIGGER trg_conversation_events_append_only_update;
CREATE TRIGGER trg_conversation_events_append_only_update
BEFORE UPDATE ON conversation_events
WHEN NOT (
    OLD.content_expired_at IS NULL AND NEW.content_expired_at IS NOT NULL
    AND COALESCE(julianday(NEW.content_expired_at)>=COALESCE(julianday(OLD.created_at),0)+30,0)
    AND NEW.event_id IS OLD.event_id
    AND NEW.conversation_id IS OLD.conversation_id
    AND NEW.sequence IS OLD.sequence AND NEW.event_type IS OLD.event_type
    AND NEW.payload_version IS OLD.payload_version
    AND NEW.message_id IS OLD.message_id AND NEW.run_id IS OLD.run_id
    AND NEW.created_at IS OLD.created_at
    AND NEW.payload=(SELECT payload FROM conversation_retention_event_metadata WHERE event_id=OLD.event_id)
)
BEGIN
  SELECT RAISE(ABORT, 'conversation events are append-only');
END;

COMMIT;
