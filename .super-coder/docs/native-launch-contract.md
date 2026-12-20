# Native session launch ownership

Scope #854 wires the `sc job agent` and `sc job continue` supervisor to a
shared native launch lifecycle. Browser, terminal and other headless owners
can use the same helper. They have their own integration work ahead of them.
The 30 UTC day cutoff is inclusive and measured from original native creation.
The parent retention worker owns isolated-store deletion. The host-only Codex
offline procedure below uses the official native deletion RPC for a narrow
shared-home lane.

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
Normal job launch and continuation continue to use the authenticated API.
The offline host maintenance command opens the canonical ledger read-only
under the exclusive instance maintenance lease.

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
The [Kimi physical expiry assessment](kimi-native-expiry.md) covers the exact
2.5.3 and 2.10.1 sources. Both builds require an additional ownership and writer
exclusion capability before the worker can remove job-owned native bytes.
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
| Vibe | Terminal only. The real terminal exec reports shared storage. | `$VIBE_HOME/logs/session` (default `~/.vibe/logs/session`), configured `session_logging.save_dir`, native session directories, last-session pointers, `vibehistory`, `plans`, and `logs/vibe.log`. See the [Vibe terminal storage assessment](vibe-native-expiry.md). |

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

## Codex 0.178.0 production storage feasibility (#854)

Review of the public `openai/codex` tag `rust-v0.178.0` establishes that the
shipped `sc job agent` and `sc job continue` cannot safely enable a disposable
native store for this build. The supervisor reports
`config_auth_rollouts_and_indexes_coupled` and preserves native resume. The
30-day admission cutoff still applies, but shared bytes can remain on disk
indefinitely. This assessment uses public source and synthetic tests.

### Storage controls and writers

- Local `exec` initializes state from its effective config and starts an
  embedded app-server, with start and resume requests handled in-process.
  The server constructs a process-level thread store. `RolloutConfigView for
  Config` uses the general `Config.codex_home`. `experimental_thread_store`
  supports `Local {}` and an experimental in-memory implementation, without a
  configurable local root. In-memory and `--ephemeral` cannot provide normal
  cross-process resume. [Exec and embedded server](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/exec/src/lib.rs#L843-L892),
  [store builder](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/thread_store_builder.rs#L56-L103),
  [config view](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/rollout.rs#L26-L46),
  [store enum](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/config/src/config_toml.rs#L594-L604).
- `precompute_new_rollout_path` generates paths under `codex_home/sessions`
  by local calendar date, with UTC creation in `SessionMeta`. A Tokio task
  owns the writer, lazily creates the file, reopens on retry and appends on
  resume. `open_log_file` uses append/create, with no caller-supplied exclusive
  create. Internal subagents get child thread IDs and use the thread manager
  and process-level store. Archiving, optional compression (`.jsonl.zst`),
  optional paginated migration and alternate rollout IDs can change the
  family's paths or representations. Matching an initial inode or the emitted
  root ID cannot establish exclusive ownership of all these writers and bytes.
  [Recorder](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout/src/recorder.rs#L901-L1032),
  [file creation](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout/src/recorder.rs#L1665-L1725),
  [child spawn](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/agent/control/spawn.rs#L678-L798).
- Session name updates append to `codex_home/session_index.jsonl` under a
  process-shared lock. Removal rewrites that index. Interactive message
  history uses `codex_home/history.jsonl` (the TUI is the caller in this build).
  Neither exposes a per-family path control. Even a proven individual rollout
  birth would leave indexes and the state DB behind.
  [Session index](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout/src/session_index.rs#L54-L150),
  [message history](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/message-history/src/lib.rs#L68-L124).
- `sqlite_home` / `CODEX_SQLITE_HOME` and `log_dir` are storage controls.
  Configured `sqlite_home` takes precedence over the environment variable.
  A managed requirement can fix the SQLite directory and log location. More
  importantly, state startup receives both the SQLite root and general Codex
  home. A fresh state DB performs metadata backfill by collecting rollouts
  from **both shared session directories**. It can import unrelated history
  metadata into disposable SQLite. The store also materializes content in
  `thread_history_1.sqlite`. Other runtime files include `state_5.sqlite`,
  `logs_2.sqlite`, `goals_1.sqlite`, `memories_1.sqlite`, `memories_v2_1.sqlite`,
  `queue_1.sqlite`, sidecars and recovery backups. State also stores projects
  and device bindings. Local exec passes `log_db: None` to its embedded server,
  while the standalone app-server installs a SQLite tracing layer. A SQLite
  override alone leaves shared rollouts and name indexes, introduces a
  mixed-scope database, and can split state needed for existing resumes.
  [Config precedence](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/config/mod.rs#L4659-L4687),
  [startup](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout/src/state_db.rs#L83-L163),
  [backfill](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout/src/metadata.rs#L271-L335),
  [SQLite files](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/state/src/sqlite.rs#L51-L155),
  [history materialization](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/thread-store/src/local/thread_history_materialization.rs),
  [device bindings](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/state/migrations/0028_device_key_bindings.sql),
  [standalone logs](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server/src/lib.rs#L775-L789).
- Moving `CODEX_HOME` changes home-relative config, profiles, requirements,
  skills and credentials, including the keyring key derived from the canonical
  home path. Provider and MCP credential stores use this home too. Copying or
  linking selected files cannot ensure the same semantics for credential
  rotation, atomic file replacement and relative configuration. The optional
  `CODEX_ROLLOUT_TRACE_ROOT` routes diagnostic trace recording only. Optional
  memory output directories also derive from the general home.
  [Auth file](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/login/src/auth/storage.rs#L177-L179),
  [keyring key](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/login/src/auth/storage.rs#L427-L439),
  [config loader](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/config/src/loader/mod.rs#L167-L181),
  [provider OAuth](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/model-provider-info/src/oauth_session.rs),
  [trace root](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout-trace/src/thread.rs#L47-L118),
  [memory roots](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/config/mod.rs#L3980-L3987).

### Alternatives and remaining dependency

The upstream app-server `thread/delete` obtains the spawned subtree, checks
references, stops writers and deletes rollout variants, materialized history
rows and name index entries. It operates on shared storage. SQLite row deletion
also cannot establish reclamation of all old bytes in pages and WALs. The original private-store investigation excluded this route. The follow-up
#854 assignment permits official native deletion for positively proven owners
and adds the offline procedure below.
[RPC handler](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server/src/request_processors/thread_delete.rs#L34-L111),
[local deletion](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/thread-store/src/local/delete_thread.rs#L258-L370).

The existing job supervisor uses the caller's seat and `Popen` with its own
process group. The sandbox launcher mounts the whole `.codex` directory from
the host (`HOME_BIND_MOUNTS` in `sandbox_devkit.py`). This is seat-wide, with
no per-job mount composition or persistent namespace owner. The Codex adapter
records the existing bubblewrap permission refusal on sandbox seats. A storage
namespace would require its own platform and writer lifetime design, including
access by telemetry and the retention worker. Shared path manipulation or
intercepting file opens cannot supply the needed ownership proof.

A separate-storage direction would require a reviewed upstream release with a
process-level native storage root separate from `codex_home`. The local store and `RolloutConfigView` already
centralize part of the routing. The new root must cover creation, exact resume,
archives, compression, name indexes and locks, state backfill and thread
history DBs, logs and sidecars. It must preserve effective managed config,
credentials, provider, skills, hooks and non-conversation state identity,
with a verified design for enabled memories and traces. The Subfloor telemetry
parser (`scripts/token_parsers/codex.py`) currently discovers rollouts under
its own process's `CODEX_HOME`. Owned-store discovery and durable attributed
capture before retirement are needed for a new root.

Before enabling that build in `job.supervise_agent`, verify its identity and
effective route, including managed overrides, then use the existing original
registration identity and lease contract. For crash recovery with several
primaries and no emitted root ID, a durable root identity or proven native
parent metadata is needed. Current bounded recovery refuses ambiguous primaries.
Local exec's embedded server and Tokio writers end with its process. Shell
commands can run in separate process groups, and current descendant/worktree
cleanup is observational. Any independent Codex server or writer must retain
the lease or be fenced by a proven lifetime owner through crashes. Continuation
must reopen the original private directory through the original receipt.
Existing shared references must use their current route until their existing
admission cutoff. A new private allocation cannot authorize shared history
deletion retroactively.

Product decisions are needed on the upstream/build dependency and legacy
shared byte retention. A hard wall-clock cap even for active writers at 30
days would also require a policy to stop those writers before the deadline.
The parent worker uses the inclusive creation cutoff but defers live leases,
ambiguous ownership and unsafe filesystems. It provides bounded, retryable
deletion of eligible stores. Changing that contract is outside this launch
investigation.

## Codex 0.178.0 official offline retirement

The follow-up to PR #1946 expands the authorized implementation to official
native deletion on a shared home. It adds `sc job native-candidate <run-id>`
with the required `--offline-quiescent` flag and an explicit `--apply` option.
The default performs an offline inspection. Apply sends one exact
`thread/delete` request for a positively proven, expired leaf root. Neither
operation belongs in the autonomous retention worker.

### New launch provenance

`job.supervise_agent` observes only fresh original Codex exec launches in shared
mode on Linux, at version 0.178.0. The independent instance-private receipt
binds the original registration digest to the actual direct ELF executable
and observed SQLite route, canonical engine database inode, home inode, exact
root UUIDv7, UTC millisecond birth, rollout path and file identity, and a digest
of the first native metadata record. A bounded filename inventory precedes
spawn. The original CLI's `thread.started` output, fresh UUIDv7 clock, native
`exec`/`codex_exec` root metadata, and successful process exit provide positive
birth evidence. The witness verifies the actual process executable and open
state, logs, goals, memories and queue DB descriptors under the same home. It
also pins the presence and inode of optional history and v2 memory databases.
It records no conversation text or credentials. A receipt is published once
with a private no-follow exclusive create. Missing evidence leaves normal job
execution and native resume admission in place.

The candidate lane intentionally excludes legacy receipts, wrappers (including
npm launch shims), other platforms/builds, moved/updated binaries or databases,
relocated SQLite/log routes, changed/archived/compressed rollouts, histories
with missing or changed optional database identity, imported IDs, uncertain
birth, any continuation registration, and any native spawned descendant,
attachment, fork or alias. It also excludes failed or interrupted launches. The first native exec on a fresh home may lazily create
`thread_history_1.sqlite` after the initial process observation. This changes
the optional DB identity and withholds the best-effort witness. It receives no
retirement authority through this lane; the original job still completes normally.
A real supported route is a direct official Linux release binary on the shared
home with all eager DBs already in their ordinary root. The code observes the
reported version and same executable inode/size/timestamps; the installation
operator supplies the authentic upstream release. No custom build is required.

### Host operator procedure and fences

The command is available from the main host checkout. The operator must stop
and exclude **all** engine supervisors and external Codex clients/writers for
the entire operation, including remote clients, scheduled restarts, other
installations sharing the home, and any service that can import/restore or
mutate a thread graph. The attestation includes no known intervening restore,
no replacement of the original storage, and no startup integration capable of
launching independent Codex writers. The exclusive instance maintenance lease
also excludes participating engine runtimes and other maintenance commands.
Subfloor has no universal cross-process lock over external Codex clients. An
online or unattended invocation would violate the procedure.

```text
sc job native-candidate <original-run-id> --offline-quiescent
sc job native-candidate <original-run-id> --offline-quiescent --apply
```

Inspection and apply both check the independent witness against the canonical
ledger, require terminal success and proven-gone supervisor and native process
incarnations, reject any other agent/conversation/owned-store reference and any
registered continuation (even before it reports a session), and compare birth
inclusively with `now - 30 UTC days`. The engine database inode and registration
digest reject replaced databases and reused numeric registrations. In-place
restores that preserve all observable identities cannot be distinguished from
unchanged storage by these checks. Such restores are outside the operator's
attested lane.

Before opening the app-server, the command verifies the witnessed native
DB identities and the SQLite sidecars. It accepts a complete, stable WAL/SHM
pair, including empty WALs, and refuses rollback journals, unsafe file aliases,
malformed WAL frames or inconsistent WAL-index data. The graph DB always
requires a complete pair when sidecars exist. A SHM without its WAL refuses
on every DB. While the app-server is running, a lone auxiliary WAL also refuses. The
bounded check validates WAL header and committed-frame checksums, salts,
commit boundary and the corresponding SHM page map/hash tables. Old-epoch
trailing frames may remain after a WAL reset and are excluded from the
committed prefix. The graph is queried with SQLite `mode=ro` in one read
transaction when a valid pair exists, including uncheckpointed frames.
Immutable mode is reserved for a stopped WAL-mode DB whose sidecars are
absent. It is never used with an existing WAL. A rollback-mode database with
no journal uses a normal read-only transaction. A running WAL-mode DB must
already have its sidecar pair. The reader can take SQLite read locks and update
SHM coordination/recovery bookkeeping. Subfloor does not create, truncate,
checkpoint or remove native sidecars. Main and WAL stamps and the SHM inode,
size and committed index view are reverified across the graph read. These
checks follow the [SQLite WAL format](https://sqlite.org/fileformat2.html#walformat),
[Unix WAL-index format](https://sqlite.org/walformat.html) and
[read-only WAL constraints](https://sqlite.org/wal.html#read_only_databases).
A stopped auxiliary DB can legitimately retain a WAL without its SHM after
native shutdown. Before startup and after a clean server exit only, a lone WAL
on a witnessed auxiliary DB is accepted if it is empty or its complete
current-epoch committed prefix is structurally valid and every latest page
image matches the main DB byte-for-byte, with the exact final database size.
The checksum-validated prefix must end at a commit. Older-epoch trailing frames
may remain after a reset, but they must have consistent earlier epoch salts in
physical order. Current-epoch frames cannot follow that tail.
Pages beyond the final database size, uncommitted frames, malformed or
truncated WALs, page mismatches and identity drift refuse the proof. Page
comparisons charge both reads against the existing validation budget. This
proves equivalence of the committed view to the main database at the observed
stamp; it does not prove a specific checkpoint was run. No SQLite connection
is opened on a lone auxiliary WAL by the verifier. Native app-server startup
may rebuild its own SHM. The original state graph and all active-server checks
retain the paired-sidecar requirement.

The query checks the exact `threads` path and millisecond birth, completed
backfill, and absence of any inbound or outbound `thread_spawn_edges` for the root. It also checks the
complete bounded plain-rollout inventory, including header IDs, session IDs,
parent, fork, history-base references and filename aliases. This is necessary
because the official ancestor list joins spawn edges to thread rows and can
omit an orphan edge or attached row. The delete handler traverses the actual
spawn graph, including edges without thread metadata. The graph schema has no
foreign key requiring matching child metadata. [Graph schema](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/state/migrations/0021_thread_spawn_edges.sql),
[descendant query and metadata join](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/state/src/runtime/threads.rs#L255-L305),
[thread manager graph traversal](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/src/thread_manager.rs#L1554-L1588).

The command launches the recorded executable with a private stdio transport
(`--listen stdio://`) and original `CODEX_HOME`. This transport is local to the
child pipes under the caller's OS authority; the command does not use a remote
websocket, account token, server proxy or arbitrary RPC supplied by the
operator. It negotiates `initialize` with `experimentalApi: true` and sends
`initialized`. The root delete method itself is stable in this build. The
ancestor/attachment list filters are experimental and require negotiation.
`thread/read` requests metadata only (`includeTurns: false`), checks exact ID,
root session, path, source, cwd, version, birth seconds and `notLoaded`, and
repeats the read. The live loaded list must be empty. Both archived and current
relations must return empty, unpaginated results. No saved side-chat IDs are
sent. [Protocol](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server-protocol/src/protocol/common.rs#L635-L644),
[delete params](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L809-L820),
[list filters](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L1522-L1615),
[stdio CLI](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/cli/src/main.rs#L571-L635).

App-server startup is an upstream stateful operation. It can initialize and
migrate SQLite stores, create lock files and diagnostic log rows, perform
background SQLite reclamation, refresh plugin/config state, and move damaged
SQLite files into recovery backups. A completed backfill is required before
startup to avoid inducing a shared rollout metadata backfill. The temporary
server pins SQLite and diagnostic log DB locations to the witnessed root,
disables analytics, compression, background rollout migration, memory/import,
plugin/apps and remote control features with runtime flags, and uses the pinned
remote-control disabled-start environment marker. Apply checks the config and
managed feature requirements returned through the official API, and refuses
startup warnings or changed actual DB identity. These temporary process
settings do not rewrite the operator's config or auth. The upstream startup
and configured telemetry exporters can still have side effects. An operator
must accept normal upstream startup/recovery behavior even for inspection.
[Startup and log layer](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server/src/lib.rs#L675-L789),
[corruption recovery](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server/src/lib.rs#L1406-L1468),
[backfill gate](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout/src/state_db.rs#L113-L163),
[remote control startup flag](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server-transport/src/transport/remote_control/mod.rs#L90-L99).

Apply additionally requires the existing analytics capture for the exact
rollout path, reviewed parser version, original run and owner, a capture clock
at or after final rollout mtime, and the durable run usage aggregate. Parser
versions 1 and 2 have identical cumulative usage semantics. The v2 title
provenance change in PR #1936 (included in #1944) preserves v1 usage and may
leave expired captures at version 1. Both are accepted. Unknown versions,
missing or malformed usage, stale or future clocks, incorrect attribution and
inconsistent run aggregates refuse apply. An explicit `no_usage` capture has
null counters and a validated zero contribution to the aggregate. The parser
keys Codex usage by rollout pathname and derives cumulative totals from the
last token count. This telemetry fence supplies no ownership evidence.
After rechecking the ledger, file and native RPC identity, inspection and
apply both read the committed graph while the sole private app-server is open.
The process must still have no loaded threads before apply. A private fsynced
attempt marker prevents any retry by ID. The stable graph snapshot is rechecked
immediately before the single `thread/delete` RPC, after its response, and
after the server exits. Retained WAL frames are included in each query.
The native server can create or remove sidecars at its lifecycle boundaries;
files present at successive observations must retain their identities. An
auxiliary SHM can disappear on a clean exit only under the page-equivalence
proof above. A subsequent apply establishes that proof afresh before startup.
SHM read marks and recovery bookkeeping may change through SQLite's read-only
connection. Ambiguous committed views, file identity drift, noncanonical
sidecar layouts and over-budget validation refuse the operation.
If the operator cannot establish exclusive shared-home quiescence, the RPC's
lack of a compare-and-delete condition makes apply unsafe. The command never
uses direct native SQL writes or raw shared unlink.

The client has a 30-second RPC deadline and an aggregate 2 MiB response limit;
header lookups are capped at 1 MiB per line, 16 MiB per inventory, 4096 entries
and bounded traversal depth and cooperative deadlines. WAL validation is
bounded to 32 MiB across native pairs per observation, 8192 physical frames
per WAL, four 32 KiB SHM blocks, and cooperative five-second deadlines. The witness observes
process descriptors only in a bounded initial window. The receipt namespace
admits at most 4096 launch receipts (one attempt per witnessed registration).
Native operations and filesystem calls can block beyond cooperative limits;
there is no claim of a hard Rust process memory bound. On a timeout, RPC
error, forced shutdown, partial result or failed postcheck the result is
indeterminate. No automatic retry is authorized; the operator can investigate
with the attempt marker and native tools. A successful response `{}` is
followed by exact rollout/state/graph absence checks in the committed SQLite
view both before and after clean server exit. Persistent WAL/SHM are permitted. An earlier successful apply cannot be repeated by ID.

### Native deletion coverage and residual history

The pinned handler computes the root plus spawned subtree, preflights attached
and fork references, stops local removal writers, and calls the thread store.
Only the proven leaf is eligible in this implementation. The store acquires
cross-process writer locks, scans both rollout directories, removes associated
plain and compressed rollout variants, and deletes materialized thread-history
rows and session-name index entries. It deletes state after rollout removal,
including exact thread-tagged diagnostic log rows, queued messages, goal and
versioned memory rows, dynamic tools, spawn edges, model-session state, read
receipts and thread rows. The upstream code may partially succeed before an
error and expects retries in some cases; this caller deliberately withholds
retry authority on ambiguous state. [Handler](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server/src/request_processors/thread_delete.rs#L34-L111),
[writer ownership](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout/src/writer_lock.rs),
[local store deletion](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/thread-store/src/local/delete_thread.rs#L151-L370),
[strict state cleanup](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/state/src/runtime/threads.rs#L1229-L1282),
[history DB cleanup](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/thread-store/src/local/thread_history.rs#L340-L375).

The status `native_logical_deleted` means the official RPC succeeded and the
specified root rollout and native state row are absent. It provides logical
coverage, without proving forensic reclamation of SQLite free pages, WAL/SHM
or rollback journals, filesystem snapshots, recovery backups, untagged logs,
file logs, global interactive history, exported memories/traces, telemetry
exports or separate engine evidence. The parent engine retention policy remains
responsible for its own data. The general automatic 30-day byte cap, continued
and child-bearing families, other storage routes, and historical shared data
remain unresolved. Synthetic fake-writer and stdio tests exercise this path;
no installed Codex or live native data was used for this implementation.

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

`test_codex_shared_writers_and_owned_expiry_control` takes the unmodified job
storage route through agent and continue with a fake Codex 0.178.0 writer in a
separate supervisor process. It verifies shared rollout and SQLite locations,
original birth, inclusive continuation rejection and preservation of synthetic
auth/config/hooks and external data. An explicitly exclusive synthetic writer
provides a positive control with child rollout, history and index files and
SQLite content. The parent removes every file in that family at the inclusive
cutoff and leaves all shared bytes unchanged. The test substitutes empty host
process enumeration for the fake writer, which spawns no strays. It proves
the current safe behavior and parent byte expiry, without claiming native
Codex storage isolation or a production byte cap.

Full automatic 30-day removal for the four real job harnesses remains open.
The explicit Codex offline leaf lane above is a limited logical retirement path.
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
