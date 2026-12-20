# Managed conversation restore points

Feature #24 uses the inclusive rolling 30 UTC day cutoff from
`conversation_retention.cutoff_stamp()`. Managed SQLite backups and generated
instance snapshots use the saved content timestamps, including the 0304
legacy title and native-session inference. The time a copy was made, touched,
restored or relocated has no bearing on its content age.

## Production and restore

- `db_backup.write_backup()` is the common WAL-safe backup writer for migration,
  restart, rebuild, update, rollback and removal. It creates a private staged
  SQLite copy, redacts it, vacuums it, then publishes without overwriting an
  existing restore point. Count pruning remains per lifecycle class and applies
  only to copies registered for the same database owner. The relocation backup
  also verifies the original logical fingerprint before scrubbing and records
  the scrubbed fingerprint in its recovery receipt.
- `snapshot.persist_instance()` copies one committed SQLite read view to private
  disk staging, scrubs it and streams the generated SQL per row. Causal message
  order is computed by SQLite with disk-backed temporary storage. The existing
  string serializer is a compatibility API and necessarily allocates its
  returned string. Production persistence and replay avoid that API.
  Maintenance and localization use the current trusted migrations only as a
  detached validation/redaction workspace. They stream the original SQL's
  table and column projection back out, retain unchanged nonconversation
  statements and add retired-reference rows only when the original snapshot
  represented that table. They never upgrade a historical restore point to
  the maintainer's schema floor. Already-sanitized legacy rows are recognized
  on repeat sweeps without adding expiry columns to the saved SQL.
- `snapshot.load_generated_snapshot()` accepts the known generated SQL grammar
  (literal table inserts/deletes, skill grants/upserts and legal Sprint replay
  edges). It rejects unknown statements and rolls back the candidate transaction.
  Rebuild and render-check use this loader and scrub the candidate at the
  current clock. Rollback stages and scrubs the selected database at the current
  clock, checks integrity, and keeps its original schema floor and migration
  ledger. Before replacement, the stopped outgoing database is checkpointed so
  failure to publish does not discard its WAL. Existing maintenance/restore
  authority gates continue to apply.

The copy scrub removes old message bodies, nonstructural event payloads, titles,
boot bytes and free-form run/outbox/steer/wake errors. It also redacts standalone
agent terminal result bodies in `shell_messages` and `wake_message` at the
message's own age. The same sender, receiver, dedupe key and unique run-link
ownership predicates as live agent evidence retention apply. A captured process
or delivery claim cannot defer detached-copy redaction; detached maintenance
runs SQL only and never deletes agent files or probes processes. Non-agent and
ambiguous results, message identifiers, delivery fields, run ledgers and
unrelated shell memory survive. Current and pre-0305 floors use a disk-backed
unique link inventory, so the historical inbox index is unnecessary. The event metadata view
from migration 0304 preserves token and process metadata. The native session
pointer is retired when its binding or boot becomes old, while historical
session references, run IDs and transcript-path evidence remain. Copied native
runs that could send or recover expired content are terminalized in the copy,
with stale process links cleared. Fresh unstarted work can bind a new session.
Message identifiers, causal links, event sequences, archive/run links, token
usage rows, shell memory, seed content and other operational tables survive.
Opaque analytics parse caches are discarded in SQLite copies because their
contents can include arbitrary older title text even after a recent parse.
Analytics titles age from their session start, with missing age treated as due.
Legacy backups use the same event projection and retain their legacy schema and
immutable triggers. The legacy format has no expiration marker or retired-ref
ledger, so its body placeholder and sanitized payload persist in those columns.
A pre-0304 SQL snapshot cannot represent new retirement-ledger rows or expiry
markers. Its maintained content and historical run references survive replay
on the old floor; a newer rebuild applies the current retention projection.

## Periodic integration interface

The API starts `conversation_retention.RetentionService` after the listener
binds, under the existing shared runtime maintenance lease. Agent and analytics
catch-up run on startup and each recurring 60-second sweep, without waiting
for a backup, snapshot, agent launch or analytics harvest. One companion thread
owned by the retention worker maintains detached copies independently, so a slow
copy cannot block chat, attachment, agent, analytics or native retention. Shutdown
signals and joins both threads before releasing the runtime lease. Detached copy
operations are serialized in the companion.

The agent scheduler seeks the `run_agents` primary key directly, preserving
the per-run ownership and continuation fences. Ordinary job rows consume no
agent scan slots. Each slice attempts up to eight 32-agent pages with a
cooperative two-second budget. Between ordinary sweeps, an unfinished agent
pass gets another slice after a one-second interruptible wait, while other
maintenance continues at its existing cadence. Transfer and lock operations
already in flight can overrun the cooperative budget. A completed pass waits
for the next ordinary sweep, even if agents were deferred or failed. The
high-water mark is fixed at the start of the pass, so a growing ledger cannot
prevent revisiting deferred rows. An individual row failure is counted and
retried in the next pass and cannot pin the cursor to its page. A failed page
advances only when an independent bounded index query establishes its bounds.
The page is counted and retried on the next pass. An unavailable
connection or damaged index defers the slice to the next ordinary sweep.

The worker checkpoints the cursor and high-water mark atomically in
`agent-retention-progress.json` in the existing instance maintenance namespace,
under a nonblocking advisory lock. The identity includes the instance ID and
DB device/inode, so a replaced database starts a new pass. Only changed
progress is written, including the completion marker for a previously
unfinished pass. A shutdown checkpoints the last attempted agent, and a crash
can repeat an uncheckpointed slice. An unreadable or stale hint is reported and
restarted safely; a checkpoint write failure retains in-memory progress while
the worker retries. Such a failure can repeat backlog work after restart.
Missing agent facts remain outside the provable ownership inventory. The
all-ledger diagnostic API remains available for examining those cases.

The server attempts the existing bounded analytics expiry before backfilling
credentials. A failure logs a content-free warning and startup continues. Each
recurring live tick calls `analytics.expire_history` against the explicitly
bound database and repository, without harvesting
native sessions. Both owners retry WAL truncation with zero reader wait.
Old oversized Claude parse caches are disposable; the accounting ledger and
session identity remain intact.

Copy maintenance independently interleaves the approved backup directory
streams and exact reserved generated snapshot paths. Each slice visits up to
32 discovery slots and attempts one copy, then yields for one second while
work remains or up to a minute while idle. Each directory restarts its scan
independently after a minute. Exact snapshot paths get independent recurring
slots, and a bounded cache of 256 verified backup destinations gets a separate
round-robin retry slot. A large shared directory cannot delay rechecking a
current snapshot, a completed private directory or an already verified backup
until the shared directory ends. Uncategorized entries consume discovery
slots but do not grant ownership. A single slow eligible copy is allowed to
finish without a wall-time cutoff; other detached copies wait for that serial
operation, while ordinary retention continues. Failures advance the inventory
cursor and are retried on subsequent rounds.

SQLite progress handlers, file chunks and statement iteration observe shutdown
and foreground contention. Scheduled SQL parsing reads 64 Ki-character chunks
and retains a bounded statement with the existing 16,777,216 decoded-character
limit (16 MiB for ASCII). One audited exception is the quoted TEXT value of
`documents.body`: detached replay validates the complete literal and replaces
only its contents with empty text in the temporary SQLite database. Document
keys and all other fields are replayed normally, and the complete reduced
statement must satisfy the same literal-only grammar. The trusted schema is
checked for body dependencies and an SQLite authorizer prevents retention from
reading the placeholder or mutating documents. Publication streams the original
statement bytes from the verified source, preserving the original text,
escaping and saved column order, including legacy batched INSERTs. The ordinary
foreground replay always receives the original document text.

The source is decoded as strict UTF-8 without newline translation. Document
projection rejects embedded NUL, malformed SQL and statements exceeding SQLite's
existing replay limits. Other oversized literals (including document BLOBs),
columns or nonprojected statement text above the existing character limit are
reported as `OversizedSnapshotStatement` and require existing offline owner
maintenance, which has no scheduled size cap. SQL execution/regex, filesystem
calls and atomic publication can overrun cooperative cancellation. Shutdown
joins the copy worker before releasing its authority, so an uninterruptible
operation may delay shutdown. The number of ledger rows and inventoried copies
determines catch-up time. Up to 256 agent rows are attempted per slice, separated
by a one-second wait while a pass is unfinished. Growth above the sustainable
attempt rate still requires additional time, and the fixed ceiling keeps retry
order fair.

A bounded in-memory cache of 256 verified inode/size/mtime/ctime identities
uses deadlines calculated from the validated copy, never an arbitrary saved
header. A changed identity or expired deadline forces revalidation. Unknown
legacy deadlines fall back to the next minute. Copy discovery restarts afresh;
the agent cursor resumes from its own durable checkpoint.

Backup creation and count pruning share the destination directory's advisory
`.sc-backup.lock` with maintenance. Snapshot maintenance uses the existing
instance content-write lock shared by API and CLI serialization. An original
0664 or 0660 content lock may be tightened to 0600 only under its acquired,
verified original inode lock. Other lock files retain strict ownership and mode
checks. Foreground operations acquire shared intent on the adjacent `.foreground`
lock before waiting for the original destination lock. Background operations
admit no waiting foreground owner and probe intent during cancellation checks,
yielding unpublished staging work to foreground callers. Both background locks
are nonblocking. A foreground caller may still wait for an in-flight operation
or atomic publication to finish. Exclusive maintenance for update, migration,
rollback, rebuild and removal continues to serialize with the runtime lease.
Owner, path and copy identity are rechecked under the relevant lock before
mutation. Diagnostics contain aggregate counts and exception classes only.


Python interfaces (from `scripts/`):

```python
import db_backup
import managed_history
import snapshot

# Obtain paths from a trusted lifecycle inventory, not from a filename glob.
entry = db_backup.registered_backup(backup_path, original_database_path)
# For a legacy backup only after the owner independently establishes provenance:
# entry = managed_history.OwnedCopy.attest(backup_path)
counts, _ = db_backup.maintain_backup(
    entry, original_database_path, dry_run=True,
)
counts, entry = db_backup.maintain_backup(
    entry, original_database_path, compact=first_legacy_adoption,
)

# An independently attested generated instance snapshot.
entry = managed_history.OwnedCopy.attest(snapshot_path)
counts, _ = snapshot.maintain_snapshot(entry, dry_run=True)
counts, entry = snapshot.maintain_snapshot(entry)
```

Persist the returned identity after every replacement. The backup writer
records the source owner and file identity (device, inode, size and mtime) in
an adjacent `.sc-owner` receipt. For an already registered copy, a receipt
covers both identities across the atomic file replacement, allowing recovery
from interruption between receipt and database publication. The original mtime
is preserved on maintenance because rollback orders its paired backups by mtime.
Dry-run returns aggregate counts; it leaves the original artifact, receipt and
ordering intact. A validated private database owner also records its opaque
instance ID and private state leaf device/inode. These prove continuity when
host and sandbox see the same leaf at different bind-mount paths. Only the
trusted HOME/XDG/explicit state anchor is canonicalized before namespace
validation. Managed descendants and configured overrides retain link refusal.
Old path-only receipts can use the current canonical spelling, a proved
configured anchor alias or the known default sandbox mount spelling within
that private leaf. Other alternate spellings remain unproved, particularly
shared-directory legacy receipts on a different seat. The owner can register
them only after independent evidence. Legacy first adoption can use `compact=True` once to remove
preexisting SQLite free-page remnants. No-change backup checks use read-only
queries and skip copying/vacuuming. A generated snapshot's advisory
`snapshot.next_maintenance_check(entry)` can avoid reopening the full SQL until
its next potential expiration, but use this hint only for a trusted current
serializer output with unchanged identity. Older snapshots or absent/invalid
hints need a full pass. Restore always re-evaluates the current cutoff.

A killed process can leave a private `.sc-retention-*` staging directory. The
writer records its destination and directory identity and holds an exclusive
lock while working. Under the copy owner's existing authority, call
`managed_history.clean_abandoned_stage(stage_dir, inventoried_destination,
dry_run=True)` to validate a single candidate and then call without `dry_run`
to remove it. Active, linked, unmatched or unexpected artifacts are refused.
The destination restore point is not removed. A failure before the ownership
marker becomes durable may leave an empty or ambiguous staging directory for
operator inspection. Do not blindly delete unrecognized staging paths.

## Coverage and integration limits

The restore selector orders preupdate/legacy prerebuild points by their saved
mtime, excluding only independently registered foreign files in shared
locations. Unknown, linked, damaged or missing receipt-backed candidates remain
in the ranking. The receipt's original mtime prevents a backdated damaged
point from silently falling behind an older restore point. Shared-directory
legacy backups have no reliable owner metadata. Register them only after independent creation/relocation records or
operator inventory establish provenance. An ambiguous selected restore point
fails closed until the existing owner registers it. A dedicated canonical
instance backup directory can still select its own unregistered legacy point.
Earlier relocation copies under the private `db_backups/legacy` directory and
removed-instance backups require inventory by their respective lifecycle owners.
Do not infer ownership of matching filenames in a shared directory.

The worker inventories the active generated snapshot, the former
`.sc-state/local/content.sql`, `.sc-state/content.sql` and
`.super-coder/snapshot/content.sql` locations, accepting only the known generated
header and validated SQL grammar at those explicit paths. A Git index check
protects tracked files, including historical tracked snapshots. Repo-local
copies are deferred if Git ownership cannot be checked (including an unavailable
Git mount in a sandbox). The worker maintains registered backups in the active
configured directories and examines historical home, repo-local and private
relocation directories for still-valid receipts. Unsigned legacy backups are
adopted only inside the validated canonical private instance backup directory,
with the lifecycle filename, existing restore-owner gate and a recognized
engine migration ledger; initial adoption compacts them once. Shared or
repo-local unsigned matches, moved legacy receipts whose identity no longer
verifies, nested relocation directories, obsolete overrides, removed-instance
archives and host-only paths inaccessible to the Docker runtime require
independent lifecycle inventory. A stage is eligible for cleanup only when its
receipt names an independently verified destination in the inventoried directory.
Missing, ambiguous, or interrupted hardlinked publications whose owner cannot
be proved require recovery by the lifecycle owner. Preserve independently authored or tracked source files and user
exports. Unknown historical schema or SQL grammar, damaged copies, linked
files, foreign owner receipts, or outstanding SQLite sidecars require owner
recovery/verification before maintenance. They are reported for retry and are
never deleted to achieve retention. A restored pre-0304 runtime lacks ongoing
live retention enforcement; the integration owner must promptly return to a
retention-capable runtime or arrange the existing offline maintenance policy.
Native stores, uploads, Manager analytics and external filesystem/storage
snapshots remain with their respective retention owners. SQLite vacuum and atomic replacement remove accessible old
content from managed copies; forensic recovery of released storage blocks is
outside this lifecycle guarantee.
