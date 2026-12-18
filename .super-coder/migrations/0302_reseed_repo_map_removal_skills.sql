-- 0302 — reseed the skills that pointed at the removed repository map.
-- onboard and spec_authoring now find a repo's docs with `git ls-files`;
-- engine_database, fork_skill_design, self_update and web_search drop their
-- map mentions. No schema change; a full-body UPSERT by name keeps skill_id
-- and grants. Idempotent.
BEGIN;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'engine_database',
  'Admin-only map of Subfloor''s private instance database, schema, tables, backups, snapshots, rebuild path, SQL diagnosis, and repair boundaries.',
  'substrate',
  NULL,
  0,
  '# engine_database — inspect and repair the control plane

Admin only. The boot `ENGINE MAINTENANCE` block names the active engine floor
and private instance-state directory. Resolve the canonical database again
before any repair:

```bash
python3 .super-coder/scripts/instance_state.py active-database .super-coder
```

Require the printed absolute path to sit under the boot''s private instance
state. The private directory owns the live `shell_db.db` plus WAL/SHM sidecars,
local control-plane snapshot, verified backups, relocation receipt, maintenance
lease, and DB-generation evidence. A product database remains the fork
application''s concern.

## Source and rebuild model

In the Subfloor source repository, `.super-coder/schema.sql` is the current
baseline and `.super-coder/migrations/*.sql` are ordered, ledger-tracked deltas.
Installed downstream floors materialize the same engine source. `sc rebuild`
creates a candidate from that source plus the private instance snapshot,
verifies it, and publishes only through the maintenance cutover. Load
`engine_migrations` before changing the baseline or migrations and `snapshot`
before serializing instance content.

## Data model

| Surface | Storage |
|---|---|
| Shell core | `shells` — role, flavor, mandate, system prompt, current state, active session/archive identity |
| Seed and L&S | `shell_identity_entries` — capped identity entries with retirement |
| Decisions | `shell_decisions` — append-only decisions and supersession links |
| Narrative | `shell_memory_archives` — per-session narrative |
| Planning | `roadmap`, `feature_blockers`, `projects`, `project_shells`, `spec_tasks` |
| Documents | `documents` — revisioned spec/doc bodies and freeze state |
| Flags | `flags` — open/resolved work linked to features |
| Skills | `skills`, `flavor_skills`, `shell_skills`, `resolved_shell_skills` |
| Coordination | message, wake, conversation, Sprint, PR-subscription, and liveness tables |

Normal reads and writes still use `sc mem` and bounded APIs. The table map is
for diagnosis, migration authoring, and recovery—not ordinary shell work.

## SQL and mutation boundary

`sc sql` is the Admin read-only diagnostic lane and remains available from the
host Admin seat when the API is down. `sc sql-rw` is an overt escape hatch and
must refuse outside a named procedure satisfying all of these gates:

- managed runtime stopped;
- exclusive maintenance lease held;
- WAL-safe backup verified before mutation;
- exact canonical target independently matched;
- candidate and ledger verified before publication;
- restart health and rollback evidence retained.

Prefer the typed maintenance command (`sc migrate`, `sc rebuild`, `sc update`,
`sc rollback`, or the named recovery procedure) over direct SQL. Keep external
calls outside transactions. A path mismatch, unresolved private state,
conflicting legacy/private copies, failed backup, or absent authority stops the
operation with the runtime down.

## Recovery routing

- API down, database healthy: use host Admin `sc health`, `sc logs`, and
  read-only `sc sql`, then restore the managed service with `sc restart` /
  `subfloor restart`.
- Migration or rebuild work: load `engine_migrations` and require its backup,
  candidate, ledger, and restart receipts.
- Snapshot or render repair: load `snapshot`; do not hand-edit serialized or
  rendered state.
- Update/rollback failure: load `self_update`; preserve the engine/database
  generation pair.
- Ambiguous or damaged canonical state: keep the runtime stopped and present
  the exact database, backup, generation, and relocation evidence to the FnB.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'fork_skill_design',
  'Design and maintain DB-canonical fork-local skills that describe the fork''s real systems, tools, testing seats, and core processes. Planner-only; use when a capability needs durable shell guidance without becoming global doctrine.',
  'substrate',
  NULL,
  0,
  '# fork_skill_design — describe fork capabilities

Use a fork-local skill when shells need durable knowledge specific to this
repository, stack, host, VM, deployment surface, database, or core fork
process. Keep global skills limited to Subfloor itself, supplied tools and
testing environments, and core Subfloor processes.

## Discover the real capability

Read the repository''s docs, tracked configuration, declared dev-kit hooks, and current
readiness evidence before drafting. Identify:

- the capability and the shells that need it;
- its tracked declaration or owning source;
- the seat, host, VM, service, or database it reaches;
- readiness states and evidence locations;
- authority, recovery, and data-tenancy boundaries; and
- one observable success receipt.

Pass = every operational claim names evidence available in this fork. Do not
infer package managers, test policy, credentials, hosts, or deployment steps.

## Apply the purpose test

Keep a line only when it explains this fork, a supplied tool or testing
environment, or a core fork process. Use an imperative only when variation
would break shared state, authority, compatibility, or recovery. Remove generic
planning, coding, API, test, database, deployment, VM, and troubleshooting
method.

## Draft and persist

Write a Planner-owned draft with a lowercase underscore name and
`common: false`:

```yaml
---
name: repo_capability
description: State the capability and when it fires.
category: substrate
common: false
---
```

Describe locations, commands, states, boundaries, and receipts. A testing-seat
skill identifies the runner, fixtures, reach, readiness, and evidence; it does
not choose assertions. A VM or host skill identifies the supplied control
surface and reset boundary; it does not invent a lifecycle. A deployment or
database skill records the fork''s tracked procedure and authority; it does not
teach generic deployment or SQL technique.

Persist and grant through the supported DB-canonical surface:

```bash
sc skill put --file <path/to/SKILL.md>
sc skill grant <skill_name> <shell>...
sc skill list
```

`put` succeeds only after DB, local snapshot, flat catalogue, and managed skill
projections reconcile. Naming a standard shell changes its shared flavor pack;
naming a Bespoke shell changes only that shell; `flavor:<name>`, the spelling
`sc skill list` prints, changes a flavor pack directly, including one with no
shell. Creation grants nothing.

Frontmatter values in a draft are read as YAML scalars: a quoted description
is stored without its quotes, a bare one is taken whole, and the stored line
is what every projection renders.

Planner owns fork-local skill operations via the API lane: on a launched seat
every `sc skill` verb runs through the engine API, the single writer, with
identical validation and persistence; if the API is down they refuse rather
than write the DB directly. `sc skill list` shows each
row''s category so a redraft can carry the existing metadata forward.

## Update, retire, and recover

```bash
sc skill put --file <path/to/SKILL.md>
sc skill revoke <skill_name> <shell>...
sc skill rm <skill_name>
```

Retry the exact command after fixing a reported snapshot, render, or projection
path. Pass = the full persistence receipt returns and the projected body
matches `sc skill list` plus the intended grant. On a launched seat the same
receipt names which of the four layers (DB, snapshot, flat render,
projection) is still outstanding. `rm` is only for
fork-local names; retire an upstream skill with `sc skill retire <name>` and
restore it with `sc skill unretire <name>`. The retire list is instance-local
state and rides `sc update`; it is never committed.

Keep fork-local skill bodies on the supported `sc skill` surface; do not place
them under engine assets, regenerate the engine seed for them, or set them
common.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'onboard',
  'One-time, FnB-supervised ingest of a repo''s EXISTING docs/specs into the DB + roadmap backfill — the only time content flows file→DB. Run once after first-run orientation on a fork with existing documentation. Planning shell''s job.',
  'substrate',
  NULL,
  0,
  '# onboard — ingest the repo''s existing docs (once, with the FnB)

Run once, after first-run orientation, on a fork that has existing documentation —
FnB-supervised. Brings the repo''s *existing* docs into the DB so the GUI shows
real content and the roadmap reflects what''s already there. This is the ONE
legitimate file→DB direction; after it the DB owns content and the flow is
DB→flat only — re-importing = drift. `<self>` = your shell_id.

## 1. List what exists — the tracked docs, not a blind walk
```
git ls-files -- ''*.md'' ''*.mdx'' ''*.rst''
```
These are the repo''s real docs (README, `docs/`, `specs/`, guides); git lists
only tracked files, so ignored scratch and build output stay out. NEVER
ingest `_sc` dirs — those are OUR render output.

## 2. Read + classify, with the FnB
Read each doc; decide together:
- **spec** = describes a feature / planned work -> tie to a roadmap feature.
- **doc** = reference / guide / overview (README, CONTRIBUTING) -> general, no
  feature.
Skip noise (changelogs, license, vendored docs) unless the FnB wants it.

All writes below go through `sc mem` to durable shared control-plane state; the
import never touches the app DB.

## 3. Backfill the roadmap
Create one feature per coherent area/initiative the docs imply; status by how
built it is: `shipped` = done + documented, `near_term`/`brainstorm` = planned.
```
sc mem roadmap add "…" --status shipped --summary "…"
```

## 4. Ingest into `documents` (DB owns the body)
`--body-file` reads the real file straight into the body — no pasting:
```
# general doc (no feature):
sc mem doc add "README" --kind doc --body-file ./README.md --render-path docs_sc/readme.md
# a feature''s spec (link it):
sc mem doc add "…" --kind spec --feature <id> --body-file ./path/to/spec.md --render-path specs_sc/….md
```
Spec describes shipped work -> freeze it: `sc mem doc freeze <document_id>`.

## 5. Persist
Each confirmed `sc mem` write is live in the shared control plane immediately -> the GUI''s
Docs/Roadmap tabs reflect the import as you go. Flat `_sc` copies + git commit
= an admin/GUI publish step, not part of onboarding.

## 6. The host''s original files — three exits (optional; coexist by default)
The DB now holds the canonical copy; renders go to `_sc/`, so originals never
collide. Offer the FnB:
- **freeze** — leave the original files as-is (default).
- **archive** — move them to an abandoned branch, drop from `main`.
- **delete** — remove them (the DB has them).

## Stance
Ingest once. After onboarding: author via the shell/GUI, render DB→flat. NEVER
edit the flat files or re-import them.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'self_update',
  'Update the Subfloor engine in place with sc update; use when an update is available or an engine change just merged in the source repo. In a fork it fetches + materializes new code + migrations; in the source repo it reconciles the tracked engine. All memory intact; sound rollback. The shell hands off to its own next boot.',
  'substrate',
  'sc update',
  0,
  '# self_update — laying a new floor under your own feet

The local shell updates its own substrate — no external rebuild. All state lives
in the DB and engine code is read live each session, so a code-only update
touches no data; a schema change applies as an in-place migration, never a
destructive rebuild. `current_state`, narrative, decisions, flags, seed, and
L&S all carry across. This is succession for the substrate: you handing off to
you.

## In the source repo

The procedure below is written for a tracking fork. In the Subfloor source
repo (your boot''s PROJECT vs ENGINE section says you are upstream) the engine
is tracked source, so there is nothing to fetch, materialize, or pin: after an
engine change merges, sync the main checkout with `origin/main`, then run
`sc update`, which reconciles the tracked engine and its managed catalogue in
place. Steps 1, 3, 4, and 6 apply as written; step 5 has nothing to commit,
because the engine arrived by merge and `.sc-state/engine.ref` is not the
delivery unit here.

## When

- An engine update is available and you choose the moment — no external race.
- The running prompt + schema were read at the old boot -> reboot after the
  update; they refresh only on the far side.

## Procedure

1. **Clean tree first.** `git -C <repo> status` -> clean. Commit, PR, or
   discard any prior update''s output BEFORE running again — a fresh `sc update`
   on top of a stranded one stacks two engine bumps into one diff. Glance at
   `current_state` + make it true for now (the snapshot captures it).

2. **Run.** `sc update` — fetches the Subfloor engine from its upstream remote
   (named `super-coder` in existing forks),
   materializes it into the gitignored `.super-coder/` dir (engine = dependency,
   not fork source), pins the new upstream SHA in `.sc-state/engine.ref`
   (prior saved as `engine.ref.prev`), backs up the live DB, applies pending
   migrations in place, syncs the skills catalogue, re-grants common skills,
   wires the git hooks, re-snapshots the live state.
   - `sc update --no-fetch` = reconcile against the current working tree
     (offline / dev); engine + `engine.ref` unchanged.
   - Missing-remote error -> `git remote add super-coder <subfloor-url>`.

3. **Verify.** `sc verify` — headless boot proof: shells, memory, granted
   skills intact + schema current. Wrong count -> `sc rollback` (below).
   - Then `sc render && sc render-check` before step 5. `sc update` re-renders
     from the live DB, which can skip a change the new engine shipped (e.g. a
     skill body) — only `render-check`''s hermetic rebuild surfaces it. A red
     render-check here = a local mirror to regenerate. Pipeline + guard details:
     `snapshot` skill.

4. **Record the crossing.** Append a narrative entry — identity event for a
   shell that updates its own floor. Note what changed + write the handoff.

5. **Let the engine land the repin.** In a fork, `sc update` (and every
   `sc launch` / `sc restart`) commits the engine-managed files — `sc`,
   `.sc-state/engine.ref`, `.sc-state/engine.source`, the managed `.gitignore`
   block — to the `subfloor/repin` PR, merges it and fast-forwards main. Never
   stage those by hand; a `⚠ repin:` warning names what to fix and the next
   launch retries. Snapshot SQL and `_sc` renders remain ignored beneath
   `.sc-state/local/`; never force-add them. In the source repo, commit the
   reconciled tree on a branch as usual.

6. **Reboot** the session -> boot onto the new floor.

## Rolling back a bad update

`sc rollback` = sound pair-restore. Engine code is read live and a migration
exists because new code expects the new schema — restoring only the DB strands
new code on the old schema, so rollback restores both:

1. backs up the current (post-bad-update) DB first, under its own
   `prerollback` prefix so it is never mistaken for a pre-update restore point
   — rollback is itself reversible. Where that copy is *written* is an ordered,
   fail-closed choice: `$SC_DB_BACKUP_DIR` when set and writable, else
   `~/db_backups/<repo-name>/` (keyed by this fork''s repo dir name — distinct
   from any `db_backups/` dir the fork''s app keeps at its repo root), else the
   gitignored repo-local `.sc-state/db_backups/`. Pruning keeps the five newest
   backups per lifecycle prefix per directory, so classes never evict each
   other;
2. restores the DB from the newest pre-update backup found across *every*
   candidate directory, not just the currently writable one — the writable
   destination can change between update and rollback, and discovery must not
   hide a restore point behind it;
3. re-materializes the engine at `.sc-state/engine.ref.prev` + restores
   `engine.ref`.

Whole-restore, not per-step schema reversal. Only data written between update
and rollback is lost (seconds, in practice). Reboot afterwards; commit the
restored `.sc-state/` if the rolled-back floor should persist.

## The contract you rely on

Every schema change AFTER a fork exists ships as a migration file
(`migrations/NNNN_*.sql`), never an edit to `schema.sql` — a baseline edit
reaches fresh clones but never an existing fork; the migration ledger carries
the delta. Authoring engine changes (source repo): structural change -> new
migration file, additive where possible.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'spec_authoring',
  'Planner spec procedures; load before you create a feature, write or revise a spec, set acceptance criteria, or freeze and document one. Holds the feature/spec/doc model, posture-then-challenge, the acceptance feasibility walk (also for a spec entering a Sprint), the spec contract, and the revise, move, freeze, document, and retire commands.',
  'workflow',
  NULL,
  0,
  '# spec_authoring — from objective to resolved contract

## Features, specs, and docs

A feature is a `roadmap` row, alive from `brainstorm` onward. Specs
(`documents`, kind `spec`) hang off the feature, ordered by `seq`; a feature
may hold several unfrozen specs at once, and freezing one never gates the
others. A spec is **shipped** when frozen, **active** when unfrozen with rows
in `spec_tasks`, otherwise **backlog**. The **doc** (kind `doc`) is the
feature''s readable face, written when its first spec ships. Bodies live in
the DB; never author a loose `.md` as the canonical copy.

Every feature belongs to a work-stream (`projects`). On every feature create,
spec author, or spec update, assess it in the same act: `sc mem get projects`;
a new feature -> `sc mem roadmap add "<title>" --project <shortname>`;
ungrouped -> `sc mem roadmap project <feature_id> <shortname>`; no fit ->
`sc mem project add <shortname> "<title>" --purpose "…"` then assign. Ask the
FnB only when several streams fit. Quick fixes need no feature.

## Posture, then challenge

Before writing: `sc mem get documents`, `sc mem get decisions`, and the repo''s
own docs (`git ls-files -- ''*.md''` lists them). A spec that touches a
recorded decision honors it or supersedes it explicitly
with `sc mem decision "…" --parent <id>`; never silently re-decide.
Documentation is the preferred account of intended posture; when it is absent,
ambiguous, or plausibly stale, verify the narrow code path and name that
fallback in the spec. Documentation and code disagree -> surface both to the
FnB; do not pick one as truth.

Walk the proposed workflow end to end. Challenge contradictions, missing
boundaries, hidden assumptions, audience mismatches, partial failure,
concurrent use, permissions, and the unhappy path. Ask the FnB to resolve
anything that could change implementation or acceptance; a deferral belongs in
Out of Scope with the boundary it leaves behind. The conversation is input;
the spec is the resolved contract: settled FnB decisions sit beside the clause
they govern, and an unconfirmed suggestion is never promoted to a requirement.

## Acceptance feasibility

Every acceptance criterion must be testable and achievable by the shells who
will carry it: a named seat, a named action, an observable result. Specs
derail when a Developer discovers mid-Sprint that nothing on hand can prove
success, so settle the proof path before handing a spec to implementation.
Two seats are always in play — the Developer proving behavior during
implementation, and a post-deploy check in Dev or an alpha production
environment — and between the `drive_browser` skill and the fork''s VM seats
(`remote_seats`, plus any fork-declared seat) a proof path nearly always
exists, even when it is not yet configured. Missing or unconfigured resources
are a prerequisite to raise with the FnB and resolve or deliberately defer,
never grounds to narrow the claim silently, label inference as proof, or leave
the gap for the Developer to find.

Before committing acceptance criteria or handing a spec to implementation,
walk each criterion through these questions in order. Apply this to new specs,
substantive revisions, and existing specs entering a Sprint.

1. **Can we meet it with available resources?** Name the environment, tools,
   access, data, people, and time needed, and establish what is available now.
   A hoped-for capability is an unresolved prerequisite, not a test plan; a
   seat that exists but is not yet configured for this check is a prerequisite
   to surface and discuss with the FnB, not a reason to drop the criterion.
2. **What evidence is worth obtaining?** Separate directly proven success
   from inferred success. Weigh the value of direct proof against its cost;
   assess how accurately success can be inferred from available tests and
   observations, naming assumptions, blind spots, and residual uncertainty.
   Choose and justify the evidence level with the FnB when it changes the
   acceptance promise. Never label inference as proof or demand direct proof
   merely because it sounds stronger. Evidence choices do not waive the
   correctness, authorization, or tenancy requirements themselves.
3. **Is post-implementation verification practical in Dev?** Describe the
   setup, action, observable result, and cleanup on the actual available seat.
   Bound the effort and state what that environment can and cannot establish;
   mocks or a Dev pass do not prove behavior beyond their demonstrated reach.
4. **Can the FnB supply the missing proof?** Consider concrete privileged
   console commands run by the FnB in cooperation with shells during or after
   the Sprint. Specify the target, commands, expected evidence, shell role,
   cleanup, and timing; confirm FnB participation before depending on it.
   Distinguish Sprint completion from any pending post-Sprint acceptance, and
   keep unperformed checks explicitly pending.
5. **Is a privileged process still justified?** Only if direct proof remains
   required and the preceding paths are insufficient, consider implementing a
   narrowly scoped privileged process. State why it is worth building, its
   exact operations and authority, lifetime, cleanup, and verification path.
   Resolve that scope with the FnB before adding it to implementation; a
   verification gap is not authority to build general privileged tooling.

Record the result in `## Acceptance Criteria`: for each criterion, give the
claim, required evidence level and rationale, verification method and seat,
owner and timing, prerequisites, and observable pass condition. Keep this
proportional to the work; a compact table is sufficient. Unavailable required
proof -> resolve the prerequisite, agree a narrower claim or justified
inference, or defer the criterion explicitly before releasing dependent work.
If feasibility breaks during implementation, return to the FnB and the normal
spec revision/Sprint rebind procedure before expanding verification scope.
Do not keep adding code to chase an acceptance claim the resources cannot prove.

## The spec contract

Every new spec and every substantive revision of an unfrozen spec carries:

| section | holds |
|---|---|
| `## Current Posture` | related systems and behavior before the change; documents and decisions consulted; code paths read because documentation was missing, ambiguous, or stale |
| `## Scope` → `### In Scope` / `### Out of Scope` | what this delivery adds, changes, or removes; what it deliberately excludes and the boundary retained ("not in this delivery", never "never") |
| design sections | synthesized FnB decisions and rationale beside the requirement they constrain |
| `## Acceptance Criteria` | per-criterion evidence choice, feasibility, verification method, owner, timing, prerequisites, and observable pass condition from Acceptance feasibility above |
| `## Anticipated User Activity` | `### Vocabulary`, `### Expected Activity`, `### Reach`, `### Audience and Assurance`, `### Data Tenancy`, `### Beyond Intention`; about 60 lines at most |

Vocabulary roster: Valid Privileged User, Valid User, Visitor, Future
Potential User, System, Shell, Unexpected Participant. Audience postures:
Unknown, Authenticated, Operational, Technical, Administrator. Separate process
curation (how much explanation a surface needs) from safety hardening
(correctness, validation, authorization, tenancy, safe failure — never waived
by expertise). Soft vocabulary, hard invariants: write anticipated activity,
Unexpected Participant, Beyond Intention, Reach, and tenancy; never threat
model, attack, adversary, exploit, abuse case, vulnerability, breach,
privilege escalation, exfiltration, or malicious. Internal-only features still
carry the section.

Author with
`sc mem doc add "<title>" --kind spec --feature <id> --body-file ./draft.md --render-path specs_sc/<slug>.md`;
`--seq` auto-advances. Body format: the `themed_markdown` skill.

## Revise, freeze, document

Unfrozen -> edit in place: `sc mem doc edit <document_id> --body-file ./draft.md`
(also `--title`, `--render-path`); no new row, no seq bump. Frozen -> title
and body are refused; open a new spec under the same feature; only
`--render-path` still moves. When a new era makes a feature''s history
misleading: create the fresh feature with its work-stream, run
`sc mem doc move <document_id> --feature <target>` (atomic across the spec,
its tasks, and document-linked decisions; refuses frozen, doc-kind, terminal,
or Sprint-bound), re-read under the target, then retitle the old feature and
set its truthful terminal status.

On the dev''s docs-pending flag: `sc mem doc freeze <document_id>`; read the
shipped code, not the spec, and write
`sc mem doc add "<feature> — how it works" --kind doc --feature <id> --body-file ./draft.md --render-path docs_sc/<slug>.md`;
then `sc mem flag close <flag_id> --notes "Spec frozen; doc <id> written → docs_sc/<slug>.md"`.
Until that close, shipped + open flag is the truthful interim state.

When a successor replaces a document, retire the old one with
`sc mem doc retire <id> [--superseded-by <id>]` — metadata about the document,
never an edit to it, so a frozen body stays untouched while readers are pointed
at what is current (`--undo` reverses a wrong id).',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'web_search',
  'Search the web through the engine (`sc search`, Tavily). Use when a task needs current facts, docs, release notes, or error text you cannot find in the repo or your own knowledge. The key lives on the host; you only need your shell token.',
  'substrate',
  'sc search',
  1,
  '# web_search — look it up through the engine

`sc search` is the one web search verb every shell has, on every harness.
It posts your query to the engine API with your own bearer token; the host
calls Tavily with the instance''s API key and returns the results. The key never
reaches a shell, and a sandboxed shell needs no network egress.

## When to search

- A fact that changes: a library''s current API, a release note, a CLI flag, a
  version''s known bug, an error message you cannot explain from the code.
- Before guessing at an external service''s protocol or a package''s behaviour.
- Never for anything the repo or your own memory already answers.

## The verb

```bash
sc search "<query>"                      # 5 results + a short synthesized answer
sc search "<query>" --max 10             # 1..20 results
sc search "<query>" --depth advanced     # deeper crawl, slower
sc search "<query>" --json               # raw payload: answer, results[] (title, url, snippet, score)
```

Output is a numbered list: title, URL, snippet. Treat snippets as leads, not
proof — open the URL that matters (`curl -sL <url>` or your harness''s fetch
tool) before you rely on it, and cite the URL in what you write.

## When it fails

Every failure names its cause and carries no secret:

| Message starts with | Meaning | Do |
|---|---|---|
| `web search is not configured` | no key on this instance | Tell the FnB: set it in the GUI → **Scripts → Web Search**. Do not work around it with a key of your own. |
| `Tavily rejected the API key` | the stored key is invalid or revoked | Tell the FnB to rotate it in the same GUI card. |
| `Tavily plan usage limit` / `rate limit` | quota exhausted | Stop searching; say so; continue from what you have. |
| `Tavily unreachable` | host network failure | Retry once later; then surface it. |
| `the engine API is required` | your shell is not API-wired | Boot via the launcher with the server up. |

Search results are not persisted anywhere by the engine. What you learn goes
where any other finding goes: the narrative, a decision, or the work itself.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

COMMIT;
