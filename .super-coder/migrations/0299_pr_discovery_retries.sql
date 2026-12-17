-- 0299 — pr discovery retries.
-- Retain only eligible PR identities with unreadable heads as the discovery
-- watermark advances. Like the watermark, this is runtime-derived state.

BEGIN;

CREATE TABLE IF NOT EXISTS pr_discovery_retries (
    repository TEXT NOT NULL REFERENCES pr_discovery_watermarks(repository),
    pr_number  INTEGER NOT NULL CHECK (pr_number>0),
    PRIMARY KEY (repository, pr_number)
);

COMMIT;
