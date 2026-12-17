# Sprint PR watcher

**Posture: current operator runbook.** Applies to every install whose review
server is up and whose host has an authenticated `gh`. Repository names, PR
numbers and shortnames below are illustrative. Exact CLI syntax remains in
`sc help --all` and verb help; the Sprint protocol itself belongs to the
`sprint_protocol` and role skills.


The engine's GitHub observation service. It reads pull requests the fork's
shells own, turns each state change into a durable transition, and
delivers the fact to the owning shell as a message and a wake — inside a
Sprint or outside one. **Headless shells never poll GitHub**; this is why. A
terminal seat receives wakes only at its next boot, so there a shell sets up
its own bounded monitors for what it is waiting on.

It is read-only against GitHub: it never pushes, merges, closes, re-runs checks
or comments. The merge gate stays where the boot document puts it — an FnB
directive, or `sc sprint authorize-merge` inside an armed Sprint.

## What is watched

A subscription is `(repository, pr_number)` owned by exactly one live shell,
of any flavor — the store refuses a deleted shell and an identity reused with
different ownership. A shell that opens a PR is always subscribed to it; there
is no manual verb.

**Discovery** lists this repo's PRs (`gh pr list --state all`) and attributes
each unsubscribed one to the shell named by the first
`Co-Authored-By: <name> <SHORTNAME@subfloor.local>` trailer on its head commit —
the trailer the `prepare-commit-msg` hook writes on every shell commit. What the
shell has checked out afterwards does not matter. An open PR is always eligible.
The first pass sets the repository's high-water mark without replaying historic
merges or closures. Later passes also consider terminal PRs above that mark,
so a PR opened and merged between passes can still wake its owner.

If an eligible head is missing or unreadable locally, discovery saves that
repository and PR number in `pr_discovery_retries` in the same transaction that
advances `pr_discovery_watermarks`. Each time the PR appears in the listing,
discovery retries its current head, even after a restart, merge or closure.
A subscription or a definitive lookup clears the retry. A readable commit
without a live shell's trailer gets no subscription. Each new subscription
takes an immediate first observation.

A Sprint's registered PRs are the same subscriptions with
`sprint_registered_pr_id` linked, which adds Sprint events, work-unit resolution
and the review loop on top.

## Cadence

| Interval | Value | Source |
|---|---|---|
| pulse | 5 s, and immediately on `notify_commit()` | `PULSE_SECONDS` |
| discovery | at most every 60 s, forced on startup, and run even when that pulse's polling failed | `DISCOVERY_SECONDS` |
| heartbeat history | one bounded row per 60 s of scanning | `HEARTBEAT_HISTORY_SECONDS` |
| GitHub call timeout | 20 s per `gh` read | `GITHUB_TIMEOUT_SECONDS` |
| failure backoff | `min(300, 5 × 2^failures)` seconds, at least 60 s when the error mentions a rate limit | `MAX_BACKOFF_SECONDS`, `RATE_BACKOFF_SECONDS` |

Each pulse polls only subscriptions whose latest transition is not `merged` or
`closed`, and groups them by repository: two or more in one repo take a single
`gh pr list` and a lone one takes `gh pr view`. A missing base SHA or a new
green Sprint observation requires an exact read even in a batch.

## CI rollup truth

`normalize_state()` projects one GitHub response onto the durable vocabulary, in
this order: **merged** (state `MERGED`, or a `mergedAt`, or a merge SHA) ·
**closed** · **red** (any failed check) · **green** (rollup `SUCCESS`) ·
**pending** · **created** (no checks reported at all).

What counts as failed, pending or successful is decided in
`scripts/github_pull_requests.py`, and it is deliberately conservative:

- failure states include `CANCELLED`, `STALE`, `TIMED_OUT`, `ACTION_REQUIRED`
  and `STARTUP_FAILURE`, not only `FAILURE`;
- a cancelled run is **ignored** when another run of the same check name exists —
  concurrency control leaves the superseded run in the rollup beside its
  replacement, and GitHub's own gate reads the replacement (#1376);
- a bare `COMPLETED` status, or any state outside the known-good set, reads as
  `PENDING`, never as success;
- an **open** PR that looks green is cross-checked against
  `gh run list --commit <head>`: a failed workflow flips it to red, and a pending
  one — or a full 100-item page, which cannot prove every current-head run was
  seen — flips it to pending.

So "green" means *proven green at this head SHA*; an unproven rollup is pending.

## What becomes a wake, and to whom

An owner transition is recorded only when `(normalized_state, head_sha)` differs from
the latest transition, so a steady PR is silent. A recorded transition gets a
chained `transition_key` (a hash over subscription, parent key, state and head),
a row in `pr_subscription_transitions`, a mirrored `sprint_pr_transitions` row
when the PR is registered, and a `pr.transition` Sprint event.

If discovery observes a PR before registration, the first successful read
after linking supplies the Sprint evidence. When state and head still match,
the Sprint row and event reuse the existing transition identity without
another owner wake. Earlier states are never copied into the Sprint.

Four states message the **owning shell** — and only that shell —
as a `notification` with `declared_type: "re-enter"` and an idempotency key of
`pr-transition:<transition_key>:shell:<id>`, so a redelivery is a no-op:

| State | Body carries | Instruction varies by |
|---|---|---|
| `red` | `head_sha`, `event` | armed · paused ("fix now, do not wait for resume") · outside a Sprint |
| `green` | `head_sha`, `event` | armed ("judge readiness, pass the baton") · paused ("wait for resume") · outside ("merge only under a standing FnB directive naming it") |
| `closed` | `head_sha`, `event` | armed/paused ("tell the Planner if this blocks the Sprint") · outside |
| `merged` | `head_sha`, `event`, `merge_sha` | armed/paused ("follow sprint_dev post-merge cleanup; do not wait for another PR fact") · outside (git-skill after-merge cleanup) |

`pending` and `created` never message; a registration observing `created` with
no checks at all also writes a `pr.no_checks_observed` Sprint event.

Two couplings reach the Sprint machinery in the same transaction: a `closed`
transition on a singly-linked work unit resolves that lane's live review
expectations (`registered_pr.closed_without_merge`), and a `merged` transition
on a lane not in `merge_ready` resolves them as
`registered_pr.merged_grant_bypassed` — a merge that bypassed the grant is
recorded, not hidden. `merged` additionally runs the review loop's merge
observation, whose pause receipts are signalled after the commit.

## Liveness expectations (`scripts/sprint_liveness.py`)

**Nothing creates an expectation any more.** Migration 0149 added a trigger,
`trg_sprint_liveness_acceptance`, that wrote one row the moment an actionable
Sprint message was read and accepted. Migration
`0193_retire_sprint_liveness_acceptance.sql` dropped it, no later migration
recreates it, and nothing in `scripts/` or `api/` inserts into
`sprint_liveness_expectations`. Accepting Sprint work creates no expectation,
and a database built from `schema.sql` plus every migration carries the table
with no writer at all.

**Resolution is all that remains, and only over history.** The watcher holds a
`SprintLivenessMonitor` and resolves a lane's live review expectations on the
`closed` and grant-bypassed `merged` transitions above; the review loop, the
message store and the Sprint domain call the same in-transaction entry points
(`resolve_in_transaction`,
`resolve_review_requests_for_work_unit_in_transaction`; `resolve` is a
standalone-transaction wrapper around the first, which no caller currently
uses). Those paths can only act on pre-0193 rows that an install still holds —
they keep a finished lane from carrying a stale historical expectation, and do
nothing at all on a database created after 0193.

**There is no evaluation half.** Decisions #126, #127 and #130 retired the
evaluator, and this delivery deleted its code: no liveness nudge, no Planner
escalation, no waking ninety-minute stuck-CI backstop, and no evidence
collector, quota probe or escalation router. Sprint health is a derived
progress-carrier projection; ordinary participant silence emits nothing, and
suppressor and stuck-CI conditions surface as non-waking board attention.
Nothing nudges a silent worker — raise a stall with the FnB.

The five `liveness.*` Sprint event types still carry field sets in
`sprint_board.py` so that rows written by the old evaluator, in databases that
already hold them, keep projecting a payload. No producer writes them now.
`POST /_sc/sprint/monitor` (`./sc sprint monitor`) still returns an
`"outcomes"` key for response-shape compatibility; it is always empty.

## Failure handling

A `gh` read that fails raises a sanitized `GitHubReadError` (first stderr line,
240 characters). The watcher then:

1. writes or coalesces a row in `pr_subscription_poll_failures` — a repeat of
   the same trigger and detail within one streak bumps `repeat_count`;
2. computes the backoff above and stores it, never shrinking a streak's delay;
3. writes one `pr.poll_failed` Sprint event per distinct failure, when the
   subscription belongs to a Sprint;
4. holds that subscription out of the scan until `retry_at`.

A successful observation clears the in-memory backoff. A response whose PR
number does not match the subscription is a read failure, never an observation.
Failures are per-subscription — one unreachable repository does not stall the
others — and the pulse loop prints any unexpected error rather than dying.

## Running it — and telling whether it is

Nothing to start: the single process-wide `sprint-pr-watcher` thread is
installed when the review server binds, and a commit that creates a
subscription nudges it through `notify_commit()`.

```
./sc sprint watcher-state --sprint <id>    bounded durable evidence (JSON)
./sc logs                                  server.log, UTC-stamped
```

`watcher-state` is the read to trust. Its `watcher.status` is derived from the
`sprint-pr-watcher` row in `daemon_heartbeats`:

- **`live`** — the last beat is within `3 × (interval + 20 s)`;
- **`stale`** — older: the thread is wedged, the server restarted without it, or
  every pulse is timing out on `gh`;
- **`never-started`** — no heartbeat row at all.

The same payload carries each registered PR's latest transition with its age,
the recent heartbeat history with `subscriptions_scanned`, and up to 20 poll
failures with their backoff and error detail — where an expired `gh` token or a
rate limit shows up in words. In `server.log`, look for
`sprint-pr-watcher: pulse failed (…)`, `: service failed (…)` and
`: PR discovery failed (…)`.

**A PR event that never arrived**: confirm the subscription exists and is not
already `merged`/`closed`; read `watcher-state` for a `stale` status or a
poll-failure streak on it; confirm the fact is one of the four that message (a
`pending` rollup is not); confirm the owner is the shell you expect, since
the message goes to the subscription owner and nobody else. No subscription at
all: read the head commit's trailers (`git log -1 --format=%B <head>`) — no
`@subfloor.local` trailer means the hook did not run for that commit.

## Limits

- **No subscribe or unsubscribe verb**: a subscription leaves the scan by
  reaching `merged` or `closed`.
- **Attribution needs the trailer.** A head commit made without the shell's
  `SC_SHELL_*` environment (so without the hook's trailer), or one only on
  another machine, is never attributed.
- **`gh` is the whole transport.** No webhooks, no GitHub App: losing the host's
  `gh` authentication turns every subscription into a poll-failure streak rather
  than an error anyone is told about directly.
- **`./sc sprint monitor` does not evaluate liveness.** It reconciles unread
  wake pickup once and returns the pickup, runtime and health projections with
  an empty `outcomes` list. Nothing else evaluates liveness either — see the
  liveness section above.
