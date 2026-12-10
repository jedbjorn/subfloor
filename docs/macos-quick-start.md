# Subfloor on macOS from the terminal

On Apple Silicon, Subfloor runs on the host runtime. Install it from a Mac Git
checkout and sign in to the Mac desktop as the account that will run
Subfloor. Its launchd login session supervises the local services. Harnesses
run with that account's access to the Mac: its files, credentials and network.
For an isolated install, see [Isolation in a Linux VM](#isolation-in-a-linux-vm).
The Docker sandbox is not available on macOS.

## Install and launch the native runtime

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
./sc install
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

## Sign in and work in a native shell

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

## Update, recover and remove the native runtime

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

Engine removal on macOS does not use Docker. The one exception is an
application Postgres sidecar the fork has configured: it is a Docker container,
so `launch`, `down` and `remove` still start or remove it through Docker. An
install that an earlier engine left in the Docker sandbox is refused by the lifecycle commands, such as `launch`,
`update`, `rollback` and `migrate`. Its engine state stayed in that sandbox
and is not carried over to the host runtime. To start over, run `./sc remove`,
then install again as above.

## Isolation in a Linux VM

The host runtime gives every harness the Mac account's access. To narrow that,
create a Linux VM, clone the repository onto the VM's own disk rather than a
shared folder, and follow the [Linux quick start](quick-start.md) inside the
VM. Subfloor then runs in the VM with the default Docker sandbox or the Linux
host runtime.

## Tested combinations

Developer checks used disposable Git forks on an Apple Silicon Mac test VM
running macOS 26.6.2 build `25G83` (`arm64`) and Python 3.14.10. Native checks
used launchd and preinstalled harnesses.

| Runtime | Engine candidate | Harness and route | Observed result |
|---|---|---|---|
| macOS host | [`859ecde99dd8`][native-candidate] | Codex CLI 0.172.0, `gpt-6.2-sol`, medium | Returned `MAC_CODEX_177_OK`. The Codex banner reported the exact model and medium. Exit `0`. |
| macOS host, signed-in desktop login domain | [`859ecde99dd8`][native-candidate] | Claude Code 2.1.332, `claude-sonnet-5-5`, medium | Returned `MAC_CLAUDE_177_OK`. The Claude transcript reported the exact model and medium in both effort fields. Exit `0`. |

[native-candidate]: https://github.com/jedbjorn/subfloor/commit/859ecde99dd83bafe9f7e2302b0190ca29618bcb

The Claude turn ran in zsh under a temporary LaunchAgent in the signed-in
user's GUI login domain. The same installed command from the brokered SSH
session asked for Claude sign-in and exited `1`. The desktop sign-in is stored
in the login Keychain, which the SSH session could not open. Check
authentication from the account session that will run the turn. On a host
runtime, `doctor` asks Claude and Codex for their sign-in status in the session
that runs the command, and reports opencode by whether its credential file
exists. A later check reported Claude signed out over SSH and signed in from
the desktop login domain, matching `claude auth status` in each. On the
candidate in the table, `doctor` read a saved credential file instead and
reported a Claude login that the SSH session could not use.
See the [native installed-turn receipts](https://github.com/jedbjorn/subfloor/pull/1868#developer-evidence).

The release review repeated both native turns at
[`015e0d6e0d90`](https://github.com/jedbjorn/subfloor/commit/015e0d6e0d90c450b1a7c91f00fd7b167388f2c5).
Codex returned `S39_REV2_178_CODEX_OK` and Claude returned
`S39_REV2_178_CLAUDE_OK` in the signed-in desktop login domain. Both reported
the exact model and medium effort and exited `0`.

On the native candidate, a fresh install and repeated launch passed. A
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

Later checks on the same test VM used engines newer than the table's
candidates.

- **Native update** at
  [`60c94ced8416`](https://github.com/jedbjorn/subfloor/commit/60c94ced84162bf5cbf35b0922f9bd26e0423321).
  Five consecutive updates, each the first update of a fresh install at
  `859ecde99dd8`, passed. While a helper process held the engine database
  open, or kept reopening it, the update stopped with exit `1` and named that
  process. After the helper stopped, the same `./sc update --ref` advanced
  the pin. A helper that opened the database and then exited did not stop the
  update.

Intel Macs, other macOS versions, SSH-agent forwarding and browser operation
are outside this test record. Release review is pending.
