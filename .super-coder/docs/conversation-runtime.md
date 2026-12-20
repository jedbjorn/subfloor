# Browser-conversation runtime

**Posture: current operator runbook.** Applies to every install that serves the
review layer. The FnB at the browser holds every operator verb here — there is
no CLI for Stop or Close. Example pids are illustrative. The user-facing
workflow lives in the [user guide](../../docs/README.md#browser-conversations);
authority and session minting live in
[the interface trust boundary](interface-trust-boundary.md).


A browser chat is a real native harness process, launched by the API server in
the shell's worktree. In-process services dispatch turns, watch for output, terminate what outlives
its turn, displace a chat that has gone silent, and expire stored conversation
content. None of it is a separate daemon — all of it lives
inside the review server and dies with it. The governing invariants: **nothing
alive may be invisible, and nothing visible may be nameless.**

## Runtime services

All are started from `start_runtime_services()` in `api/server.py` after the TCP
bind succeeds, so a losing duplicate process never dispatches a queued prompt.

| Service | Thread name | Cadence | Owns |
|---|---|---|---|
| Conversation broker (`scripts/conversation_broker.py`) | `conversation-broker` | commit-woken; 10 s heartbeat, 5 s lease recovery | claiming queued turns, launching the harness, streaming normalized events, finishing runs |
| Conversation reaper (`scripts/conversation_reaper.py`) | `conversation-reaper` | 60 s sweep | signalling process groups no chat links any more |
| Activity monitor (`scripts/activity_monitor.py`) | inside `sprint-runtime` | 5 s pulse | the chat inactivity ceiling and failed engine-wake recovery |
| Conversation retention (`scripts/conversation_retention.py`) | `conversation-retention` | startup, then 60 s after each sweep | engine transcript and upload expiry; native reference retirement |
| Active-chat registry (`scripts/active_chat_registry.py`) | — | called by the others | the one-active-chat-per-shell link and its process identity |

The broker is **commit-woken, not interval-polled**: routine dispatch follows
startup, a post-commit `notify_commit()`, or a worker's terminal notify, and its
timers exist only for bounded crash reconciliation.

## Conversation stream retention

The Codex app-server shares one stdout pipe for RPC replies and native
notifications. A run can emit notifications before its `turn/start` reply
while the broker is still waiting to start the stream. The reader admits
notifications into an ordered, per-app-server backlog of at most 4,096 frames
and 8 MiB of serialized JSON payload. It can dispatch replies, including Stop
and steer acknowledgements, even when the consumer is paused. Native item and
turn snapshots retain the metadata used by normalization and steering. The
backlog excludes repeated full item text, tool outputs and ignored notification
types. History RPC replies retain their full native results.

When either limit would be exceeded, the transport stops its owned app-server
process group and reports `HARNESS_NOTIFICATION_OVERLOAD`. Already admitted
notifications are available in order before the stream error. Outstanding and
subsequent RPCs receive the transport error promptly unless their reply was
already delivered. A lost steering reply remains uncertain under decision #496.
Check the broker's event-persistence health before retrying an overloaded turn.
No overflow queue or disk spool is used. The byte limit covers queued payloads.
Additional memory consists of bounded per-frame queue overhead, the frames being
decoded by the reader and consumer, and the broker's separate bounded event queue.
The size of an individual native JSON frame and full history reply depends on
the harness.

SSE wake generations exist only while at least one authorized stream holds a
subscription for that chat. Each stream registers before its replay query and
captures the generation before every query. A commit between a query and its
wait therefore wakes that stream immediately. Each commit wakes the listeners
for its own chat. Each disconnect or cancellation releases the listener's
outstanding wait. The last one removes the chat's wake state. Durable sequences
remain in the database for later reconnects.

Reproduce the deterministic retention and SSE lifecycle checks with

```bash
./.subfloor/dev-kit test -s -q tests/test_conversation_stream_bounds.py \
  tests/test_conversation_api.py::ConversationEventStreamTest
```

The synthetic app-server sends 1,025 small deltas before a start reply and
also attempts 8,192 deltas with 8 KiB bodies while the consumer is paused.
The offered payload exceeds 64 MiB. The retained serialized backlog is at most
8 MiB. The count-limited burst, oversized frame, stalled broker producer,
concurrent RPCs, EOF, cancellation and process cleanup are checked in the same
fixture.
The wake-state test notifies 10,000 distinct chats with and without listeners
and requires zero retained entries after the listeners close.

## The state machines

`scripts/conversation_state.py` holds the vocabulary, mirrored by migration 0132
whose DB triggers are the final backstop. Code checks the edge first so a caller
gets a typed error instead of an `IntegrityError`.

| Machine | States | Notes |
|---|---|---|
| conversation | `idle` `queued` `running` `waiting` `error` `closed` | `closed` returns only to `idle` (a send reopens the chat) |
| message | `accepted` `queued` `running` `completed` `failed` `cancelled` | the three terminals are absorbing — a message never leaves one |
| run | `leased` `starting` `running` `succeeded` `failed` `cancelled` `unknown` | `unknown` is a terminal, not an error |
| outbox | `pending` `claimed` `dispatched` `cancelled` | |

## Stop and Close are different verbs

Both are FnB actions in the Chats tab. They are not degrees of the same thing.

**Stop** — `POST /api/conversations/<cv_…>/interruptions`, optional `run_id`.
It asks the current turn to stop and never kills anything outright:

- an active `leased`/`starting`/`running` run gets a durable interrupt intent
  plus, when the broker holds the worker, immediate delivery through the
  adapter — for Claude, `SIGINT` to the turn's own process, or to its recorded
  group when the turn was attached rather than piped;
- if the newest active run has **no process of its own** — a run deferred
  `SHELL_LINGERING` behind an earlier turn's surviving process — Stop resolves
  the chat's *lingering* process instead and `SIGINT`s that group. Before
  PR #1603 Stop picked the deferred run and the process holding the chat never
  heard it;
- with no live process at all, Stop answers `409 RUN_ALREADY_TERMINAL`.

**Close** — `PATCH /api/conversations/<cv_…>` with `{"state":"closed","version":N}`.
Since PR #1603 close **is a kill**. In one committed transaction it cancels
queued turns, records `conversation.close.requested` and `conversation.closed`,
sets `closed`, and deletes the `active_shell_chats` link. Immediately after the
commit it terminates every process identity the chat still linked — the registry
process and any active run's — through `shell_liveness.terminate()`: pidfd-bound
`SIGTERM`, then `SIGKILL` after a 3 s grace, including the group each process
leads. A failure to signal never fails the committed close; it is printed and
left to the reaper. Closing is unconditional: a live turn does not block it, and
`state` may only ever be changed to `closed`.

## Live steering: messages sent during a running turn

Decision #496. There is no setting: a message queued while a Codex turn runs
is delivered into that turn with the app-server's `turn/steer`
(`threadId`, `expectedTurnId` = the run's native turn, `input`,
`clientUserMessageId`), instead of waiting for the next turn. A Claude turn
takes it too, written into its stdin while it runs a tool (see *Claude*
below). Nothing is interrupted or cancelled; Stop and Close are unchanged.
Other harnesses have no `live_steering` capability and keep the queue.

- **Who sends it.** A commit wake only raises a flag on each live run; the
  run's own worker reads the queue and calls the harness, outside any
  transaction, at most every 0.1 s even when the stream is silent. One shell's
  harness never holds up another's.
- **What may join.** Queued messages are read oldest first, and only when
  the running turn is this broker's exact native turn, not a compaction, not
  stopping, not recovered or a continuation, the chat is not closing, the shell
  is not Admin, and no compaction is waiting for its re-ground line. Operator
  prompts join. An engine wake turn joins only when every fact it carries is a
  job/run outcome from the runs ledger (`runs.message_id`), still open and not
  on a busy retry, and the shell has no live terminal seat (#424).
- **PR event notices wait without blocking.** A notice is known by provenance,
  never by text: an engine turn whose every wake fact is a `notification`
  keyed `pr-transition:` by the PR watcher. It stays queued until the turn
  ends (#458) and is passed over, so the operator message or job result
  behind it still joins the running turn, however many notices wait. At the
  boundary the notices run in their own order, each once. Every other message that may not join (a
  manual compact request, a message refused or returned before, a delivery
  in doubt, any other wake) holds every later one back, so order is kept.
- **Accepted is not read.** Codex answers `turn/steer` as soon as it queues
  the input; the turn reads it only at its next model request, and a turn
  stopped first never does (Codex 0.155.1, job 614). So an answer naming the
  expected turn only reserves the message: the steer is `acknowledged`, the
  message stays `queued` and its outbox row `claimed` (lease expiry never
  re-queues it), and the next queued message may follow it.
- **Read.** The proof is the turn's own `userMessage` item carrying the
  steer's client id (`clientUserMessageId`, stored as `client_ref`): live from
  the stream, or from `thread/read` of the exact turn when it ends. Item ids
  are not used (they differ between the stream and history on 0.146.1); text
  is not used (repeated text is told apart by client id). Then the message
  goes `queued → running`, its outbox row is closed (`cancelled`, with
  `last_error` naming the run), the steer is `delivered`, and a
  `message.steered` event places it in the transcript where the turn read it.
  It ends with the run's outcome, Stop included. It is never sent again: a
  client id is used once, since Codex runs a repeated one twice.
- **Stop before the read.** When the turn ends, a steer not yet read is
  settled from the exact turn's `thread/read` record. Only a complete record
  proves absence: the turn finished (`completed`, `interrupted` or `failed`),
  its items are listed in full, it is the thread's latest turn, every input
  has a client id, the first is the run's own trigger, and no other turn holds
  the id. Then the message goes back to `pending` exactly as Stop leaves any
  queued follow-up: it starts a later turn once, in order, and is never
  steered again; a job result's wake stays `enqueued` for that turn.
- **Refused or unsupported.** An error answer (turn ended, wrong turn,
  method not found) puts the message back to `pending` and marks the steer
  `declined`; it starts the next turn as before. The run stops offering
  messages for the rest of its turn, so a refusal never repeats.
- **In doubt.** A lost or timed-out answer, or one naming another turn,
  leaves the steer `sending` with the outbox row `claimed`; later messages
  wait behind it. It is settled like an unread one: read → delivered;
  absent from a complete record → queued once. With no usable record
  (unreadable, still running, a summary view, inputs without client ids, a
  later turn) an unread steer is never replayed: the message is `failed`
  with a `message.steer.failed` line and the transcript's Retry. A broker
  that dies meanwhile leaves the same record to the recovering broker or to
  the run's finish.
- **Close.** Close cancels every queued message, held steers included, at
  once; nothing the turn later reads or leaves unread is revived.
- **Busy writers.** The worker keeps what it proved (read or unread) for
  each steer until the run ends. A read seen live joins the run's ordered
  event queue: it is committed before, or in the same transaction as,
  anything the turn said after it, however long a busy SQLite writer holds
  the queue back; the message is never sent twice. A write still lost when the
  turn ends is applied in the transaction that ends the run, on every
  terminal path (an error finish included), so a proof never turns into a
  failure, a lost return or a blocked wake.
- **Wake receipts.** A job result's wake is consumed by the run whose turn
  read it, recorded in the same transaction that ends that run. For the
  run's own trigger the proof is the exact turn's recorded prompt (Codex
  `thread/read`), read outside any transaction and recorded by the finish;
  nothing is recorded without it.
- **Transcript pages.** A reply belongs to the latest user message before it
  in its run (the trigger or a steered message) and appears on that message's
  page, so a long steered turn's replies are on exactly one page each. Pages
  stay by message id, within the usual turn and byte budgets. The default
  page also shows the prompt that owns the newest reply when it is older
  than the page's oldest one (a notice that waited while later messages
  joined the turn runs last): one prompt more at most. The cursor names it,
  so older pages leave out just that one, and the byte budget drops it last.
  A `message.steer.failed` line stays with its message whatever page the run
  it was sent into is on. The page merges an older page by event order, since
  a steered message sits where its turn read it, between newer items, and
  moves a drawn message to its new place when a turn takes it (moves are
  placed from the end of the page, so messages one request read together
  keep their order). A reply that arrived live for a prompt older than the
  loaded window is on an older page too: loading it then takes one fresh
  window, which shows that reply with its prompt, and reloads as many older
  pages as were open. Any other repeat is refused as a conflict. Stream
  events that arrive while a fresh window is read are held (2048 at most)
  and replayed past the sequence the window reaches, so a reply that ends
  during the read still shows its last text and its turn still ends; more
  than that reopens the stream from the window.

### Claude

Claude has no steering request, so a Claude browser turn reads its input as
stream-json from a stdin the worker holds, and a steer is one more user line
written there. The ledger, the candidate rules, receipts, transcript order
and Stop/Close above are the same; what differs is when a line may be
written and what proves it was read (Claude Code 2.1.352, jobs 605/606).

- **Which turns.** Only a fresh or resumed turn this broker launched and
  streams, on a build `adapters/claude/adapter.json` `conversation.live_steering`
  verifies (`claude --version` at launch, probed once per installed binary,
  and the turn's own `system.init`). Any other build, an unreadable version, a
  `/compact` run and a recovered or attached turn keep the plain `-p <prompt>`
  launch and the queue, exactly as before.
- **When.** Claude takes a written line into its next model request after
  the tool calls in flight finish. A line written while the turn's last
  request is already generating runs as one more native turn in the same
  process. So a line is written only while top-level tool calls are
  outstanding: after an assistant message ends with `stop_reason: tool_use`,
  until its last `tool_result`, and never after the turn's `result`, a Stop,
  an in-turn compaction, a trigger no request named, or a write that was cut
  short. While that window is shut nothing is claimed or declined; the
  message waits, in its place, for the next opening or the next turn. A
  window that shuts between the broker's look and the write sends nothing
  (`deferred`): the claim is undone and the message is offered again.
- **Ids.** A steer's `client_ref` is the exact uuid of its input line, and
  the trigger's uuid is the run reference (`claude-<uuid>`). Repeated text is
  told apart by uuid.
- **Accepted is not read.** `command_lifecycle` `queued` only acknowledges a
  line. It is read when a `system.status` `requesting` or a `result` names its
  uuid in `user_message_uuids` (live), or when the run's transcript slice
  holds a `queued_command` attachment with that `source_uuid` or a user entry
  with that uuid. The slice starts at the run's launch offset; an attach after
  a broker restart reads with its own cursor and leaves that offset. It
  reports a read not yet recorded at that input's entry, before what follows
  it, and starts after the entry of the last read already recorded, since
  everything before it was stored first. It reads nothing on until the entry
  of every recorded read is whole; if the process exits first, the run fails
  and nothing earlier is replayed. An attached run completes only if the
  slice's last user or assistant entry is assistant text with no tool call: an
  earlier reply followed by an unanswered input, or a reply that only calls
  tools, fails it. A restart that finds the process gone (or that loses it
  before the attach) reconciles from the same slice with the same rule: the
  run completes only if every recorded read has a whole entry and a reply
  follows the last of them; otherwise it fails with nothing replayed.
- **The turn's end.** At the turn's `result` the stdin is closed: Claude
  finishes what it accepted and exits. A line accepted just too late then runs
  as the extra native turn, read by the same run. That turn owes its own
  result: the first `result` stops being the run's end once the line is read
  after it (stream and broker) or its `command_lifecycle` `started` follows it
  (stream; started alone is not a read). The run is not finished early as
  lingering while any accepted line is unread by the broker or read with no
  later result. The extra turn's result ends the run, Stop during it cancels
  the run, and an exit with no result fails it. A process that exits
  abnormally (a nonzero exit, or a stdout that broke off) while an input it
  was sent has no result after it and was not `discarded` cannot end in its
  earlier success, whatever stdout showed of that input: the run fails, or is
  cancelled after a Stop, once the exit is verified. Absence from such a
  turn's stream proves nothing. Absence is proven only when the whole stdout
  was read to its end and the process exited after a result, and no other
  trace names the uuid (a lifecycle past `queued` other than `discarded` with
  no request naming it, a write cut short, or a mention in the transcript);
  then the message goes back to the queue once. Anything weaker leaves it in
  doubt: failed visibly, never resent. Stop (SIGINT) during a tool ends the
  process without the unread lines (`aborted_tools`, exit 0, each line
  `discarded`), so they return to the queue once.
- **Writes.** Every write is non-blocking and bounded (2 s for a steer, 30 s
  for the trigger). A refused write with nothing sent declines (the message
  starts the next turn); a partial one is in doubt and shuts the window. A
  stream the broker stops reading (reconcile) has its input ended so the
  process drains and exits instead of waiting.

## A lingering process is background work, not a bug

A harness can emit its `result` and keep working — background tasks, a long
tool call. The broker consumes the whole stream rather than breaking on the
first terminal. When a pending terminal has been quiet for
`linger_grace_seconds` (3.0) while the process is still alive, the run finishes
early so the reply is visible, but **keeps its registry process link** and the
same worker watches on. Meaningful output then opens a *continuation* run — same
trigger message, attempt+1, same session and process identity, with a
`run.resumed` event. A verified exit with no continuation releases the link.
Nothing on this path signals a process.

While that link is held, the chat projects
`process: {pid, start_ticks, alive, lingering, since}`, the GUI pill reads
"process still running · pid N", and Stop stays enabled. A follow-up send is
refused `SHELL_LINGERING` naming the pid, rather than starting a second process
on one native session file. A
Sprint wake for that shell is **deferred**, not failed: lease re-armed, message
still queued, one `run.deferred` event, bounded at 120 deferrals.

## The reaper ladder

The reaper acts only on runs **no active chat protects** — the registry link is
the protection, so a process becomes reapable the moment the FnB closes the
chat. Candidates are live runs (`starting`/`running`) with a pid, plus terminal
runs that still carry one (the lingering case), excluding any run whose ladder
already ended with its own `run.interrupted`/`run.reaped` event.

Each sweep advances one rung per candidate:

1. younger than `young_grace` → skipped;
2. process gone or pid recycled → finish, record the outcome, clear the identity;
3. no signal yet → native interrupt through the broker, recorded as `interrupt`;
4. `interrupt` older than `term_grace` → `SIGTERM` to the process group;
5. `SIGTERM` older than `kill_grace` → `SIGKILL`, then finish.

On an **already-terminal** run the reaper writes a `run.reaped` event and
nothing else: state, `ended_at`, message and conversation belong to whoever
finished it. An `unknown` run keeps `run.interrupted`. A run it proves exited
also loses its process identity, so it leaves every later scan — that plus
migration 0265's partial index on `conversation_events(run_id, event_type)` is
why the sweep is cheap on a long-lived engine (PR #1604).

## Config — environment only

There is no `instance.json` block. The reaper and the activity ceiling read the
environment of the server process; every broker constant (8 workers, 30 s lease,
10 s heartbeat, 5 s recovery, 3.0 s linger grace, 120 deferrals) is a
constructor default with no env override.

| Variable | Default | Effect |
|---|---|---|
| `SC_REAPER_HEARTBEAT_SECONDS` | `60` | sweep interval; must be positive |
| `SC_REAPER_TERM_GRACE_SECONDS` | `15` | interrupt → `SIGTERM` wait; `0` allowed |
| `SC_REAPER_KILL_GRACE_SECONDS` | `15` | `SIGTERM` → `SIGKILL` wait; `0` allowed |
| `SC_REAPER_YOUNG_GRACE_SECONDS` | `30` | minimum run age before the ladder starts |
| `SC_CHAT_INACTIVITY_CEILING` | `3600` | seconds of chat silence before the active chat is closed for inactivity |
| `SC_CHAT_COMPACT_WINDOW_CLAUDE` | `250000` | fallback for Claude's auto-compaction trigger (tokens) in browser chats, used only until a value is saved on the Claude Harness card; `off` turns auto compaction off, never idle compaction |
| `SC_CHAT_COMPACT_WINDOW_CODEX` | `250000` | the same fallback for Codex |
| `SC_CHAT_COLD_RETURN_TOKENS` | `60000` | context size (tokens) at or above which an idle chat gets the cold-return notice |
| `SC_CHAT_COLD_RETURN_MINUTES` | `60` | minutes since the chat's last activity after which that notice is due |

The two compact-window variables are fallbacks for the per-harness
compaction settings (see [Per-harness compaction
settings](#per-harness-compaction-settings-threshold-and-idle-compaction)): a
value saved on the harness's card replaces the variable for that harness, and
the order is saved, then the variable, then the default 250,000. `off` turns
that harness's auto compaction off and leaves idle compaction to the card's
dropdown. A value below 90,000 is raised to 90,000 when the engine decides.
They are read from the server environment at each dispatch, so a restart of
the server process is what picks up a change to a variable; an open chat then
takes it on its next turn. A value that is neither a positive whole number nor
`off` logs a warning and uses the default. Only Claude and Codex read one;
Kimi and OpenCode are set on their cards alone. The two cold-return settings
are read whenever a chat is projected; a value that is not a positive whole
number logs a warning and uses the default.

### Setting the four chat-compaction variables

The server process reads them. On both runtimes, export the variable in the
shell that runs `./sc launch` or `./sc restart`; the launcher carries each of
the four that is set across to the server, and an unset or empty one is left
out so the default applies. A running server keeps the values it was started
with, so a change needs `./sc restart`.

- **Docker sandbox** (`./sc runtime sandbox`): forwarded into the container
  by name (`docker run -e NAME`).
- **Host runtime** (`./sc runtime host`): the review server is a transient
  systemd user unit, which does not inherit the launching shell; the launcher
  passes each set variable to it (`systemd-run --setenv`).
- **Foreground** (`./sc serve`): the server inherits the shell's
  environment directly.

Three cases where exporting and restarting does not change the value:

- **A restart from the review GUI.** The engine-ops service runs
  `./sc restart` with its own environment, which is that of the launch that
  started the service, not of any shell you exported in since. Run the
  restart from a terminal.
- **A sandbox restart that keeps the container.** An ordinary
  `./sc restart` recreates the container and applies the exports. The
  exception is a fork that declares native packages whose image could not be
  built or verified: the running container is then kept, `./sc restart`
  reports `restart preserved healthy sandbox`, and it goes on with the values
  it was created with. Run `./sc down`, then `./sc launch`.
- **Host runtime, a variable set in the systemd user manager.** The server
  unit inherits the user manager's environment
  (`systemctl --user show-environment`), and the launcher only adds the
  variables set in its shell. Unsetting one in the shell therefore does not
  restore the default while the manager still holds it: remove it there too
  (`systemctl --user unset-environment NAME`). A value that comes from a
  file under `~/.config/environment.d/` returns at the next login unless it
  is removed from that file as well.

## Compaction, the context meter and the re-ground line

Feature #95, spec #272. The engine summarises nothing; it makes each
harness's own compaction earlier and visible.

- **`context.compacted`** is a normalized event: `trigger` (`auto`, `manual`,
  `unknown`), `tokens_before` and `tokens_after` when the harness states them
  or the adapter can read them, and never any summary text. One event per
  compaction. The chat shows it as a marker, for example
  `Context compacted · 123k → 28k · automatic`; a figure that was not reported
  is left out. When the figure after is not lower than the figure before, the
  marker does not show a reduction: it reads
  `Context compacted · 21k, nothing to drop · manual`. That happens on a
  small Codex chat, where the figure after is Codex's own estimate of the
  rebuilt context (its instructions plus the summary) and exceeds the few
  thousand tokens the chat held. The event keeps both figures as stated, the
  rule is the same for every harness, and the meter moves to the next
  request's own figure as soon as that request reports. Claude, Codex,
  Kimi and OpenCode are mapped (see each adapter's README). Since spec #275
  the event also carries `cause` (see [Why a chat
  compacted](#why-a-chat-compacted)).
- **`usage`** now says what it measures. `scope: request` is one model request
  of the chat and carries `context_tokens` (uncached input, cache read and
  cache write together) and, where the harness states it, `context_window`.
  `scope: turn` is a whole-turn total and `scope: subagent` is a delegated
  agent's request; neither is the size of the chat's context.
  `scope: compaction` is the engine's own compaction request, a cost and never
  a reading. An event with no scope (recorded before scopes existed) still
  labels its reply as before but never drives the meter. Kimi's wire is read
  after the run ends, so each Kimi `request` reading also carries
  `requested_at`, the request's own time in epoch milliseconds.
- **The meter** is the latest `request` reading, or the size a newer
  compaction left behind. The transcript projection returns it as `context`
  (`context_tokens`, `context_window`, `measured_at`, `sequence`), each `null`
  when unknown. Nothing is estimated. `context.compact_window` is the
  trigger in effect for that chat's harness: its saved, environment or
  default trigger, raised to 90,000 if lower (`null` when auto compaction is
  off for the harness, or the model's window is smaller).
- **The percentage is of the compact window**, not of the model's window
  (decision #451), so 100% is where the harness compacts:
  `Context 95k · 38% of 250k compact window` on a Claude Haiku chat with a
  1,000,000-token model window, `Context 84k · 34% of 250k compact window`
  on a Codex chat with a 258,400-token one. It is shown only when
  `compact_window` is set, which since spec #275 includes Kimi and OpenCode
  chats whenever their harness's auto compaction is on (OpenCode's is off by
  default); auto compaction off, or a model whose window is smaller than the
  trigger, shows the size alone, and the tooltip says no auto-compact window
  applies. The percentage is not
  capped: a context past the window reads above 100% (for example `125%`),
  which says the harness has not compacted at the size the engine asked for,
  and the tooltip says so. Claude compacts within its window, so it fires
  somewhat below 100%; the tooltip says that too. The tooltip also states the
  model's full window when the harness reported one. The meter turns to its
  high style at 80% of the compact window. The per-reply label (`84k · 70%`)
  uses the same basis. The page computes the percentage (rounded to a whole
  number); the server sends only the token counts. Each assistant item
  carries `context_measured`: true only when its figure is a `request`
  reading, so a figure of another meaning gets no percentage and a tooltip
  that says so.
- **`message.reground`** records that the engine appended the re-ground line
  to the text it dispatched for that message. The broker adds the line to the
  first message sent to a resumed session after a compaction (operator
  messages and engine wakes alike), once per compaction. The stored message,
  the boot file and the system prompt are never changed. The line is the
  same for every harness and is a direct instruction (decision #451):

  > Your context was compacted. Your first action this turn, before you
  > reply: run `sc mem get state`. If you carry a task or work unit, also run
  > `sc context --task <id>` or `sc context --work-unit <id>`.
- **Claude's marker says "summary".** Claude's figure after is the summary
  alone; the next request also carries the system prompt and tools and is
  several times larger. Its marker reads
  `Context compacted · 172k → 13k summary · automatic`. Only the wording
  differs: the stored event is the same for every harness.

## The manual compact button

`POST /api/conversations/<cv_…>/compactions` (empty body, `Idempotency-Key`
required) asks the chat's harness to compact its stored session now. The
button sits at the bottom left of the composer, beside the meter.

- **How it runs.** The request joins the chat's own queue as an engine-sent
  control message (`sender_kind: engine`, `sender_ref: compact-button`,
  `message_kind: control`). The broker runs it like a turn: one at a time, in
  order, interruptible with Stop, and a message sent meanwhile waits behind
  it. Instead of sending text it calls the adapter's `compact()`: Claude, a
  resumed headless run whose prompt is `/compact`; Codex,
  `thread/compact/start` on the resumed thread; OpenCode,
  `POST /session/{id}/summarize`; Kimi, `/compact` as ACP `session/prompt`
  on the stored session (`kimi acp`; spec #275's gate, see
  `.super-coder/adapters/kimi/README.md`).
- **What is recorded.** `compaction.requested` (engine-initiated, with the
  requesting user) when the button is pressed. No operator message is
  created, and the transcript, which lists prompts only, never shows the
  request. From the request's own run only `session.started`, `run.started`,
  the compaction and the request's token usage are kept; the summary a
  harness streams is dropped. That usage is stored with `scope: compaction`
  and no `context_tokens`: it is a cost of the chat, never a reading of how
  full its context is, so it does not move the meter. A request that spent
  nothing (a refusal) records none. Claude's figure comes from the run's
  `modelUsage`, OpenCode's from the summary message; Codex states none for a
  compaction, so none is recorded.
- **Exactly one result per press**, each written on the chat rather than on
  the request's run so it shows without a turn:
  `context.compacted` with `trigger: manual` (the marker, and the meter
  drops); `compaction.failed` (one line: the harness refused, the request
  broke, or it was stopped); or `compaction.not_reported` (the harness
  accepted the request and finished without reporting a compaction, within a
  bounded wait). A failed request does not put the chat in `error`: the
  session is as it was. The paths that end a request without the broker
  finishing it write the line too, as "Compaction stopped": the reaper
  (a request orphaned by a broker death), and a chat closed or displaced
  while its request is still queued.
- **The re-ground line** is not added to the request and is not spent by it.
  The first real message after a manual compaction carries it, exactly as
  after an automatic one.
- **What the page is told.** The single-chat read and the transcript's
  `controls` carry `compaction`: `supported` (the harness has a trigger),
  `available` (and the chat has a stored session and is open; this shows the
  button), `enabled` (and nothing is in flight; otherwise it is greyed out),
  `pending` and the pending request's `message_id`. The server refuses a
  press it would have greyed out.

| Code | Meaning |
|---|---|
| `COMPACTION_UNSUPPORTED` | the chat's harness has no manual trigger |
| `COMPACTION_NO_SESSION` | the chat has not had a turn yet, so there is nothing to compact |
| `COMPACTION_PENDING` | an earlier press is still in flight; one compaction runs |
| `CONVERSATION_BUSY` | a turn is queued, running or waiting; press again when it has finished |

## Per-harness compaction settings, threshold and idle compaction

Feature #95, spec #275. Each harness that runs browser chats and can be
compacted (Claude, Codex, Kimi, OpenCode) has two settings, kept in the
engine database (`chat_compaction_settings`, migration 0289, one row per
harness, kept across rebuilds) and edited on that harness's card in
**Shells → Harness**. A saved value applies on each chat's next turn and the
next idle heartbeat, with no restart. They apply to browser chats only, and
to every shell's browser chats on the install. Vibe has no browser chats and
no settings.

| Setting | Fields | Claude | Codex | Kimi | OpenCode |
|---|---|---|---|---|---|
| **Auto compaction** | `auto_enabled`, `trigger_tokens` | on, 250,000 | on, 250,000 | on, 250,000 | **off**, 250,000 |
| **Idle compaction** | `idle_after_minutes` (`null` is Off), `idle_min_tokens` | 50 min, 125,000 | 25 min, 125,000 | 25 min, 125,000 | **Off**, 125,000 |
| Cache life (fixed, not a setting) | | 60 min | 45 min | 30 min | 60 min, not measured |

- **Precedence.** A saved row wins. With none, `SC_CHAT_COMPACT_WINDOW_CLAUDE`
  or `SC_CHAT_COMPACT_WINDOW_CODEX`, when set, supplies that harness's trigger
  (`off` turns its auto compaction off); otherwise the default applies. The
  environment never touches idle compaction or any other harness. A save
  writes the whole row, copying every value it does not change from what was
  in effect (an environment trigger or `off` included), so after the first
  save for a harness its variable is ignored. Each value reports its source:
  `saved`, `environment` or `default`.
- **Validation.** The trigger and the idle size are whole numbers of at least
  90,000. The wait is Off or one of 5, 10 … 55 minutes below the harness's
  cache life (Claude and OpenCode to 55, Codex to 40, Kimi to 25). A refused
  value is answered `422` (`COMPACTION_SETTING_INVALID` or
  `COMPACTION_SETTING_UNKNOWN`), an empty change `400`, an unknown harness
  `404`, and the saved row is left as it was. The last save wins.
- **The 90,000 floor** (decision #460). The engine never compacts a chat on
  its own below 90,000 tokens. The trigger in effect is the trigger raised to
  90,000 when lower, and so is the idle size; the threshold check, the idle
  rule, the pass-through and the meter read only these values, so an
  environment value or an older row below 90,000 cannot compact early. The
  manual button has no floor.
- **Auto compaction off** means only that the engine does not compact
  earlier. The harness's own compaction near the model's full window still
  happens; the engine never turns that off.

**Threshold compaction** has two parts, both on the trigger in effect.
The trigger is passed to a harness that takes a token count: Claude as
`--autocompact <n>`, only from 100,000 to 1,000,000; Codex as
`model_auto_compact_token_limit`. Neither gets it when the chat's model
window is smaller, and Kimi and OpenCode get nothing. Then, when a turn ends
(succeeded, failed or unproven; not one the operator stopped, and not one
followed by a close), the broker checks the chat in the same transaction: with
auto compaction on, no `context.compacted` from that turn, and the meter at
or above the trigger, it queues one compaction with `cause: threshold` (key
`threshold:<run_id>`, so at most one per turn). It runs next, while the cache
is warm, and a message sent meanwhile waits behind it.

**Idle compaction** is a step of each conversation reaper heartbeat
(`SC_REAPER_HEARTBEAT_SECONDS`, 60 s by default), so a wait is honoured to
about a minute. A chat is compacted with `cause: idle` when all of these
hold: its harness's wait is not Off and the harness has a manual trigger;
the chat is open; no turn is running or queued; its meter is at or above the
idle size in effect; its last model activity is at least the wait old and
less than the cache life old; and no idle compaction was requested since that
activity, whatever its outcome. Last model activity here is the newest
`usage` or `context.compacted` that is not an engine compaction's own record
(`scope: compaction` usage, or a marker with cause `operator`, `threshold` or
`idle`). An idle compaction therefore runs once per idle period and is not
retried until a new turn opens another. Every rule is read from the database,
so a restart resumes where it was. A failure in the step is logged and never
stops the reaper's orphan ladder.

### Why a chat compacted

The button, the threshold check and the idle step all queue through one
helper with the button's refusals, sender (`compact-button`) and body
(`/compact`). `compaction.requested` carries `cause` (`operator`,
`threshold` or `idle`; `requested_by_user_id` only with `operator`), and the
broker copies it onto the outcome: `context.compacted`, `compaction.failed`
or `compaction.not_reported`. A compaction the harness made on its own is
`cause: harness`. The marker opens with the cause:

| `cause` | Marker opening |
|---|---|
| `operator` | `Context compacted` |
| `threshold` | `Context compacted at the trigger` (adds `still at or above the trigger` when the size after is not below it) |
| `idle` | `Context compacted while idle` |
| `harness` | `Context compacted by <harness>` |

A marker recorded before causes existed keeps `automatic` / `manual`.

### Operator routes

All three are session-only `/api` routes from the GUI's own origin; a
Bearer credential gets `403 fnb_operator_required`.

| Route | Answer |
|---|---|
| `GET /api/harnesses/compaction` | every compacting harness's settings in card order: values, `sources`, the values in effect and whether each was raised to the floor, cache life, dropdown choices, what applies to the harness, and this week's compaction count |
| `PUT /api/harnesses/{harness}/compaction` | save one or more of `auto_enabled`, `trigger_tokens`, `idle_after_minutes`, `idle_min_tokens`; answers the card as saved |
| `GET /api/harnesses/{harness}/compaction-data?days=7\|30` | the card's figures, computed on request from this install's chats (`400` for another `days`) |

## The cold-return notice

A chat whose latest `context_tokens` is at or above
`SC_CHAT_COLD_RETURN_TOKENS` and whose last model activity is more than
`SC_CHAT_COLD_RETURN_MINUTES` ago has lost its provider cache: the next
message re-reads the whole context uncached. When the operator opens such a
chat, comes back to a tab left open on it, or puts the cursor in its
composer, one line above the composer says so, with the size.

- **Last model activity** is the time of the chat's newest `usage` or
  `context.compacted` event: when the model last answered. It is not the
  conversation row's `last_activity_at`, which closing, reopening, renaming,
  Stop and a refused compact press all stamp without warming any cache.
- **Which chats.** An idle chat, and a closed chat that a message would
  reopen onto its stored session. Opening another chat on a shell closes the
  previous one, so a closed chat is the usual way back.

- **Actions.** *Compact now* (the button's own request, where the button is
  available), *Continue here* (dismiss), and *New chat* (the history pane's
  close-and-start path, after a reminder that only control-plane state
  carries over).
- **It is a suggestion.** It never disables the composer or Send. Sending,
  compacting or *Continue here* dismisses it. It is not shown during a turn,
  for a closing chat, or for a chat the engine still manages for a
  participant. On a closed chat there is no live session to compact, so it
  offers no compaction there.
- **Data.** The transcript projection returns `cold_return`
  (`threshold_tokens`, `threshold_minutes`, `last_model_activity_at`,
  `server_time`, and `due` as of that read); the single-chat read returns
  the two thresholds under the same names. Both are the settings, not the
  chat's own size or idle time: the size is `context.context_tokens`.
  The page re-checks the rule while it stays open, so a tab left open is
  covered without a reload. It does so on the server's clock: it records how
  far its own clock is from `server_time` and corrects for it, so a browser
  whose clock is wrong does not move the rule.

A non-numeric or non-positive reaper value raises at startup; a bad
`SC_CHAT_INACTIVITY_CEILING` logs a warning and falls back to the default.

The ceiling exists specifically to displace a live but silent turn: it closes
and unlinks the chat, appends `conversation.closed` with
`reason: "chat inactivity ceiling exceeded"`, and leaves the process identity on
the run row so the reaper terminates the newly unprotected group. The same pulse
re-homes failed non-Sprint wakes (up to 24 h old) onto a pending wake or a fresh
one 180 s out.

## Refusals an operator meets

| Code | Meaning and way out |
|---|---|
| `SHELL_LINGERING` | this chat's own previous turn is still running; wait, or press Stop, then send again |
| `SHELL_BUSY` (browser) | another browser chat holds the shell; the message names that chat and pid — interrupt or close it |
| `SHELL_BUSY` (CLI) | a live or orphaned `./sc enter` session holds the worktree; the payload carries each holder's pid, start ticks and orphan state |
| `SHELL_HOLDERS_CHANGED` | `POST /api/conversations/shell-release` refused because a holder you were never shown appeared; review the new list before killing anything |
| `SHELL_RELEASE_FAILED` | no pidfd support, a foreign user, or a holder that survived `SIGKILL` |
| `RUN_ALREADY_TERMINAL` | Stop found no live process — the turn is genuinely over |
| `CONVERSATION_VERSION_CONFLICT` | the chat changed under you; re-read it and retry with the new `version` |
| `CONVERSATION_CLOSED` | a title or state change was sent to an already-closed chat |
| `CONVERSATION_BROKER_UNAVAILABLE` | the broker thread is not live; the interrupt intent is still persisted and startup reconciliation delivers it |

A CLI holder whose `docker exec` client died is detected through the enter-lease
flock (`SC_ENTER_LEASE`) and reported as `client-gone` rather than a permanent
`busy` (PR #1599/#1600): the containerd shim keeps the pty open, so nothing else
could tell.

## Running it — and telling whether it is

Nothing to start. The services come up with the review server and stop with it;
the reaper is joined in the server's `finally` before its DB can disappear.

```bash
./sc health                       # the review layer answers
./sc logs                         # server.log — each line is UTC-stamped
```

`server.log` is the operational record: `conversation-broker: startup
requeued=N recovered=M`, `conversation-broker: cycle error (…)`,
`conversation-reaper: run <id> sweep failed (…)`, and the close-path notes
`conversation close: <cv_…> pid N survived SIGKILL; left to the reaper`.
Durable liveness lives in `daemon_heartbeats`: the broker writes
`conversation-broker` every 10 s and the reaper `conversation-reaper` every
60 s (Admin-only DB read).

**A chat that looks stuck**, in order:

1. read the chat's `process` projection — `alive: false` means nothing runs and
   the state is the whole story;
2. `lingering: true` → the turn finished and its child works on: Stop `SIGINT`s
   that group, or leave it if the work is wanted;
3. still holding after Stop → Close, which kills the linked processes itself and
   is the strong verb, not a gentler one;
4. a named CLI holder → confirm no running work, then release those exact
   identities from the GUI;
5. unlinked and still alive → the reaper's ladder owns it, one rung per sweep.

## Limits

- **No CLI surface.** Stop, Close and release are browser actions against the
  loopback API; there is no `sc chat` verb.
- **Linux only.** Process identity is `/proc/<pid>/stat` pid + start ticks and
  the kills are pidfd-bound; a host without them fails closed rather than
  signalling by pid number alone.
- **One active chat per shell**, and the reaper never re-finishes a run it did
  not own.

## Rolling conversation retention

The engine content boundary is 30 consecutive days in UTC. Content created
at or before the cutoff is due, including content in starred and open chats.
Chat activity, starring, reopening, and duplicate uploads leave the original
creation clock intact. A renamed title has its own clock.

Migration 0304 adds age indexes and one-way expiration markers. Messages retain
their IDs, states, idempotency keys, request hashes and causal links, with expired bodies replaced
by `[Expired conversation content]`. The message API returns
`content_expired_at`. Event sequences, types, timestamps and foreign keys remain
stable. Expired payloads retain only allowlisted structural metadata, token
counts and process identity evidence. Free-form error text, command lines,
nested response material and old title copies in events are removed. Boot
snapshot copies expire once their native reference is retired. Durable shell
memory and the underlying work, Sprint, wake and run ledgers still have their
own lifecycles.

The server starts a background worker after binding the listener. It takes
short SQLite write transactions with at most 32 rows per indexed content
category and yields between full batches. Expired prompts cannot be newly
leased or steered, including when a broker recovers an aged lease.
Undispatched expired prompts are cancelled, and their outstanding wake
receipts are settled as blocked with `CONVERSATION_CONTENT_EXPIRED`. Fresh
queued work remains ordered. An automatic busy wake retry inherits the
original prompt's creation timestamp.

A live or lingering run keeps its conversation evidence and uploads until its
durable process/run links are released. Titles expire independently. The reaper
also checks up to 32 terminal process links per heartbeat that are excluded
from its normal signal ladder, including existing `run.interrupted` and
`run.reaped` outcomes. An outcome event alone provides no proof of exit.
The recorded PID incarnation must have disappeared or been recycled and its
group must be absent. Kernel existence queries use signal zero, which delivers
no signal. Live, ambiguous or inaccessible identities and live continuation
links remain protective. A verified exit clears only matching terminal and
registry identities, records the original PID/ticks/group in a process-ended
event, and leaves the original terminal outcome intact. An unresolved link
without trustworthy group evidence may still defer cleanup.

When the oldest native binding evidence or its bound boot copy reaches the
cutoff, dispatch waits for retirement. Retirement clears the current session
pointer in the same transaction that records the retired reference and last
native event sequence. The next fresh normal turn starts a new native
session. If a fresh trigger has already been leased and its session or boot
crosses the age boundary before launch, the broker defers the same unstarted
lease and retries its preparation after retirement. The message, outbox,
wake receipts and original creation clock stay intact. Other live or
lingering identities continue to fence retirement. Exact resume and exact
boot bytes continue for unexpired bindings.
Legacy databases infer the binding age from the earliest matching run trigger
and fall back to chat creation if there is no run evidence. An old legacy chat
with incomplete provenance can consequently start a new session conservatively.

Uploads live under `shared/chat-uploads/<conversation_id>/`. The engine records
creation time against a hash of the generated filename, so touching a tracked
file cannot extend its retention. Legacy attachments without a record use
their existing mtime as the available creation evidence. A descriptor-based
sweep recognizes generated upload and partial-file names and skips symlinks,
hardlinks and unrelated filenames. A per-chat database fence prevents new
dispatch while eligible files are being removed. File IO runs outside the
SQLite writer transaction. Eager cleanup on Close continues for owned
uploads once the run/process fence permits it. The periodic worker recovers
crash-left sweep fences individually after an eligible directory succeeds or
its absence is verified. An error in another directory cannot hold that
chat's fence. Recovery shares the file lock with active sweeps in the bound
server; offline operations require the existing maintenance authority.

### Policy interface and limits

Other retention owners can import `scripts/conversation_retention.py`:

- `cutoff(now=None)` returns the inclusive, timezone-aware UTC boundary.
  `cutoff_stamp()` is its SQLite-compatible representation.
- `dry_run(con, now=...)` returns content-free due, ready and deferred counts
  per category from a consistent read view. `boot_sessions` counts native
  references affected by old boot copies, so its counts can overlap
  `sessions` and `boot`.
- `run_batch(con, now=..., limit=32)` applies one bounded transaction on an
  explicitly supplied migrated connection. It is safe to repeat and returns
  per-category counts. Use the existing maintenance authority for offline
  calls. The service logs aggregate counts and WAL checkpoint status.
- `retired_sessions(con)` yields conversation ID, harness, worktree, retired
  native reference and retirement time. Historical `conversation_runs` still
  identify before/after sessions, native turns and transcript paths.
- `retire_native_session_in_transaction(con, chat_id, session_ref, now=...)`
  lets a harness cleanup owner compare and retire a current reference when
  its own creation evidence proves expiry. Invoke under
  `db_driver.write_transaction`; a false result means the pointer changed or
  work still holds it. Notify the broker after a successful commit. A retired
  reference supplies ownership evidence, and native deletion must additionally
  verify the harness-specific path, other owners and active references.
- `scripts/conversation_uploads.py:sweep(con, repo_root, now=..., dry_run=True)`
  counts eligible owned files and those deferred by a live run. The ordinary
  scheduled sweep skips live directories until the runtime releases them.

Logical engine expiration is enforced at the next successful sweep while the
server is running, with bounded catch-up after downtime or upgrade. Busy
writers, active readers and in-flight work can delay deletion. SQLite secure
deletion is enabled on the scrub connection and the worker attempts a
nonblocking WAL truncate. A reader holding old WAL frames can delay truncation.
Earlier free-page remnants, filesystem snapshots, external copies and storage
device recovery are outside that SQLite guarantee.

The policy covers the engine-owned data and upload tree. The native harness
stores use the ownership interface below. Derived analytics/title copies,
managed backup and restore, and older generated snapshots need their own
retention passes using the same cutoff and ownership evidence. Retired session evidence and upload creation records
are included in the normal instance snapshot table order; transient upload
sweep fences are excluded. Existing snapshots and backups may still contain
pre-expiry bytes until their lifecycle owner handles them. Retention is
inactive while the server is offline. No database or worktree is wiped.

### Native session store retention

`scripts/native_session_retention.py` runs a separate indexed pass in the
retention worker. It can remove an exclusively allocated native session family
at the inclusive UTC cutoff. The disposable store includes that family's
nested agents, archives, session indexes and sidecars. A private OpenCode store
must contain only the bound root session and its descendants. No shared native
database is edited. The worker retires an exact browser binding through the
engine transaction before deleting its bytes. It preserves newer engine
messages and the historical run/session identity. Subagent continuation
admission also checks the oldest launch clock in the original `run_agents`
continuation lineage, including legacy references.

The ownership index is local to the validated instance state directory, under
`native-session-stores/ownership.sqlite`. It holds identity and time metadata,
with durable retirement status and no transcript text. A store is an empty
directory minted by `NativeStores.allocate()` before its first native launch.
It cannot be adopted from a home path, encoded project path, analytics row,
mtime, or historical run reference. The launch owner must use the following
contract before the worker can dispose of any store.

- Allocate against the canonical instance state and the observed, verified
  harness build. Use the conversation ID, original agent run ID, or a minted
  terminal/headless launch identity as the owner. Route a single native session
  family into the new private store. The effective native home and any storage
  overrides must stay inside the disposable directory. Shared credentials,
  settings, skills and unrelated sessions cannot be copied into it.
- Hold `NativeStores.lease()` for every launch, resume and compaction. Carry
  the lease descriptor through any process that can outlive its supervisor,
  or hold it until every descendant is proved gone. Resume with the exact
  store ID, owner, harness build and session reference. A failed unbound
  initial launch cannot reuse that store for a second session. Retired and
  over-age stores refuse new leases, even if an old reference still exists.
- Once the native session reports its identity, call `bind()` under that
  lease with the observed primary native artifact path and native content
  creation timestamp. Whole-second rounding at allocation and observation is
  accepted, with the original native timestamp retained. Creation can be
  bound once. Neither activity nor a filesystem timestamp can refresh it.
  The recognized paths are Claude's
  `projects/<project>/<id>.jsonl`, Codex's rollout under `sessions` or
  `archived_sessions`, Kimi's `sessions/wd_*/<id>/state.json`, Vibe's
  `logs/session/<id>/meta.json`, and OpenCode's `opencode/opencode.db` in a
  dedicated data home. Paths outside the leased inode and unknown layouts or
  builds cannot establish disposal authority. Claude 2.1.383 and Codex
  0.178.0 additionally require the matching native ID and creation timestamp
  in the primary JSONL metadata at bind time. This verifies the actual store
  layout independently of browser adapter protocol compatibility.

A crash before `bind()` can be recovered after the exclusive lease is free.
Recovery is limited to the exact previously minted directory. A single
primary artifact must identify the session and its creation time from native
metadata. The worker checks the same engine reference and owner liveness
fences before removal, even when the owner never reported a reference. An
empty failed launch can retire from its allocation clock. Missing or invalid
birth metadata, multiple possible primaries, and conflicting owners defer
removal. A recovered birth still inside the retention window is indexed at
its original expiry. An exact recovered reference can be leased while fresh,
using its original store and owner identity. Empty recovered stores and
retired stores refuse further launch leases.
The ownership index upgrades locally from schema 1, 2 or 3 to schema 4 on its
next writable open. Existing rows and tombstones remain intact. Read-only dry
runs can inspect any of those schemas. First-use initialization
is serialized by a lock on the private store directory. The schema and its
version are committed in one SQLite transaction in a uniquely named staging
database. After closing and syncing it, Linux and Darwin publish it through
an atomic, no-replace rename. An interruption before publication leaves the
staged artifact for inspection; the next allocation can initialize a fresh
stage. An interruption after publication leaves a complete canonical index.
The legacy zero-byte `ownership.sqlite` placeholder can be recovered only
with its original owner-only permissions, single-link inode and a pristine
namespace free of store directories, canonical sidecars and unknown files.
It is relocated under a reserved empty-placeholder name, preserving its inode.
Existing nonempty indexes are never reinitialized. Unknown schemas, corrupt
files and foreign provenance defer without replacing the index. The lock is
released before ordinary lease bodies so nested binding can proceed.
Index-lock acquisition retries for at most one second. A busy index defers
the native pass without waiting indefinitely for another allocator, and an
absent database alongside existing stores is reported as missing provenance.
Schema 4 adds the surface and owner index used by launch lookup and allocation,
including historical tombstones. New agent allocations use root registration
identity alongside the run ID. Numeric owner records are preserved; their
legacy receipt and reference fences still apply. The engine retention fence
checks the stable registration identity whenever a store has one.
Mixed-instance allocation checks use two covering index range probes,
including historical tombstones. Foreign rows are reported without occupying
the local deletion batch or receiving retry mutations.

A restored engine database can predate an explicitly bound private store.
After the original age reaches the cutoff, the independent instance index,
recorded primary layout, verified build, original minted inode and exclusive
lease can authorize expiry if the owning chat or agent row is absent. The
engine writer transaction still checks current, historical, retired and
dangling native references and live/lingering owner links. An agent run ID can
be reissued after rollback. Its old explicitly bound store may expire if the
replacement has a verified registration timestamp more than one second after
both the old allocation and native birth, and is a distinct job, devkit or
probe run without agent facts or children, or an agent with a distinct native
reference and verified later continuations of that same reference. Legacy
native and unknown run kinds defer removal. The fence rejects explicit links
to the old store or reference in commands, paths or linked chat turns.
An unrelated replacement can remain active under its own identity and lease;
the orphan cleanup changes only the old store. Same-reference reuse, pending
or dangling continuation identities, uncertain timestamps and conflicting
references defer removal. Reused chat IDs still defer. An orphan retirement
marker is durable before byte removal. Each partial-deletion retry repeats
the fence, including the replacement proof, and defers if the former owner
reappears. Unbound or recovered-only stores with an absent owner remain
deferred because they lack the original explicit binding.

Migration 0307 adds reference-first indexes for current and retired chat
references, turn references before and after execution, agent references,
and live or lingering chat turns. Native retention combines exact reference
lookups before checking chat ownership and liveness. Dangling reference checks
also use indexed probes. The native fence pins the exact lookup indexes,
reference-first join order and live-turn index for both dry-run and retirement
checks, including when planner statistics estimate low selectivity. A ledger
without migration 0307 defers native retirement until upgraded. Large histories
of the same reference or continuation family can still exhaust that budget and
defer.

The pass checks the engine's exact current and retired chat references, live
and lingering process links, and agent run and continuation ledgers. A
conflicting reference, unproven exit, held lease, replaced store inode, link,
mount boundary, unknown build or missing receipt defers removal. Deletion
walks the leased directory by descriptor. Recovery reads only bounded birth
metadata and never emits native content. Linux checks mount IDs through
descriptor metadata. Darwin uses `fstatfs` filesystem and mount identities,
nonblocking no-follow file opens, and `F_GETPATH` with checked directory and
SQLite artifact identities. SQLite connections use the checked private
directory under the cooperating launch lease. The Darwin implementation is
covered by synthetic platform mocks on Linux and still requires an Apple
Silicon validation of the ABI, filesystem mount and WAL/locking behavior.

The worker checks up to four indexed due stores per minute. Fresh/progress
work and deferred retries use separate indexed lanes, with at least one slot
for each when both have eligible work. Repeated ambiguous deferrals back off
from one hour up to 24 hours; transient lease, process and database contention
retain the hourly retry. The ledger reference-query budget starts only after
the writer transaction is acquired. Before retirement
it streams the tree with bounded memory and a depth limit of 32, outside the
engine writer transaction. Removal advances in batches of at most 4,096
entries with descriptor identity and mount checks on every entry. Large
OpenCode families are counted through a read-only recursive SQLite query
with disk-backed temporary storage, including disconnected-cycle detection.
Progress retries on the next sweep. A crash
after retirement leaves the same store tombstone for retry, and further
batches recheck engine liveness and conflicting references. The small empty
retired directory and identity record remain to fence subsequent access.

`NativeStores.sweep(con, dry_run=True, now=...)` reports the total due and
ready/deferred counts for a bounded candidate batch, with reason codes. It
takes the same nonblocking lease and does not remove files or retire bindings.
`legacy_deferrals(con, stores, now=...)` audits retired chat references and
old root agent references lacking an allocation, by harness. It counts ledger
evidence rows, not native files, and runs at startup and daily in the worker.
Logs contain only counts and reason codes. Native paths and transcripts are
never printed.

**Launch integration still required.** Existing browser launches record exact
Claude transcript paths using the effective launch environment, the native
Codex rollout path when reported, and Kimi wire paths. The current managed
OpenCode server uses a shared native DB. These paths and native IDs do not
prove exclusive store ownership. Current browser, terminal, one-shot and
`sc job agent` launches still use their existing native homes and have no
exclusive-store lease. They therefore remain deferred for physical deletion,
even after a browser pointer or an agent continuation has expired. Vibe is
terminal-only in the shipped adapter. There is no complete inventory of old
terminal/headless references, so the audit cannot count their native bytes.

The launch owners must provision the isolated native homes with supported
harness settings, preserve authentication and configuration independently,
and perform the allocation, lease and binding above. Browser recovery must
reuse the exact store ID (including host/container identity) and keep the
lease across lingering processes. Job launch/continue must retain the origin
run's store ID with its existing `run_agents.session_ref` and pass the lease
through the supervisor. Terminal/headless launchers must capture the native
identity and creation clock and prevent unleased resume. A shared OpenCode
server needs per-family isolation or a supported exact-session deletion
mechanism with durable ownership and equivalent liveness fencing. Native
stores already created in shared homes need a proven migration or supported
per-session purge; they cannot be retroactively claimed from cwd. Backup and
restore must preserve provenance and retirement status without making old
native bytes resumable. No isolated native home is enabled by this layer alone.
