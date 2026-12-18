-- 0301 — remove the repository map's leftover engine-DB tables.
--
-- The repo map is gone: no command, hook, schedule or boot section reads or
-- writes dr_* any more. Its live data sat in a separate map database; these
-- engine-DB copies only remained so a pre-split snapshot could load. Drop
-- them with their indexes. Nothing is carried over.

BEGIN;

DROP INDEX IF EXISTS idx_dr_filepath_role;
DROP INDEX IF EXISTS idx_dr_filepath_lang;
DROP INDEX IF EXISTS idx_dr_dependency_mgr;

DROP TABLE IF EXISTS dr_repo;
DROP TABLE IF EXISTS dr_filepath;
DROP TABLE IF EXISTS dr_section;
DROP TABLE IF EXISTS dr_dependency;
DROP TABLE IF EXISTS dr_env;

COMMIT;
