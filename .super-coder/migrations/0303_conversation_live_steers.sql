-- 0303 — conversation live steers.
-- Decision #496: a queued browser message can be delivered into the chat's
-- running native turn (Codex ``turn/steer``) instead of waiting for the next
-- one. The outbox cannot name that turn (its run must be the message's own),
-- so this table is the durable record of which running turn took which
-- message, and of a delivery whose result is not yet known. Codex accepting
-- ``turn/steer`` only reserves the input: the turn takes it at its next model
-- request, and a turn that ends first (Stop) never reads it. Only the
-- harness's own record of the exact turn, matched by the steer's client
-- reference, proves it was taken.
--   sending      the request may have reached the harness; the outbox row is
--                held ``claimed`` and is never re-queued by lease expiry.
--   acknowledged the harness accepted it for the exact turn; still held and
--                still ``queued`` until the turn shows it took it.
--   delivered    the turn's record holds it; the message ends with that turn
--                and is never sent again.
--   declined     the harness refused it, or the finished turn's complete
--                record proves it never read it; it waits for the next turn
--                as before, and is never steered again.
--   unknown      delivery could not be proven either way; it is not resent.
-- Instance truth like the outbox it sits beside: the snapshot carries it.

BEGIN;

CREATE TABLE IF NOT EXISTS conversation_steers (
    message_id      INTEGER PRIMARY KEY
                    REFERENCES conversation_messages(message_id),
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
    run_id          INTEGER NOT NULL REFERENCES conversation_runs(run_id),
    state           TEXT NOT NULL DEFAULT 'sending'
                    CHECK (state IN ('sending','acknowledged','delivered',
                                     'declined','unknown')),
    client_ref      TEXT NOT NULL CHECK (length(client_ref) BETWEEN 1 AND 255),
    detail          TEXT CHECK (detail IS NULL OR length(detail) <= 2000),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    resolved_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_conversation_steers_run
    ON conversation_steers(run_id, state);

COMMIT;
