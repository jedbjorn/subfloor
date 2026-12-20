# Kimi native physical expiry (#854)

## Decision required for production removal

The `sc job agent` and `sc job continue` path on PR #1942 retains its shared
Kimi home and inclusive 30 UTC day admission cutoff. There is no safe automatic
physical expiry capability for the shared home on either reviewed build.
The parent native retention worker may remove exclusive allocations, but a
Kimi job's shared receipt supplies no disposal authority. Existing native
session bytes can therefore survive the cutoff indefinitely.

The first decision is whether to require a Kimi-supported session-family storage
boundary with independent auth/configuration, or to run managed Kimi jobs in an
enforced exclusive storage and writer domain. The second option would require
platform-specific lifetime and filesystem isolation, including for host/VM
shared mounts, and a telemetry handoff. Either choice must establish the
boundary before the first launch. Changing the native home for today's job
would affect login, configuration, skills, provider routing and usage discovery.

## Pinned source findings

Reviewed the public application source at 2.5.3
(`5af9942e9fb789b6a1530830575b3768499932e9`) and separately at 2.10.1
(`a0315bcad0ffa29985da02296cf2f2f53a1a45b4`, the commit resolved from the
annotated tag `@moonshot-ai/kimi-code@2.10.1`). The application manifests
identify these versions. The Dockerfile fetches the official install script
without an exact version pin, so the 2.10.1 source assessment is independent
of what a particular image or machine runs. The 2.10.1 layout has no new
retention authorization in `native_session_retention.VERSIONS`.

- **Storage and creation.** Both builds derive the session root from
  `KIMI_CODE_HOME` (or its default under the user's home). The bootstrap also
  derives credentials, config, blobs, store, cache and logs there. The print
  command's fresh creation call omits `sessionId`; the lifecycle creates the
  identifier internally. `-S`/`--session` performs lookup and resume. There is
  no CLI session-only storage or caller-chosen fresh ID option in these builds.
  A bind mount of only `sessions/` would still leave the native index, locks
  and other persistence scopes at the shared home. It would also hide the
  redirected transcripts from existing host-side usage discovery.
  See the [2.5.3 bootstrap](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/packages/agent-core-v2/src/app/bootstrap/bootstrapService.ts),
  [CLI options](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/apps/kimi-code/src/cli/commands.ts),
  [print create/resume](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/apps/kimi-code/src/cli/v2/run-v2-print.ts),
  [2.10.1 bootstrap](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/packages/agent-core-v2/src/app/bootstrap/bootstrapService.ts),
  [CLI options](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/apps/kimi-code/src/cli/commands.ts)
  and [print create/resume](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/apps/kimi-code/src/cli/v2/run-v2-print.ts).
- **Writer exclusion.** 2.5.3 `SessionLockService` publishes a JSON holder
  through an exclusive hardlink in `locks/sessions/<id>.lock`. Ordinary
  session locks can be disabled by `KIMI_CODE_SESSION_LOCK` and publication
  errors allow the writer to proceed. Takeover unlinks the marker. In an open
  session, the run gate releases the lock after idle and flushing, so an
  absent marker cannot attest that all clients and descendants have exited.
  The process identity in the marker is native PID/hostname/time, with no
  proof of the engine installation or filesystem incarnations. 2.10.1 adds a
  required mode for the session-index projection and stronger process stamps,
  while ordinary session lifecycle leases still allow publication failure and
  disabled locking. Its claim/reclaim path also permits replacing a holder
  from a different hostname. Neither an engine `flock` on a session directory
  nor publishing a Kimi-shaped marker excludes all native writers.
  See the [2.5.3 lock service](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/packages/agent-core-v2/src/persistence/backends/node-fs/sessionLockService.ts),
  [idle run gate](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/packages/agent-core-v2/src/session/sessionActivity/sessionRunGateService.ts),
  [2.10.1 lock service](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/packages/agent-core-v2/src/persistence/backends/node-fs/sessionLockService.ts)
  and [required projection lock](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/packages/agent-core-v2/src/app/sessionIndex/sessionIndexService.ts).
- **Exact deletion and copies.** Both CLI `session` subcommands expose listing.
  The SDK session lifecycle delete operation acquires an ordinary session
  lease, removes the directory, updates the global index and file-history
  tracking, and appends a deletion record to `session_index.jsonl`. The
  visualizer also has an exact-ID delete endpoint that enumerates sessions,
  chooses a match and recursively removes the directory without a writer
  exclusion guard. The lifecycle supports forks and separate child sessions
  that can copy conversation records out of the original directory. A single
  root directory is consequently an insufficient family boundary. The newer
  build additionally resolves project aliases and permits some cross-directory
  resumes within the same project. The 2.5.3 exact workspace-bucket probe
  cannot establish all 2.10.1 placements or aliases.
  See [2.5.3 CLI session management](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/apps/kimi-code/src/cli/sub/session.ts),
  [lifecycle delete and fork](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/packages/agent-core-v2/src/workspace/sessionLifecycle/sessionLifecycleService.ts),
  [visualizer deletion](https://github.com/MoonshotAI/kimi-code/blob/5af9942e9fb789b6a1530830575b3768499932e9/apps/vis/server/src/routes/sessions.ts),
  [2.10.1 CLI session management](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/apps/kimi-code/src/cli/sub/session.ts),
  [lifecycle delete and fork](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/packages/agent-core-v2/src/project/sessionLifecycle/sessionLifecycleService.ts),
  [visualizer deletion](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/apps/vis/server/src/routes/sessions.ts)
  and [project aliases](https://github.com/MoonshotAI/kimi-code/blob/a0315bcad0ffa29985da02296cf2f2f53a1a45b4/packages/agent-core-v2/src/app/project/projectAlias.ts).

## Why the current job receipt cannot grant ownership

The fresh job receives a stream-JSON resume hint after launch. Its supervisor
can correlate the exact ID, bounded state metadata, cwd and creation clock
with the registered root. A second client could create or import an otherwise
matching session into the same shared home during that window. There is no
exclusive creation event tied to the root registration and no persisted proof
of the created directory inode. Later observation cannot prove the identity
survived restore, rollback, migration, inode reuse or machine/instance change.
The origin endpoint and registration digest prevent numeric run-ID reuse from
inheriting a private allocation; they cannot give an external shared directory
the corresponding provenance.

Even if a future receipt captured the directory identity at creation, the
retention worker would still need to exclude all external clients and aliases
at deletion. Checking the native lock or scanning a PID namespace provides
only a momentary observation. The actual supervisor lease protects only
participants in that lease. A live external client, an unlocked idle session,
a detached writer in another mount/PID namespace, and a newly resumed session
can race the sweep. Opening with no-follow descriptors and checking inode and
mount identities reduce path ambiguity, while a replacement of the name before
unlink or a writer through an open descriptor can still invalidate removal in
a concurrently writable shared tree.

## Narrow offline alternative and acceptance boundary

An operator-controlled offline removal workflow could be considered for future
families if it establishes exclusive access at original creation and again
through the full retirement transaction. Quiescence at deletion time alone
cannot upgrade existing shared receipts. For an offline design to be usable,
the operator must be able to enforce exclusion across every host, container,
server, editor, visualizer, import and fork writer that can access the home,
including descendants and held leases. The following prerequisites are needed.

- At creation, record the exact version, immutable root registration, native
  ID and birth, and session-directory and mount identity under exclusive
  creation, in an external ownership registry tied to the installation and
  filesystem incarnation. Restore and rollback must preserve its tombstones
  independently of the ledger and refuse an unverified namespace or identity.
- At expiry, enforce the same exclusive access until removal and durable
  retirement finish. Refuse missing identity, unverified versions, active
  leases, changed mounts or files, other owners, copies/aliases and ambiguous
  descendants. The original birth defines the inclusive 30 UTC day boundary.
- Bound validation and removal work to the exact registered family with
  descriptor-relative identity checks and retryable retirement. Account for
  every native index/sidecar that retains conversation content. Preserve shared
  config, credentials, managed skills, unrelated history and native usage
  attribution. `token_parsers/kimi.py` currently reads the shared default path
  and uses the exact session directory as the usage ref, so any future private
  routing needs an explicit ingest/expiry handoff before deleting wire data.

Exclusive original creation and lifetime enforcement are absent from the
current shared job contract. Implementing an offline remover for its existing
receipts, or activating a route by only setting `KIMI_CODE_HOME`, would fail
the ownership requirement. A product decision and implementation of one of the
above boundaries are prerequisites. No shared-home deletion code is enabled
by this assessment.

The synthetic job tests exercise both sides of the existing worker contract.
A Kimi-shaped stub with an explicitly injected storage-only route writes in a
fresh exclusive store, retains a lease during execution, resumes the same
family, and expires the family bytes at the original cutoff while preserving
shared sentinels. The ordinary Kimi-shaped stub follows the production shared
route; a real worker sweep at the cutoff preserves its bytes and the ledger
refuses stale continuation. These tests establish the worker mechanics and the
refusal boundary for the job verbs. Coverage of the real Kimi CLI, 2.10.1
metadata compatibility, preexisting shared history, native browser/terminal
owners, global native logs, copied history and external backup data remains
outside the proven physically expirable set.
