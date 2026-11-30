# Subfloor on macOS from the terminal

## Choose a runtime

- **Native CLI.** Use `./sc install --runtime host` to run directly on Apple
  Silicon. Docker is optional. The steps below cover this runtime.
- **Docker sandbox (default).** Before running `./sc install`, install the
  Docker CLI on the Mac and start a local Lima instance running Docker.
  Configure the provider's firewall and DNS, select its named Docker context,
  and enroll it from a checkout containing the engine with
  `./sc darwin-provider enroll <LIMA_HOME> <instance>`. The operator supplies
  this setup. The installer checks it before publishing the installation.
  Docker Desktop alone does not satisfy the current provider requirements.
  See the [Mac provider settings](../.super-coder/docs/engine-ops.md).

## Install and launch

Sign in to the Mac desktop as the account that will run Subfloor. Its launchd
login session supervises the local services. Harnesses run with the launch
account's access to the checkout and the rest of the Mac.

Use Git, curl and Python 3.14 with SQLite. If you use Homebrew, you can select
its Python explicitly from zsh.

```zsh
export SC_PYTHON="$(brew --prefix python@3.14)/bin/python3.14"
"$SC_PYTHON" -c 'import sqlite3, sys; print(sys.version.split()[0], sqlite3.sqlite_version)'
```

From your Git repository, use a [release bootstrap](https://github.com/jedbjorn/subfloor/releases)
that contains native macOS support, or fetch the development branch as below.
The installer asks for an operator username and creates the starting team.

```zsh
git remote add -t main super-coder https://github.com/jedbjorn/subfloor.git
git fetch super-coder
git checkout super-coder/main -- .super-coder sc
./sc install --runtime host
git add -A && git commit --no-verify -m "chore: install subfloor"
```

The bootstrap commit is an operator action on the default branch. Commit before
booting shell worktrees. If the harness CLIs are installed already, you can pass
`--skip-harness-install` to the installer.

Open a new zsh terminal in the repository, or source the installed function to
use it immediately. The `./sc` entry point also works from the checkout.

```zsh
source "${ZDOTDIR:-$HOME}/.zshrc"
subfloor runtime
subfloor doctor
subfloor launch
subfloor health
```

If launch reports that the login domain is unavailable, sign in to the desktop
as the launch account and retry. If it reports an occupied port, identify the
listener before retrying. `subfloor logs` reads the local service log. Use the
harness's own sign-in status to check credentials in the current session.

## Sign in and work in a shell

Sign in using the harness CLI in the account session that will run Subfloor.
Use `codex login` or `claude auth login`, then check `codex login status` or
`claude auth status` in that same session. This also matters for remote
terminals. If Claude reports that it is signed out, complete its supported
sign-in there before retrying the turn.

```zsh
subfloor enter DEV1
```

Enter your Subfloor username if prompted. The shell boots into its linked
worktree. Create a feature branch before editing. Run `sc test` if the
repository declares a test hook. Start, inspect and read completion for a
detached job from the shell.

```sh
sc job start --label terminal-check -- /bin/sh -c 'printf "job-ok\n"'
# Replace 4 with the run ID printed by sc job start.
sc job status 4
sc job tail 4
sc mem message check
```

You can exit the harness while the job runs. Re-enter with `subfloor enter DEV1`
and use the same run ID to read its status, log and inbox result. For jobs
started with `sc job start` in an interactive shell, completion goes to the
shell inbox. Jobs started by `subfloor run` can open a browser wake for that
shell. If entry reports an open browser chat, close that chat in Interface
before retrying.

For a bounded connectivity check, run one turn from the checkout after launch.
Use two idle shells to check the two harnesses independently.

```zsh
subfloor models refresh
subfloor models resolve codex gpt-6.2-sol --effort medium --shell DEV1 --json
subfloor run DEV1 --harness codex -m gpt-6.2-sol --effort medium \
  -p 'Reply with exactly MAC_CODEX_OK. Do not use tools or change files.'
subfloor run DEV2 --harness claude -m claude-sonnet-5-5 --effort medium \
  -p 'Reply with exactly MAC_CLAUDE_OK. Do not use tools or change files.'
```

Check the harness's observed model, effort, reply and command exit. A route
preview reports local route evidence. An authenticated turn is the check for
provider access and the actual reply.

## Update, recover and remove

From the primary checkout, run `subfloor update`, then `subfloor restart` and
`subfloor health`. Re-enter the shell after restart to load the new engine.
If an update stops after materializing the engine and before publishing the
new pin, rerun the same update command. Check `.sc-state/engine.ref` and
`subfloor health` after retrying. Use `subfloor rollback` to recover the
engine and DB together after a completed update turns out bad. See the
[update and recovery guide](README.md#update-a-fork).

`subfloor down` stops this fork's services. To uninstall, run
`./sc remove --dry-run` from the primary checkout, resolve any dirty managed
worktrees named in the plan, then run `./sc remove` and confirm. It preserves a
verified database backup. See the [removal guide](README.md#host-admin-and-safe-removal).

## Tested combinations

Developer acceptance used two disposable Git forks on `mac-test`, an Apple
Silicon VM running macOS 26.6.2 build `25G83` (`arm64`), Python 3.14.10 and
launchd. The integrated engine was
[`859ecde99dd8`](https://github.com/jedbjorn/subfloor/commit/859ecde99dd83bafe9f7e2302b0190ca29618bcb).
The forks used local Git origins and existing harness installations.

| Runtime | Harness and route | Observed result |
|---|---|---|
| macOS host | Codex CLI 0.172.0, `gpt-6.2-sol`, medium | Returned `MAC_CODEX_177_OK`. The Codex banner reported `gpt-6.2-sol` and medium. Guest exit `0`. |
| macOS host, signed-in desktop login domain | Claude Code 2.1.332, `claude-sonnet-5-5`, medium | Returned `MAC_CLAUDE_177_OK` through the installed CLI. The Claude transcript reported the exact model and `medium` for both effort fields. Guest exit `0`. |
| macOS Docker sandbox | Codex and Claude | Installed CLI turns are pending. Subsequent tests on the same VM built the Linux ARM64 image and launched Subfloor with Lima and Docker. |

The Claude turn ran in zsh under a temporary LaunchAgent in the signed-in
user's GUI login domain. The same installed command from the brokered SSH
session asked for Claude sign-in and exited `1`. Check authentication from the
account session that will run the turn. In this test, the `doctor` summary
reported a saved Claude login even though the SSH session could not use it.

On the integrated candidate, a fresh install and repeated launch passed. A
Codex terminal session ran the project's declared hook. A separate regression
on the updated engine used a test harness launched through `subfloor enter`.
The job finished after the terminal exited. Re-entry succeeded after completion,
and the shell read exit `0`, the retained log and its inbox result.

One fork refused to launch when its loopback port was occupied. After the
listener stopped, the retry passed. The second fork stayed healthy through
the first fork's shutdown and removal. Both removals produced verified SQLite
backups and released their launchd jobs and loopback ports.

The native update test started at `784c190427c3`. The test stopped the update
after the integrated engine materialized and confirmed the pin still named the
earlier candidate. Repeating `./sc update --ref` with the same target advanced
the pin. The fixture's API-written memory value was readable after the update
and restart. The update fixture skipped downloads for the two absent optional
harnesses to preserve the shared Mac account's installed tools.
The same interruption and retry also passed when updating from
`859ecde99dd8` to the engine with the terminal job change.

Intel Macs, other macOS versions and browser operation are outside this test
record. Reviewer repetition is pending.
