-- Apply the same review standard to Sprint and delegated reviews.
-- Update bodies in place, preserving IDs, grants and seat assignments.
-- Standard Reviewer prompts refresh from templates during sc update.
BEGIN;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'cli_orchestration',
  'Planner-run delivery from a terminal seat; load when the FnB assigns work in this chat for you to orchestrate with CLI agents. You stay the oversight layer while native or cross-harness agents verify the spec, build, review, deploy to Dev, and verify. Covers the kickoff contract, agent launch per harness (Claude, Codex, Kimi), terminal-seat PR/CI monitors, the FnB''s merge and deploy directives, acceptance review, and cleanup.',
  'workflow',
  NULL,
  0,
  '# cli_orchestration — run a delivery from the terminal

Use when the FnB assigns a spec, task set, or work unit "in this chat" and
wants you to orchestrate it with your harness''s own agents. You are the
oversight layer: you brief, launch, monitor, verify handoffs, and surface
questions. Agents do the work. Keep your context window for the FnB and you.

## Your lane

- Do not write code or propose fixes. Route blockers to the agent that owns
  the change. Offer an opinion only when the FnB asks for one.
- Delegate reading as well as writing. Have agents read the large sources
  and report only conclusions, identifiers, and evidence paths.
- Surface every question that could change scope, acceptance, or authority
  to the FnB, verbatim and with the agent''s evidence. Do not answer it
  yourself, and do not let agents choose for the FnB.
- You own the durable writes: `sc mem state`, narrative, flags, decisions,
  and task status. Agents report back to you; they do not write `sc mem`.
- Never accept an agent''s report as proof. Verify each claim against the
  durable artifact: the branch on the remote, the PR, check results, and
  receipts or evidence files.

## Kickoff contract

1. Load the assignment with `sc context --task <id>` or
   `--work-unit <id>`. Read the spec''s tasks and run the version-control sync
   from your boot.
2. Restate the assignment in one block: the work, the lanes, the model and
   effort per lane, the monitors, the verification seat, and what stays with
   the FnB.
3. Ask the open questions before launching anything, and ask them in one
   batch:
   - Spec freshness. The spec may name sites that have moved on main. Offer
     a spec-verification agent before dev starts.
   - Merge authority. This loop runs outside an armed Sprint, so your boot''s
     merge gate applies in its first form: merge only on an explicit FnB
     directive that identifies the PR. The directive may name the PR by
     number, or name an assignment and the condition its PRs must meet (for
     example "merge this assignment''s PRs once green and review clean"); that
     kind covers only that assignment''s PRs, and only once the stated
     condition is met. Ask for that directive here. It is not a standing
     grant or a third form: no answer, a PR outside the assignment, or an
     unmet condition -> report the PR as ready and wait.
   - Deploy authority. Ask for the target (Dev only, unless the FnB says
     otherwise), when to deploy, and whether a final deploy at the end
     replaces the intermediate ones.
   - Prerequisites and gates. List the PRs, seats, or flags the work waits
     on, and decide with the FnB whether to wait or to proceed.
   - Lanes the FnB has not assigned, such as doc or skill edits, and whether
     an agent takes each one.
   - What stays with the FnB, such as release, follow-up disposition, and
     production.
4. When the FnB answers, record the directives (merge, deploy, models, gates)
   in one `sc mem narrative` line and point `sc mem state` at it. They last
   for this assignment only; cite the merge directive when you merge.

## Lanes and order

Run the lanes in this order. Independent lanes run in parallel.

1. Spec verification. One agent checks every site, contract, and budget the
   spec names against current `origin/main`. It reports a drift table. You
   take any drift to the FnB, who may revise the spec (`sc mem doc edit`)
   before the build starts.
2. Baseline evidence, when acceptance compares before with after. Capture it
   on the verification seat before any deploy changes that seat.
3. Development. The agent builds one branch per unit in its own worktree. It
   pushes the branch and opens a PR. It does not merge.
4. Review. Use a reviewer from a different model family than the developer
   wherever one is available. Give the reviewer the spec and the diff
   without steering their judgment. Copy the PR review instruction from
   `delegation` (Write the brief) into every review brief, including for
   native agents. Route only blockers back for fixes and re-review. A clean
   review may include accepted residual risk. Take disagreements to the FnB.
5. Merge and deploy, only under the FnB''s recorded directive. Run
   `gh pr merge <n> --squash` (or the repo''s convention) on a PR the directive
   covers, once its condition holds: checks green and review clean unless the
   FnB said otherwise. Deploy only to the directed target, using the fork''s
   dev_kit or remote-seat procedure.
6. Acceptance review. Before any verification run, show the FnB the method
   and pass condition for each criterion. Change them only with the FnB''s
   agreement.
7. Verification. An agent runs the agreed criteria on the named seat and
   keeps transcripts, receipts, and readback. It reports each criterion as
   pass, fail, or pending, with the evidence path. It never presents
   inference as proof.
8. Evaluation. Report the results to the FnB. The FnB decides the follow-ups
   and you record them as flags or tasks.

## Launching agents

Name the model and effort the FnB asked for, exactly. If a harness cannot set
one of them, say so and do not substitute silently.

**Native subagents** keep their output out of your context:

| harness | how |
|---|---|
| Claude Code | Agent tool. Set `model` (alias such as `opus`) and `effort` only when the FnB names them. Agents run in the background and notify you on completion. Use `isolation: "worktree"` for a builder. Continue an agent with SendMessage instead of starting a new one. |
| Codex | Native multi-agent tools, when `codex features list` shows `multi_agent` enabled. If you need a model or effort the native tool cannot pin, use a CLI child instead. |
| Kimi, others | Use CLI children. |

**CLI children** let any harness run any other harness, which gives you
cross-family review. Write the brief to a file and run each child as one
background command with its own log:

```bash
# Claude child (from Codex/Kimi or for a pinned model)
claude -p --model <model> --effort <level> --dangerously-skip-permissions \
  --output-format json < brief.md > lane.json 2> lane.err
# Codex child
codex exec -m <model> -c model_reasoning_effort=<level> -s danger-full-access \
  -C <worktree> -o lane.final.md - < brief.md > lane.log 2>&1
# Kimi child (prompt mode auto-approves; --yolo/--auto are refused with -p)
KIMI_MODEL_THINKING_EFFORT=<level> kimi -m <alias> -p "$(cat brief.md)" > lane.log 2>&1
```

To continue a child, resume its session: `claude -p --resume <session_id>`
(the id is in the JSON result), `codex exec resume <thread_id> "<follow-up>"`,
or `kimi -m <alias> -S <session_id> -p "<follow-up>"`. Kimi''s session id has
the form `session_<uuid>`; `kimi session list --cwd <worktree> --json` lists it.

Rules for CLI children:

- Run a child from its own worktree, never from yours. Your worktree holds
  your rendered boot file, so a child started there boots as you.
- A child inherits your `SC_*` environment, so the engine sees it as you.
  The brief forbids `sc mem` writes. Read-only `sc` verbs and the project
  verbs you name (`sc test`, `sc context`) are allowed.
- Start one background child, or one monitor, per tool call. A process
  started inside a compound command can lose its completion signal.
- Keep the run directory (briefs, logs, final messages) outside git, for
  example `${TMPDIR:-/tmp}/sc-orch-<shortname>/`.

## The brief

Each brief is self-contained. It contains:

- the goal, and the spec and task ids with the command that reads them;
- the worktree path, branch name, and base (`origin/main`);
- the scope boundary and what is out of scope;
- the authority: push the branch and open a PR, yes; merge, deploy, and
  `sc mem` writes, no;
- the acceptance that applies to this lane and the tests to run;
- a stop rule: on a question that changes scope or acceptance, stop and
  report it instead of choosing; and
- the report shape: PR number and URL, commit SHAs, each test run with its
  result, evidence paths, open questions, and nothing else.

## Monitors

Set up your own monitors: no engine service watches a PR for you in this
session. Inside a Sprint the engine delivers PR facts as wakes instead.

- **PR checks:** `gh pr checks <n> --watch --interval 60` as a background
  command; it exits when the checks settle. Read the result with
  `gh pr view <n> --json state,mergeable,reviewDecision,statusCheckRollup`.
- **Merge conflicts:** an open PR whose `mergeable` is `CONFLICTING` belongs
  to its developer. Route it back.
- **Stalls:** if a child''s log has stopped growing past the expected window,
  read its tail before you decide. Kill and relaunch only with a fresh brief.
- **No auto-wake:** if your harness does not re-invoke you when a background
  command exits, read every log and exit status at each turn and before any
  status report. Report only what you have read.

## Ledger

Keep a short ledger in the run directory. List each lane with its agent
or session id, model and effort, worktree, branch, PR, monitor, and status.
Update it at every event. After a context compaction, the ledger and
`sc mem state` are how you recover the run.

## Close

Before you report done:

- Confirm every PR is merged, closed, or handed to the FnB with its state.
- Remove every worktree you created with `git worktree remove <path>`, then
  run `git worktree prune`. Delete local branches whose PRs merged.
- Stop every background child and monitor you started. Leave no orphans.
- Delete the run directory, or name it to the FnB as evidence.
- Mark tasks done, open flags for the follow-ups the FnB decided, and close
  the flags your work cleared.
- Update `sc mem state` and add a closing narrative line.
- Give the FnB a final report: what shipped (PRs), the verification result
  for each criterion, what remains pending, and the decisions that are theirs.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'delegation',
  'Delegate small work to an `sc job` subagent or set a watcher; load before you launch, continue, stop or clean one. Covers who may launch, the rule that a subagent acts as you and you answer for it, harness, model and effort, the brief, reading a result, the limits and their refusals, and cleanup.',
  'workflow',
  NULL,
  0,
  '# delegation — subagents and watchers through `sc job`

A subagent is one headless harness run that the engine starts for you, on any
installed harness, with the model you name. It works in its own worktree,
outlives your turn, and wakes you once when it ends. A watcher is a job that
ends when a condition holds and wakes you once. Both go through `sc job` and
both work on either seat.

## When to use it, and when not

- Use a subagent for small work with a clear boundary and a clear report: a
  check of a spec against `origin/main`, a review of a diff by another model
  family, a research question, one contained change on its own branch.
- Big work that needs several shells, review and a merge is a Sprint, not a
  subagent.
- A question for the FnB is not delegated. Ask the FnB.
- Whether your harness''s native agents are an alternative depends on your
  launch seat: see your boot SEAT section.

## You are accountable

- A subagent holds exactly your identity and your authority, no more and no
  less. It runs with your environment: your API token, your shell identity,
  your git identity. The engine sees its `sc` calls as yours, and its commits
  carry your name.
- The engine adds no refusal for what a subagent writes to `sc mem`, to git or
  to GitHub. Your brief is the only thing that limits it.
- You answer for everything it does. Your mandate, your boot rules and your
  merge gate bind the work you delegate. A merge by your subagent is a merge by
  you: outside an armed Sprint it needs the FnB directive that identifies the
  PR; inside one it needs the grant `sc sprint authorize-merge` returns.
- Its report is input to you, never proof. Verify before you rely on it.

## Who may launch

- Every non-Admin flavor may launch a subagent, on either seat. Admin is
  refused.
- Inside an armed or paused Sprint, Developers and the Planner may launch. A
  Reviewer of that Sprint may not: a review verdict must not rest on a reader
  nobody assigned. A Reviewer outside a Sprint may launch.
- A subagent cannot launch or continue a subagent. It may start command jobs
  and watchers; those belong to you and wake you.

## Choose the harness, model and effort

- `--harness` and `--model` are required. `--effort` is optional: when you
  omit it the engine sends no effort setting and the harness''s own default for
  that model applies.
- Name the model and effort the FnB asked for, exactly. If a harness cannot
  carry what was asked, the launch is refused; say so and never substitute
  another model silently.
- For review, choose a model family different from the one that built the
  change.
- Check a selector before launch: `sc models resolve <harness> <selector>`.
  A model id the provider rejects is not caught at launch: the run starts,
  ends `failed`, and its log carries the provider''s message.

## Write the brief

The subagent starts as a plain harness in a fresh worktree. It has no boot
file, no skills and no memory of your conversation. The brief is all it knows.
A brief is at most 64 KiB and states:

- the goal, with the spec and task ids and the commands that read them;
- the base and the branch it works on, and what is out of scope;
- what it may and may not do, each stated: push, open a PR, merge, deploy,
  `sc mem` writes;
- the acceptance that applies and the tests to run;
- a stop rule: on a question that would change scope or acceptance, stop and
  report it instead of choosing;
- the shape of the report: PR number and URL, commit SHAs, each test run with
  its result, evidence paths, open questions.

For a PR review, include this instruction in the brief.

> For each blocker, show a realistic path in supported use to material harm
> or a broken requirement. Rare but credible data loss, security failures
> and breaches of explicit guarantees still block. Weigh the smallest adequate
> fix against the complexity and failure modes it adds. If requirements hold
> and further hardening is disproportionate, explain the residual risk as a
> nonblocking note. Recommend approval when no blockers remain.

## Launch, then end your turn

```bash
sc job agent --harness <name> --model <selector> [--effort <level>] \
  (--brief-file <path> | --brief "<text>") \
  [--base <ref>] [--branch <name>] [--label <text>] [--timeout <seconds>]
```

- The engine creates the worktree `.sc-worktrees/agent-<run_id>` at `--base`
  (default: your current commit). Without `--branch` the worktree is detached,
  which suits reading, review and research. With `--branch` the engine creates
  that new branch at the base; use it when the subagent is to commit.
- A refusal registers nothing, creates no worktree and starts no process.
- The verb prints the run id, the resolved harness, model and effort, the time
  limit and the worktree. One launch per tool call. The run''s end wakes you
  once; how that wake reaches you, and whether to end your turn now, is in
  your boot SEAT section. `sc job wait <id>` is a bounded foreground wait.
- `sc job list --kind agent` shows your live subagents with the time each has
  left, and the input + output tokens of each once a usage sweep has read them
  (cache reads and writes are not counted there; the Analytics tab counts
  them). `sc job status <id>` shows one run. `sc job tail <id>` shows its log.

## Read the result

The wake states the facts: state and exit, harness, model and effort, time run
against the limit, the worktree or that it was removed, branch, HEAD, whether
uncommitted changes exist, and the size of the result. It carries no part of
the subagent''s final message.

```bash
sc job result <id>          # the final message and the recorded facts
sc job result <id> --json   # the structured form
```

- The result shows at most 256 KiB and says when it was cut; the full text is
  `result.md` beside the run''s log.
- States: `done`, `failed`, `timeout` (the time limit stopped it), `killed`
  (you or the operator stopped it), `lost` (its supervisor died; the outcome is
  unknown, never success, and nothing is rerun). For a lost run the wake has
  a line `When the run was marked lost:` that says what the engine found of
  the harness process then: that it stopped it; that it was left running,
  because it could not be tied to the run or could not be signalled; or that
  it could not be checked, so it may still be running. No such line means the
  harness was found gone.
- Check every claim against the branch, the PR and its checks before you act
  on it or repeat it to the FnB.

## Continue, or launch again

```bash
sc job continue <id> (--brief-file <path> | --brief "<text>") [--label <text>] [--timeout <seconds>]
```

- A continue is a new run in the same worktree and the same harness session,
  on the same harness and model. It takes a slot and has its own time limit.
  Use it for a follow-up in the same thread of work, such as "re-check after
  commit abc".
- It is refused while the earlier run is live, when no session reference was
  captured, and after the worktree was removed with `--discard`.
- When the first run went wrong, do not continue it. Launch a fresh subagent
  with a fresh brief.

## What happens to the worktree

- When a run ends and its worktree is unchanged (no uncommitted change, and
  HEAD still at the base commit), the engine removes the worktree. A later
  continue recreates it at the same path.
- Untracked files count as a change and keep the worktree. Files the
  repository ignores (`.gitignore`) and files excluded locally
  (`.git/info/exclude`) do not count as work and are not kept: they are removed
  with the worktree, and the wake says so. Tell the subagent to commit
  anything you need to keep, or to write it where git does not ignore it.
- A changed worktree is kept until you remove it:

```bash
sc job clean <id>             # remove a kept worktree
sc job clean <id> --discard   # remove it with uncommitted or unpushed work
```

- `clean` is refused while a run is live in the worktree. Without `--discard`
  it is refused when the worktree holds uncommitted changes or commits that
  are on no remote branch. A branch the run created is kept either way. After
  a discard the subagent cannot be continued.

## Stop

`sc job kill <id>` stops a running subagent or watcher. The run ends `killed`
and you are woken with that state. The worktree is kept or removed by the same
rule as for any ended run.

## Watchers

```bash
sc job start --until "<shell command>" [--every <seconds>] [--timeout <seconds>]
sc job watch pr --pr <n> [--repository owner/name] [--every <seconds>] [--timeout <seconds>]
sc job watch timer --after <seconds>
```

- `--until` repeats a `/bin/sh` command until it exits 0. It tries every 30
  seconds for at most 1 hour unless you say otherwise.
- `watch pr` wakes you when that PR''s checks settle (green or red) or it is
  merged or closed. It reads every 60 seconds for at most 1 hour unless you
  say otherwise. Green means proven green at the head commit. Any shell may
  watch any PR it can read. The wake grants no merge authority: green is not a
  directive.
- `watch timer` wakes you once after the delay, which is at most 24 hours.
- A Developer''s own PR still gets its facts from the PR watcher; do not
  duplicate those wakes. Never loop on `gh` in your own turn.

## Limits, and what a refusal means

| Limit | Value |
|---|---|
| Live subagents for one shell | 3 |
| Live subagents on the install | 6 |
| Run time of one subagent run | 2 hours by default; `--timeout` up to 8 hours |
| Nesting | none: a subagent cannot launch or continue a subagent |
| Live watchers for one shell | 10 |
| Brief size | 64 KiB |

- A refusal at a concurrency limit names the count and the runs holding the
  slots. Wait for one to end or stop one with `sc job kill <id>`. Do not retry
  in a loop.
- A run that reaches its time limit is stopped and ends `timeout`.
- A refusal for nesting, for a Reviewer in a Sprint, or for Admin is a rule,
  not an error to work around. Report it; do not look for another route.

## Close

Before you report the work done:

- Stop every subagent and watcher of yours that is still running:
  `sc job list` shows them.
- Remove every kept worktree with `sc job clean <id>`, after you have pushed
  or copied what you need from it.
- Record the outcome in `sc mem`: state, a narrative line, flags and task
  status. Those writes are yours.

## Seat

Whether `sc job agent` is your way to delegate or an option beside your
harness''s native agents is set by your boot SEAT section. On any seat it adds
a launch on another harness built by the engine, a ledger row, and a run the
operator can see and stop.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'sprint_rev',
  'Review Sprints v2 work units and whole-Sprint conformance as Reviewer; load after sprint_protocol in every Sprint review turn. Own review, re-enter, abort, and conclude judgments, author the conformance and Sprint reports, and direct safety actions through durable messages. Inside an armed Sprint the recorded verdict replaces the Reviewer boot''s FnB-gated handoff.',
  'workflow',
  NULL,
  0,
  '# sprint_rev — independent review and conformance

Load `sprint_protocol` first; it holds the lifecycle, wake types, inbox
commands, relay contract, the typed-handoff order and body limit, artifact
paths, receipt recovery, and authority boundary. This skill holds only the
Reviewer''s steps: pre-declaration QA/QC, one work-unit review, or whole-Sprint
conformance. Your typed handoffs are `record-review`, `record-conformance`,
and a Sprint-level `decision` to the Planner; each is final and follows the
protocol''s order.

Inside an armed Sprint this verdict path stands in place of the Reviewer
boot''s FnB-gated handoff. Your boot''s REVIEW PROCEDURE has you draft the
handoff, propose it to the FnB, and send only on approval; here the FnB
already authorized the loop by arming the Sprint, so you record the verdict
or decision directly, with its findings in the body, and wait for no
per-review approval. Outside an armed Sprint the boot procedure governs.

## Route the entry

| Entry | Route |
|---|---|
| Explicit pre-declaration QA/QC request | Read and sign the exact current spec directly; there is no Sprint id or Sprint inbox yet. |
| Work-unit review / `sprint.delivery_terminal` | Inspect the Sprint inbox once; accept the actionable request. |
| Live FnB instruction | Preserve board-level authority; read only durable state needed for independent judgment. |

QA/QC precedes all Sprint inbox commands and is one write:

```text
sc mem doc qaqc <spec-document-id> --verdict pass|fail [--findings-doc <document-id>]
```

Reviewers never receive PR-event wakes.

## Conformance decisions and Planner controls

You own review, re-enter, abort, and conclude judgments. The Planner
independently owns operational plan structure: safe-edit pauses, recalling
unreleased work, lane changes/repeats, assignment/routing, unreleased-scope
cancellation, and validated resume. Never run standalone replan, recall,
reroute, cancel, resume, complete, or abort actions; clean
`record-conformance` alone performs its narrow atomic close.

Pause the Sprint yourself only for an integrity problem that makes continuing
unsafe, in the protocol''s integrity-pause order: one `--intent information`
message to the Planner with the evidence, impact, and recommendation, then
`sc sprint pause --sprint <id> --reason <what is unsafe>` as the turn''s last
action. That message is not a `decision` and is not final; the pause
is.

Base judgment on durable Sprint state, bound revisions, current work/PR facts,
progress-carrier evidence, and ratified judgments. A decision body names:

- `decision`: `re-enter`, `abort`, or the exact safety-critical recommendation;
- Reviewer-owned evidence + rationale;
- exact Sprint/unit ids, reason, outcome, and complete action arguments;
- immediate safety impact for FnB.

The Planner verifies your identity and executes the transition without
surrendering plan authority. A rejected action requires a revised judgment
supported by returned durable state, never an improvised bypass. A live FnB
instruction is the FnB''s board-level override.

## Severity rubric

Apply the Reviewer''s STANCE before assigning severity, on every pass.
Trace a realistic path to material harm or a broken requirement in supported
use. Rare but credible security failures, data loss and violations of explicit
guarantees still block. Weigh the smallest adequate fix against the complexity
and failure modes it adds. When requirements hold and further hardening is
disproportionate, explain the residual risk as a Low note. With checks green
and no blockers, approve without requesting another round or opening a flag.

- **Critical** — active security/authority violation, destructive corruption,
  or unsafe continued operation.
- **Major** — wrong behavior, data loss, broken invariant, material spec
  violation, or silently wedged delivery/recovery.
- **Medium** — concrete normal-use correctness/recovery gap, missing negative
  enforcement, or unreliable handoff.
- **Low** — bounded cleanup, clarity, test-depth, or resilience improvement;
  delivered behavior remains correct.

Critical/Major/Medium block unit approval; Low is a report note. At closeout,
severity does not decide timing: you judge whether each finding requires
in-Sprint patching or acceptable post-Sprint follow-up.

## Work-unit review

Accept the request and retain that exact message id. Its body is a bare
locator: intent, PR URL, registered PR id, exact head, work-unit id. Scope
narrative, verification, rationale, or focus steering is a protocol defect. PR
comments and annotations are forbidden; the PR body contains only unit id +
spec reference plus the Developer''s rationale.

Bind inspection/verdict to the accepted request''s message id, registered PR,
and work unit. Review the live PR head; a rebase since the locator''s head is
not a defect. Read the exact spec revision + full diff, then checks, tests,
relevant runtime facts, and ratified judgments. Each round is clean: no prior
Developer evidence or prose; prior findings clear only when the new head
proves it. Trace code paths, failure cases, and spec behavior rather than
names or PR prose.

### Red-check doctrine

Accepted-red is not a legal review outcome. A departure that leaves checks
failing is never acceptable; the handoff remains green-only, without exception
or waiver: do not note the failure and approve anyway.

- In-scope failure -> record `changes_requested` so the Developer fixes them and restores green.
- Out-of-scope failure -> keep the lane unapproved and send the Planner a `replan`
  decision naming the failures; Planner widens the lane or cuts follow-up work.

Read cited and feature-scoped resolved flag evidence through memory
(`sc mem get flags <flag-id>`, `sc mem get flags --feature <id> --resolved`).

Each finding pins severity/title, violated invariant, exact location/evidence,
reproducible consequence, and fix boundary without unnecessary architecture.

Finish every inspection, finding, and the verdict body, then record the
verdict as the final handoff:

```text
sc sprint record-review \
  --sprint <id> --registered-pr <registered-id> \
  --verdict changes_requested|approved --body-file <path> --key <stable-key>
```

Require durable judgment evidence + the Developer wake.

Use `approved` only with no Critical/Major/Medium finding. Engine validation
requires the accepted request. Do not message around the surface; an
unrecorded verdict cannot unlock merge.

## Delivery-terminal closeout

Retain the exact notification message id + delivered wake as this closeout
episode''s identity. The engine sends this notification only to the selected
conformance owner for the current ownership generation, and its body names no
owner: receiving it normally means you are that owner. Ownership can move
across a pause and resume while an earlier notice is still delivered: if
`sc sprint show` names a different `conformance_owner`, or `record-conformance`
is refused as not the selected conformance Reviewer, `accept` the notice and
stop without sending anything. Inspect inbox, lifecycle, and units first:

- Already completed/aborted -> `accept` notification and stop.
- Any non-terminal unit visible -> the wake is stale: `accept`, stop, and
  await a fresh delivery-terminal episode.
- Only an armed Sprint whose units are all terminal enters conformance.

Compile the bounded evidence packet first, yourself:

```text
sc sprint compile-report --sprint <id> --limit 50 \
  > shared/sprints/sprint-<n>/evidence.json
```

Increase only when truncation omitted needed evidence; maximum 200. Judge
integrated `main` against every bound/current revision + ratified judgment. All
units cancelled and nothing shipped -> `abort`, not `conclude`.

Choose one branch:

- **In-Sprint patching required.** Do not run `record-conformance`. Send the
  Planner a durable `re-enter` decision with every blocking finding; each spec
  task''s title and description; grouping, waves, dependencies, routing, and
  capacity rationale. State independent lanes, expected review overlap, useful
  reserve, and critical-path effect. After three re-entry episodes, escalate
  non-convergence to FnB.
- **Clean or post-Sprint-only findings.** Prepare conformance report,
  final report, reason, and outcome; submit the atomic close below. Send no
  conclude message.

## Whole-Sprint conformance

Review the integrated system, not unit diffs. Classify every requirement
`as-specced`, `deviated-intentionally` with ratified judgment,
`deviated-silently`, or `unimplemented`; the last two are findings. Include
spec document + work-unit ids when known.

For the clean branch, write findings directly in the conformance report.

Before recording conformance, author the final Sprint report. Name yourself as
author and cover governing scope/revisions, shipped units/PRs, judgments +
ratified deviations, failures/retries/recovery/anomalies, conclusion,
follow-ups, and evidence location. Preserve discrepancies. Both reports are
handoff bodies under the protocol''s limit.

Record one atomic final write:

```text
sc sprint record-conformance \
  --sprint <id> --body-file <report> \
  --final-report-file <final-report> --reason <reason> --outcome <outcome> \
  --key <stable-pass-key>
```

Require the receipt: conformance report id, final report id,
completed state, Planner message id, and Planner wake id. Closing ends the
Developer chats and schedules deletion of the Sprint artifact directory; your
chat persists and no worktree is reset. Do not poll cleanup, wait before
stopping, or manually close peer chats. Never reopen editing after recording;
a re-enter defers reports until new scope is terminal and a fresh
delivery-terminal wake arrives.

## Stop

Each ending is a final handoff in the protocol''s order:

- Unit review -> `record-review`.
- Clean conclude -> the atomic `record-conformance` command above, once every
  artifact and body is final. When it confirms completed state and all receipt
  identities, stop; the Planner is notified.
- Re-enter/abort -> the Sprint-level `decision` to the Planner (relay form in
  `sprint_protocol`); require durable write + Planner wake, and run nothing
  more until another native wake.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

COMMIT;
