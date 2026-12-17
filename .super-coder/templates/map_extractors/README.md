# Map extractors — reference plug-ins

These are **reference** extractors. They are NOT run from here. Read the closest
reference, then author the adapted source at `.sc-state/map_extractors/<name>.py`
on a branch and land it through a reviewed PR. After the merge reaches the main
checkout, the launched Admin installs it there, only with:

```sh
sc map-extractor install ".sc-state/map_extractors/<name>.py"
```

Pass = output prints the canonical installed path + SHA-256 matching the
authored bytes. NEVER copy, move, redirect, or edit directly into another
checkout's `.sc-state/map_extractors/`.

The engine maps the generic 80% — files, languages, roles, dependencies, env
vars. Extractors add the semantic, per-repo dimensions the engine can't know
generically: HTTP **endpoints**, the app **DB schema**, UI **routes/components**.

## The contract

Each module defines one function:

```python
def extract(con, repo_root, cfg) -> str:
    ...
    return "N things"   # short summary for the map log
```

- `con` — the live **map db** connection (`.sc-state/local/map/map.db`). `dr_filepath` is
  already populated and committed when your extractor runs, so query it to find
  your inputs (don't re-walk the tree).
- `repo_root` — `pathlib.Path` to the repo root; read file bodies from here.
- `cfg` — the parsed `.sc-state/local/map/config.json` (dict). Per-extractor settings
  live under `cfg["extractors"]["<module_stem>"]` by convention.

Rules:
- **Inspect structure through the CLI.** Run `sc map-schema <dr_table>` before
  using unfamiliar columns; use `sc map-sql` only for data queries.
- **Own your table(s).** `DELETE` your rows then re-`INSERT` — the map is a
  derived cache, re-run on every `sc map`. Write only to the `dr_*` tables your
  dimension owns (`dr_endpoint`, `dr_db_table`/`dr_db_column`, `dr_route`,
  `dr_component`). Their columns are standardized in `map_schema.sql`.
- **Best-effort, not exhaustive.** Match the dominant pattern; expect to miss
  dynamically-registered routes, computed paths, ORM-built schemas. Return a
  count, and log (in the summary) anything you knowingly skipped — never imply
  100% coverage.
- **Never raise fatally.** Guard file reads/parses. `map_repo` rolls a failed
  plug-in's writes back and preserves the core map, but `sc map finalize` keeps
  Live map failed until the module succeeds.
- Files named `_*.py` are ignored (use for shared helpers), and `install`
  refuses them outright. The installer also requires the launched Admin
  (resolved from its token), a regular non-symlink file that is a direct child
  of its checkout's `.sc-state/map_extractors/`, valid UTF-8, exactly one
  top-level synchronous `extract(con, repo_root, cfg)` (no `*args`/`**kwargs`/
  keyword-only params), and a filename matching `[A-Za-z][A-Za-z0-9_]*.py`.

## What ships here

| File | Stack | Fills |
|---|---|---|
| `fastapi_endpoints.py` | FastAPI / Flask-style decorators | `dr_endpoint` |
| `sqlite_schema.py` | SQL `CREATE TABLE`/`VIEW` files | `dr_db_table`, `dr_db_column` |
| `sveltekit_routes.py` | SvelteKit filesystem routing | `dr_route`, `dr_component` |

Adopt the one(s) matching your repo; rename the `framework` label and the file
filter as needed. For an uncovered stack (Django URLs, Express, Spring, Rails),
read the closest reference and author the new match on a branch. After Admin
installs it, run `sc map`, verify rows through `sc map-schema` + `sc map-sql`, then
run `sc map finalize`; pass = every required row is `PASS` / `N/A`.
