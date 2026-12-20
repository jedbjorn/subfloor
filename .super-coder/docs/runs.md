# Runs and durable jobs

`sc job start --label gate -- <command and args>` registers an authenticated
owner and monotonic run id before launching the detached supervisor. The
command argv is passed without another shell evaluation. Labels are display
text and never form paths. `--timeout` accepts positive integer seconds.
After the supervisor confirms command startup, the caller can end its turn.
Use `sc job status <id>` for the authoritative outcome and delivery receipt,
`sc job tail <id>` for bounded log output, and `sc job kill <id>` to request
cancellation. `wait --for N` remains an optional bounded foreground wait.

`sc job tail <id> -n N` shows up to the last N lines from the final 64 KiB of
log data (including when reading local evidence offline or from a legacy job).
Long lines or older lines outside that window are clipped. The first displayed
line may be partial, and incomplete or invalid UTF-8 is decoded with replacement
characters. A log still being written may end with a partial line.

The command survives its launching harness. A service stop, reboot, or container
loss can interrupt computation; no interrupted command is automatically rerun.
The engine retains identity, evidence and notification intent. On startup and
five-second runtime pulses it reattaches a surviving supervisor incarnation or
records `lost` when it is proven gone without terminal evidence. `lost` means
unknown, never success. Unverifiable process identities are not signalled.

For a lost command or wrapped dev-kit job, the engine attempts to stop the
command group. The ledger must hold the checked-in child PID, start ticks
and boot ID. The kernel must confirm that the child leads its own session
and group and carries this run's engine-assigned evidence path. A shared
checkout or a PID in `meta.json` cannot establish ownership. Linux uses a
pidfd group signal. On kernels that reject the group flag, the engine signals
verified members individually and checks once more for late children while
the leader still owns its PID. Children can start between a scan and the
signals, so the command or its children may still be running. Darwin uses
process identities. If safe signalling is unavailable or the leader is gone,
children may also survive.

The terminal `spawn_error`, inbox result and wake report what happened.
For blocked runs the warning stays in `last_error`.
Check for unfinished work before starting another command.

The supervisor writes its local terminal record before submitting it through
the owner-authenticated terminal route. API outages retry with exponential
backoff capped at five minutes; local attempt time and error remain in the
run's evidence directory. The runtime can recover that record without the
launching session's token. General shell tokens are never persisted in job
metadata. Duplicate terminal submissions return the original receipt;
conflicting outcomes are refused.

Terminal state and the result inbox row commit atomically with any engine-wide
re-enter wake intent. The wake names the outcome and status/tail commands;
it conveys no review, merge or Sprint authority. A command or dev-kit wake
reads on its own, in the inbox or a chat: kind, label, id, outcome, exit and
cwd; for a dev-kit run, its receipt (hook, exit, duration and any pytest
counts) as recorded when the outcome was written; and any lost note. Status
and log are named for detail or a problem, not as a required next step. Each
run has its own message; transport may coalesce wakes. Status distinguishes `pending`, `enqueued`,
`consumed` (the exact wake appears in the native transcript), and `blocked`.
A broker run id alone is not consumption evidence. Settled receipts leave the
active reconciliation set, including non-job engine wakes. A completed turn
without consumption evidence is blocked for operator recovery. Invalid run or
receipt evidence blocks only that row with a bounded reason; other delivery
and runtime heartbeats continue. The supervisor bounds spawn-error text in its
terminal submission while retaining full local evidence.

Results of ordinary background runs (`sc job start` commands and background
dev-kit hooks) gather per owner across delivery pulses and arrive as one turn
(decision #497). A dev-kit result, or two or more pending results, wait until
10 seconds pass without a new one. A dev-kit result also waits while the
owner has another active background dev-kit run. A lone job result goes out
on the next pulse unless another of the owner's jobs or background hooks is
running; a running one adds only the 10-second grace, never a longer wait.
The first pulse at least 60 seconds after the oldest pending result releases
the batch, so later arrivals never push it back. Any other wake for the owner
releases the batch at once, in arrival order: an agent completion, a watcher
or probe, a PR notice, a direct or force-new wake, or an operator or armed
Sprint message. A paused Sprint's undelivered backlog does not. Outside a
Sprint route, a turn of several run outcomes opens with one header line: the
result count per outcome and the ids of runs that did not end `done`. Each
run's own message follows unchanged, with its own handling; the header adds
none, so an agent completion in the same turn keeps its review duty. The
header reads only immutable terminal state, so a retried delivery repeats the
same prompt even when a receipt arrives later. A Sprint route re-enqueues its
turns under their original keys, so its run turns carry no header. A CLI
recipient's batch still settles in its inbox.

A non-Sprint re-enter wake refused before dispatch with `SHELL_BUSY` retries
at 15, 60, 180 and 300 seconds. It retains the failed conversation attempts and
uses stable keys for subsequent attempts of the same completion intent.
Exhaustion or an invalid/deleted owner is visibly blocked, without an automatic
boot storm. Ordinary native failures are not replayed. Commands and probes
launched with `sc job start` in an interactive terminal record an inbox result
with `wake_state=none`. The result is readable in the current terminal session
or on re-entry. The launch-time delivery choice survives disconnect and
recovery. A browser wake waits out the CLI lock. The engine never injects into
the CLI session.

`run/jobs/<legacy-id>/meta.json` and logs remain readable by the legacy status
and tail commands. New job evidence lives in engine-allocated
`run/runs/<run-id>/`. An upgrade does not invent legacy ownership or issue old
completion wakes. During an API outage, status, tail, wait and list read local
ledger or legacy evidence and label it unauthoritative. Status and list expose
submission errors and attempt timestamps; a local terminal result does not
prove wake delivery. Ledger cancellation requires the authenticated API.

## API and integration boundary

Shell routes require a bearer token and derive ownership from it. Another
shell's run id cannot be read, signalled, or finalized. Loopback operator
routes expose the fleet and may request cancellation; they do not register or
submit execution outcomes. Cancellation verifies boot id, pid and start ticks.

| Route | Contract |
| --- | --- |
| `POST /_sc/runs` | `{registration_key,kind,label,argv,cwd,commit,foreground?,timeout_seconds?,inbox_only?}`; returns registered run with engine-allocated evidence path; retries require identical input. Only jobs and probes accept `inbox_only: true`. An `agent` run adds an `agent` object and omits `cwd` (see Subagent ledger) |
| `GET /_sc/runs` | Owner's runs, newest first, with `total`, `attention_count` and `limits` (see The Runs view) |
| `GET /_sc/runs/<id>` | Owner's authoritative state and wake receipt |
| `POST /_sc/runs/<id>/running` | Supervisor/child pid, start ticks, boot id, started timestamp. Refused (409) once the run has a terminal result; a supervisor that receives that launches nothing and submits nothing |
| `POST /_sc/runs/<id>/terminal` | `{state,exit_code,finished_at,spawn_error?}`; one immutable terminal payload. An `agent` run may add `agent: {head_commit?, uncommitted?}`, what the supervisor found in the worktree |
| `GET /_sc/runs/<id>/tail` | Bounded log text; absent evidence is identified |
| `POST /_sc/runs/<id>/receipt` | Owner-only immutable dev-kit receipt; duplicate identical submissions are idempotent |
| `POST /_sc/runs/<id>/prune-evidence` | Record pruned completed receipt evidence; preserve the row and parsed receipt |
| `POST /_sc/runs/<id>/facts` | Owner-only facts an agent run reports: `session_ref`, `provider_model`, `result_bytes`, `worktree_removed_at`; each is written once, an identical repeat is idempotent, a different value is refused |
| `GET /_sc/runs/<id>/result` | An agent run's final message, at most 256 KiB, with `truncated` and its recorded facts |
| `POST /_sc/runs/<id>/clean` | Owner-only, `{discard}`: records that an agent run's worktree is being removed by `sc job clean`; refused (400) while a run is live in that worktree |
| `POST /_sc/runs/<id>/kill` | Owner cancellation request; supervisor retains authoritative exit |
| `GET /api/runs[/<id>[/tail\|/result]]` | Operator projection; `?shell_id=`, `?kind=` and `?state=` filter the list |
| `POST /api/runs/<id>/kill` | Operator cancellation, guarded browser origin |

`kind` registration accepts `job`, `devkit`, `probe`, and `agent`. Native process
observations are reserved for the process-tree lane. Attachment columns remain reserved for their downstream lane. The snapshot includes runs
and delivery evidence after their message/conversation parents.

## Subagent ledger

Feature #96 (spec #273) adds `sc job` subagents. `sc job agent` registers an
`agent` run and detaches the job supervisor, which creates the worktree, runs
the harness, and ends the run (see Running a subagent). `sc job watch` adds two
watch forms (see Watchers). The browser shows both (see The Runs view), and the
`delegation` engine skill, granted to every non-Admin flavor, tells a shell
how to use them.

The two are for small delegated work with a clear report. Big work that needs
several shells, review and a merge is a Sprint.

Every run may record `timeout_seconds`, its time limit, fixed at registration;
`sc job start` sends its `--timeout`. Rows registered before this column
exist carry none.

An `agent` run is one headless harness run. Its registration carries
`commit` (the base commit, a full object id) and an `agent` object:
`harness`, `requested_model`, `requested_effort`, `effective_effort`, `branch`,
`adapter_version`, `brief_bytes`, `launched_from_run`, `continues_run_id`. The
engine assigns its `cwd`, the worktree `.sc-worktrees/agent-<run_id>`; a
continue is given the worktree, base commit and branch of the run it
continues. The facts live in
`run_agents`, keyed by `run_id`, and appear as `agent` on the run row in
`GET /_sc/runs`, `GET /_sc/runs/<id>` and the operator routes; a run of any
other kind has no `agent` key. The result route reads `result.md` beside the
run's log.

Registration holds the limits, inside its write transaction:

| Limit | Value | Refusal |
| --- | --- | --- |
| Live subagents for one shell | 3 | 429, naming the count and the runs holding the slots |
| Live subagents on the install | 6 | 429, naming each run and its shell |
| Run time | default 7,200 s; at most 28,800 s | 400 |
| Brief size | 64 KiB | 400 |
| Nesting | depth 1 | 403: a registration carrying `launched_from_run` (the `SC_JOB_AGENT_RUN` of a subagent's environment) is refused. It prevents delegated work whose owner can no longer be traced. A command job or probe from the same environment registers and belongs to the launching shell |
| Reviewer of an armed or paused Sprint | may not launch | 403. It prevents a review verdict that rests on a reader nobody assigned. Developers and the Planner of that Sprint register, as does a Reviewer outside one |
| Admin | may not launch | 403. Every non-Admin flavor may launch; Admin's command jobs are unaffected |
| A shell named `agent-<number>` exists | no shell may launch | 403, naming the shell. Its worktree is the path a run of that number would be given. Such a shell can only predate the reserved prefix; rename it. A name such as `agent-smith` names no run's worktree and refuses nothing |
| Harness, model, effort shape | harness is a shipped harness name; model and effort carry no leading dash, quote, backslash or control character | 400 |

A slot is held by a run in state `registered` or `running` that can still be
running. A finished, stopped or lost run frees its slot. An unfinished run
holds its slot while its supervisor or its harness process is proven alive
(pid, start ticks and boot id all match). Otherwise it frees the slot when its
supervisor is proven gone, or when its reconciliation was blocked (`wake_state`
`blocked`, left for operator recovery) and its supervisor is not proven alive.
`sc job kill` stops only a run whose process is running.

The run is registered before its worktree exists. The supervisor checks in
first and then creates the worktree, so a slow creation is a running run and
never a registered row with no process. If the worktree cannot be created, for
example because `.sc-worktrees/agent-<run_id>` was left behind by an earlier
run of that number, the run ends `failed` with exit code 127 and the reason,
and the launching shell is told as for any finished run.

A subagent runs in its own worktree so that it is not counted as its launching
shell's live session and does not read that shell's boot file. A shell
shortname of the form `agent-<number>` is refused at creation (other names
beginning `agent-` are allowed), and while any shell holds such a name every
subagent launch on the install is refused (403). Its environment is the launching
shell's, with `SC_SEAT` cleared and `SC_JOB_AGENT_RUN` set (inside the docker
sandbox it also gets the adapter's sandbox-only `sandbox.env`, as a shell or
chat launch of that harness does: Claude's `IS_SANDBOX`): it acts under the
launching shell's identity with exactly that shell's authority, and the engine
adds no refusal for what it writes. `SC_JOB_AGENT_RUN` marks that one process
tree only: a shell session launch and the API server both clear it at start.

## Running a subagent

```bash
sc job agent --harness <name> --model <selector> [--effort <level>] \
  (--brief-file <path> | --brief "<text>") \
  [--base <ref>] [--branch <name>] [--label <text>] [--timeout <seconds>]
sc job result <id> [--json]
sc job continue <id> (--brief-file <path> | --brief "<text>") [--label <text>] [--timeout <seconds>]
sc job clean <id> [--discard]
sc job list [--kind agent|probe|job] [--all]
```

- **Launch.** Every refusal comes before registration; a refusal registers
  nothing, creates no worktree and starts no process. The brief is copied to
  `brief.md` in the run's evidence directory. The run's `meta.json` carries the
  recorded command and, beside it, the positions of the engine's `{brief}` and
  `{run_dir}` tokens; the supervisor fills those positions and no others.
- **Supervisor.** It attaches the brief (standard input, or the argument the
  adapter names) before the process starts, and runs the harness in the
  worktree as the leader of its own process group. Standard output is the
  harness's report and is the run's log; standard error is appended to the log
  when the run ends. Exit, the run-time limit, `sc job kill`, and a signal to
  the supervisor itself all end with a signal to the whole group, then to what
  the harness started outside it (Codex runs its commands in their own group
  and session): its descendants, read before the group is signalled, and any
  process still working in the run's worktree whose environment carries this
  run's `SC_JOB_AGENT_RUN` (a terminal or shell merely sitting in the
  worktree is left alone); never pid 1 or the supervisor's own group. So no harness process outlives its run (on a host
  without `/proc`, only the group is signalled). A supervisor stopped by a
  signal records `failed` with that reason.
- **A supervisor that is killed** cannot do that. The runtime pulse then finds
  the run without a supervisor, stops the harness's process group, and records
  `lost`. The pid, start ticks and boot id of a run are written by its owner, so
  they are not enough to signal anything. The group is signalled only when the
  kernel also says the process is this run's harness: it leads its own process
  group, and its working directory is the worktree the engine assigned to the
  run. Pid 1, the server and the server's own process group are never
  signalled. The process identity and the worktree path used for that check
  are the ones the ledger held before the pass, never values a run's
  `meta.json` carries; a check-in that omits a value never clears one the
  ledger holds. The `lost` result (`spawn_error`) states what was found:
  that the engine stopped the harness; that it was running and was left
  running, because it could not be tied to the run or the signal was not
  permitted; or that it could not be checked because the ledger holds no
  complete identity for it, so it may still be running. A harness proven
  gone gets no note. The wake repeats the note on a line beginning
  `When the run was marked lost:`, and the run row in the browser shows it.
  A row whose reconciliation was blocked gets the same stop, on the same
  evidence, once its supervisor is proven gone; it stays blocked, with what
  was found added to `last_error`.
- **Result and facts.** Before the terminal result is submitted the supervisor
  writes `result.md` (the final message, or a line saying there was none) and
  `facts.json` (`session_ref`, `result_bytes`, `worktree_removed_at`), and
  posts the facts. The terminal route reads `facts.json` if the post did not
  arrive, so the wake written in the terminal transaction states them either
  way. A `session_ref` that could not be an argument of a later resume (a
  leading dash, a quote, a control character) is refused when written.
- **Wake.** An agent's wake states the state and exit, harness, model and
  effort, time run against its limit, the worktree (or that it was removed
  unchanged), branch, HEAD, whether uncommitted changes exist, the result size,
  and the result, tail, continue and clean commands. It carries no part of the
  final message. When the terminal result carries the engine's own note
  (`spawn_error`), the wake has one more line: `Reason:` with why a run never
  started, or `When the run was marked lost:` with what the engine found of
  the harness process at that time.
- **Worktree.** When a run ends with no uncommitted change and HEAD still at
  the base commit, the supervisor removes the worktree and records
  `worktree_removed_at`; a branch the run created is kept. Untracked files
  count as a change whatever git is configured to show
  (`status.showUntrackedFiles`, submodule ignore settings and a global
  excludes file are overridden). Files the repository itself ignores do not
  count and are removed with the worktree; the wake says so. Otherwise the
  worktree is kept until `sc job clean`, which refuses while a run is live in
  it, and refuses uncommitted changes or commits on no remote branch unless
  `--discard` is given. A discard is recorded (`worktree_discarded_at`).
- **Continue** registers a new run (`continues_run_id`) with its own slot and
  time limit, on the earlier run's harness and model, resuming its
  `session_ref` in its worktree. A removed worktree is recreated at the same
  path, on its branch when that exists, else detached at the base. It is
  refused while a run is live in that worktree, when no session reference was
  captured, for another harness or model, for an adapter with no resume form,
  and after a discard.
- **Usage.** `sc analytics sweep` gives a session whose working directory is
  `.sc-worktrees/agent-<run_id>` the launching shell's id and that run id
  (`session_token_usage.run_id`), and writes the totals to the run row's
  `usage_json`. A continued subagent works in the first run's worktree, so its
  usage is counted on that first run.

## Identity and authority

A subagent is not a shell. It has no shell row, no boot file, no seed, no inbox
and no chat. It acts under the launching shell's identity, with that shell's
API token and git identity, and holds exactly that shell's authority, no more
and no less. The engine sees its `sc` calls as the launching shell's and adds
no refusal for what it writes to `sc mem`, to git or to GitHub. The brief
governs what it does, and the launching shell is accountable for it: a merge by
a subagent is a merge by the launching shell and needs what that shell's merge
needs. A subagent's report is input to the launching shell, never proof.

The run belongs to the launching shell. Another shell's token cannot read,
stop, continue or clean it. The operator sees every run and may stop any of
them; the operator cannot launch one.

## Watchers

Every `probe` run is a watcher: `sc job start --until`, and two named forms on
the same supervisor. One shell may have 10 live at once; the eleventh
registration is refused (429) naming the runs that hold the slots.

- `sc job watch pr --pr <n> [--repository owner/name] [--every <s>] [--timeout <s>]`
  reads the PR every 60 seconds for at most 3,600 seconds, through the PR
  watcher's reader and state normalization, and ends when the state is green,
  red, merged or closed. Green means proven green at the head commit. A PR that
  cannot be read when the verb runs starts no watch. It creates no
  subscription and changes nothing in the PR watcher.
- `sc job watch timer --after <s>` ends `done` when the delay has passed. The
  delay is at most 86,400 seconds (24 hours); more is refused (400).

Their ledger `argv` is `sc job watch <form> ...`, which is how the condition is
read back. The wake names the condition, the final state and, for a PR, the
head commit, and grants no merge authority.

## The Runs view

The browser shows runs in two places: the **Runs** drawer in a shell's chat
rail, and **Shells → Runs**, the fleet view. Both draw the same rows from
`GET /api/runs`. There is no control that launches a run: shells launch, the
operator sees and stops.

- **Every row** shows the owner, kind, state, exit code and wake state, then
  the time: a live run shows the time elapsed and the time left against its
  limit; a finished run shows how long it ran and its limit. The time comes
  from the ledger's start time and `timeout_seconds`; a run registered without
  a limit says so. **Tail**, **Copy status command**, **Kill** (live runs) and
  **Attach receipt** (finished runs) are on every row.
- **A subagent row** adds harness, model and effort, and a **Result** action
  that opens the final message with its recorded facts. It reads
  `GET /api/runs/<id>/result`; a truncated result says so.
- **A continued subagent is one thread.** The newest run is the row; the
  earlier runs of the same worktree are folded beneath it. The thread's tokens
  are shown on that newest row, and on the folded first run labelled as the
  thread's, because the usage sweep counts a thread's usage on its first run.
  Tokens appear once a sweep has read them. The figure is input + output
  tokens only, on the row and in `sc job list`; the Analytics tab also counts
  cache reads and writes, so its figures are larger.
- **A watcher row** (kind `probe`) shows its form (`until`, `pr` or `timer`),
  its condition, and its last attempt. A finished watcher's last attempt is in
  its terminal result; a live one's is read from the end of its log.
- **Notes.** A row whose terminal result carries the engine's note
  (`spawn_error`) shows it: `Reason:`, or `When the run was marked lost:`
  with what the engine found of the harness process at that time. A row blocked for operator recovery
  shows its `last_error`.
- **Limits** are stated once at the head of each list, from the `limits` object
  of the list response: live subagents for the shell against 3 and on the
  install against 6, and live watchers for the shell against 10. A list at a
  limit says so in words. The fleet view with no shell selected gives the
  install's counts and names each shell that is at a limit.
- **The kind filter** of the fleet view offers `job`, `agent`, `probe` and
  `devkit`. The tab's badge counts running and blocked runs of every kind.

`limits` is `{agents: {per_shell, per_install, install_live, shell_live?,
by_shell?}, watchers: {per_shell, install_live, shell_live?, by_shell?}}`. A
run is counted as registration counts it. `shell_live` is present when the
list is for one shell; `by_shell` is given to the operator routes only.

The **Worktrees** tab labels a worktree named `agent-<run_id>` with that run
and the shell that launched it, the harness and model, and the newest run that
worked there and its state (`agent` on the entry in `GET /api/git-state`). A
directory of that form with no run in the ledger is labelled as such.

## Dev-kit receipts

Direct GUI-seat shell `sc test`, `sc lint` and `sc typecheck` calls each register
one `devkit` job. The caller waits up to five seconds after launch and prints the
id. A finished hook returns its actual status. A `pending` message and exit 75
mean the result is still outstanding. End the turn; the wake states the
outcome and receipt, and `sc job status <id>` and `sc job tail <id>` give
detail. The hook attaches its receipt before completion and produces one
owner wake even when it finishes during the wait.

For a chain that must wait for every hook, use
`sc job start -- sh -c './sc test && ./sc lint'`. The hooks run in the
foreground with their own receipts and real exit statuses. Only the parent
job wakes the owner. Nested hooks also get fresh foreground runs. The runner
strips the job and wrapper markers before invoking fork code and uses a
separate nesting marker. TUI, Admin and `deps` calls stay foreground without
a completion wake.

Foreground registration sets
`foreground: true` (devkit only). This immutable registration attribute makes
terminal submission and reconciliation retain `wake_state=none`; terminal
callers cannot suppress a wrapped job wake.

Logs and adjacent `.receipt.json` files live in the invoking checkout's
`.sc-state/local/devkit-logs/<hook>/`. Receipts record the declared hook argv,
appended arguments, checkout, host/container seat, starting Git commit and
branch, status, duration and log. Pytest summaries include counts and failing
node ids; missing terminal summaries remain null. Full-output mode also retains
the streams and receipt. A standalone CI/operator invocation without shell API
credentials produces local evidence without promising a ledger row or wake.

Authenticated hooks register before execution; refusal launches no command.
Receipts persist beside the engine-allocated run evidence before completion,
so reconciliation can recover them after an API outage. Owner-only receipt
submission is idempotent and refuses conflicting data. The newest twenty
log/receipt pairs per hook are retained; pruning records `evidence_pruned` on
the ledger first. If the ledger cannot acknowledge pruning, both files remain.
The row and structured receipt outlive the files. These receipts describe local
execution; GitHub checks remain the merge-gate evidence.

## Agent conversation evidence retention

`agent_evidence_retention.run_batch` applies the shared rolling 30-day UTC
policy to engine-owned headless agent evidence. The inclusive cutoff comes
from `conversation_retention.cutoff`. The actual storage paths are shared
across the Claude, Codex, Kimi and OpenCode adapters.

| Writer / store | Expiration rule |
| --- | --- |
| `job._launch_agent` → `.super-coder/run/runs/<run_id>/brief.md` | The brief is written before the recorded start. Expire at 30 days from that creation upper bound. |
| `job.supervise_agent` → `log`, `stderr.log`, `result.md` in the same directory | The stream and final result can contain content created until the supervisor finishes. Expire the whole file when the later of ledger and local finish timestamps reaches 30 days. |
| Codex's agent spawn plan → `last-message.md` in the same directory | Same finish-time bound. Only a recorded file-result plan establishes ownership of this name. |
| `RunStore.terminal` → `wake_message.body`, `shell_messages.body` | Expire each proven run-linked payload at 30 days from its own `created_at`; keep message identity, read/delivery state, wake membership and the run link. |
| `run_agents`, `facts.json`, `meta.json`, `runs` | Retain session, routing, worktree/branch, result-size, accounting, command token plan, terminal outcome and activity facts. The brief travels as a file or a materialized process argument and does not enter the stored argv. |

The legacy and current agent layouts use the same ledger-allocated path and
creation bounds. A touched or copied file's mtime does not renew retention.
The stdout and stderr streams are opaque harness output and may include
several events without reliable per-event timestamps. Whole-file expiry uses
the last possible creation time, so earlier bytes can remain until the final
bytes are due. Registered/running agents and a terminal agent with a live
continuation in its worktree or session are deferred. A lost run with unfinished
metadata needs proof both supervisor and harness incarnations have gone.
Unverifiable process identities, missing or inconsistent ownership metadata,
linked paths and nonregular files are deferred for later investigation.

The cleaner checks the exact registered path and matching `meta.json` against
the ledger. It pins directory descriptors for every component, refuses links
and multiply-linked files, and rechecks file and directory identities before
unlinking fixed owned names. It never follows a link to a target or writes to
an opened evidence file. The remaining POSIX check-to-unlink race is confined
to the fixed name in the pinned directory. The caller must supply the actual
absolute engine path used in the ledger, with no symlink components.
`sc job result` reports unavailable after expiry, with its recorded byte size
and agent facts. The tail route reports missing evidence. The run row, worktree,
ordinary job outputs, attachments, session reference and continuation links are
preserved. Continuation uses a new brief and evidence directory and the retained
native session reference.

### Maintenance integration

Call `agent_evidence_retention.run_batch(con, engine, now=..., after_run_id=0,
limit=32)` on an explicitly supplied migrated SQLite connection outside a
transaction. `engine` is the `.super-coder` directory. The function scans at
most `limit` ledger rows (including non-agent rows), returns content-free
`scanned`, `files`, `wake_bodies`, `deferred`, `unsafe`, `failed` counts and
`next_after_run_id`. Continue with that cursor until it is `None`, then start
at zero in the next periodic pass. Production passes use `agent_only=True`
and `through_run_id` to seek indexed `run_agents` rows up to a fixed high-water
mark, with `continue_on_error=True` to count individual failed attempts and
revisit them on the next pass. The scheduler persists progress within the
instance maintenance namespace and drains unfinished passes in bounded slices
between ordinary sweeps. The diagnostic default still scans ledger rows and
reports unprovable agent facts. A repeated page is safe after interruption;
missing owned files and already-expired wake bodies are idempotent. Counts of
unsafe/deferred items represent attempts, so they can recur across passes.
The function checks wake eligibility before acquiring a writer lock. Fresh,
already-expired and deferred payloads require no write transaction. Eligible
payloads have their ownership and delivery state checked again inside the
transaction. The non-unique partial index added by migration 0305 bounds the
inbox ownership lookup and permits older snapshots with ambiguous links.
Filesystem work runs outside the SQLite writer lock. Terminal state is
immutable, and later continuations only use the preserved facts. The scheduler
owner invokes this callable periodically, yields between slices, retries busy
writers and performs SQLite WAL checkpointing after the sweep. Secure deletion
is enabled for SQLite updates.

The wake body is constructed from run facts and may contain a free-text label
or diagnostic. Standalone copies are redacted only when the exact run link,
owner, message kind and idempotency/dedupe key agree. A delivery claim for the
recipient or unsettled engine wake receipt defers wake redaction. The parent
engine chat retention handles browser wake prompts, including batched turns,
and their event copies. Legacy CLI diversion copies which lack an explicit
run link and dedupe key cannot be attributed safely. Durable shell memory,
free-form terminal diagnostics and labels, worktree files, legacy `run/jobs`
command evidence, unknown directories, and other messages remain intact.

Native harness transcripts and session retirement, existing managed snapshots
or backups (including earlier `run_agents`, wake and inbox rows), analytics,
and operator-exported or manually copied content have independent lifecycles.
The native retention owner needs to preserve live agent session references
and coordinate stale continuation refusal before removing the native session.
This callable never opens a harness home or a backup. Filesystem snapshots,
old WAL frames held by readers and physical storage recovery remain outside
logical deletion.
