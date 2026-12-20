---
title: subfloor — Docs
tags: [substrate, shells, agentic-coding, harness-agnostic, sqlite]
date: 2026-07-20
project: subfloor
purpose: User and operator workflows
---

# subfloor — Docs

[![Open in md-converter](https://img.shields.io/badge/Open%20in-md--converter-6b46c1?style=flat-square)](https://md-converter.designs-os.com/?url=https://github.com/jedbjorn/subfloor/blob/main/docs/README.md)

One page, twelve workflow sections — each `##` heading renders as a tab in md-converter;
on GitHub this reads as one long page with the same anchors.

## Architecture

### A harness overlay

A coding harness ships the **loop** — model, tools, context window — and
forgets everything else between sessions. subfloor is a **harness
overlay**: it supplies the properties a harness doesn't keep, and injects
every one of them through an extension point the harness itself already
ships — nothing patched, nothing forked:

| Property | Ours | Enters the harness via |
|---|---|---|
| **Boot context** | identity · memory · laws · current state | the boot doc it reads natively (`CLAUDE.md` / `AGENTS.md`) |
| **Native tooling** | the `./sc` CLI — `mem` · jobs · models · brokers | the shell it already executes commands in |
| **Skills** | DB-canonical catalogue, per-shell grants | the skill dirs it already discovers |
| **Guardrails** | branch-guard · sandbox · worktrees | its own hook / plugin seams + the environment it boots into |
| **Coordination** | messages · detached jobs · headless boots | its headless mode (`claude -p` · `codex exec` · `opencode run` · `kimi -p`) |

The overlay makes the harness you rent behave like it has all of this built
in — without touching its loop. Think **distro over kernel**: the kernel (the
harness) runs the process; the distro (subfloor) gives it users, packages,
init, and permissions. Five harnesses, one overlay, zero forks of anyone's
loop — that is what harness-agnostic means in practice, and it's why a fork
is cheap: same overlay, whichever kernel you rent underneath.

This repo is also **dogfood**: subfloor maintains subfloor. Its own
`.super-coder/` engine manages the maintainer shell that builds it.

```stats
:::class1
value: 5
label: Coding harnesses
description: Claude · Codex · OpenCode · Vibe · Kimi
:::class3
value: 5
label: Shell flavors
description: planner · reviewer · dev · admin · devops
:::class2
value: 10
label: Review-GUI tabs
:::class2
value: 88xx
label: Per-repo port band
```

### Layout

```
.super-coder/         the engine — a gitignored, materialized DEPENDENCY in a
                      fork (see .super-coder/README.md); tracked only in this
                      source repo, where the engine IS the project
.sc-state/            fork-owned: tracked engine.ref (the upstream SHA pin)
                       + ignored local/ (flat renders)
.claude/skills/       per-shell skills, rendered at boot — gitignored
.sc-worktrees/        one git worktree per shell — gitignored (admin excepted;
                      see "How shells share one repo")
CLAUDE.md / AGENTS.md boot artifact — gitignored, rebuilt at launch
```

A fork's git surfaces show **only its project** — the engine is a dependency,
not committed source, exactly like `node_modules/`. Instance identity, memory,
maps, and renders stay local. A fresh clone is a new instance; it does not clone
another installation's shells or memory.

The live engine DB, canonical snapshot and backups use private XDG instance
state. Ordinary downstream shells cannot inspect that state or use general
engine SQL: `sc mem` and other granted API commands provide their working
surface. Admin owns maintenance and recovery. Engine memory is separate from
the application's own database.

## Install

### First installation

Follow the [quick start](quick-start.md#install-from-your-host-terminal) from
an existing Git repository. Use a host terminal for installation. The
installer seeds nine shells after asking for your operator
username. Commit the install before entering a shell worktree.

Use Python 3.14.x with `sqlite3`, Git and curl on Arch Linux (including CachyOS),
Ubuntu LTS or macOS. `SC_PYTHON` selects an absolute interpreter path. On Apple
Silicon macOS, Subfloor runs on the host runtime only; see the [macOS quick start](macos-quick-start.md).
On Windows, use a Linux VM and prefer guest-owned storage.

The default Linux **sandbox** runtime requires a reachable Docker daemon.
`./sc install --runtime host` selects native shell processes and a host server
supervised by systemd on Linux or launchd on macOS. macOS has no sandbox
runtime: install there selects host, and `--runtime sandbox` is refused. `./sc doctor` reports
prerequisites and the selected runtime.
On Linux both runtimes drive the same lifecycle verbs — `launch`, `enter`, `down`,
`restart`, `logs`, `build`, `update-harnesses`, `harness-status`, `doctor` and
`update` all follow the selection, and `./sc runtime [mode]` shows or changes it
for the next launch. `subfloor admin` is the host maintenance entry. The host
runtime requires a systemd user manager on Linux or a signed-in macOS desktop
session on the Mac. Harness processes have the launch account's host access.

### Installer internals

> [!class2]
> **UI** Shells · Scripts · **Shells** seeds the starting team — 2×planner · 4×dev · 2×reviewer · admin

subfloor installs **alongside** your code — it renders to `_sc` dirs, so it
never collides with your repo's own `/docs`, `/specs`, or skills. A fork
inherits the **system** (schema + the skill catalogue + the render chain), never
subfloor's own memory or roadmap.

> [!class4]
> **Requirements: Python 3.14.x with `sqlite3`.** Docker supplies the default
> sandbox's container boundary. The image includes Python, SQLite, Git, curl
> and the harness CLIs. For native operation, choose `./sc install --runtime host`
> or `./sc runtime host` on an existing install. `./sc launch` and `./sc enter`
> then use the host interpreter, supervisor and harness. Set `SC_PYTHON` to
> select the interpreter explicitly.

**Docker mode — rootless is the default.** `./sc doctor` checks your docker.
Both modes work (the launcher's `duser()` adapts), and **rootless is the chosen
default: zero setup, same function.** Under rootless the sandbox runs the
container as root, which maps to *you*, so repo writes come out owned by you —
no phantom-uid problem (verified). Its only wart: `claude` runs as root inside,
so its `--dangerously-skip-permissions` flag is blocked — the sandbox replaces
the need for it. **Rootful is optional**, purely to drop that wart (1:1
bind-mounts, harness runs as a normal user); it costs a one-time sudo + re-login.

**Setup is one-time per machine (and rootless needs none).** `./sc launch` only
checks the daemon is reachable and points you here if not — it never does setup.

- **Rootless (default) — nothing to do.** If rootless docker runs as your user,
  `./sc launch` works as-is.
- **Rootful (optional upgrade).** Needs sudo + a re-login (a new `docker` group
  only applies to a fresh session — which is exactly why it can't fold into
  `launch`):

  ```bash
  sudo usermod -aG docker $USER            # 1. join the docker group
  sudo systemctl enable --now docker.socket # 2. start the system daemon
  # 3. LOG OUT and back in (the group only applies to a new session)
  docker context use default                # 4. point the CLI at the system daemon
  systemctl --user disable --now docker.service  # 5. optional: stop rootless
  ./sc doctor                               # verify → "docker ✓ rootful"
  ```

Follow the [Quick start](quick-start.md): fetch the engine without merging its
history, install it, commit the bootstrap, launch, sign in, then enter a shell.
Subfloor does not replace your project's build files.

`./sc install` does the rest: checks requirements, **installs the harness CLIs**
(`claude` + `opencode` + `codex` + `vibe` + `kimi`, via their official native installers — no
npm — if any are missing; `--skip-harness-install` to detect only), wires your `.gitignore`,
**makes the engine a gitignored dependency** (`git rm -r --cached .super-coder` —
files stay on disk; pins its upstream SHA in `.sc-state/engine.ref`), **strips
subfloor's own per-instance content** (a fork inherits the *system* — schema +
skill catalogue + render chain — never the memory or roadmap), builds the system
DB, seeds your fork's **starting team** (your user + a planner-flavor *primary*
carrying the CC Lineage Seed and its own genesis seed, plus a second `planner`,
four `dev`, two `reviewer` shells and the `admin` that owns `main`), wires the
git hooks, and renders. So after install
your git surfaces show only your project — the engine no longer appears in
`git status`. It refuses to run in the subfloor source repo or on an
already-installed fork (guarding against content loss).

Interactive installation prompts for your **operator username**. The nine-shell
roster is seeded automatically; optional flags customize the primary shell. `--flavor` picks
which roster slot is your primary (default `planner`):

```bash
./sc install \
    --username Jed --name Lead --shortname lead \
    --role "Planning lead" --mandate "Scope and steer the work in this repo."
```

After `./sc enter` you're talking to the shell, working your repo. Author
memory, roadmap, and specs through the API-backed shell commands. Admin
snapshot and render operations preserve private state and refresh ignored
local visibility files; those files do not enter Git.

### Harness sign-in

> [!class2]
> **UI** — host auth, no GUI · **Shells** any (the harness is a per-launch pick)

The harnesses are CLIs. `./sc install`, `./sc update` and `./sc ensure-harness`
install the binaries. Authenticate with your own account or subscription. On
a Linux host or on macOS, start with the commands below.

```bash
claude                      # Claude Code — prompts to sign in on first run
opencode auth login         # OpenCode
codex login                 # Codex (OpenAI / ChatGPT account)
vibe --setup                # Mistral Vibe — stores the API key (or export MISTRAL_API_KEY)
kimi login                  # Kimi Code — device-code OAuth against your Kimi membership
```

`./sc launch` bind-mounts each harness's credential dir into the sandbox
(`~/.claude` + `~/.claude.json`, `~/.config/opencode` + `~/.local/share/opencode`,
`~/.codex`, `~/.vibe`, `~/.kimi-code`). A sign-in that saves to those paths
is available to the installed Linux clients.

> [!class4]
> For sign-ins that use a localhost callback, run the login on the host so the browser can reach it. The sandbox leaves these callback ports unpublished. Codex also offers device sign-in.

> [!class2]
> **Vibe creds.** `vibe --setup` stores your key under `~/.vibe`, which the sandbox now mounts — so Vibe works inside the container like the others. Prefer the env-var path? `export MISTRAL_API_KEY` on the host before `./sc launch` and it's forwarded in (only when set). Re-run `./sc launch` after first authenticating, so the mount picks up `~/.vibe`.

> [!class2]
> **Kimi creds.** `kimi login` (device-code OAuth) stores its state under `~/.kimi-code`, which the sandbox mounts — host auth flows in. Note kimi does **not** read keys from shell env vars (`export KIMI_API_KEY=…` does nothing); provider keys live in `~/.kimi-code/config.toml`. Re-run `./sc launch` after first authenticating, so the mount picks it up.

> [!class2]
> OpenCode API-key sign-in through `opencode auth login` works from the host or the container. Both write to the same `auth.json` in the shared directories. Use the host for OpenCode providers that require a localhost callback.

A note on Codex models: driven by a **ChatGPT account** (not an API key), Codex
exposes the `gpt-5.6` line (`gpt-5.6-sol`, `gpt-5.6-terra`) and `gpt-5.5` — the
flavor defaults are set from those. Plain API-only ids return a 400 on a
ChatGPT account.

### GitHub access

Harness sign-in lets a shell *think*; GitHub credentials let it **push a branch
and open a PR**. Nothing about them is automatic — set them up on the host
before the first Developer handoff.

- **HTTPS `origin`** — export `SC_GH_TOKEN` (or `GH_TOKEN` / `GITHUB_TOKEN`), or
  run `gh auth login` so `gh auth token` yields one. That single token serves
  both the git push and the GitHub API.
- **SSH `origin`** — run a live `ssh-agent` with a loaded GitHub identity
  (`ssh-add`). SSH covers git transport only; the API and PR path still needs a
  token, so in practice you want both.
- `gh` must be on the host: it is what validates a token candidate.

Every `./sc launch` (and `./sc restart`, which ends in one) re-discovers these.
Discovery reads the literal `origin` remote — fetch and push must be the same
standard `github.com` URL — tries the token candidates in order
`SC_GH_TOKEN` → `GH_TOKEN` → `GITHUB_TOKEN` → stored `gh` OAuth, and proves each
one against the actual repository before selecting it. It deliberately ignores
your global git config, credential helpers and `~/.ssh/config`, so what it
reports is what the sandbox will really have.

The credential reaches the sandbox **without being copied**: the SSH agent
socket is bind-mounted read-only at `/run/super-coder/ssh-agent`, and a token is
passed through the Docker client's environment, never in argv or on disk. Agent
forwarding additionally requires the image's pinned `known_hosts` to match the
engine's. `gh` is installed in the image with a credential helper wired, but no
account.

Launch is never blocked by missing credentials — it prints what it found:

```
→ GitHub capabilities refreshed for this launch
  Git transport: unavailable — no credential candidate; no readiness claim
  GitHub API: unavailable — no credential candidate; no readiness claim
  host remedy (API): set a working scoped SC_GH_TOKEN or repair the host gh
  OAuth login, then run ./sc launch or ./sc restart
```

Credentials are fixed for the container's lifetime: fixing the host and
re-running `./sc launch` or `./sc restart` is what changes them. Under
`./sc runtime host` this discovery does not run at all — there is no container
boundary, so shells use the host user's own `gh` config and `SSH_AUTH_SOCK`
directly.

### Git hooks the engine installs

`./sc install` points the repository's `core.hooksPath` at an **absolute** path
under `.super-coder/hooks/`, and every `./sc update` re-asserts it. It is local
repo config, so it applies to the main checkout and every shell worktree alike.

| Hook | What it does |
|---|---|
| `pre-commit` | the branch-guard backstop — refuses a commit on a protected default branch |
| `prepare-commit-msg` | appends one `Co-Authored-By: <shell> <shortname@subfloor.local>` trailer when a shell is booted |
| `post-commit` | prints the shell's `./sc preview` URL after a commit inside a worktree |

Only `pre-commit` can block; the rest never fail a git operation.

> [!class4]
> **`core.hooksPath` is exclusive, and the engine does not chain.** A repo already using husky, lefthook or the `pre-commit` framework has those hooks go dormant at `./sc install` — nothing calls through to `.git/hooks/` or to a previously configured directory. If you need them, invoke them from the matching file in `.super-coder/hooks/`, and re-apply that after an update, which overwrites the engine's own hook files. `./sc remove` unsets `core.hooksPath` again (and leaves a foreign value alone). `./sc update` re-wires it if it is ever lost.

## The loop

The operator (called **FnB** in shell guidance) decides the intended outcome and
merge authority. Start with one manual handoff; use [Sprints](#sprints) when
coordinated lanes can proceed independently.

```linear
Orient :::class2 -> Spec :::class1 -> Build :::class1 -> Review :::class2 -> Authorize merge :::class4 -> Freeze and document :::class3
```

| Role | Owns |
|---|---|
| Planner | Scope, specifications, fork-local skills, Sprint preparation and shipped documentation |
| Developer | Task implementation, affected tests, PRs and fixes |
| Reviewer | Independent review and Sprint conformance judgments |
| Admin | Host engine maintenance, private-state recovery and worktree hygiene |
| DevOps | Declared application runtime and deployment work |

1. Shells orient from the repository's own docs and source as their work
   requires.
2. Work with a Planner on a feature and a specification with clear scope and
   acceptance criteria. Review it before assigning implementation.
3. Have the Planner send the exact task to a Developer. Enter an available
   shell, for example `subfloor enter DEV1`, or open its browser chat. The
   Developer reads the inbox and exact context, then follows the task ledger.
4. The Developer creates a feature branch from its `shell/dev1` base, builds,
   runs the fork's declared checks and opens a PR. Its worktree is
   `.sc-worktrees/dev1`; each Developer has a separate editing lane.
5. The Reviewer checks the diff against the spec and reports findings. The
   Developer fixes issues and repeats affected checks until review and CI pass.
6. Outside an armed Sprint, give an explicit directive **that identifies the PR**
   before a shell merges: by number, or by naming an assignment and the condition its
   PRs must meet. Review approval and green checks alone are insufficient.
   Inside an armed Sprint, your arming decision is the recorded grant; the
   owning Developer merges its registered PR only after live
   `sc sprint authorize-merge` approval.
7. The Planner freezes the shipped spec and writes the feature document.
   Cleared flags close and worktrees reconcile.

Every-session procedures belong to each shell's boot context. Conditional
procedures belong to skills; exact command syntax belongs to help. These docs
explain the user journey without replacing those role contracts.

## Sprints

Sprints coordinate a Planner, Developers and Reviewers around one feature.
The **Sprints** tab is the operator view; the participants retain their own
worktrees, task ownership and review responsibilities.

### Prepare and choose routes

Ask the Planner to prepare a Sprint from current, non-empty specification
revisions and their task ledgers. It groups tasks into coherent work units,
assigns one Developer and one Reviewer to each, and records hard dependencies.
Independent lanes can run together; overlapping edits need separate ownership
or sequencing. One participating Reviewer owns whole-Sprint conformance.

Review the plan, participants, capacity and harness/model/Thinking level choices.
The picker and route resolver must support the intended surface. Harness default
leaves model and effort uncontrolled; unsupported effort is not silently
substituted. Vibe does not advertise Sprint support. Pre-Sprint QA/QC can be
requested as evidence; it is not the arming authority.

Preparation stays editable. Missing assignments, changed bound specs, task
coverage gaps, dependency cycles or unavailable routes must be resolved before
arming.

### Arm and monitor the Board

**Arming records your merge authorization for registered Sprint PRs.** Review
that grant with the plan. The engine validates and binds the routes, exact
spec revisions and work units before publishing assignments atomically.

Monitor the Board for unit readiness, dependencies, participant status, PRs,
review findings and blockers. Participants receive durable wakes, inspect
assignments and explicitly accept or decline them. A visible chat window alone
is not evidence of task pickup or progress.

Developers implement and test their own lanes, register PRs, and address review
findings. Reviewers return independent judgments. Required checks still matter:
pending waits, failures need fixes, and green checks lead to review readiness.
The owning Developer calls `sc sprint authorize-merge` for live green and
approved authorization before merging its registered PR. No second operator
merge directive is needed under the armed grant.

**Reading Board health**

An armed Board labels the Sprint and each work unit with one **condition**, and
tells you how long it has been in it. The vocabulary is fixed:

| Condition | What it means | What it asks of you |
|---|---|---|
| **Staged** · **Paused** · **Terminal** | lifecycle, not progress — prepared, paused, or completed/aborted | nothing |
| **Progressing** | a run is live for the unit's owner | nothing |
| **Waiting on dependency** | planned, with prerequisites still open | nothing — watch the prerequisite |
| **Waiting externally** | waiting on something outside the lane (CI pending, an unowned red PR, an idle merge or handoff) within its grace window | watch |
| **Decision waiting** | a reply the recipient has read and not answered | usually you or the Planner |
| **Needs attention** | the same waits, past their grace window | look now |
| **Infrastructure failure** | pickup exhausted, a failed wake, a runtime or watcher failure | act — this will not resolve itself |

The Sprint's own badge shows the worst non-terminal condition among its units,
so it never reads healthier than the lane underneath it.

Above the lanes, a **Health roots** strip names the conditions that are causing
the rest. A unit merely *waiting on a dependency* is not a root — it inherits
the roots of what it waits on, so the strip stays short even on a wide Board.
Each root opens durable evidence: the raw cause, the owner, how long the
episode has run, the message or record it rests on, and the next event that
would clear it; referenced messages open their own view with delivery and read
state. Hovering a unit card lights its dependency wires **and** the path back to
its root causes.

Two alerts sit in the header rather than on a card: a runtime alert when the
watcher is not live (with the last successful beat), and a pickup-exhausted
alert naming the role, shell, unit, message, wake and attempt count, followed by
the recovery instruction verbatim.

**Pause, Resume and Abort each require a typed reason.** That is deliberate —
the reason becomes part of the Sprint's durable history. Abort also reminds you
that it retains the full history and the Planner's abort-report request.

### Pause and recover

Use the Planner and the Sprint controls to pause when scope, routes or failures
need reconciliation. Pausing preserves history and work; it does not turn a
failed check into a pass. The engine pauses on its own when one lane's PR has
burned eight review rounds without approval: that lane is not converging, and
the notice asks for your judgment — often a stronger coding model — rather than
a ninth round. Before resuming, reconcile active runs, assignments,
unread messages, PRs, capacity and any spec changes. The Planner applies
Reviewer decisions and records operator overrides explicitly.

Changing harness does not imply that an existing native conversation can
resume across harnesses. Let the supported route/recovery workflow establish
the next session. If a wake is exhausted or a gate cannot prove its facts,
inspect the recorded failure and involve the operator rather than repeatedly
launching replacement workers.

### Conformance and cleanup

The assigned conformance Reviewer compares the whole result with the bound
specifications and records a final judgment. A clean conformance result closes
the Sprint atomically. Follow-ups retain explicit dispositions and evidence.
Closing also ends the Developer chats and deletes the artifact directory in the
background; the Planner and every Reviewer keep their chats, and no worktree is
reset. You only hear about cleanup again if that deletion fails.

Use `sc sprint show`, `sc sprint watcher-state`, and
`sc sprint cleanup-status` with their `--help` for focused inspection. The
originating Planner or operator can use the supported cleanup retry surface.
Abort and standalone completion are recovery actions,
not the normal successful close. See `sc sprint --help` for exact syntax and
[the wake model](#wakes) for supervision and coordinate mode.

## Harnesses & models

> [!class2]
> **UI** Shells (flavor model defaults) · **Shells** all five flavors

### Accounts, surfaces and model selection

Subfloor uses your installed harness and account. Account limits, provider
pricing and model availability belong to the provider; inspect those before
choosing a route. The local model catalogue and picker reflect the current
installation, so this guide does not pin a table of preferred model versions.

Five harness adapters ship: Claude Code, Codex, OpenCode, Mistral Vibe and Kimi
Code. Browser and Sprint availability are separate from terminal support.
Vibe supports terminal work but does not advertise browser or Sprint
support. Each [adapter reference](../.super-coder/README.md#harness-adapters)
explains its own launch and permission behavior.

Choose a shell, harness and available model in the CLI picker or browser.
Flavor defaults are advisory starting choices. Use a different model lineage
for independent review when practical, and match route capacity to the work.

### Thinking level

Where a controlled route supports it, **Thinking level** selects the model's
reasoning effort. Only supported levels are offered. `Model default` leaves
that choice to the model; Harness default leaves the model and effort to the
harness. Vibe has no controlled effort selection. A route that cannot honor
an exact requested level is rejected rather than quietly changed.

Use `sc models resolve --help` to preview a route before headless or Sprint
work. A native conversation keeps its exact harness session; choosing another
harness does not transfer that session.

### Choosing a route in the browser

In **Chats**, the two buttons differ: **＋ Chat** starts immediately on the
shell's stored default route, while **Configure** opens the form where you pick
harness, model, Thinking level and a title.

The model control is a searchable listbox grouped by model family, with the
shell default and *Harness default* offered first. The search is forgiving —
case and punctuation are folded and every term must match somewhere, so `GLM5.3`
and `glm 5-3 flash` both reach the same route — and arrow keys move, Enter
picks, Escape closes. A route that is stored but no longer available is marked
`(stale)` in the fork-wide Default Models view, with the remedy in its tooltip.
Whether a harness route is `tested` or `best-effort` is reported in the
Thinking-level guidance rather than beside the model.

Admin is **CLI-only in the browser**: both buttons are disabled and the pane
prints the two terminal commands instead.

### Headless model routing

`flavor_defaults` and the picker cover interactive boots. Generic headless
launches have no picker, so resolve the exact local route before automation.
On a sandbox install the container must be running (`./sc launch`): `refresh`
and `resolve` run inside it, against the harness CLIs shells actually launch:

```bash
./sc models refresh
./sc models list <harness>
./sc models resolve <harness> <selector> --shell <shortname>
./sc run <shortname> --harness <harness> -m <selector> -p "<bounded task>"
```

Refresh reads each installed harness's local catalogue. Resolve refuses
advisory-only models, unsupported headless adapters, and effort levels the
adapter cannot apply exactly. A failed refresh retains the last known routes as
stale evidence instead of silently erasing them. Route records are local
machine/account state and are not serialized into content snapshots.

### Keeping harnesses (and therefore models) current

A new model arrives in a new harness **CLI release** — so a shell can only reach
the models its CLI knows about. The CLIs are image-owned (harness state homes
are mounted, but their executables must never resolve from the host: a
foreign-ABI binary is fatal in a Linux container, and vibe's entry point carries
an absolute shebang into a host interpreter), and docker caches those layers
indefinitely.
`SC_HARNESS_EPOCH` is their cache key. A normal restart gives it a unique value
and reinstalls the harnesses before replacing the running sandbox. OpenCode
uses **1.19.5** because the adapter requires its v1 server API. Other harnesses
use their vendor defaults.

```
./sc harness-status      # what the sandbox actually runs + is a rebuild owed
./sc restart             # refresh harnesses, build safely, then bounce
./sc restart --no-build  # deliberately reuse the current image
```

If a model that exists is not offered to a shell, start there — it is nearly
always the CLI build, not the picker or the account. Full runbook, including the
multi-fork case and why the regression was invisible:
[`.super-coder/docs/harness-freshness.md`](../.super-coder/docs/harness-freshness.md).

## Shells & worktrees

> [!class2]
> **UI** Shells · Worktrees · **Shells** all flavors; admin is the only one on `main`

A fork boots a **nine-shell team** out of the box — 2×`planner` · 4×`dev` · 2×`reviewer`
· `admin` — and you add or retire shells from the GUI as
needed. They all work the same repo without clobbering each other:

- **Every shell boots into its own git worktree** at
  `.sc-worktrees/<shortname>/` on branch `shell/<shortname>` — parallel shells
  never share a cwd. The branch is a **moving base pinned to `origin/main`**,
  not a content branch: shells cut feature branches from it, push, and open
  PRs. Merging stays the operator's gate.
- **The launcher keeps bases fresh.** Every boot fetches and auto-syncs the
  worktree onto `origin/main` — but only when provably nothing can be lost
  (on the base branch, clean tree, no local-only commits). Anything local
  blocks the sync and is surfaced in the boot doc instead, so the shell asks
  you before any work is touched.
- **A branch-guard catches the stale-root accident** — editing or committing
  in the main checkout while believing it is a worktree. It is one shared
  script with two rails: a git pre-commit hook refuses a commit on `main` in
  every harness, and on Claude Code, Codex and OpenCode a file-tool edit hook
  refuses earlier, judging the **edit's target path**, so a file-tool edit to
  the stale repo-root checkout from inside a worktree is refused. Shell writes
  are not seen, vibe and kimi have no edit hook, and an edit to a feature
  branch outside the shell's worktree is allowed without a warning. The rails
  are reminders, not a gate: every refused commit shows the `--no-verify`
  recovery, which skips the commit hook.
- **The admin shell is the one exception.** It boots in the **repo root** on
  `main` and maintains it directly — engine updates, rollbacks, migrations,
  applying approved maintenance. Planner owns fork-local skills. The branch-guard exempts
  `SC_SHELL_FLAVOR=admin`, an environment flag the Admin launch sets (and any
  caller could). Working shells consume the substrate; admin owns the floor.
- **Reviewing a shell's UI work:** worktree edits never show on your main dev
  server. `./sc preview` serves every dev shell's worktree UI live (HMR) on the
  fork's dev port, routed by subdomain — `http://<shortname>.localhost:<port>/`
  — and the post-commit hook prints the shell's URL after each commit.

### Commit attribution

Every commit a launched shell makes is attributed to **that shell**, not to you
and not to whichever shell booted last. The launcher pins
`GIT_AUTHOR_*`/`GIT_COMMITTER_*` to the booted shell's own DB row —
`<display_name> <shortname@subfloor.local>` — overriding any inherited value,
because environment beats git config and an uncorrected inherited identity
would keep speaking for the wrong shell. A shell row without both a display
name and a shortname cannot be attributed, so the boot refuses rather than
commit as a stranger.

The `prepare-commit-msg` hook adds the matching
`Co-Authored-By: <display_name> <shortname@subfloor.local>` trailer, once, in a
way that survives an amend. This is set per **boot**, so your `git log` and any
CI that keys on author identity see one identity per shell; rename a shell and
its later commits carry the new name.

## Browser conversations

> [!class2]
> **UI** Chats · **Modes** Chat and Diff · **Shells** any ordinary shell

The **Chats** tab hosts durable normal conversations. Select an available shell,
choose a supported harness and model, and create a chat without opening a
terminal. Each accepted message is stored before dispatch, queued in order, and
resumed against the exact harness-native session recorded for that conversation.

A shell has at most one open browser conversation. Browser and CLI ownership
are mutually exclusive: a CLI launch refuses while browser chat is open, and a
browser conversation refuses while a CLI session owns the shell. **Close** is
the explicit browser-to-CLI handoff.

A shell held by a CLI session that has since disconnected is not a dead end.
The engine holds a kernel lease for each `enter` session, so a departed client
is detected rather than read as busy forever, and the refusal names each
holding process and whether it is orphaned. The GUI shows that warning and,
once you confirm nothing is running there, releases the holders and retries the
create or send; the interactive boot prompt asks the same question instead of
booting a second session beside the first.

### Chat lifecycle

- **＋ Chat** creates a distinct durable conversation and closes only an idle,
  waiting, or failed prior chat for that shell.
- Messages submitted during an active turn never interrupt it. On Codex, and
  on Claude Code 2.1.352 or later while the turn is running a tool, they are
  delivered into the running turn itself (live steering): the message moves to
  where the turn read it and finishes with that turn. Other harnesses, older
  Claude builds, and any message the running turn cannot take, wait in order
  in the queue and start the next turn. Job results join a running turn the same way; GitHub PR
  notices wait for the turn to end without holding later messages back.
- **Stop** interrupts only the active turn and preserves queued follow-ups,
  including a message sent into the turn that the turn had not read yet. A
  message whose delivery cannot be proven either way is marked failed with a
  Retry, never resent on its own.
- **Close** cancels queued work, requests interruption when needed, waits for
  terminal proof, and then releases the shell.
- Closed conversations remain readable history. Send a message to reopen an
  eligible ordinary conversation after route and ownership checks. Sprint-scoped
  conversations cannot reopen. Stars pin chats without changing lifecycle.
- Browser refresh resumes from a bounded transcript snapshot plus the live event
  cursor; the harness transcript is evidence, never the message queue.

A turn can *look* finished while its child process is still working. When that
happens the state pill reads **working in background** and keeps animating, and
its tooltip names the pid. You can still type and send — the message simply
waits for that child to finish — and **Stop** stays available as the way to end
it. If the child keeps producing output past its terminal, the broker opens a
continuation run and the finished-looking turn goes back to running.

**Close** is hidden entirely on Sprint-managed chats; the Sprint owns their
lifecycle. Selecting a different chat closes the one you are leaving, so a
shell never ends up with two — except Sprint-scoped chats, which are never
auto-closed, and a chat mid-turn, which refuses and asks you to let the queue
drain first.

The broker owns dispatch and crash recovery. It leases an outbox item, creates
one run, starts or exactly resumes the harness session, stores normalized
events, and commits the terminal result before releasing the lease. Startup and
lease-expiry scans are bounded recovery, not scheduled work discovery.

### Chat and Diff

**Chat** renders user prompts, assistant output, durable activity, queue state,
and recovery controls. Large histories load in bounded pages and transcript
snapshots; omitted display history remains durable. Rendered code blocks carry
a copy-to-clipboard button.

Images and documents can be dropped onto the composer or pasted into it. The
browser posts the raw bytes and file name over the page's own origin. The API
accepts sniffed PNG/JPEG/GIF/WebP images, plus PDF, Word (`.docx`), Excel
(`.xlsx`), PowerPoint (`.pptx`), and UTF-8 text files (`.txt`, `.md`, `.csv`,
`.tsv`, `.json`, `.yaml`, `.yml`, `.log`) whose content matches their
extension. It stores each file content-addressed under
`shared/chat-uploads/<conversation>/` (documents keep a sanitized copy of
their name). Images appear as compact `image 1`, `image 2` chips in the
composer. Hover or focus a chip to reveal its X and remove it before sending.
Sending inserts `[image: <absolute path>]`; documents insert
`[file: <absolute path>]` into the message — so every harness reads it by
path, with no adapter difference. Uploads are capped at 8 MiB; only images
over the cap are downscaled in the browser. Upload directories of closed or
unknown conversations are swept on Close, on chat creation, and on each upload.

**Reading a transcript.** Enter sends, Shift+Enter makes a newline. Model
reasoning is collapsed behind a **Reasoning** disclosure and only one stays open
at a time, so a long chain never buries the reply. Assistant bubbles carry an
`N tok` label — the whole context total reported for that run, not the reply
alone. Long histories page: **Load earlier messages** walks backwards, a `↓`
button jumps to the latest, and when the window is trimmed the view says so
rather than pretending the history is gone — nothing durable is deleted. A
failed prompt gets a **Retry** that refills the composer with the original
text.

**File links.** File paths in a chat become links, whether the shell wrote a
labelled link, a bare absolute path, an `inline code` path or a local
`file:///` URL. Paths may contain `%20` and may sit next to punctuation, so
`(/repo/a.html),/repo/b.png` is two links. HTML pages, images, video and PDF
open in a new tab through the signed-in `/api/local-file/` route. They must be
inside the directory Subfloor runs from, and their scripts are blocked. Code
and Markdown open read-only in the source viewer. A `path:line[:column]`
citation selects and centres that line. This works for a `file:///` citation
and for one in inline code with spaces in its directories, such as
`/repo/my dir/app.py:2:3`. It applies to live replies, streamed updates,
reloaded chats and older messages. A link is fetched only when you click it.
A valid Markdown image embed, such as `![Shot](/repo/shot.png "Caption")`, is
different: it still loads as an image when the message renders, as before.

A relative path such as `shared/report.html` or `./out/chart.png` opens the
file in the chat's own worktree. The browser is not told that worktree. On
click, the server finds it from the conversation you own and serves the file
from it. A symlink there that leads out of the worktree, into another
checkout, the project folder or anywhere else, is refused. A page's own images
and styles load the same way. For a non-admin shell that worktree is
`.sc-worktrees/<shell>`, whose `shared/` is a different folder from the
project's `shared/` handoff folder at the repository root. The worktree's copy
is the one that opens. If it is missing and the project folder has a file with
that name, the tab shows "Not in this chat's worktree" with a separate link to
the project copy.

An absolute path is not limited to the chat's worktree. It opens exactly that
file if it is inside the directory Subfloor runs from, or shows a plain
not-found message.

Limits:

- These stay text: ordinary prose such as `and/or`, and paths inside fenced
  code, code snippets and existing links.
- Relative links to the GUI's own files keep their meaning: `signin.html`,
  `./index.html`, `vendor/…`, `api/…` and `_sc/…`.
- In prose or inline code, a relative path becomes a link only for a page,
  image, video or PDF.
- Outside a link, a path written with literal spaces must start with `/`, `./`
  or `shared/` and end in one of those types. In inline code it may instead be
  a citation whose spaces are only in its directories.
- A bare path with spaces is matched to the first such ending, so a labelled
  link with `%20` is the exact form.
- A `file://` URL that names another host stays text.

To hand a result to you, a shell writes it inside the project, checks the
exact file with `realpath` and `test -f`, and replies with a labelled Markdown
link such as `[Open report]`. The link's destination is that absolute path with
spaces written as `%20`: `/work/project/shared/Release%20review.html`.

**Diff** is a read-only projection of the same conversation's live worktree,
branch, or pull request. Switching to Diff does not stop the run or open a
second conversation. The view preserves review after local branch cleanup by
using the stored Git target and canonical merged-PR patch when available.

Diff opens on **Changes**, which has three sections: **Dirty** (staged,
unstaged, conflicted or untracked relative to `HEAD`), **Branch**
(merge-base of `origin/main` and `HEAD` through `HEAD`), and **Commits** (the
commits ahead of `origin/main`, with author and time). A summary line carries
the branch, dirty/ahead/behind counts and a refresh button. Filter the file
tree by path or by status, and step through a patch with
*Next change* / *Previous change*. The other toggle, **Shell files**, shows
that shell's own read-only boot document and granted `SKILL.md` files in the
worktree — useful for checking what the shell was actually told.

If the fetch failed, the view says so — *"this observation uses stale
`origin/main`"* — instead of quietly comparing against an old base; when the
remote base is unavailable altogether, only Dirty can be inspected. Binary files
and over-limit patches are named as such; bytes are never transported.

The browser receives normalized conversation and Git-review resources only. It
never receives harness credentials or mutates a harness transcript directly.

## Messages, jobs & headless launch

> [!class2]
> **UI** Shells · Scripts · **Shells** all flavors

Three generic tools cover work that should not live in one interactive context.

### Shell messages

`./sc mem message` provides durable shell-to-shell mail:

| Kind | Meaning |
|---|---|
| `shell` | ordinary coordination |
| `task` | a bounded instruction for another shell |
| `result` | completion evidence or a job outcome |

`check` reads unread messages without acknowledging them; `mark-read` clears
one only after it has been acted on. Sends carry a dedupe key, so a timed-out
request can be verified with `sent` before any retry.

### Wakes

A wake delivers a message into a shell's session instead of waiting for its
next boot. Shells are told only what to do with one (read it, act, accept
Sprint work explicitly); the mechanics live here for the operator.

- **Active-chat registry.** The engine tracks at most one active chat per
  shell; zero is legal. The registry is the sole current-chat authority and
  carries the verified pid/start-ticks identity only while a turn runs. Closing
  or rotating a chat unlinks its process. A 60-second reaper verifies process
  identity before interrupt/TERM/KILL escalation, and an inactivity ceiling
  closes silent hung turns so they become reapable.
- **Delivery intent and coalescing.** Every wake message creates durable
  delivery intent. Pending wakes coalesce per receiver, and one wake turn
  drains every undelivered message for that shell. The type resolves at
  delivery: `re-enter` resumes the existing chat at its next boundary; `new`
  opens a fresh chat when the shell has none or its chat is idle and is
  absorbed at the boundary of a live turn; `force-new` is never absorbed — it
  waits for the live turn to end and a quiet gate, then closes the old chat and
  opens a fresh one. Sprint assignments, review requests, and verdicts are
  `force-new`; Planner-bound results, decisions, and PR facts are `re-enter`.
- **PR facts.** Developer-owned PR subscriptions emit self-describing wakes to
  the owning Developer, inside or outside a Sprint — see
  [Pull-request wakes](#pull-request-wakes). Planner and Reviewer receive no
  PR-event wakes.
- **Job wakes.** Every `sc job` run that ends — a command, a subagent, a
  watch — writes its terminal result, a `result` message in the owner's inbox
  and a `re-enter` wake in one transaction. The wake resumes the owner's chat
  at its next boundary, or opens a chat when the shell has none. Several runs
  ending close together write one message each and may share one wake turn. A
  shell in a terminal session is never interrupted: the message waits in its
  inbox for the next boot. A wake states an outcome; it grants no review,
  merge or Sprint authority.
- **Coordinate mode.** Closing the Planner chat during an armed Sprint sets
  coordinate mode: idle Planner `re-enter` wakes open fresh ticket chats.
  Pause/resume from the GUI returns to supervise mode; automatic pauses
  preserve the dial.
- **Arming** validates every recorded role harness/model/effort selection
  before publishing work; defaults satisfy the gate.

Sprint conformance, pause/recovery and cleanup are covered in the
[Sprints workflow](#sprints). Participant command sequences remain in their
Sprint skills and `sc sprint --help`.

### Pull-request wakes

Nobody polls GitHub. The API server runs a watcher process that pulses every few
seconds and turns real PR state changes into durable wakes for the **shell
that opened the PR**. You start nothing, and neither does a shell.

A subscription reaches the watcher two ways:

- **Discovery** — the normal path. The engine attributes every PR to the shell
  named by the `Co-Authored-By: … <SHORTNAME@subfloor.local>` trailer on its
  head commit and subscribes that shell, whatever it has checked out since. A
  PR opened and merged between two passes is still caught.
- **`sc sprint register-pr`** — inside a lane, adding the work-unit link on top
  of the same subscription (and attaching to one discovery already made).

There is no manual subscribe verb. One subscription exists per PR, and a second
shell claiming it is refused. Four states wake the owner — **red**, **green**, **closed**,
**merged** — each carrying the repository, number, head SHA and an instruction.
A state that has not changed (same state, same head SHA) produces no repeat
wake.

The instruction depends on the Sprint lifecycle. Inside an armed or paused
Sprint it points at the Sprint's own gate; outside one, a green wake says
plainly that green is not authorization — merge only under an explicit FnB
directive that identifies the PR, by number or by assignment and stated
condition —
and a merged wake sends the Developer to the `git`
skill's after-merge cleanup. Watcher internals, health and recovery:
[`.super-coder/docs/sprint-pr-watcher.md`](../.super-coder/docs/sprint-pr-watcher.md).

### Session-surviving jobs

```bash
./sc job start --label suite --timeout 1800 -- pytest
./sc job list
./sc job status <id>
./sc job tail <id>
./sc job wait <id>
./sc job kill <id>
```

A job is a detached supervised one-shot. It outlives the shell session that
started it, captures bounded output, and group-kills on timeout. When it ends
it writes a `result` message to the starting shell and wakes that shell (see
[Wakes](#wakes)). Use it for suites, builds, and benchmarks that would
otherwise die with the harness process.

### Subagents

```bash
./sc job agent --harness <name> --model <selector> [--effort <level>] \
  (--brief-file <path> | --brief "<text>") \
  [--base <ref>] [--branch <name>] [--label <text>] [--timeout <seconds>]
./sc job list --kind agent
./sc job result <id>
./sc job continue <id> --brief-file <path>
./sc job kill <id>
./sc job clean <id> [--discard]
```

A subagent is one headless harness run that a shell launches for small,
bounded work: a check, a review by another model family, a research question,
one contained change. Big work that needs several shells, review and a merge
is a Sprint. A Claude shell can launch a Codex subagent and the reverse; Kimi
and OpenCode are offered too, and Vibe is refused because its adapter has no
headless mode.

- **Identity.** A subagent is not a shell. It acts as the shell that launched
  it, with that shell's token and git identity, and holds exactly that
  shell's authority, no more and no less. The engine adds no refusal for what
  it writes. The brief governs what it does, and the launching shell is
  accountable for it.
- **Model and effort.** The harness and model are required. Effort is
  optional; omitted, the harness's own default for that model applies.
- **Where it runs.** The engine creates a worktree for it,
  `.sc-worktrees/agent-<run_id>`, at the launching shell's current commit or
  at `--base`. `--branch` creates a new branch there; without it the worktree
  is detached. When the run ends with the worktree unchanged the engine
  removes it. Files that git ignores do not count as a change and are not
  kept. A changed worktree stays until its shell runs `sc job clean`.
- **Result.** The wake states the facts of the run and carries no part of the
  subagent's final message. `sc job result <id>` prints that message.
  `sc job continue <id>` resumes the same harness session in the same worktree
  as a new run.
- **Who may launch.** Every non-Admin flavor, from a browser chat or a
  terminal. Inside an armed or paused Sprint, Developers and the Planner may;
  a Reviewer of that Sprint may not. The operator has no launch control in
  the browser: shells launch, the operator sees and stops.

| Limit | Value |
|---|---|
| Live subagents for one shell | 3 |
| Live subagents on the install | 6 |
| Run time of one subagent run | 2 hours by default; `--timeout` up to 8 hours |
| Nesting | a subagent cannot launch or continue a subagent |
| Brief size | 64 KiB |
| Live watchers for one shell | 10 |

A launch that would pass a limit is refused before anything starts, and the
refusal names the runs that hold the slots.

### Watchers

```bash
./sc job start --until "<shell command>" [--every <seconds>] [--timeout <seconds>]
./sc job watch pr --pr <n> [--repository owner/name] [--every <seconds>] [--timeout <seconds>]
./sc job watch timer --after <seconds>
```

A watcher is a job that ends when a condition holds and wakes its shell once.
`--until` repeats a shell command until it exits 0 (every 30 seconds, for at
most an hour, unless set). `watch pr` ends when a PR's checks settle green or
red, or it is merged or closed (read every 60 seconds, for at most an hour,
unless set); any shell may watch any PR it can read, and the wake grants no
merge authority. `watch timer` ends after a delay of at most 24 hours. Nothing
recurs: each watcher has one outcome. A Developer's own PR still gets its
facts from the [PR watcher](#pull-request-wakes).

The **Runs** drawer in a chat and **Shells → Runs** show each subagent's
harness, model, effort, state, time elapsed and time left, with **Result**,
**Tail** and **Kill**; a continued subagent is one folded thread; watchers
show their form, condition and last attempt; the limits are stated at the head
of each list. The **Worktrees** tab labels a subagent's worktree with its run
and launching shell. Reference:
[`.super-coder/docs/runs.md`](../.super-coder/docs/runs.md).

### Generic headless launch

```bash
./sc models refresh
./sc models resolve <harness> <selector> --shell <shortname>
./sc run <shortname> --harness <harness> -m <selector> -p "<bounded task>"
```

`./sc run` renders the same shell identity and skills as an interactive boot,
executes one non-interactive harness turn, records its archive, and exits.
Model resolution is exact: unsupported aliases, headless adapters, or effort
levels fail before launch. On a sandbox install `refresh` and `resolve` run
inside the running container, so `./sc launch` comes first. The caller owns the
task contract and any follow-up message; the launcher does not invent workflow
or merge authority.

## Update a fork

> [!class2]
> **UI** Scripts (migrate · rebuild) · **Shells** admin

Ship an improvement to subfloor, pull it into each fork — **in place**, with
no loss of memory. The shell updates its own substrate: it pulls the new engine,
applies new migrations under its own feet, and the next boot stands on the new
floor with every row intact. (The shell-facing version of this is the
`self_update` skill — same procedure, framed as the handoff it is.)

```bash
./sc update                     # fetch + materialize the engine, reconcile, land the repin
```

The engine lands its own repin. After the update — and again on every
`./sc launch` and `./sc restart` — it compares the engine-managed tracked files
(`sc`, `.sc-state/engine.ref`, `.sc-state/engine.source`, the managed block of
`.gitignore`) with `origin/<default>`. On drift it commits only those files on
top of the remote branch (your checkout's branch, index and other edits are
untouched), force-pushes the `subfloor/repin` branch, opens or reuses its PR
and merges it — or enables auto-merge when the base requires checks — then
fast-forwards the main checkout. Shell worktrees pick the pin up on their next
clean boot. Merging is a standing operator grant scoped to this engine-authored
PR alone. It needs a GitHub `origin` and a signed-in `gh`; any failure is a
one-line warning and the next launch retries.

Without a GitHub `origin` or a signed-in `gh`, land the pin by hand:

```bash
git add .sc-state/engine.ref sc && git commit --no-verify -m "chore: update subfloor"
```

That manual update commit is a deliberate operator-owned commit on the
protected default branch. Launched shells still create a feature branch first;
the pre-commit refusal shows every caller the same `--no-verify` recovery, so
the branch rule is a reminder rail, not a gate.

`./sc update` first runs a `git pull --ff-only` for the tracked checkout itself
— advisory, never blocking: an unsafe or offline pull warns and the engine
update continues from the current tree, and update never merges, rebases or
resets. It then fetches the engine from the `super-coder` remote and
**materializes** it into the gitignored `.super-coder/` dir (the engine is a
dependency — code, schema, migrations, skills; your `.sc-state/`, DB, and
`instance.json` are preserved as instance-owned inputs), **pins** the new upstream SHA in
`.sc-state/engine.ref` (keeping the prior one as `engine.ref.prev`), backs up the
live DB, **applies pending migrations in place** (never a rebuild-from-snapshot —
your unsnapshotted in-session writes survive), syncs the skills catalogue
(id-stable, so grants stay valid), re-grants any new common skills, re-wires the
git hooks, re-installs the `subfloor` shell function for bash, fish and macOS zsh, and
re-snapshots the live state. Nothing under `.super-coder/` is
committed — the engine lands the bumped pin itself (above); you commit only
deliberately authored project changes. Generated snapshots and `_sc` renders
remain ignored. Then restart the session to boot onto the new floor.

- `./sc update --no-fetch` reconciles against the current working tree (offline /
  dev) — engine + `engine.ref` unchanged, and the checkout pull is skipped too.
  `--branch <name>` to track a non-`main`
  engine branch. `--ref <tag|sha>` pins the materialize to a specific upstream
  version instead of the branch head — hold a fork at a known-good engine and
  move deliberately.
- Missing remote? `git remote add -t main super-coder https://github.com/jedbjorn/subfloor.git`

> [!class4]
> **Local engine edits block the update — never silently overwritten.** The
> materialize is a wholesale overwrite, so the engine keeps a hash manifest
> (written at install and after every materialize) and `./sc update` refuses
> when an engine file was locally modified since — listing the files and the
> real options: revert the edit, **upstream it** (PR subfloor — the strong
> default), `--force` to knowingly discard it, or `./sc eject` to own the
> engine outright (see *Customize a fork vs diverge from it*, next).

### An update that aborts partway — re-run it

An update that fails **after** the materialize step leaves a consistent,
resumable state: `engine.ref` is not advanced, the new engine is fully on disk,
and whatever migrations ran are already recorded in the ledger. **Re-run `./sc
update`.** The second run is dispatched from the on-disk (new) engine, the
materialize is a byte-identical no-op, `migrate` reports nothing pending, and
the run continues from where the first one stopped and advances the pin.

Don't reach for `./sc rollback` here — that is the remedy for a *completed*
update that turned out bad, not for one that stopped halfway.

### Engine files missing though update reports success — re-lay the engine

Help entries and verbs name engine files (`.super-coder/docs/*.md`, scripts,
skills) that the engine materializes. A fork pinned at a ref that contains a
file can still be short of it on disk: the materialize's completeness check
and its hash manifest can both pass with a file absent, so nothing detects
the shortfall — a `sc help --all` pointer lands on nothing (worked example:
[#1609](https://github.com/jedbjorn/subfloor/issues/1609)). The remedy is the
everyday command: `./sc update` (with network fetch) re-materializes the
entire engine at the pin and rewrites the manifest, restoring what was
missing; the local-edits gate variant (`--force` after confirming no
deliberate edit) is covered too. The full procedure — symptom list,
verification that the pin carries the file, bounds, and the upstream report —
lives in the [engine integrity runbook](../.super-coder/docs/engine-integrity.md).

> [!class4]
> **This pointer survives the failure it describes.** The runbook itself
> ships inside the engine and can be the file that's missing; the fork-owned
> `docs/README.md` is tracked, so this entry is always on disk. The runbook is
> also viewable upstream at `jedbjorn/subfloor` under `.super-coder/docs/`.

> [!class4]
> **Why a fix that is already upstream can still bite a fork once.** The
> crossing is driven by the updater you *already have*: `update.py` is loaded
> into memory before the new engine is written over it, so for the rest of that
> run old updater code is reading new engine data. A defect fixed in the updater
> therefore takes effect from the **next** crossing — a fork pinned before the
> fix hits it exactly once, and the re-run is the crossing that clears it. This
> is the same constraint that makes a breaking engine change ship as a two-hop
> floor (a compatibility release first, the real change second). Worked example:
> [#1430](https://github.com/jedbjorn/subfloor/issues/1430), where a pre-fix
> updater validated the new engine's skill-tombstone registry with its own
> older, hyphen-rejecting name pattern and aborted catalogue sync on
> `api-design`.

### Roll back a bad update

```bash
./sc rollback                   # restore the DB + engine together, then reboot
./sc rollback --engine-only     # repair a new-engine / unchanged-state half floor
```

`./sc rollback` is a **sound pair-restore**: because engine code is read live and
a migration exists *because new code expects the new schema*, it restores both —
it backs up the current DB first (rollback is itself reversible), restores the DB
from the most recent pre-update backup, and re-materializes the engine at
`.sc-state/engine.ref.prev`. Whole-restore, not a per-step schema reversal; the
only data lost is anything written between the update and the rollback.
`--engine-only` is the narrower repair for the half floor where the new engine
is on disk but the control plane never moved: it re-materializes the engine at
`engine.ref.prev` and leaves the DB alone, and refuses unless it can prove the
DB still holds exactly the pre-update migration floor.

> [!class4]
> **The contract:** every schema change *after* a fork exists ships as a `migrations/NNNN_*.sql` file, never an edit to `schema.sql` — the migration ledger is what carries a delta across to an existing fork. Additive where you can make it.

### Retire the make aliases (one-time)

Before the `subfloor` command existed, install and every update wired a fork's
Makefile to the engine's alias file — a one-line Makefile when the fork had
none, otherwise an appended `-include .super-coder/aliases.mk` block. That alias
file is retired and no longer materialized, but an update never deletes files
the engine dropped upstream, so an updated fork keeps the include on disk until
you clear it:

```bash
./sc make-cleanup --dry-run     # print the plan, change nothing
./sc make-cleanup               # apply
```

It deletes the Makefile only when the file is byte-for-byte the installer's
one-liner; otherwise it removes just the appended block or the include line and
leaves the rest of your own Makefile intact, then deletes the materialized
`.super-coder/aliases.mk`. Nothing else is touched, and a second run reports
nothing to do. `./sc <cmd>` and `subfloor <cmd>` stay equivalent afterwards;
`./sc alias` re-installs or refreshes the `subfloor` function itself
(`--status` reports, `--remove` drops it).

### Host Admin and safe removal

Run `subfloor admin` from the host checkout for engine maintenance and guarded
recovery. Use the owning installation's commands; do not run another checkout's
maintenance with a launched shell's API credentials in the environment.

To remove Subfloor, first inspect `./sc remove --dry-run`. It changes nothing
and reports the removal plan. Then use `./sc remove` from the host when ready
for its confirmation and lifecycle checks. `--yes` skips only the typed
confirmation, not safety checks. Removal is distinct from `eject`, which keeps
the engine as source you own. Use `./sc remove --help` for exact syntax and
retain the recovery evidence reported by the operation.

### Sandbox resources

`./sc sandbox-memory` shows the sandbox hard memory ceiling. A size argument
sets an override; `default` restores the default policy. The default targets
**12 GiB while reserving 20% of the RAM Docker can see** — whichever is
smaller — and an override must be at least 512 MiB. Apply configuration
through the next supported launch/restart and inspect the resource summary.
The Docker sandbox uses a hard memory limit with swap bounded to the same
total; the host runtime does not provide this Docker memory control.

`./sc docker-cache-gc` removes unused **host-global Docker build cache** older
than seven days by default. This is shared cache, not just the current fork's.
Use `--help` to inspect age and all-unused options before choosing them; future
builds may need to download and rebuild layers. It is not an application-data
or volume cleanup command.

### Customize a fork vs diverge from it

> [!class2]
> **UI** — a policy, not a tab · **Shells** admin (owns the engine boundary)

The engine/fork boundary draws a clean decision rule for the question every
fork operator eventually asks: *"the engine doesn't do what I need — now what?"*

**Customize (the default — track upstream forever).** As long as what you need
fits the **fork-owned extension points**, you never touch engine files, and
`./sc update` keeps delivering fixes, migrations, and new skills indefinitely:

| Extension point | What it carries |
|---|---|
| **Local skills** | Planner-authored capability/process descriptions via `sc skill put` — DB-canonical, serialized in `content.sql`, explicitly granted, and preserved byte-for-byte across update/rebuild |
| **Flavor overlays** | `.sc-state/flavors/<flavor>.json` — fork identity text (`role`, `mandate`, `focus`, `abbr`); skill assignments use `sc skill grant/revoke` instead |
| **Skill retire list** | `.sc-state/local/skills_retired.json` (written by `./sc skill retire <name>`) — engine skills this fork has taken out of service, e.g. ones superseded by a fork-local skill. Retired skills leave every surface (boot doc, renders, grants) on ALL shells and stay retired across updates; `unretire` restores them, grants intact |
| **`instance.json`** | Per-fork config: ports, harness default, the `pg` / `vm` / `ts` opt-in blocks |
| **`.sc-state/`** | Tracked engine provenance plus ignored local renders; memory stays in private instance state |
| **Per-shell identity** | `current_state`, connections, decisions, seed — all DB rows, all yours |
| **Your project** | Everything outside `.super-coder/` — the engine never touches it |

**Upstream (when the extension points don't reach).** Need an actual engine
change? **PR it to subfloor first.** If one fork needs it, the next fork
probably does too — that's how the engine grows (dos-arch is exactly this
proving-ground loop). Your fork then picks the change up through a normal
`./sc update`, still on the lifeline.

**Diverge (`./sc eject` — the one-way door).** Only when the change is
genuinely yours and upstream would rightly not take it. Eject flips the model:
`.super-coder/` becomes **fork source** — un-gitignored, committed, edited like
any other code — and the upstream lifeline is cut for good:

```linear
Extension points fit :::class3 -> Upstream the change :::class1 -> Eject :::class4
```

```bash
./sc eject          # interactive warning + typed confirmation, then stages the flip
```

What it does: drops the `/.super-coder/` gitignore rule (engine runtime files —
DB, `instance.json`, `run/`, `logs/` — stay ignored), deletes the engine pin
(`engine.ref`), writes a `.sc-state/ejected` marker recording the SHA you
diverged at, removes the `super-coder` remote (`--keep-remote` to keep it for
reference), and stages everything. **Committing stays yours** — review the diff
first. After eject, `./sc update` and `./sc rollback` refuse (the marker);
launch, enter, snapshot, render, and the GUI work unchanged.

> [!class4]
> **What you give up, permanently:** upstream fixes, schema migrations, and new
> catalogue skills stop flowing — every engine change from here on is yours to
> author and maintain. Re-adopting upstream later is a manual re-fork, not a
> command. Exhaust the first two lanes before taking the third.

## CLI & dev kit

### Command route map

`subfloor` is the operator shell function installed for bash and fish. From a
checkout or its subdirectories, it forwards to that checkout's `./sc`.
`sc help --all` is the authoritative inventory; use each family's `--help`
for exact flags. This table is a route map, not a second full reference.

| Need | Command family | Workflow |
|---|---|---|
| Enter and inspect work | `enter`, `url`, `context`, `mem` | [The loop](#the-loop) |
| Coordinate assignments and PRs | `sprint`, `pr`, `job`, `run` | [Sprints](#sprints), [messages and jobs](#messages-jobs--headless-launch) |
| Select a route | `models`, `harness-status` | [Harnesses and models](#harnesses--models) |
| Start or maintain the installation | `launch`, `down`, `restart`, `admin`, `update`, `rollback`, `remove` | [Maintenance](#update-a-fork) |
| Control sandbox resources | `sandbox-memory`, `docker-cache-gc` | [Resources](#sandbox-resources) |
| Run project checks | `deps`, `test`, `lint`, `typecheck`, `visual-qa` | [Dev kit](#dev-kit) |
| Preview project source | `preview` | [Worktrees](#shells--worktrees) |
| Use configured infrastructure | `feature`, `browser`, `vm`, `remote`, `pg-init` · `pg-up` · `pg-down`, host broker families, `persist` | [Opt-in features](#opt-in-features) |
| Curate skills and search | `skill`, `search` | [Customize a fork](#customize-a-fork-vs-diverge-from-it), [Web search](#web-search) |
| Read spend and reach the GUI | `analytics`, `url`, `ports`, `token` | [Analytics](#token--session-analytics), [Review GUI](#review-gui) |
| Manage the operator command | `alias`, `make-cleanup` | [Retire the make aliases](#retire-the-make-aliases-one-time) |
| Keep Actions artifact storage bounded | `actions-artifacts cleanup`, `actions-artifacts setup-ci` | [Actions artifact cleanup](#actions-artifact-cleanup) |

General engine SQL, rebuild and private-state recovery belong to Admin — the
`sc help` chart groups them as **Engine (Admin)**, and the next subsection
describes them. Ordinary shells use granted API surfaces. `sc context --task <id>`
and `sc context --work-unit <id>` provide exact assignment projections; `sc pr`
provides PR registration/subscription rather than requiring a polling loop
([pull-request wakes](#pull-request-wakes)).

### Admin engine maintenance

These are the operator's repair and proving tools. The Scripts tab runs the
common ones from a button; reach for the CLI when you need flags or the GUI is
what's broken. The live-state commands act on the **shared live instance at the
main checkout**, so they refuse from a linked shell worktree rather than
silently operating on a substitute — run them from the repo root, or through
`subfloor admin`.

**Read state**

- `sc engine-ref` — print the 40-character upstream engine SHA this fork is
  pinned to. Read-only and safe from any worktree.
- `sc artifact-mode` — show where local artifacts live (snapshot, renders)
  and confirm there is no Git publication path. Mode *switching* is retired;
  this verb only inspects.

**Serialize and rebuild**

- `sc snapshot` — serialize the live instance content to
  `.sc-state/local/content.sql`. This is what makes memory survivable; run it
  after DB writes you care about.
- `sc rebuild` — drop the engine DB and rebuild it from `schema.sql` → every
  migration in order → that snapshot. **Anything never snapshotted is lost**,
  so the GUI prompts before running it. It backs up the outgoing DB first and
  refuses while live owners are running.
- `sc clean-db` — delete the rebuilt `.db` (plus its `-wal`/`-shm`), leaving the
  text serializations intact. The follow-up is always `sc rebuild`.
- `sc init` — seed a fresh fork's operator and nine-shell roster. Runs once,
  right after a rebuild on an empty fork, and refuses the moment any shell
  exists.

**Migrate**

- `sc migrate` — apply the migration files not yet stamped in the ledger, in
  filename order, after taking a pre-migration backup.
- `sc migration new <slug>` — the authoring side: allocate the next free
  migration number and write the standard skeleton. It applies nothing.

**Render and prove**

- `sc render` — write the ignored `_sc` flat mirror from the live DB;
  `sc render skills <shortname>` projects one shell's skills.
- `sc render-check` — rebuild a throwaway DB from *this checkout's* tracked
  `schema.sql` + migrations + `content.sql`, render from it, and byte-diff
  against the active mirror. Non-zero on drift; it never writes your tree. This
  is the hermetic-reconstruction proof, and it is what CI runs.
- `sc verify` — copy the engine source into a disposable tempdir and run the
  whole chain there (rebuild → init → render → a render-only boot). Live memory
  and artifacts are untouched; the run says so when it finishes.
- `sc seed-skills` — upsert `.super-coder/assets/skills/` into the live DB. In
  the engine source repo it also regenerates the seed migration; a tracking fork
  only upserts. It never retires a name that is merely absent from assets.

![Subfloor CLI picker showing the available demonstration shells](https://raw.githubusercontent.com/jedbjorn/subfloor/main/docs/images/cli-picker.png)

_Recorded with an earlier roster that included a since-removed map shell; a fresh install now seeds nine shells._

### Dev kit

> [!class2]
> **UI** Scripts · **Shells** dev (and any builder)

Every sandbox bakes a **seat toolchain** — `rg`, `sqlite3`, `curl`, Node 22 /
`npm`, and a Playwright + Chromium browser for E2E — but deliberately not a
fork's dependency, test, lint, or typecheck policy. A fork owns that policy in
its tracked `.subfloor/dev-kit.json`. The engine validates the declaration and
runs only the exact argv attached to each named hook; it does not discover
manifests, create `.venv`, install packages, or choose pytest/Ruff/mypy/vitest.

```bash
./sc deps          # exact fork-declared dependency hook
./sc test          # exact fork-declared test hook
./sc lint [paths]  # exact fork-declared lint hook plus literal caller args
./sc typecheck     # exact fork-declared typecheck hook
```

In GUI shells, direct `test`, `lint` and `typecheck` jobs wait up to five seconds
after launch. A `pending` message and exit 75 mean to check `sc job status <id>`
on wake. Fast results return the hook status and still wake you. For a long
chain, use `./sc job start -- sh -c './sc test && ./sc lint'` for one wake.

Boot reports `no fork dev kit declared` when the file is absent. An absent
declaration or missing named hook returns exit `78` with no fallback; invalid
policy exits `64`, an unavailable executable exits `126`, and a started child
keeps its shell-observable status. `SC_DEVKIT_ROOT`, `SC_DEVKIT_SEAT`, and
`SC_DEVKIT_HOOK` provide neutral context to the fork script. A hook's full
output is written to a log under the ignored `.sc-state/local/devkit-logs/`,
and the command prints a bounded envelope — the argv, cwd, exit status,
duration, output size, log path and hook state, plus an excerpt — instead of
the whole stream; `SC_DEVKIT_OUTPUT=full` restores the unbounded output, and
the envelope names that recovery line itself. In Docker, a
fork-owned dependency hook should treat an out-of-repo interpreter as a
host-managed shared tree: verify it, but never pip-install into it.

The full declaration schema — every key, the hook contract, provisioning, and
the sandbox extension points — is the [dev kit reference](dev-kit.md); the
variables named above and the rest are in [environment variables](environment.md).

A fork may also declare exact native Debian packages without maintaining an
extension Dockerfile:

```json
{"version":1,"sandbox":{"packages":{"apt":["libexample1","tool=1.2-3"]}}}
```

The list is bounded, canonical, and literal: no architecture qualifiers,
repository options, inferred names, fallback names, or relaxed pins. The engine
builds packages over an immutably identified baseline, proves the final image
with `dpkg-query` and no network, and writes one format-version-2 capability
receipt. Package-specific validation/build/proof failure leaves a healthy
sandbox untouched or selects the proven engine baseline. CLI and Flags then
show `native_packages=advisory` / `fork_readiness=degraded`; this advisory never
blocks core shell entry, roadmap completion, or runtime. Run `subfloor admin`
from the fork root to inspect evidence and prepare a reviewed tracked fix. The
FnB retains downstream update and live restart approval.

### Actions artifact cleanup

GitHub Actions artifacts are stored separately from Git history and consume the
repository owner's artifact allowance. Use seven days for routine CI reports:
set `retention-days: 7` on `actions/upload-artifact` steps. Changing upload
retention affects new uploads; it does not shorten old artifacts' expiry dates.

Inspect a repository before deleting its old artifacts:

```bash
./sc actions-artifacts cleanup                       # read-only dry run; caller's origin
./sc actions-artifacts cleanup --repo OWNER/REPO      # inspect another repository
./sc actions-artifacts cleanup --repo OWNER/REPO --apply
./sc actions-artifacts cleanup --older-than-days 14   # use a longer grace period
```

The default cutoff is seven days. Cleanup first reads the complete paginated
inventory, then selects artifacts older than the cutoff whose producing runs
are completed and have not been updated within that grace period. Runs without
usable identities are kept; API failures stop cleanup with a nonzero exit.
Before each deletion it rechecks the producing run to protect active or recent
reruns. JSON lines identify individual deletions and summarize counts and bytes.
Dry runs require Actions read access; deletion requires Actions write access.
Authentication uses the existing `gh` login or `SC_GH_TOKEN`/`GH_TOKEN`.

Enable the daily sweep explicitly from a fork's root, on a feature branch:

```bash
./sc actions-artifacts setup-ci                      # seven days
./sc actions-artifacts setup-ci --older-than-days 14  # match longer upload retention
```

Review and commit `.github/workflows/subfloor-artifact-cleanup.yml`, then merge
it into the default branch. It runs daily at 04:23 UTC and supports manual
dispatch, which defaults to a dry run; check **apply** to delete. GitHub can
delay scheduled runs. The job runs only on the default branch, has only
`actions: write` permission, and embeds the same standalone cleanup code without
checking out the repository or installing the engine. Install/update do not
seed or overwrite this fork-owned workflow; rerunning setup refuses an existing
file. Keep its retention setting aligned with longer-lived upload policies.

This sweep applies to all Actions artifacts in the selected repository,
including reports for open PRs after the grace period. It does not delete
workflow runs, logs, caches, release assets, GitHub Packages, or Git branches;
published Visual QA evidence on its independent branches remains available.
Deleting artifacts cannot erase storage charges already accrued. GitHub may
take 6–12 hours to update usage, and other private repositories or Packages can
still exhaust the owner's shared allowance. See [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions).

`./sc visual-qa` is the fifth check, and the only one the engine implements
itself: it drives headless Chromium over your configured routes at your
configured viewports and writes full-page PNGs into a gallery with an HTML
index. `visual-qa init` scaffolds `.sc-state/visual-qa.json` (detecting your
`package.json` scripts where it can, and refusing to overwrite an existing
config); `visual-qa run` captures an app you already have running;
`visual-qa ci` boots the configured app itself, captures, and can post or
update one marked comment on the PR. Unconfigured, `ci` is a **neutral pass**,
not a failure.

> [!class2]
> **The CI lane was retired; the command was not.** Subfloor used to seed a managed Visual QA workflow into every fork. It no longer does — the fork workflow template is a no-op shim kept only so `./sc update` can recognize and remove copies it seeded, and the example config template is an empty `{}`. A fork that wants visual QA in CI authors its own workflow calling `./sc visual-qa ci`.

Configured Visual QA can publish inline screenshot tables on PRs. Explicit
`./sc visual-qa setup-ci` scaffolds fork-owned capture and trusted-publisher
workflows; it refuses overwrites and competing capture lanes. An optional
`capture_command` lets ordinary Playwright scenarios capture named UI states
and theme/viewport variants. CI runs the scenarios, generates the gallery,
stores images on evidence-only branches, and updates one commit-pinned PR
report. See [Visual QA evidence](../.super-coder/docs/visual-qa.md) for setup,
the manifest contract, permissions and retention. Install/update does not
automatically enable the pipeline.

One boundary trips people up: **you work inside the sandbox container**, and the
app the FnB watches in their browser is a *separate*, host-supervised instance. To
see your own changes, start a dev server **inside** the container on
`0.0.0.0:$SC_DEV_PORT` — the launcher publishes it to `http://127.0.0.1:$SC_DEV_PORT`
on the host — and use `datasette <db.sqlite>` the same way to browse a SQLite DB in
a web GUI. Never restart the host stack from inside the sandbox; run your own
instance instead. (The Developer and Reviewer boot documents' `DEV TOOLS`
sections carry the active-seat detail; Planner can load `dev_kit` on demand. For
the FnB-facing review of a shell's UI changes, use
`./sc preview` — see *Shells & worktrees*.)

## Opt-in features

> [!class2]
> **UI** Scripts (VM wizard · Browser · Web Search key · Services panel) · **Shells** see fork-local guidance when configured

Beyond the core loop, the engine ships **optional infrastructure**: a sidecar
or host broker controlled by a config block in the gitignored
`.super-coder/instance.json`. `./sc feature` is the front door to those blocks.
Fork-specific operating procedure is deliberately not a global grant; Planner
uses `fork_skill_design` to describe the fork's real capability as a
DB-canonical local skill.

```bash
./sc feature                 # list infrastructure + its config state
./sc feature enable pg       # wire an automatic block or print the link boundary
./sc feature disable pg      # remove that instance block
```

| Feature | Config block | What it gives the fork |
|---|---|---|
| **`pg`** | `pg` (auto-created) | A `postgres:17` sidecar on `sc-net`, with `DATABASE_URL` forwarded for the fork's **app**; the engine memory DB remains SQLite. |
| **`windows`** | `vm` (operator-linked) | The VM broker: host-owned lifecycle for one linked VM, plus broker-served SSH to named `remotes`. |
| **`tailnet`** | `ts` (operator-linked) | The tailnet broker for declared build/deploy hosts, with a read-only diagnostics tier, without sharing its credential with the sandbox. |
| **`pm2`** | `pm2` (operator-linked) | The PM2 broker for a fail-closed set of host application processes. |
| **`browser`** | `browser` (operator-linked) | Bare-metal driving of a dedicated Chromium profile through the Playwright extension, plus the `drive_browser` grant for dev, reviewer, planner and admin. |

`enable pg` is complete in one step — the sidecar needs no host input, so the
block is auto-created and the next `./sc launch` starts it (data persists in a
named volume; `./sc pg-down` stops it, volume retained). `windows`, `tailnet`,
`pm2`, and `browser` are **link-only**: their blocks carry host-specific,
operator-verified config (a ready VM, a tailnet scope, a linked Chromium
profile), so `enable` prints exactly how to link.
The sections below describe the supplied mechanisms. A fork-specific test,
deployment, VM, database, or host procedure belongs in a differently named
local skill so engine updates preserve its body and grants.

Everything here can still be done by hand through `instance.json`; `./sc
feature` makes the supported block boundary visible and repeatable.

### Focused infrastructure runbooks

For a linked VM, use the typed `./sc vm` client; for a named remote,
`./sc remote`. Keys stay behind the host broker in both postures. Supported
adapters receive a managed `windows-mcp` definition; `./sc vm mcp up` starts
and verifies that GUI connection to dos-win-mcp, the GUI server provisioning
installs in the guest (four tools: `observe`, `act`, `wait`,
`execute_script`; guest port 8765). A Windows guest is adopted in two commands —
one bootstrap line in the guest console, then `./sc vm adopt` on the host, which
installs the key, provisions the guest, writes the block and takes the baseline
snapshot; `./sc vm init` remains for hand-linking a guest prepared some other
way. `./sc remote add` and `./sc ts init` link the other two seats, and the
opt-in skills `remote_seats`,
`windows_testing`, and `tailscale_diagnostics` carry the shell-side procedure.
The runbooks below own setup and lifecycle details; Planner supplies the
fork's actual scope through `fork_skill_design`.

| Capability | Applicability and reference |
|---|---|
| VM and named remotes | Operator supplies a booted, licensed Windows guest and the remotes' keys; `./sc vm adopt` provisions the guest and takes the baseline snapshot; [remote seats runbook](../.super-coder/docs/remote-seats.md) |
| Tailnet | Host identity and configured routes remain broker-owned; read-only hosts get the diagnostic verb table; [tailnet runbook](../.super-coder/docs/tailscale-broker.md) |
| PM2 | Operate only configured host application processes; [PM2 runbook](../.super-coder/docs/pm2-broker.md) |
| App database | Read-only diagnostics through a host broker, not access to engine memory; [DB broker runbook](../.super-coder/docs/db-broker.md) |

The app-DB broker is linked with its own one-time `./sc db-init` rather than
through `./sc feature`. Every host broker is started by `./sc launch` once its
block exists and stopped by `./sc down`; `./sc persist` installs and enables the
systemd user unit for each applicable broker, so they survive a reboot, and
skips the rest with a reason. The Scripts tab's **Services** panel shows the
same set — each broker and the Postgres sidecar with its state, a running
toggle, and a "survive reboot" toggle; a service with no configuration shows
its setup steps instead of running anything. From a sandbox GUI the panel is
status-only and prints the host command to run.

Planner records each fork's actual tools, scope and operating procedure as a
local skill. Infrastructure configuration does not grant arbitrary host access.
Operate an existing supervised stack through its declared supervisor.

### Browser driving

Shells can drive a real browser instead of only reading pages. This is
**bare-metal only** — the API server must run on the host, so setup, open and
arm refuse under the Docker runtime — and it is supported for Claude, Codex and
OpenCode; Kimi and Vibe are not.

The operator owns everything that involves an account: create a Chromium
profile named **Subfloor**, install the Playwright extension in it, and sign in
only to what you intend to make available. Then link it:

```bash
./sc feature enable browser   # grants drive_browser to dev, reviewer, planner, admin
./sc browser setup --json     # discover and link the Subfloor profile, start the service
./sc browser doctor           # what is linked, installed and reachable
```

`setup`, `status`, `open`, `up`, `down`, `doctor`, `arm` and `disarm` are the
verbs; the Scripts tab's **Browser** card runs the same operations.
`enable browser` is safe to re-run: the `drive_browser` grants for dev,
reviewer, planner and admin are added idempotently, so nothing is duplicated or
disturbed, and `disable browser` removes exactly those flavor grants again.

`doctor` is the one to run when something is off. It is not purely diagnostic —
it checks the required packages and **installs or repairs them**, restarting the
service if it had to. It then reports the overall `state` (`absent` ·
`declared` · `disarmed` · `ready` · `failed`), whether the feature is armed,
whether the server and proxy processes are up, whether the linked profile
resolves and carries the Playwright extension (with the remedy line when it does
not), and whether a shell connection is actually live — plus a single
`setup_ready` and an overall `ok` that is true only when all of that holds.
`--json` returns the same fields. A shell
given a directive can `./sc browser open` and work through the managed MCP
connection, which you approve in the extension once per shell. Closing a window
does not suspend access — **disarm** does. The engine never creates profiles,
signs in, approves connections, or stores an extension credential. Full setup,
package and diagnostic detail:
[`.super-coder/docs/browser-driving.md`](../.super-coder/docs/browser-driving.md).

### Web search

The optional Tavily integration keeps its key on the host and gives shells the
API-backed `sc search` surface. The host makes the outbound call, so a
sandboxed shell needs no egress of its own — and never sees the key.

Configure it in the Scripts tab's **Web Search** card. The key field is
write-only: once stored, the card shows only the provider, the last four
characters and when it was set, because the key itself never crosses back over
the API. **Test before you save** — the card probes Tavily with the candidate
key and reports a failure as a red result rather than an error, so you find out
before shells depend on it. Saving again rotates in place, atomically; the next
search reads the new key, nothing is cached, and revoking the old key at Tavily
remains yours to do. The key is stored `0600` in private host instance state,
never in `instance.json`, the engine DB, a snapshot or a render. Clearing the
card removes the file, and `sc search` then refuses with a message naming
Scripts → Web Search.

Shells query with `sc search "<query>" [--max N] [--depth basic|advanced]
[--json]` — up to 20 results, and results carry a synthesized answer plus
title, URL and snippet per hit. Failures are named rather than generic (key
rejected, rate limited, plan usage limit, unreachable), with the key redacted
from every message. No key belongs in a prompt, public screenshot or repository
file.

## Review GUI

> [!class2]
> **UI** this IS the GUI — Chats · Sprints · Shells · Roadmap · Documents · Flags · Worktrees · Dependencies · Analytics · Scripts · **Shells** reviewer (every shell reads it)

A zero-dependency localhost GUI to review the substrate and hold normal browser
conversations. One stdlib Python server serves the JSON API, static UI, and
conversation event stream; no venv, no npm, no build step. Its ten tabs are
the windows the workflow above refers to:

| Tab | What it shows |
|---|---|
| **Chats** | Durable normal conversations by shell: queued turns, streamed state, history, stars, Stop/Close recovery, and read-only Diff review. See [Browser conversations](#browser-conversations). |
| **Shells** | Each shell's role, mandate, editable `current_state`, identity, decisions, and skill grants. The default landing tab. |
| **Sprints** | Preparation and orchestration views for coordinated Developer/Reviewer lanes, status, evidence and cleanup. |
| **Roadmap** | Features in a planning funnel (Brainstorm → … → Shipped), each with its spec tasks, linked docs, and flag blockers. Two views — a **Board** for editing a feature inline, and a **Flow** that groups features by work-stream and wires their blocker dependencies (see below). |
| **Documents** | Specs and docs, marked by kind and grouped in collapsible work-stream sections. Search by document number, title, feature or work-stream; open in md-converter to read. Unfrozen documents can be edited here. |
| **Flags** | The blocker / follow-up tracker, grouped by feature, filterable Open/Resolved/All. |
| **Worktrees** | Live git-hygiene report — dirty worktrees, prunable merged branches, clean trees. |
| **Dependencies** | The dependencies declared in the project's tracked `package.json`, `requirements.txt`, `pyproject.toml`, `go.mod` and `Cargo.toml` files, nested ones included, read fresh each time the tab opens. Nothing is indexed or scheduled; manifests it cannot parse are listed by path. The API server must be able to see the project: with a separate `work_repo` and the server in the Docker sandbox, the repository has to be inside the sandbox's mounts, or the tab says it is unavailable and names the configured path. It never falls back to another repository. |
| **Analytics** | Two sub-views: **Token Analytics** — per-class spend cards, a local-day graph, and the session history swept from each harness's on-disk usage data — and **Provider Quota**, one card per provider showing how much of each window is left (see [Token & session analytics](#token--session-analytics)). |
| **Scripts** | Run the maintenance chores (snapshot, render, seed-skills, migrate, rebuild) from a button, configure the VM, Browser and Web Search integrations, and start/stop host services from the Services panel. |

The header's **save locally ⤓** button refreshes the private canonical snapshot
and ignored local flat renders. Generated artifacts are never committed or published.

![Review GUI, Roadmap tab — Board view: a feature expanded into its inline editor with title, status, summary, and spec-task checklist](https://raw.githubusercontent.com/jedbjorn/subfloor/main/docs/images/roadmap-tab.png)

![Review GUI, Worktrees tab — live git-hygiene report for the clean demonstration checkout and its two shell worktrees](https://raw.githubusercontent.com/jedbjorn/subfloor/main/docs/images/worktrees-tab.png)

![Review GUI, Chats tab — the real Planner conversation summarizing a prepared demonstration Sprint](https://raw.githubusercontent.com/jedbjorn/subfloor/main/docs/images/chats-tab.png)

![Review GUI, Sprints tab — two independent demonstration lanes waiting in a prepared, unarmed Sprint](https://raw.githubusercontent.com/jedbjorn/subfloor/main/docs/images/sprints-tab.png)

### Roadmap views — Board & Flow

The Roadmap tab renders the same feature rows two ways, toggled top-centre:

- **Board** — the planning funnel. Features sit in status columns (Brainstorm →
  In Progress → Next → Near Term → Long Term → Shipped, plus a Retired filter),
  and clicking one expands its inline editor — title, status, summary, and the
  spec-task checklist (the screenshot above).
- **Flow** — a left-to-right read of *what's committed and in what order*.
  Features are grouped into **work-streams** (a `projects` row doubles as a
  work-stream; `roadmap.project_id` is the link, NULL = Ungrouped), and the
  **blocker edges** between them (`feature_blockers`) draw as wires — a
  prerequisite must land before what it blocks. The graph is kept acyclic, so it
  reads cleanly stage by stage.

![Review GUI, Roadmap tab — Flow view: demonstration features grouped by work-stream across three planning stages](https://raw.githubusercontent.com/jedbjorn/subfloor/main/docs/images/roadmap-flow.png)

> [!class2]
> **Drive it from the shell, too.** `./sc mem roadmap project <feature_id> <work-stream>`
> assigns a feature's work-stream and `./sc mem roadmap depends <feature_id> --on <id>`
> sets its blocker edges (cycles refused) — the Flow view is the same data the
> CLI writes.

The server runs **inside the sandbox container** as its foreground process, so
`./sc launch` brings it up (printing its URL) and `./sc down` stops it. Under
the host runtime (`./sc runtime host`) the same two verbs start and stop it as
a transient systemd user service instead, with its log at `.super-coder/run/server.log`
(`./sc logs` tails it). `./sc enter` starts a CLI-owned shell session, while the Chats tab starts a
separate browser-owned conversation through the same harness adapters. The two
surfaces never own one shell concurrently. The port publishes to `127.0.0.1`
only.

```bash
./sc health    # curl /api/health
./sc serve     # run the server in the foreground on the host (no docker)
./sc ports     # show this fork's derived port
```

> [!class2]
> **Ports are derived per repo**, never fixed — a fork runs *inside* a host repo that may have its own dev server, and several forks can run at once. Each fork hashes its path to a stable port in the `88xx` band (clear of superCC 8000 / dos-arch 8001 and common host ports), persisted to a gitignored `.super-coder/instance.json` you can hand-edit. Two forks won't collide.

What you can do in the GUI: read everything; **create shells** (pick a flavor —
the factory grants its skill set and opens its first session); rename a
shell's `display_name` (✎ next to the name); edit a shell's
operational fields (`current_state`, `connections`, `workspace`) and skill
grants; edit the roadmap (linear status buckets, with toggle-filters) and
**non-frozen** documents; create and resolve flags. **seed and L&S are
read-only** — the laws say the shell curates them, so the API ships no endpoint
to write them at all. A **save locally ⤓** button re-serializes + renders after
edits into `.sc-state/local/`. There is no Git publication path for generated
instance state.

The **Scripts** tab lists the maintenance scripts (snapshot, render, seed-skills,
migrate, rebuild) — each with a description and a **run** button, so the common
chores work from the GUI without dropping to a terminal (rebuild prompts first,
since it discards un-snapshotted DB edits). Beside them sit the configuration
cards — Windows Test VM, Browser, Web Search — and the **Services** panel
described under [Opt-in features](#opt-in-features).

The GUI asks you to sign in with a password and an authenticator code. Create
the GUI user once on the host with `./sc auth user add <username>`, then
finish in the browser; `./sc auth user reset <username>` is the recovery path
for a lost password or authenticator. `./sc token` is retired: no token a CLI
prints is a browser session. See
[GUI sign-in](../.super-coder/docs/auth.md) and the
[browser trust boundary](../.super-coder/docs/interface-trust-boundary.md).

The live engine DB, canonical snapshot and backups live in the private XDG
instance-state root. See the [engine reference](../.super-coder/README.md) for
current state boundaries and Admin recovery ownership.

> [!class2]
> **Spec:** the founding design lives in the roadmap (`super-coder` feature row) and renders to `specs_sc/`.

### Shells tab

The landing tab has five sub-views. **Harness** and **Skills** are scoped to the
selected shell; the other three are fork-wide, and the shell selector greys out on
them.

- **Harness** — opens on **Harnesses**, one collapsible card per shipped
  harness, then the selected shell's own sections. The cards are
  install-wide: they read the same whichever shell is selected. Collapsed, a
  card shows the harness, its provider and one summary line (its
  background-conversion tier and, where it compacts, auto compaction on or
  off with its trigger, the idle wait, and this week's compaction count).
  Click the header to expand its sections (the browser remembers which
  cards are open): **Background conversion** (the GUI conversion status,
  with Claude's **Re-verify**), then, on the Claude, Codex, Kimi and
  OpenCode cards, browser-chat **Compaction settings** and **Compaction
  data**. Vibe's card has no compaction.
  - *Auto compaction* — a switch and a trigger in tokens; tooltip:
    "Compacts a chat when its context reaches the trigger size, checked after
    each turn."
  - *Idle compaction* — a wait dropdown (Off, or 5 to 55 minutes, kept under
    the harness's cache life) and an idle size; tooltip: "Compacts a large
    chat that has gone quiet, before the provider's cache expires, so your
    next message is cheap."
  - Each value shows its source (*saved*, *environment* or *default*); a
    change saves at once, says *Saved* or the refusal beside the field, and
    applies on each chat's next turn. The trigger and idle size must be at
    least 90,000: the engine never compacts a chat on its own below that,
    and a value under it from the environment or an older row is shown as
    raised to the floor. The card also states the cache life (a fixed engine
    value) and what applies to that harness: the trigger passed to the
    harness, compaction after a turn, idle compaction.
  - *Data*, over 7 or 30 days, from this install's own chats: chats and
    model requests, median context and the share of requests at or above the
    trigger, warm share (cache reads of input), cold rate by idle gap, cold
    returns at or above the idle size, compactions by cause (harness,
    threshold, idle, operator), idle compactions followed by a message within
    24 hours, and what the engine's own compaction requests cost. A figure a
    harness does not report reads *not reported*. The Claude, Codex and Kimi
    cards link to their Provider Quota card.

  Defaults: Claude auto compaction on at 250,000, idle after 50 minutes;
  Codex and Kimi on at 250,000, idle after 25; OpenCode both off; idle size
  125,000 everywhere. `SC_CHAT_COMPACT_WINDOW_CLAUDE` / `_CODEX` are only a
  fallback until a Claude or Codex value is saved ([environment](environment.md#operator-knobs)).
  Rules and records:
  [conversation runtime](../.super-coder/docs/conversation-runtime.md#per-harness-compaction-settings-threshold-and-idle-compaction).
- **Skills** — read a granted skill's content with an inline grant toggle beside
  each entry. The viewer shows rendered Markdown with a **raw** toggle, plus a
  character count and token estimate. It says whether you are editing a shared
  flavor pack or one bespoke shell's pack.
- **Skill Assignments** — the fork-wide grant matrix: a switch per standard
  flavor (every shell of that flavor inherits the pack), and a separate group
  for bespoke shells, which stay individually assignable.
- **Default Models** — the fork-wide `flavor_defaults` launch matrix: one card
  per flavor, one row per harness, with a star for the default harness, an exact
  model override and a Thinking level. *Harness default* clears an override.
  **↻ Refresh & verify** re-reads the local catalogues and then reports, per
  harness, the observed version and whether support is `tested` or
  `best-effort`, followed by a summary of how many harnesses are ready and how
  many configured defaults are actually runnable — each non-runnable default
  named with its reason. If it finds any of that, it says *review verification
  warnings* rather than claiming success.
- **Runs** — the runs of every shell, as a chat's **Runs** drawer shows
  them for one (see [Subagents](#subagents)).

### Links and keys

Every view is addressable, so you can bookmark or paste a link to exactly what
you mean: `#sprints/<id>`, `#roadmap-feature-<id>`, `#roadmap-flow`,
`#analytics-quota`, `#shells-skill-assignments`, `#shells-default-models`, and
`#interface/<shell>/<conversation>` — with `/diff` appended for Diff mode.
Bare `#docs`, `#flags`, `#worktrees`, `#dependencies` and `#scripts` work too; anything
unrecognised lands on Shells. Esc closes the topmost modal, and the Analytics
chart moves point to point with ← and →.

### Token & session analytics

> [!class2]
> **Every token, every harness** — swept from what the CLIs already write to disk; no wrapper, no proxy, nothing in the model path

subfloor never calls a model itself — it launches harness CLIs — so token
telemetry is **pull-based**: each harness already writes usage data to disk
(claude transcripts — subagents included, codex rollouts, kimi wire logs, the
opencode DB, vibe session metas), and a per-harness parser normalizes what it
finds into one table, `session_token_usage` — one row per harness session ×
model, in four token classes (fresh input / output / cache read / cache write)
plus an informational reasoning split. `NULL` means *this harness doesn't
expose the class*; `0` means *measured zero* — parsers never invent zeros.

The sweep is incremental and idempotent — re-sweeping never double-counts —
and runs from four triggers:

- **every boot** — `./sc enter` sweeps before opening the session, so the view
  is current and the previous session's end time gets backfilled;
- **claude SessionEnd hook** — real-time capture the moment a session ends;
- **Analytics tab load** — the GUI sweeps on open;
- **manual** — `./sc analytics sweep [--harness <name>] [--quiet] [--full]`
  (`--full` re-parses everything instead of continuing incrementally).

Sessions attribute to shells by cwd (a worktree maps to the shell whose
shortname names it) and archive time-window; anything ambiguous stays visibly
**unattributed** rather than guessed. The Analytics tab reads it all back:
per-class stat cards with harness/model filters, a local-day spend graph,
usage panels (favorite model by flavor, peak day, features and specs shipped,
docs outstanding), and a session history grouped by local day with per-session
token rollups.

The same reads are served as JSON at `/api/analytics/*` (session window +
cursor, token totals and series, filters) for anything outside the GUI.

**Conversation title retention.** Session titles in analytics are conversation
content. They expire at the rolling 30-day UTC boundary measured from session
creation, even for an active session with recent activity or file modification
times. Claude and Codex additionally validate the originating prompt's creation
timestamp. Kimi, Vibe and OpenCode expose native titles without an independent
title creation time, so their session creation time is the conservative bound.
Missing, invalid or future creation times suppress titles. Long-running sessions
can lose a recently changed title early because the session creation bound is
deliberately conservative. Native titles copied into newly created sessions
without their original timestamps cannot be dated independently.

The collector clears expired titles in `session_token_usage` while keeping the
usage rows, token totals, attribution and lifecycle metadata. On upgrade,
unverified legacy Claude and Codex titles are cleared and recent source sessions
are revalidated on the next sweep. Older usage watermarks remain valid for this
title-only parser change. Claude's persisted parse cache retains offsets and token
aggregates without prompt text. A cached replay can recover a still-fresh title
from the ledger. A malformed legacy parse cache is discarded so expiry can
commit and a subsequent sweep can rebuild the disposable cache from its source.
Manager applies the same checks to source reads and expires its
own cache on startup, refresh and at title deadlines, including projects that
are stopped, missing or fail collection.

Engine startup and every sweep perform database-only expiry independently of
native history availability. If analytics maintenance fails at API startup,
startup reports a content-free warning after the schema guard has succeeded.
The next sweep or scheduled cleanup retries expiry. The scheduled
history-retention worker should also
call `analytics.expire_history(database, repo_root=checkout)` from
`.super-coder/scripts/analytics.py` for every instance's resolved database,
including stopped instances. This idempotent function returns the count of
titles cleared and performs no native history walk. Schedule it at the
retention deadline independently of sweeps. Session reads also enforce the
cutoff without running a sweep or writing to the database.

Manager reads source databases read-only. Source cleanup for stopped instances
therefore belongs to the engine retention worker. SQLite content removal uses
secure deletion for affected records and requests a non-waiting WAL truncation
whenever the WAL remains nonempty after cleanup. This retries after a busy
reader releases its snapshot, including on a later pass that clears zero
titles or after a restart. Cleanup uses SQLite's connected main database path
to locate the WAL, including when a database is opened through a filesystem
alias. An absent or empty WAL costs a database metadata query and a file
metadata check.
Previously freed pages and historical backups require the corresponding
database and backup maintenance. Native history cleanup should capture spend
before removing a session and retain usage records or cumulative totals in any
surviving session source to allow subsequent sweeps to account for its spend.

**Provider Quota** is the tab's other sub-view, and answers the opposite
question: not what was spent, but how much is left. One card per provider
(Claude, Codex, Kimi) shows that provider's most recent reading per window —
session, 5-hour, weekly — with the age of the reading, a countdown to reset,
and a link to the provider's own usage page. Colour comes from the used
percentage alone, never from a provider's own severity vocabulary. A percentage
that could not be derived renders `n/a` with no bar rather than a reassuring
0%, and a failed probe leaves the last-known figures standing with their age
instead of claiming anything about your account.

The **Settings** drawer (header button) shows the same readings in short
under **Tokens**: one weekly row per provider (`weekly n/a` when none was
read), followed by a **5-hour** row wherever the provider reported a 5-hour
window, each with its reset countdown and percent used. A provider that
reports no 5-hour window shows the weekly row only; nothing is estimated.
