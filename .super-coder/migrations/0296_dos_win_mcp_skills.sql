-- 0296 — dos-win-mcp is the Windows GUI server (feature #106, spec #287).
-- Reseeds windows_testing (its transport section taught Windows-MCP and port
-- 8000) and remote_seats (who adopts a VM, decision #487). No schema change;
-- a full-body UPSERT by name keeps skill_id and grants. Idempotent.
BEGIN;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'remote_seats',
  'Drive a test VM or named remote through the host vm-broker with sc vm and sc remote; load before touching a test seat or named remote. Posture 1 owns a test VM''s lifecycle (start, exec, push/pull, snapshot, reset); posture 2 runs exec, push, and pull against named remotes. Opt-in; Linux targets need nothing more, Windows adds windows_testing.',
  'substrate',
  'sc remote',
  0,
  '# remote_seats — two postures, one broker

## Posture

GitHub has history and a test VM has snapshots, so a mistake there is
recoverable. A machine in real use — a workstation, a server, production — has
no undo, so there you run read-only diagnostics unless your mandate or an
explicit FnB assignment covers the change. That is a precaution against accidents, not distrust. The class of
machine decides, not the route: a test seat reached over the tailnet is still
a test seat.

A test seat is disposable and shared. Any shell may reset one to its snapshot
at the end of its own session without asking, on every OS. Refreshing the
shared snapshot itself is the owner''s call: a shell that keeps reinstalling
the same dependencies proposes a snapshot refresh to the FnB instead of
absorbing the cost (decision #434).

## Access model

Reach a target through the host-side vm-broker: `./sc vm` and `./sc remote`
speak to its unix socket, on bare metal or in a sandbox. The broker holds the
libvirt connection, the SSH keys, and the known-hosts files, so key material
has one host-side home and never lands in a worktree, a log, or a sandbox
(decision #353). This is key hygiene, not a mechanism that confines you: use
the broker instead of raw `ssh`, `scp`, or `virsh` because it pins host keys,
serializes sessions behind one lock, and returns structured results. Two
postures share it (decision #355):

| Posture | Who owns lifecycle | Shell verbs |
|---|---|---|
| 1 · host to VM | this engine, through `./sc vm` | adopt, status, start, stop, restart, snapshot, bake, reset (`--running` or `--off`), push, pull, exec, capture |
| 2 · VM to VM | the FnB or the upstream instance | `./sc remote` status, exec, push, pull |

`./sc remote` has no lifecycle verbs. When a named remote is a test seat, its
fork skill names the reset procedure; otherwise report the need for a start,
reset, or snapshot instead of improvising one.

## Set up once per fork

Host-side Admin links the targets, and sets up and re-adopts a VM, on the
FnB''s word; the FnB decides when a shared baseline is refreshed (decision
#487). Each command writes only its own block of the gitignored
`instance.json` and reports whether the broker is up plus the command that
starts it (`./sc vm-broker-up`).

```bash
./sc vm adopt --domain <libvirt-domain> --ssh-user <guest-account>
./sc vm init --domain <libvirt-domain> --snapshot <baseline> \
  --ssh-host <guest-address> --ssh-user <guest-user> --ssh-key-path </abs/host/key>
./sc remote add <name> --host <address> --user <user> --key-path </abs/host/key> [--port 22] [--known-hosts-path </abs/path>]
./sc ts init ...        # Tailscale diagnostics tier; see tailscale_diagnostics
```

`adopt` is the normal path for a Windows guest: the operator runs one bootstrap
line in the guest console, then `adopt` installs a host-held key, provisions the
guest, writes the block and takes the baseline snapshot. It is host-only and
idempotent. `init` is the hand-link path for a guest already prepared by other
means. `windows_testing` carries the Windows detail.

Remote names match `[a-z0-9][a-z0-9-]{0,31}`. `key_path` is an absolute,
host-owned, mode-0600 file; the broker refuses anything else. Without
`known_hosts_path` the broker pins the host key on first contact into its own
file under `.sc-state/local/remotes/`. `./sc remote list` and
`./sc remote remove <name>` manage the block; no output includes key material.

## Posture 1 session

```bash
./sc vm status                       # broker, domain, SSH readiness, MCP tunnel
./sc vm start                        # only when off; waits for SSH
./sc vm push <local-file> [<dest>]   # scp to the guest; dest defaults under the workspace
./sc vm pull <guest-path> <dest>     # scp back into the repo or .sc-state/local/
./sc vm exec -- <command>            # or --command-file <utf-8 file>
./sc vm capture [--output <path>]    # console screenshot under .sc-state/local/vm-captures
./sc vm reset --off                  # back to the configured baseline, powered off
```

Lifecycle verbs beside those:

- `stop` is graceful; `--force` is the only route to `virsh destroy`. `restart`.
- `snapshot list`, `snapshot create <name>` (any state; a running domain gets a
  live snapshot, and a hypervisor that refuses one answers
  `snapshot_live_unsupported`), `snapshot delete <name>` (the configured
  baseline is refused).
- `reset [<name>] --off|--running`; exactly one of the two flags is required.
- `bake [<name>]`: graceful shutdown, then a replace-not-stack offline snapshot
  that becomes the baseline. `./sc vm-bake` runs the same operation against
  libvirt in-process with no broker — host-only, never in the sandbox, and only
  when the broker is down.

`push` sources and `pull` destinations must sit inside the repo or
`.sc-state/local/`, and never inside `.sc-state/local/vm/` (the host''s key and
host-key pin live there); a pull destination inside `.super-coder/` or `.git/`
is refused too. Add `--json` to any verb for one result object.

The VM is a disposable test box, so install, reconfigure, snapshot, and reset
are yours (decision #434). `bake` replaces the baseline every later session
resets to: that is the snapshot refresh the same decision leaves to the owner,
so propose it and bake when the FnB asked for it or agreed.

Sharing rule: the broker''s mutation lock is the only concurrency control, so
read `status` first, do not start, reset, or snapshot a VM another shell is
visibly using, and finish your own session with `reset --off` while you still
have control. The engine supervises nothing after you stop (decision #101).

## Posture 2 session

```bash
./sc remote status <name>
./sc remote exec <name> -- <command>          # or --command-file <utf-8 file>
./sc remote push <name> <repo-file> <remote-path>
./sc remote pull <name> <remote-path> <local-path>
```

`push` sources resolve inside the repo; `pull` destinations resolve inside the
repo or `.sc-state/local/`. Treat the remote as shared: leave it as you found
it and say what you changed.

## Structured errors

Every verb returns `{ok, operation, error: {code, message}}` on failure. The
full vocabulary is the Structured errors table in
`.super-coder/docs/remote-seats.md`; read the row for a code not listed here.
The ones you act on:

| Code | Do |
|---|---|
| `vm_not_linked` | no `vm` block exists; starting the broker fixes nothing. Ask the FnB to link a VM with `./sc vm adopt` or `./sc vm init` |
| `remote_not_found` | the name is undeclared (also the answer when the broker is down and the remote was never added); check `./sc remote list`, then ask the FnB to add it |
| `broker_unreachable` | a seat is linked but the broker is down; report the printed start command (`./sc vm-broker-up`) to the FnB |
| `vm_busy` | another call holds the mutation lock and nothing was attempted; wait, then retry |
| `remote_path_not_allowed` | move the file inside the repo or `.sc-state/local/` |
| `remote_unreachable`, `remote_exec_failed`, `exec_failed`, `push_failed`, `pull_failed` | read `stderr` or the message; report, do not retry blindly |
| `snapshot_live_unsupported` | normal on many hosts: `./sc vm stop`, snapshot, then start again |
| `snapshot_protected` | the baseline is redefined with `bake`, never deleted |
| `stop_timeout`, `reset_result_unknown`, `<operation>_timeout` | the final state is unconfirmed and the work may still be running; read `status`, report it, do not retry blindly |
| any `adopt_*` | adoption is the FnB''s host-only command (`adopt_sandboxed` says so from a sandbox); report the code and message verbatim. `adopt_host_key_changed` names a pin file and the `rm` that clears it — leave that removal to the FnB. After `adopt_broker_failed` the `vm` block IS written: the resume is `./sc vm-broker-up`, then adopt again |

Other codes fall into two groups. Argument errors are yours to correct:
`remote_name_invalid`, `snapshot_name_invalid`, `pull_source_invalid`,
`pull_destination_invalid`, `push_source_invalid`, and an empty command''s
`exec_validation_failed`. Host-configuration errors are reported: keys
(`remote_key_invalid`), the saved block (`remote_config_invalid`,
`bake_config_write_failed`), the host''s OpenSSH (`scp_unsupported`,
`exec_unavailable`). Do not hand-install keys, aliases, or known-hosts entries,
and do not open a raw `ssh` to a target the broker serves. If a target needs
something the broker does not give you, stop and report it.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

INSERT INTO skills (name, description, category, command, common, content, is_deleted) VALUES (
  'windows_testing',
  'Windows-only add-on to remote_seats — two-command guest adoption, the shell''s authority over the box, PowerShell exec conventions, capture, and the dos-win-mcp GUI transport (observe, act, wait, execute_script) for a posture 1 Windows VM. Opt-in; load with remote_seats.',
  'substrate',
  'sc vm',
  0,
  '# windows_testing — the Windows add-on

`remote_seats` owns the posture, setup, the session shape, sharing, snapshots,
and errors. This skill adds only what a Windows guest changes. Linux guests
never need it.

The Windows guest is a test seat: mistakes there are recoverable from its
snapshot, so work freely and reset it at the end of your own session without
asking. Refreshing the shared baseline is the owner''s call: if you keep
reinstalling the same dependencies, propose a refresh to the FnB instead of
absorbing the cost (decision #434).

## Preparing a Windows guest

Bring-your-own-licence: the operator supplies a booted, licensed Windows 10 or
11 guest with a working network and a local administrator account. Adoption is
two commands. First, in an elevated PowerShell on the guest console:

```powershell
powershell -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=''Tls12''; irm https://raw.githubusercontent.com/jedbjorn/subfloor/<ref>/.super-coder/assets/winbox/bootstrap.ps1 | iex"
```

`<ref>` is the engine''s pinned commit — `.sc-state/engine.ref` when that file
exists, else `main`; `./sc vm adopt` prints the exact line. Then, on the host:

```bash
./sc vm adopt --domain <libvirt-domain> --ssh-user <account>
```

Adopt locates the guest, installs a host-held key behind one password prompt,
turns password auth off, pins the host key, provisions, verifies, writes the
`vm` block, brings the broker up and takes the baseline snapshot. The key is
generated on the host and never handed to a shell (decision #353) — key
hygiene, not a control on you; the password is read from the operator''s TTY,
never on argv, never persisted. Every phase is
idempotent, so re-running adopt after a toolchain change skips what is already
satisfied. `./sc vm init` still hand-links a guest prepared by other means.

Provisioning reads the fork-tracked `.subfloor/winbox.json`. Every key is
optional:

```json
{
  "winget_manifest": "winget-manifest.json",
  "checks": ["dotnet --version", "git --version"],
  "mcp": true,
  "mcp_port": 8765,
  "workspace": "C:\\SubfloorTest"
}
```

Defaults: `winget_manifest` is `winget-manifest.json` at the repo root when that
file exists, else none; `checks` empty; `mcp` true; `mcp_port` 8765; `workspace`
`C:\SubfloorTest`. The declared `checks` are also what `./sc vm status` runs as
the toolchain check — none declared means the check passes with "no checks
declared". Each entry is a command line run through the guest''s `cmd.exe`, so it
must not contain a double quote: cmd re-parses the line and the quotes arrive as
literal characters. Anything needing quotes goes in a `.cmd` file you push and
name instead. Changing the fork''s toolchain means editing `winbox.json` and
running `./sc vm adopt` again, or doing it by hand over `./sc vm exec` and then
`./sc vm bake` — both redefine the baseline, so both wait for the FnB''s word.

## Authority

The guest is a disposable test box: it holds no real data and no real accounts,
snapshots are free, and the FnB owns the physical host. So install software,
change settings, schedule tasks, snapshot and reset are all yours
(decision #434). Snapshot before a risky change and reset to it when the change
goes wrong. `./sc vm snapshot create <name>` is allowed while the domain is
running, but many hosts cannot checkpoint a live guest (a host-passthrough CPU
with non-migratable flags, UEFI pflash) and answer `snapshot_live_unsupported`.
That is the normal case, not a fault; take the snapshot offline instead:

1. Finish or save any in-guest work — an offline snapshot does not keep memory.
2. `./sc vm mcp down` if the tunnel is up, then `./sc vm stop`.
3. `./sc vm snapshot create <name>` (now offline), then `./sc vm start`.
4. Later, `./sc vm reset <name> --running` returns to that state booted, or
   `--off` leaves it powered down.

The baseline is the one snapshot `reset` depends on, and delete refuses it. It
is redefined only with `./sc vm bake [<name>]`, when the FnB asked for a new
baseline or agreed to one. Leave the box in a state the next shell can either
use or reset: finish with `./sc vm reset --off`, or say plainly what you
changed and which snapshot returns the box to the state you found it in. The
sharing rule in `remote_seats` still governs.

## PowerShell exec conventions

`./sc vm exec` runs under `cmd.exe`, so invoke PowerShell explicitly and
prefer a command file for anything longer than one line:

```bash
./sc vm exec -- powershell -NoProfile -NonInteractive -Command "Get-Service sshd | Select Status"
./sc vm exec --command-file run-tests.ps1.cmd      # exact UTF-8 contents, one command
```

The command file holds the exact text the guest receives; a typical body is
`powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\SubfloorTest\run.ps1`
after `./sc vm push run.ps1` lands it in the guest workspace. Use Windows paths
on the guest side and `--json` when you need `exit_code`, `stdout`, and `stderr`
separately. A guest path for `push` and `pull` may be written with either
separator — `C:\SubfloorTest\out.bin` or `C:/SubfloorTest/out.bin` — because
the engine normalises it for scp''s SFTP mode; `exec` command text is yours and
is passed through untouched. The transfer path limits are in `remote_seats`.
Guest console output is decoded lossily; base64-encode guest-side
(`[Convert]::ToBase64String(...)`) when a result must be byte-exact, and write
large results to a file and `./sc vm pull` it rather than through stdout.

## Capture

`./sc vm capture [--output <path>]` saves a console screenshot as a mode-0600
file under `.sc-state/local/vm-captures/`; an explicit `--output` must stay
there. Installers and dialogs show state on screen, so capture before and after
a GUI step and after any timeout.

## GUI transport (dos-win-mcp)

```bash
./sc vm mcp status      # adapter, tunnel, relay, endpoint — read-only
./sc vm mcp up          # SSH-forward the guest''s MCP port to run/vm-mcp.sock, start the relay, probe the endpoint
./sc vm mcp down        # stop relay and tunnel; reports each separately
```

The guest runs dos-win-mcp, which serves Streamable HTTP at `/mcp` on the
guest''s loopback port `mcp_port` (8765) only; the tunnel is the only route in.
Supported harnesses receive a managed adapter definition still named
`windows-mcp` — a label for the GUI server, not the old program. `mcp up` is
what brings that endpoint online (in a sandbox it also runs the in-container
relay on this fork''s `vm_mcp_port`). Do not add an MCP server by hand or edit
harness configuration. Verify GUI steps with a capture when it matters, and
`mcp down` before `reset`.

The server has four tools:

- `observe` — the window list and a numbered view of the window you name.
- `act` — act on a numbered control from the last `observe`.
- `wait` — wait for anything that takes time (a window, a control, a state)
  instead of sleeping and re-observing.
- `execute_script` — loops and bulk reads in one call.

The script API `execute_script` accepts is served by the server itself as the
resource `winmcp://reference/api`; read it there rather than guessing.

The server takes one call at a time per seat. A `busy` answer means another
caller has the desktop: follow the sharing rule in `remote_seats` and do not
retry in a loop. On an adopted guest the service runs with administrator
rights, so any program it starts is elevated. It is tested on Windows 10 22H2
only.

Provisioning installs the newest dos-win-mcp on every adoption, in place.
The service starts at sign-in, so a guest with no interactive desktop session
has it installed and correct but not started — adoption reports that as a
warning and finishes, so a freshly adopted guest with no listener is expected,
not broken. `./sc vm mcp up` is what reports readiness. When it finds no
listener, start the service over exec, or log the adopting account in on the
console when no desktop session exists:

```bash
./sc vm exec -- dos-win-mcp service start
./sc vm exec -- dos-win-mcp service status --json
```

That is a legitimate repair under Authority above, not a workaround. Report what
you did.

## Session end

Finish as `remote_seats` says: `./sc vm mcp down` if you brought it up, then
`./sc vm reset --off`, and report test results separately from the reset
result. A `reset_result_unknown` answer is reported as-is; run `./sc vm status`
and stop rather than retrying the reset.',
  0
)
ON CONFLICT(name) DO UPDATE SET
  description=excluded.description, category=excluded.category,
  command=excluded.command, common=excluded.common,
  content=excluded.content, is_deleted=0;

COMMIT;
