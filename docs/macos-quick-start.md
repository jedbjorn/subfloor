# Subfloor on macOS from the terminal

On Apple Silicon, choose the [native host runtime](#install-and-launch-the-native-runtime)
or the [Docker sandbox](#install-and-launch-the-docker-sandbox). Both start
from a Mac Git checkout. In native mode, sign in to the Mac desktop as the
account that will run Subfloor. Its launchd login session supervises the local
services, and harnesses run with that account's access to the Mac.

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

If a Docker CLI is installed and no daemon is running, removal of an install
that never used Docker still completes. The plan and the result list the
container check and the volume and image cleanup it did not perform, with the
commands to run once Docker is up. An install that has used Docker, for
example one with a Postgres sidecar, is refused until the daemon answers.

## Install and launch the Docker sandbox

Use the Mac terminal and the same Git, curl and Python 3.14 prerequisites as
the native runtime. The tested provider runs Linux arm64 Docker in a local
Lima VM with QEMU. The [Lima Docker
template](https://github.com/lima-vm/lima/blob/v2.3.0/templates/docker-rootful.yaml)
provides a starting point for the VM and its Docker socket. The tested setup
used a writable 9p share for the checkout, with SQLite on a Linux Docker
volume. Make the harness paths Subfloor mounts from your launch account's home
visible to the daemon as well. The checkout and bind sources must be visible
at their Mac absolute paths. Keep Subfloor's host-private state and the Lima
configuration outside sandbox-writable shares.

Configure the provider's bridge to block guest access to Mac loopback while
allowing public DNS and HTTPS. Follow the [Lima network and isolation
settings](../.super-coder/docs/engine-ops.md#boundary-host-loopback-tcp-and-state-the-sandbox-cannot-write)
before enrollment. Use a DNS resolver reachable from the VM on your network.
Configure the Docker socket forward to `sock/docker.sock` under the Lima
instance directory. Subfloor probes file sharing and the production bridge
before installing.

With the VM running, select the named Docker context that points to its local
Unix socket. This example assumes a Lima Docker instance and context both
named `subfloor-docker`. Use the names and Lima home for your provider. Create
the Docker context once, or select your existing context.

```zsh
lima_home="${LIMA_HOME:-$HOME/.lima}"
lima_instance=subfloor-docker
unset DOCKER_HOST DOCKER_CONTEXT
docker context create subfloor-docker \
  --docker "host=unix://$lima_home/$lima_instance/sock/docker.sock"
export DOCKER_CONTEXT=subfloor-docker
docker info --format '{{.OSType}}/{{.Architecture}}'
```

On Apple Silicon the last command prints `linux/aarch64`. Docker reports the
VM kernel's name for the architecture. Images on the same daemon are labelled
`linux/arm64`. Subfloor treats the two names as the same architecture.

In the primary checkout, fetch the engine as shown in the native bootstrap
above or use a [release bootstrap](https://github.com/jedbjorn/subfloor/releases)
that includes macOS sandbox support. With `./sc` in the checkout, enroll the
provider before installing. The Docker sandbox is the default.

```zsh
./sc darwin-provider enroll "$lima_home" "$lima_instance"
./sc install
git add -A && git commit --no-verify -m "chore: install subfloor"
./sc launch
./sc health
```

The first install builds the Linux sandbox image, which can take more than ten
minutes on an emulated provider. The installer stops a build that is still
running after one hour and says so. Run `./sc runtime sandbox` to continue
from the steps Docker finished, or set
[`SC_SANDBOX_IMAGE_BUILD_SECONDS`](environment.md#operator-knobs) to allow
longer.

For Tailscale, PM2 or database broker access, add `--broker-ref` and the full
trusted Subfloor release commit to the enrollment command, then configure the
policies from the Mac. See the [enrolled broker setup](../.super-coder/docs/engine-ops.md#tailscale-pm2-and-database-brokers-on-the-enrolled-mac-sandbox).
The app sidecar uses the private Docker network. Review and preview are
published to Mac loopback.

### Sign in and verify the installed Docker turns

Use the installed Linux clients so the credentials land in the harness paths
used by the Docker turns. Mac desktop sign-in can use the Mac Keychain. Use a
device sign-in for Codex and follow the Linux Claude CLI's interactive login
prompts. These steps are the post-deploy verification procedure for the two
pending Docker rows below.

In the Mac terminal, from the primary checkout after a healthy sandbox launch,
find the instance container and enter it as the sandbox launch user. Leave the
Mac terminal's Docker context set to the enrolled context.

```zsh
instance_id=$("${SC_PYTHON:-python3.14}" -c \
  'import json; print(json.load(open(".super-coder/instance.json"))["instance_id"])')
sandbox="sc-$instance_id"
checkout=$(pwd -P)
docker --context "$DOCKER_CONTEXT" exec -it -w "$checkout" -e HISTFILE=/dev/null \
  "$sandbox" /bin/bash --noprofile --norc
```

In that Linux shell, complete each interactive prompt, then check the two
login statuses and exit back to the Mac.

```sh
codex login --device-auth
codex login status
claude auth login
claude auth status
exit
```

For interactive project work from the Mac checkout, use `./sc enter DEV1`.
For the installed headless checks, use two idle shells assigned to your
operator account. Substitute their names if they differ and set `sc_operator`
to the Subfloor username you chose during install. Run both turns in the
original Mac terminal.

```zsh
sc_operator='your-subfloor-username'
docker --context "$DOCKER_CONTEXT" exec -w "$checkout" -e "SC_USER=$sc_operator" \
  "$sandbox" ./sc run DEV1 \
  --harness codex -m gpt-6.2-sol --effort medium \
  -p 'Reply with exactly S39_WU178_CODEX_OK. Do not use tools or change files.'
codex_rc=$?
docker --context "$DOCKER_CONTEXT" exec -w "$checkout" -e "SC_USER=$sc_operator" \
  "$sandbox" ./sc run DEV2 \
  --harness claude -m claude-sonnet-5-5 --effort medium \
  -p 'Reply with exactly S39_WU178_CLAUDE_OK. Do not use tools or change files.'
claude_rc=$?
printf 'Codex=%s Claude=%s\n' "$codex_rc" "$claude_rc"
```

For each turn, record the installed engine ref, CLI version, exact model,
effective effort, reply and exit. Expect the requested reply and exit `0`.
Keep account tokens, device codes and callback URLs out of shared results.

### Switch, recover and remove the sandbox

Stop the instance before a runtime change. Subfloor uses a Docker volume for
SQLite in sandbox mode and a verified Mac archive when moving state between
runtimes. For example, switch to native mode, then return to the sandbox.

```zsh
./sc down
./sc runtime host
./sc launch
./sc health

./sc down
./sc runtime sandbox
./sc launch
./sc health
```

If launch reports a failed Docker connection, start the enrolled Lima instance
and check `docker --context "$DOCKER_CONTEXT" info` before retrying. If launch
names a missing bind source, restore that path to the configured share and
check the original absolute path from the VM. If the bridge probe refuses
launch, check the guest firewall and DNS settings. If install or launch says
the provider's file share restarts directory listings, Git cannot finish on
that share and a shell turn would never start. Share the checkout another
way, for example a Lima instance with `vmType: vz` and `mountType: virtiofs`,
or change the QEMU or Lima version, then enroll that provider and retry. For
a provider outage while running, restore the context, then run `./sc down`
and relaunch to recover the broker lease and services.

Stop the sandbox before updating. From the primary checkout, run these
commands in order.

```zsh
./sc down
./sc update
./sc launch
./sc health
```

To uninstall, use `./sc down`, review the plan with
`./sc remove --dry-run`, then confirm `./sc remove`. Keep the verified backup
location printed by removal. The enrolled provider must be running, also after
a switch to native mode, because removal archives and removes the Docker state
volume. With the provider stopped, the plan says removal will be refused and
`./sc remove` stops before it changes anything.

## Tested combinations

Developer checks used disposable Git forks on an Apple Silicon Mac test VM
running macOS 26.6.2 build `25G83` (`arm64`) and Python 3.14.10. Native checks
used launchd and preinstalled harnesses. The Docker provider ran Lima 2.3.0
with QEMU 11.1.3 and Docker 29.10.1. `docker info` reported `linux/aarch64` and
the images were `linux/arm64`.

| Runtime | Engine candidate | Harness and route | Observed result |
|---|---|---|---|
| macOS host | [`859ecde99dd8`][native-candidate] | Codex CLI 0.172.0, `gpt-6.2-sol`, medium | Returned `MAC_CODEX_177_OK`. The Codex banner reported the exact model and medium. Exit `0`. |
| macOS host, signed-in desktop login domain | [`859ecde99dd8`][native-candidate] | Claude Code 2.1.332, `claude-sonnet-5-5`, medium | Returned `MAC_CLAUDE_177_OK`. The Claude transcript reported the exact model and medium in both effort fields. Exit `0`. |
| macOS Docker sandbox | [`bb7e0d09694b`][docker-candidate] | Codex CLI 0.172.0, `gpt-6.2-sol`, medium | **pending, post-deploy operator verification (#781)**. [Run #469][docker-turn-evidence] displayed the exact model and medium, received HTTP 401 while signed out, and exited `1`. No expected reply. |
| macOS Docker sandbox | [`bb7e0d09694b`][docker-candidate] | Claude Code 2.1.332, `claude-sonnet-5-5`, medium | **pending, post-deploy operator verification (#781)**. [Run #469][docker-turn-evidence] reached the installed CLI, which requested login and exited `1`. No expected reply or authenticated model and effort evidence. |

[native-candidate]: https://github.com/jedbjorn/subfloor/commit/859ecde99dd83bafe9f7e2302b0190ca29618bcb
[docker-candidate]: https://github.com/jedbjorn/subfloor/commit/bb7e0d09694b3d7f6ad41fdcafe3bd7e83d0f38d
[docker-turn-evidence]: https://github.com/jedbjorn/subfloor/pull/1881#developer-evidence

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

On the Docker candidate, a fresh default install and launch passed with the
Linux arm64 engine image. The test confirmed two-way checkout writes, real
SQLite WAL writer contention, the busy runtime-switch fence, a declared project
hook, and a private Postgres TCP and SQL round trip. Mac loopback review and
preview answered from the host, and the sandbox was blocked from reaching Mac
loopback. Public DNS, HTTPS and a Git HTTPS read succeeded from the sandbox.
The enrolled Tailscale, PM2 and database brokers accepted permitted calls and
refused out-of-policy calls.

Restart restored the sidecar and broker lease. A stopped provider, missing
Docker context and unshared harness home each caused launch to refuse. After
restoring the prerequisites, the test relaunched and confirmed the saved
SQLite row and database integrity. A sandbox–host–sandbox switch preserved the
same state. Teardown verified that the disposable resources were gone and the
prepared checkout and enrolled provider were available.

Later checks on the same test VM used engines newer than the table's
candidates.

- **Signed-out Docker turns** at
  [`67cdbb689e56`](https://github.com/jedbjorn/subfloor/commit/67cdbb689e5639aa4a215a05fc4974287e38c40a).
  A fresh default install needed two manual steps on that engine: `chmod 700`
  on the private state directory that enrollment had created, and
  `./sc runtime sandbox` after the cold image build ran past that engine's
  ten-minute limit. Launch and the health check then passed. The installed
  image carried Codex CLI 0.174.0 and Claude Code 2.1.339. Each turn was
  started with the model and medium effort named in the rows above and
  reached its installed CLI. Codex received HTTP 401, Claude reported that it
  was not logged in, and each exited `1` with no reply. The two signed-in
  Docker rows above are still pending.
- **Native update** at
  [`60c94ced8416`](https://github.com/jedbjorn/subfloor/commit/60c94ced84162bf5cbf35b0922f9bd26e0423321).
  Five consecutive updates, each the first update of a fresh install at
  `859ecde99dd8`, passed. While a helper process held the engine database
  open, or kept reopening it, the update stopped with exit `1` and named that
  process. After the helper stopped, the same `./sc update --ref` advanced
  the pin. A helper that opened the database and then exited did not stop the
  update.
- **First install and removal** at
  [`d5548f54575c`](https://github.com/jedbjorn/subfloor/commit/d5548f54575c39572f680a29a0063aabd2072e88).
  On a state directory that did not exist beforehand, provider enrollment,
  the default install, launch and health check passed without the `chmod`.
  With the provider stopped, `./sc remove --dry-run` said removal would be
  refused and `./sc remove --yes` stopped before changing anything. After the
  provider started, `./sc down` and then removal completed. A native install
  that had never used Docker was removed with the Docker CLI pointed at a
  socket where no daemon answered. Its plan and its removal both reported the
  container check and the Docker cleanup as not performed.
- **Signed-out Docker turns on merged `main`** at
  [`38897f1d3ba9`](https://github.com/jedbjorn/subfloor/commit/38897f1d3ba99eb421e86078950c9858d5271ba4).
  On a state directory that did not exist beforehand, provider enrollment,
  the default install, launch and health check passed with no manual step.
  The installed image carried Codex CLI 0.174.0 and Claude Code 2.1.339, and
  neither was signed in. Each turn was started through the installed engine
  with the model and medium effort named in the rows above. For each, the CLI
  process ran inside the sandbox container with that model and effort on its
  command line, and the prompt reached it. Codex was refused by its provider
  with HTTP 401. Claude reported that it was not logged in; whether it
  contacted its provider was not shown. Each turn exited `1` with no reply,
  and that exit status reached the caller. The two signed-in Docker rows
  above are still pending.
- **Directory listings on a QEMU 9p share**, 2026-12-09, at
  [`ef08e1b406e8`](https://github.com/jedbjorn/subfloor/commit/ef08e1b406e806c4c1b5d41a6a7fae32d4456e53).
  On an Apple Silicon Mac running macOS 26.6.2, the provider was
  Lima 2.1.2 with QEMU 11.1.4, an Ubuntu 24.04 guest on kernel 6.8.0-117 and
  Docker 29.10.1, with the checkout on a writable 9p share. Install, launch
  and the health check passed. The first headless turn then produced no
  output: `git worktree repair` inside the container ran for more than ten
  minutes, reading `.git/worktrees` again and again without reaching the end
  of the directory. `git worktree list` did the same in the container and in
  the VM. After files elsewhere on the share were opened and closed, the next
  read of an open directory returned its entries again. Git worked a few
  times shortly after the VM first booted, then failed on 40 of 40 runs, and
  on 20 of 20 after a VM restart. On a second Lima instance sharing the same
  checkout with `vmType: vz` and `mountType: virtiofs`, the directory read
  ended correctly on 200 of 200 runs and `git worktree list` passed 40 of
  40. No Subfloor
  install, launch or turn was run on that instance.

The checks at `d5548f54575c` and `38897f1d3ba9` reused cached image layers,
so no cold image build has run on the test VM under the one-hour limit.

Intel Macs, other macOS versions, Docker Desktop, SSH-agent forwarding and
browser operation are outside this test record. Release review is pending.
