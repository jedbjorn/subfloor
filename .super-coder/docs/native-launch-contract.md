# Native session launch ownership

Scope #854 wires the `sc job agent` and `sc job continue` supervisor to a
shared native launch lifecycle. Browser, terminal and other headless owners
can use the same helper. They have their own integration work ahead of them.
The 30 UTC day cutoff is inclusive and measured from original native creation.
The parent retention worker remains the sole deletion owner.

## Callable contract

`native_launch.py` exports these entry points:

```python
observed_version(harness: str, binary: str, env: Mapping[str, str],
                 cwd: Path, *, cancelled: Callable[[], bool] = lambda: False) -> str | None
stores_for_launch(engine: Path) -> NativeStores | None

prepare_launch(*, stores: NativeStores | None, harness: str,
               version: str | None, surface: str, owner_ref: str,
               cwd: Path, env: Mapping[str, str], started_at: datetime,
               session_ref: str | None = None, prior: dict | None = None,
               ownership_ref: str | None = None,
               route: StorageRoute | None = None, now=None,
               cancelled: Callable[[], bool] = lambda: False)
# Context manager yielding NativeLaunch.
# StorageRoute = Callable[[Path, Mapping[str, str]], dict[str, str]]

NativeLaunch.pass_fds -> tuple[int, ...]
NativeLaunch.env -> dict[str, str]
NativeLaunch.evidence(session_ref: str | None, *, native_path: Path | None = None,
                      now=None) -> dict

vibe_session_route(path: Path, env: Mapping[str, str], *,
                   session_prefix: str, enabled: bool) -> dict[str, str]
```

Call `observed_version` against the effective launch environment and executable.
The job supervisor applies `agent_scratch.environment` before both the version
probe and the actual launch.
It accepts a startup cancellation predicate, bounds combined stdout/stderr to
4 KiB and stops the probe's process group on cancellation, overflow or timeout.
An unavailable or unrecognized build leaves the launch in its existing
shared-coverage path. The job supervisor checks cancellation again before spawn.
Supply the original engine owner's stable identity (conversation ID, original
agent run ID, or minted terminal/headless launch ID) and timezone-aware launch
clock. `stores_for_launch` resolves the same instance namespace as the worker
without opening the engine DB. The caller must be in the same instance and
filesystem namespace as the retention worker. If the private state mount or
instance identity is unavailable, the helper reports shared coverage. A
previously tracked owned session fails closed if its allocation is unavailable.

An isolated `route` is an internal capability supplied by a launch owner after
verifying that the exact build's native storage can be separated from auth,
configuration, skills, hooks, telemetry and provider routing. The callback
receives a newly allocated, empty leased path and the existing process
environment. Return the effective environment with only the proven storage
controls changed. The owner must also establish that every native writer,
including children and servers, uses the route and can retain the lease.
Credentials must stay in their existing secure storage. Do not copy auth,
config, transcripts, or user files into the disposable directory. A callback
must never route an existing shared session into a new allocation.

Pass `launch.env` and `pass_fds=launch.pass_fds` to the process launch. Keep the
context open through process exit, descendant cleanup and `evidence()`. Any
writer that can outlive the supervisor must retain the descriptor or be fenced
by a proven lifetime owner. A new process that closes its inherited descriptor
requires that owner to remain alive until it has exited. The job supervisor
already stops its process group and tracked strays before collecting evidence.
The helper does not establish a new process containment mechanism on Darwin
or Linux. An isolated route cannot be activated until its writer lifetime is
proved on that platform.

Call `evidence()` with the exact emitted/pinned native reference (or `None` if
none was emitted). The helper matches it with bounded native birth metadata in
the leased store and binds exact reference, primary path and creation time.
If the reference is absent, only a single recoverable primary may be bound.
The durable index records the original owner, version, path, inode and clock.
A new process can recover a crashed unbound launch with the same exact ref.
Continuation reopens the existing allocation and verifies its primary and birth
before and after launch. A retired store, conflicting ref, changed version,
missing route, held lease or incompatible birth fails closed. Never refresh
birth on continuation or compaction. The optional `now` parameter supports
synthetic UTC cutoff tests.

`NativeStores` exposes these launch-facing methods in addition to the parent
`allocate`, `lease`, and `bind` interfaces:

```python
binding(harness: str, surface: str, owner_ref: str, *,
        session_ref: str | None = None, initialize: bool = False) -> Binding | None
bind_observed(lease: Lease, session_ref: str | None, *, now=None) -> Binding
recover_binding(store_id: str, session_ref: str, *, now=None) -> Binding
verify_binding(lease: Lease, binding: Binding, harness: str) -> Binding
```

`Binding` contains `store_id`, `version`, `session_ref`, `native_path` (relative
within the store), `created_at` (UTC epoch seconds), and `status`. A retired
binding remains a fence. Agent allocations are exclusive to the original root
registration identity, including when a restored ledger reissues its run ID.
Conversation owners can allocate a new family after an earlier family retires.
For a verified fresh route, `initialize=True` uses the parent's atomic index
publication and interrupted-first-use recovery. Lookup upgrades a recognized
older ownership index to version 4, then uses the indexed surface and owner
lookup, including tombstones.

## Real job launch coverage

The supervisor calls `prepare_launch` before spawning the harness, holds any
lease through native process cleanup, and records the returned receipt as an
immutable `native_launch` fact. Migration 0306 retains that metadata with the
run, independently of local result/evidence pruning. The shell uses the
owner-authenticated `GET /_sc/runs/{id}/native-origin` endpoint to recover the
original run, receipt and `ownership_ref` on continuation. The latter is the
root ID plus a digest of its shell ID and immutable registration key, generated
by `agent_owner_ref(run_id: int, owner_shell_id: int, registration_key: str) -> str`.
Pass the numeric root ID as `owner_ref` and this identity as `ownership_ref`.
The receipt continues to identify the numeric root, while the independent index
uses the registration identity. A fresh registration cannot inherit an old
numeric allocation. A legacy resume can reopen a numeric allocation only when
its immutable receipt names that exact store, subject to all normal fences.
An uncertain legacy allocation or conflicting native reference refuses a resume.
Existing registration also checks the
oldest lineage clock. Native birth evidence can shorten the admission window.
No shell code connects to the engine DB.

The `native_launch` receipt has `mode`, `owner_ref`, `harness`, `version`,
`session_ref`, `native_path`, `created_at`, `store_id`, `reason`, and `uncovered`.
The `shared` mode carries no disposal authority and no store ID. `native_path`
and native `created_at` are null when an exact artifact/birth was unavailable.
A shared reference predating a new root launch is stale and refuses continuation.
Malformed observed metadata preserves results and terminal delivery while
refusing an unverified continuation.
For verified shared artifacts, the helper checks the original ref and birth
before continuation. For Codex, the three UTC creation-date directories
(the launch date and its two neighbors) are the authoritative current lookup.
All entries in those directories share a 4096-entry budget. A unique verified
current rollout completes lookup without opening the archive directory. A
duplicate, malformed or unsafe current candidate, or an exhausted current
budget, refuses verification. Only an absent current reference permits flat
archive fallback, with a separate 4096-entry budget; a previously recorded
exact path can be verified directly if the current reference is absent.
Continuation repeats the current uniqueness check and compares the original
birth clock. Archived aliases are not enumerated when a current rollout or a
previously verified exact archived path establishes identity. An oversized
archive without a current or previously verified exact path remains unverified.
Kimi Code 2.5.3 resolves resume IDs globally. The local workspace key uses
the normalized working directory, but imported or older workspace keys can
differ. The job helper therefore streams immediate workspace buckets via a
descriptor for `sessions/` and probes only the requested session basename
relative to each no-follow directory descriptor. It never enumerates the
sessions inside a workspace. Only a hit performs the full mount, ownership,
path and bounded state metadata checks. The entire scan must complete within
five monotonic seconds, with a startup cancellation check between buckets.
Memory is independent of the number of workspaces. A duplicate exact ref,
unsafe link, malformed state, or interrupted scan refuses verification even
when a prior receipt names a valid path. For 2.5.3, the verified state must
include the exact ID and cwd; older supported layouts retain their compatible
metadata checks. A supported Kimi continuation with missing prior birth must
verify the current exact ref, original age and uniqueness before spawning.
This is a cooperative filesystem deadline; an individual blocked filesystem
operation can exceed it. The scan cannot provide an atomic snapshot of a
shared home being concurrently modified by external writers.
An effective
shared location change refuses a tracked continuation. Pre-upgrade refs without
receipts retain the existing lineage cutoff and native exact-resume command.

The job path reports uncovered native storage at startup and exposes the receipt
through `sc job result <run-id> --json`. The existing harness argv, auth,
provider routing, skills, hooks, environment, telemetry and run attribution
continue to use the normal shared native configuration for these launches.

| Harness | Current real job route | Uncovered native storage and required follow-up |
| --- | --- | --- |
| Claude | Shared, pinned UUID and bounded first-entry metadata for the exact project transcript when present | `$CLAUDE_CONFIG_DIR` (default `~/.claude`), `projects/<encoded-cwd>/<ref>.jsonl`, project subagents, `history.jsonl`, `file-history`, `session-env`. Need a native session-only partition plus independent auth/settings/skills and telemetry ingest. Moving the config home affects login and user policy. |
| Codex | Shared, thread ID from JSON output, exact rollout metadata if found in the creation-date directories or flat archive | `$CODEX_HOME` (default `~/.codex`), `sessions/YYYY/MM/DD/rollout-*-<ref>.jsonl`, `archived_sessions`, `session_index.jsonl`, `history.jsonl`, state and logs SQLite databases and sidecars (also `CODEX_SQLITE_HOME` or config `sqlite_home`). Need rollout/index storage separated from auth, config, hooks, skills and telemetry. |
| Kimi | Shared, exact resume hint; deadline-bounded global workspace-bucket probe of only that ref's `state.json` | `$KIMI_CODE_HOME` (default `~/.kimi-code`), `sessions/wd_*/<ref>/state.json`, agents' `wire.jsonl`, contexts and native logs. Need session-only storage separated from provider/model config, credentials and skills. |
| OpenCode | Shared, exact reported session ID and lexical DB location. No shared DB query; native creation time is unavailable | `$XDG_DATA_HOME/opencode` (default `~/.local/share/opencode`), `opencode.db` or `OPENCODE_DB`, WAL/SHM, storage, snapshot and log directories. 1.18.9's DB includes account tokens and a credential table, so overriding only the DB can lose auth or place credentials in disposable bytes. Need separated auth and native family storage, plus telemetry integration. |
| Vibe | Terminal only. The real terminal exec reports shared storage. | `$VIBE_HOME/logs/session` (default `~/.vibe/logs/session`), configured `session_logging.save_dir`, native session directories, last-session pointers, `vibehistory`, `plans`, and `logs/vibe.log`. See the terminal storage assessment below. |

Shared locations are diagnostic candidates based on the launch environment and
known layouts. Config-only storage overrides, unknown builds, other native
sidecars, missing birth metadata, and layouts outside the bounded lookup are
unverified. Shared evidence never enters `NativeStores.allocate` or authorizes
file removal. OpenCode's shared auth/session DB is never opened by the helper.
No home-wide deletion is performed. Independent analytics, backups, and the
run evidence-log lifecycle are outside this integration.

Public build references for the storage constraints and Vibe's supported path:

- [Codex 0.178.0 rollout location](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout/src/recorder.rs)
  and [SQLite/config controls](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/config/src/config_toml.rs).
- [OpenCode 1.18.9 account schema](https://github.com/anomalyco/opencode/blob/v1.18.9/packages/core/src/account/sql.ts)
  and [credential migration](https://github.com/anomalyco/opencode/blob/v1.18.9/packages/core/src/database/migration/20260611035744_credential.ts).
- Kimi Code 2.5.3 at commit `5af9942e9fb789b6a1530830575b3768499932e9`,
  [workdir keys](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/packages/agent-core-v2/src/_base/utils/workdir-slug.ts),
  [global resume index](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/packages/agent-core-v2/src/app/sessionManager/sessionManagerService.ts)
  and [print-mode cwd check](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/apps/kimi-code/src/cli/v2/run-v2-print.ts).
- [Vibe 2.22.0 environment layer](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/layers/environment.py)
  and [session logger](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/session/session_logger.py).

## Vibe terminal storage assessment

The host `sc boot`/`sc enter` and Docker terminal dispatch reach the same
`run.py` exec seam. The Docker seat binds the instance-private state under
its container namespace and the shared Vibe home through the home mounts.
That mount enables access to the native configuration but does not confer
deletion authority. The terminal process continues directly through `execvpe`
with its existing trust, sandbox approval, environment, cwd and terminal
identity. It emits a content-free shared storage notice before exec. There is no
owned production Vibe allocation or 30-day native expiry in this release.

The exact manifest-verified build, **2.22.0** (public tag `v2.22.0`,
commit `89350a4064ca90e4732271dcc27688e5d684871d`), has the following blockers:

- `VIBE_SESSION_LOGGING__SAVE_DIR` is supported, but `session_logging` uses
  replace merge and other fields include the enabled flag and session prefix.
  The selected trusted project or user TOML, case-insensitive environment
  settings, and runtime/agent-profile overrides determine effective settings.
  The built-in task tool even supplies its own session logging table at the
  higher runtime layer. An environment projection alone cannot establish
  effective storage throughout an interactive launch. See [default orchestrator](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/default_orchestrator.py),
  [schema](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/vibe_schema.py),
  [models](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/models.py), and
  [task tool](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/tools/builtins/task.py).
- The TUI persists submitted text through `HistoryManager` to the global
  `VIBE_HOME/vibehistory` file. It merges entries from concurrent terminals,
  with a count limit and no per-entry age. Plan mode also uses the global
  `VIBE_HOME/plans` path. The file logger writes to `VIBE_HOME/logs/vibe.log`;
  its size/level controls supply no age guarantee. Changing the session save
  directory leaves all of these paths shared. Changing `VIBE_HOME` also
  changes auth/config and other persistent paths. See [home paths](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/paths/_vibe_home.py),
  [chat input](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/cli/textual_ui/widgets/chat_input/body.py),
  [history manager](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/cli/history_manager.py),
  [plan session](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/plan_session.py),
  and [logger](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/logger.py).
- `SessionLogger.save_interaction` serializes the base configuration and
  profile overrides in `meta.json`. Configuration models include plain
  provider `extra_headers`, static MCP auth `headers` (including Authorization),
  and MCP subprocess `env`. The engine cannot assert that disposable bytes
  exclude credentials. See [session logger](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/session/session_logger.py)
  and [config models](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/models.py).
- `/clear`, compact and session resume can create or use multiple session
  roots under the same logging directory. `.last_session/<tty-key>` pointers
  reference a full session ID. The current native index binds a single
  primary, with no multi-root age/identity contract. An inherited descriptor
  remains locked across exec only while an actual writer holds it. The native
  child/process and runtime config changes have no verified lifetime fence on
  either seat. See [agent loop](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/agent_loop/_loop.py),
  [TUI resume](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/cli/textual_ui/app.py),
  [last-session pointer](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/session/last_session_pointer.py),
  and [managed bash](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/tools/builtins/managed_bash/_posix.py).

The existing environment projection helper remains available for explicitly
proven synthetic single-family writers. Vibe binding now requires the full
native `session_id` and timezone-aware birth from metadata, including when a
directory happens to match the supplied ID. Multiple top-level primaries
defer binding, verification and retirement even if one has the expected
reference. A bound store must still match its original primary path, ID and
birth before the parent retires it. Existing retirement tombstones and
inherited lease checks remain authoritative. Pointer-only and malformed stores
without birth evidence defer. This is a conservative fence pending a proven
multi-root owner, so those stores can exceed the age cutoff.

`VibeTerminalCoverageTest` in `tests/test_run_session.py` executes the real
terminal launcher with synthetic boot dependencies and an executable Vibe
stub. It exercises host and sandbox argv, native configuration and auth
sentinels, enabled/disabled logging, an alternate logging directory, normal
and abrupt process exit, and post-exit usage discovery from the default path.
`tests/test_native_launch.py` exercises the separately proven synthetic route
including the inherited lease at the inclusive cutoff and recovery after an
unbound exit. `tests/test_native_session_retention.py` covers malformed
metadata, incomplete and multiple roots, pointer handling, reference
collisions, and preservation of unrelated stores. These fixtures establish
the launch seam and retirement fences. They supply no evidence of a complete
real Vibe writer or credential-free route.

All production Vibe builds, including unknown builds, config-path overrides,
disabled session logging and prior shared sessions, remain uncovered. Disabled
session logging does not disable global prompt history. No legacy discovery,
adoption, migration, or shared-home deletion is authorized by the terminal
notice. The Vibe parser continues to ingest the existing default shared
`meta.json` location, including after process exit. Configured alternate paths
remain outside its existing discovery coverage. No second telemetry stream or
new title ingestion is introduced. PR #1936 at
`d5c036d181129f34b07eeb98d4a6778606850eae` separately ages analytics content;
production owned storage would require an idempotent usage handoff before
retirement, with the original content clock and no stale title re-ingestion.

## Synthetic integration and remaining acceptance

The four real job launch/continue commands use the helper in shared mode.
`tests/test_native_launch.py` exercises these verbs with synthetic writers and
asserts original ownership, birth evidence when available, inclusive lineage
admission and preservation of unrelated files. A separate test runs the real
registration and supervisor lifecycle with an explicitly injected storage-only
capability of the synthetic Codex stub. It allocates a store in the helper,
executes, binds native metadata, continues, refuses expiry and removes the
isolated bytes via the parent worker. This proves the integration contract;
it does not establish a production Codex storage-only capability. Vibe's
storage override, inherited FD and recovery are exercised using the same
helper and a synthetic harness writer.

Full automatic 30-day removal for the four real job harnesses remains open.
The storage/auth and telemetry separation in the table is a dependency of
activating private storage routes. Browser and terminal launch owners require
separate integration, including their server/child-process lifetime checks.

## Combined evidence-retention validation

The sibling job-evidence retention change, PR #1940 at
`338ba62c8bd468b648d40c6974c1a821852847b5`, owns migration 0305. This branch's
unmerged native-launch migration uses 0306. Both can apply in numeric order
on a fresh ledger or on a ledger that already has the sibling index.

To reproduce the combined check before the sibling lands, extract an archive
of this branch into a private synthetic test directory, then apply the diff
from its merge base with the exact sibling revision through that revision.
Apply the patch inside the isolated archive (outside any enclosing checkout);
do not merge the sibling into the working branch. From that combined source,
run the following with a private test home and interpreter:

```bash
python -m pytest -q tests/test_native_launch.py tests/test_agent_evidence_retention.py \
  tests/test_migration_management.py tests/test_migrate.py
```

The combined-only test exercises the actual job writer and detached
supervisor for all four agent harnesses with synthetic stubs. It calls the
sibling's `run_batch` with a clock advanced by 31 UTC days. It expects exactly
34 run-owned content files and 16 linked inbox/wake bodies to expire, while
the run ledger, original native references and birth metadata, native files,
and unrelated files and ordinary job evidence remain available. On a source
tree without the sibling module, that combined-only test is explicitly skipped.
