-- 0300 — remove the Cartographer shell flavor.
--
-- The engine no longer ships a Cartographer template. Existing Cartographer
-- shells get the ordinary shell delete (is_deleted=1) and lose the flavor, so
-- nothing — prompt refresh, pack regrant, the skill and default-model views —
-- can find a flavor whose template is gone. Rows stay in place so foreign keys
-- from messages, sessions and other shared records keep resolving. The
-- singleton guard, launch defaults and skill pack go with the flavor.

BEGIN;

UPDATE shells
SET is_deleted = 1,
    flavor = NULL
WHERE flavor = 'cartographer';

DROP TRIGGER IF EXISTS trg_singleton_cartographer;

DELETE FROM flavor_defaults WHERE flavor = 'cartographer';

DELETE FROM flavor_skills WHERE flavor = 'cartographer';

COMMIT;
