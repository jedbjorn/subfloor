-- 0306 — agent native launch provenance.
-- Intent: retain content-free native launch identity with the existing run ledger.

BEGIN;

-- Content-free launch provenance, independent of the run's evidence lifetime.
-- Shared receipts are diagnostic. Only NativeStores grants disposal authority.
ALTER TABLE run_agents ADD COLUMN native_launch_json TEXT
    CHECK (native_launch_json IS NULL OR json_valid(native_launch_json));

COMMIT;
