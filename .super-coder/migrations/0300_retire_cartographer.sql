-- 0300 — retire the Cartographer shell flavor.
--
-- The engine no longer ships a Cartographer: the repository catalogue (dr_*),
-- its automated remap hooks and hourly refresh, extractors, and the map
-- commands stay, with no dedicated owning shell. This converges every
-- installation on that state without destroying anything:
--
-- * Existing Cartographer shells are soft-deleted (is_deleted=1), the same
--   supported retirement the GUI's shell delete performs. Their rows, memory,
--   identity entries, messages, conversations, archives and worktrees stay
--   untouched as history; every launch, picker and addressing path already
--   filters on is_deleted.
-- * The singleton guard has nothing left to guard.
-- * Launch defaults and the shared skill pack for the retired flavor are
--   role configuration, not shell history; with no template to launch they
--   would only resurface a dead flavor in the Default Models and skill views.
--
-- Rebuild from an older snapshot reloads those rows after this ledger entry
-- is stamped, so shell_factory.retire_flavors() repeats the same convergence
-- after the snapshot load (rebuild) and during update reconciliation.
-- Idempotent: a re-run changes nothing.

BEGIN;

UPDATE shells
SET is_deleted = 1
WHERE flavor = 'cartographer'
  AND COALESCE(is_deleted, 0) = 0;

DROP TRIGGER IF EXISTS trg_singleton_cartographer;

DELETE FROM flavor_defaults WHERE flavor = 'cartographer';

DELETE FROM flavor_skills WHERE flavor = 'cartographer';

COMMIT;
