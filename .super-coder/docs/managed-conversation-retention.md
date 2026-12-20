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
boot bytes and free-form run/outbox/steer/wake errors. The event metadata view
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

The lifecycle owner must schedule this independent of new backup or snapshot
creation, including when a restore point has not been used for months. Use the
existing maintenance authority and instance content-write lock as appropriate,
serialize against other copy and restore operations, and pass an explicit
inventory of **detached** copies. A sweep can process one copy per invocation,
with a round-robin cursor, retrying failures independently and catching up after
any downtime. Ensure the entire inventoried set is visited within the retention
worker's maintenance cadence, sized to the number and size of saved copies.
Never pass the canonical live database or any harness/user export to these APIs.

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

Inventory current and older local generated snapshots, including the former
`.sc-state/content.sql` and `.super-coder/snapshot/content.sql` locations where
appropriate. Preserve independently authored or tracked source files and user
exports. Unknown historical schema or SQL grammar, damaged copies, linked
files, foreign owner receipts, or outstanding SQLite sidecars require owner
recovery/verification before maintenance. They are reported for retry and are
never deleted to achieve retention. A restored pre-0304 runtime lacks ongoing
live retention enforcement; the integration owner must promptly return to a
retention-capable runtime or arrange the existing offline maintenance policy.
Native stores, uploads, analytics outside managed copies, launch/worker
scheduling and external filesystem/storage snapshots remain with their own
retention owners. SQLite vacuum and atomic replacement remove accessible old
content from managed copies; forensic recovery of released storage blocks is
outside this lifecycle guarantee.
