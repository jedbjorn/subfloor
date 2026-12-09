---
name: windows_testing
description: Windows-only add-on to remote_seats — two-command guest adoption, the shell's authority over the box, PowerShell exec conventions, capture, and the dos-win-mcp GUI transport (observe, act, wait, execute_script) for a posture 1 Windows VM. Opt-in; load with remote_seats.
category: substrate
command: sc vm
common: false
---

# windows_testing — the Windows add-on

`remote_seats` owns the posture, setup, the session shape, sharing, snapshots,
and errors. This skill adds only what a Windows guest changes. Linux guests
never need it.

The Windows guest is a test seat: mistakes there are recoverable from its
snapshot, so work freely and reset it at the end of your own session without
asking. Refreshing the shared baseline is the owner's call: if you keep
reinstalling the same dependencies, propose a refresh to the FnB instead of
absorbing the cost (decision #434).

## Preparing a Windows guest

Bring-your-own-licence: the operator supplies a booted, licensed Windows 10 or
11 guest with a working network and a local administrator account. Adoption is
two commands. First, in an elevated PowerShell on the guest console:

```powershell
powershell -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol='Tls12'; irm https://raw.githubusercontent.com/jedbjorn/subfloor/<ref>/.super-coder/assets/winbox/bootstrap.ps1 | iex"
```

`<ref>` is the engine's pinned commit — `.sc-state/engine.ref` when that file
exists, else `main`; `./sc vm adopt` prints the exact line. Then, on the host:

```bash
./sc vm adopt --domain <libvirt-domain> --ssh-user <account>
```

Adopt locates the guest, installs a host-held key behind one password prompt,
turns password auth off, pins the host key, provisions, verifies, writes the
`vm` block, brings the broker up and takes the baseline snapshot. The key is
generated on the host and never handed to a shell (decision #353) — key
hygiene, not a control on you; the password is read from the operator's TTY,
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
declared". Each entry is a command line run through the guest's `cmd.exe`, so it
must not contain a double quote: cmd re-parses the line and the quotes arrive as
literal characters. Anything needing quotes goes in a `.cmd` file you push and
name instead. Changing the fork's toolchain means editing `winbox.json` and
running `./sc vm adopt` again, or doing it by hand over `./sc vm exec` and then
`./sc vm bake` — both redefine the baseline, so both wait for the FnB's word.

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
the engine normalises it for scp's SFTP mode; `exec` command text is yours and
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
./sc vm mcp up          # SSH-forward the guest's MCP port to run/vm-mcp.sock, start the relay, probe the endpoint
./sc vm mcp down        # stop relay and tunnel; reports each separately
```

The guest runs dos-win-mcp, which serves Streamable HTTP at `/mcp` on the
guest's loopback port `mcp_port` (8765) only; the tunnel is the only route in.
Supported harnesses receive a managed adapter definition still named
`windows-mcp` — a label for the GUI server, not the old program. `mcp up` is
what brings that endpoint online (in a sandbox it also runs the in-container
relay on this fork's `vm_mcp_port`). Do not add an MCP server by hand or edit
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
and stop rather than retrying the reset.
