# Remote seats — VM and named remotes

**Posture: current operator runbook.** Applies to a fork with the optional
host vm-broker configured. Host setup and lifecycle belong to its authorized
operator; Planner grants the opt-in skills. Example names, paths and hosts
below are illustrative and do not grant access to another fork. Exact CLI
syntax remains in `sc help --all` and verb help.


## What a seat is, and what it is not

A test seat is a machine kept for testing — a VM. It is **disposable and not
protected**: a mistake there costs a snapshot restore, so a shell may run
anything on it and reset it to the kept snapshot without asking. Refreshing a
shared snapshot is the owner's call (decision #434). Nothing on this page
makes a seat safe to keep valuable state on.

A machine in real use — the owner's workstations, servers, production — has no
undo, so shells get read-only diagnostics there and nothing more. That tier
is the [tailnet broker](tailscale-broker.md)'s `readonly_hosts`. It is a
precaution against accidents, not distrust of the agent: the guards here are
confusion rails, not containment (decisions #427, #428), and this page
describes only what is actually enforced.

What matters is the **class of machine, not the route** to it. A seat is
reached three ways, and all three are the same disposable seat:

| Route | Verb | Use |
|---|---|---|
| libvirt on this host | `./sc vm` | one domain whose lifecycle (start, snapshot, reset, bake) the engine owns |
| SSH to a named remote | `./sc remote` | a seat whose lifecycle belongs to the owner or to another instance |
| the tailnet | `./sc ts` with the seat in `allowed_hosts` | a seat that is only reachable over the tailnet, such as one that travels with the owner |

One host-side broker serves the first two (decision #355); the tailnet has
its sibling. `./sc vm` and `./sc remote` have **no read-only tier**: every
verb is unrestricted, so link only test seats through them. A machine in real
use belongs in the tailnet broker's `readonly_hosts`, and what protects it
beyond that is the tailnet policy JSON, which decides what a node may reach
at all.

**Keys are hygiene, not a fence.** A seat key lives in one host-owned file,
is never committed and is never copied to a guest (decision #353); the broker
is the process that runs `ssh` with it, and a sandboxed shell has no copy.
That keeps a key from leaking or being overwritten. It does not confine a
bare-metal shell, which runs as the operator's own account.

## Why a broker

A fork's shells run in a sandbox container with no route across libvirt NAT,
no `virsh`, no SSH key and no known-hosts material, so something on the host
has to run those for them. A bare-metal shell shares the operator's account
and uses the same verbs so that there is one path, one place a key lives and
one set of structured errors. The vm-broker runs on the host, where libvirt
and the keys are, and exposes verbs over a unix socket inside the
bind-mounted engine dir (`.super-coder/run/vm-broker.sock`). The socket is
mode 0600 (other users cannot open it); no network surface, no auth token,
nothing copied into a container. The broker refuses to start under
`SC_SANDBOX`.

## Two blocks, one file

Both live in the gitignored `.super-coder/instance.json`; `ports.py`
preserves keys it does not own, and neither block holds key material.

### `vm` — posture 1

```json
"vm": {
  "domain": "w10c-testing",
  "snapshot": "baseline",
  "libvirt_uri": "qemu:///system",
  "ssh_host": "192.168.122.50",
  "ssh_user": "tester",
  "ssh_key_path": "/home/op/.ssh/vm_tester",
  "ssh_port": 22,
  "known_hosts_path": "/home/op/repo/.sc-state/local/vm/w10c-testing.known_hosts",
  "workspace": "C:\\SubfloorTest",
  "mcp_port": 8765
}
```

| Field | Meaning |
|---|---|
| `domain` | the one libvirt domain this broker controls |
| `snapshot` | the protected baseline; `reset` defaults to it and `snapshot delete` refuses it |
| `libvirt_uri` | optional `virsh -c` target; a local hypervisor only, such as `qemu:///system` or `qemu:///session` (see [Value shapes](#value-shapes)) |
| `ssh_host`, `ssh_user`, `ssh_key_path`, `ssh_port` | guest SSH for `exec`, `push`, `pull`, readiness waits and the MCP tunnel |
| `known_hosts_path` | host-owned known-hosts file the guest's key is pinned into during adoption; every later `ssh`/`scp` uses it |
| `workspace` | guest-side working directory; `push` defaults its destination to `<workspace>\<basename>` (default `C:\SubfloorTest`) |
| `mcp_port` | guest port the GUI tunnel forwards to, where dos-win-mcp listens (default 8765; a saved 8000, the retired Windows-MCP default, is read as 8765) |

The host-share field older blocks carried is ignored and never written back;
the guest share it named is retired in favour of `scp` over the guest's SSH.

### `remotes` — posture 2

```json
"remotes": {
  "halo": {
    "host": "halo.internal",
    "user": "jedi",
    "port": 22,
    "key_path": "/home/op/.ssh/halo_shell",
    "known_hosts_path": "/home/op/.ssh/halo_known_hosts"
  }
}
```

| Field | Meaning |
|---|---|
| name (key) | matches `[a-z0-9][a-z0-9-]{0,31}`; the shell addresses the remote by it |
| `host`, `user`, `port` | SSH target; `port` defaults to 22 |
| `key_path` | absolute, host-owned, regular file with mode 0600, or every verb is refused with `remote_key_invalid` |
| `known_hosts_path` | optional absolute path; absent means the broker pins the host key on first contact (`accept-new`) into `.sc-state/local/remotes/<name>.known_hosts` (directory mode 0700) |

### Value shapes

Both blocks are in a file a sandboxed shell can write, and the broker also
takes a candidate `vm` block on `/validate`. Their values become arguments of
`ssh`, `scp`, `virsh` and `ssh-keyscan` on the host, where an argument that
begins with `-` is read as an option of that command. So the broker holds
every such value to a shape at the place it builds the command, and refuses
before anything is started. A refused value is that verb's ordinary failure
(`exec_validation_failed`, `remote_config_invalid`, `init_config_invalid`,
`adopt_config_invalid`, or `ok: false` with the reason in `output`), never an
HTTP 500. `./sc vm init`, `./sc vm adopt` and `./sc remote add` apply the same
rules before they save.

| Value | Shape |
|---|---|
| `ssh_user`, remote `user` | an account name: letters and digits (of any script), `_`, `.`, `-`, `+`, and single spaces inside the name; 1 to 128 characters; no `-` at the start of the name or of a word in it (`a -b` is refused, `a-b` and `a b-c` are not: OpenSSH rejects the first itself), no space at either end. A combining mark is not a letter, so a name that needs one (some scripts have no composed form) is refused. `@`, `:`, `/`, `\`, quotes, `$ % # ; & \|`, tabs and other whitespace are refused. So `Test User` and `tést` are accepted. `ssh` takes such a name whole; `scp`, which `pull` uses, has its own narrower check on the source user, so a name with a space or a non-ASCII letter may be refused by `scp` itself on `pull` |
| `ssh_host`, remote `host` | a host name, FQDN or IPv4 address: letters, digits, `.`, `_`, `-`, starting and ending with a letter or digit. A trailing dot is not supported. An IPv6 address is not supported: `ssh` needs it bare and `scp` needs it in brackets, so no one saved value worked for every verb |
| `ssh_key_path`, remote `key_path` | a file path with no control character (newline, tab, NUL) that does not begin with `-`. It may hold spaces: `ssh` takes the value of `-i` whole |
| `known_hosts_path` (vm and remote) | the same, and also no whitespace and none of `#`, `%`, `$`, `"`, `'`, `\`. The path is passed inside `-o UserKnownHostsFile=...`, which `ssh` reads as a configuration line: a space splits it into two files, `#` after a space cuts it short, `%h` and `${VAR}` are expanded, a backslash is an escape and a lone quote makes `ssh` exit. The file the broker manages for a remote lives under the checkout, so a checkout whose path holds one of these characters needs an explicit `known_hosts_path` (`remote_known_hosts_invalid`) |
| `ssh_port`, remote `port`, `mcp_port` | a port number, 1 to 65535. A `vm` block's unusable `ssh_port` falls back to 22, as before; an unusable `mcp_port` fails `mcp up` |
| `domain` | a libvirt domain name: letters, digits, `_`, `.`, `+`, `:`, `-`, up to 128 characters, starting with a letter, digit or `_` |
| `snapshot` | the snapshot name shape, `[a-z0-9][a-z0-9-]{0,31}` |
| `libvirt_uri` | `driver:///path` for a local hypervisor (`qemu:///system`, `qemu:///session`). A URI with a transport, a host or a `?parameter` is refused: libvirt's `ext` transport and its `command` parameter name a program that `virsh` starts on the host |
| a command, a guest path | sent as given after `--`, so it is never an option; a NUL byte is refused |

The host rule is the one `./sc ts` applies to its names. The user rule is the seats' own: a tailnet user (`./sc ts`) is still a plain ASCII account name.

`./sc vm snapshot list` leaves out a snapshot whose name begins with `-` (one made outside the engine) and reports it as skipped: such a name is never handed back to `virsh`, and no engine verb can create, delete or restore one.

## Onboarding a Windows guest — two commands

Bring your own booted, licensed Windows 10 or 11 guest with a working network
and a local administrator account. Adoption is then two commands and about five
minutes.

Host prerequisites: `virsh`, `ssh-keygen`, and an **OpenSSH client 8.7 or
newer**. 8.7 is the floor because `push` and `pull` run `scp -s` to force the
SFTP protocol, which is what keeps a Windows path byte-exact; an older client
rejects `-s` and both verbs answer `scp_unsupported`. Adoption also needs the
operator's terminal for the one password prompt, or `--password-file`.

**1 — in the guest**, from an elevated PowerShell on the console:

```powershell
powershell -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol='Tls12'; irm https://raw.githubusercontent.com/jedbjorn/subfloor/<ref>/.super-coder/assets/winbox/bootstrap.ps1 | iex"
```

`<ref>` is the engine's pinned commit — the contents of `.sc-state/engine.ref`
when that file is present, else `main`. `./sc vm adopt` prints the exact line for
this install, and `--bootstrap-url <url>` overrides it for a branch under test.
The repository is public, so the guest needs only outbound HTTPS; a guest with
no internet can have the file copied in by any means and run it the same way.
The script installs and starts OpenSSH server, opens its firewall rule, makes
key and password authentication explicit, relaxes the execution policy, creates
the workspace, and prints the account name, the guest's addresses and the next
command.

**2 — on the host**:

```bash
./sc vm adopt --domain w10c-testing --ssh-user tester
```

Adopt locates the guest, waits for `sshd`, generates a host-held key and
installs it with one password prompt, turns password authentication off, pins
the guest host key, provisions the guest from `.subfloor/winbox.json`, verifies
the declared checks, writes the `vm` block, brings the broker up and takes the
baseline snapshot. Every phase is idempotent: re-running it skips what is
already satisfied, so a toolchain change is the same command again. The
password is read from the TTY (or `--password-file`), never passed on argv and
never written to disk. Without a TTY and without `--password-file` adopt
refuses up front rather than reading the password with echo on. The engine
never installs or licenses Windows itself.

Adoption reports `warnings` alongside its phases, and the commonest one is a
dos-win-mcp listener that has not appeared: the service starts at **sign-in**,
so on a guest with no interactive desktop session it is installed and correct
and has simply not started. That is a warning, not a failed adoption.
`./sc vm mcp up` reports readiness; the recovery is
`./sc vm exec -- dos-win-mcp service start`, or a console login when no desktop
session exists.

Provisioning installs dos-win-mcp from its latest release on every adoption,
upgrading in place. A fork whose guest still carries only Windows-MCP loses the
GUI tunnel until the guest is adopted again; exec, push, pull, capture and
reset are unaffected.

A declared `checks` entry is a command line run through the guest's `cmd.exe`,
so it must not contain a double quote — cmd re-parses the line and the quotes
arrive as literal characters. Put anything that needs quoting in a `.cmd` file
in the workspace and name that file instead.

`./sc vm init` remains for hand-linking a guest you prepared yourself.
`--transfer-dir` is retired: an existing script may still pass it, but the flag
is dropped with a note and the saved block never carries a transfer-directory key.

```bash
./sc vm init --domain w10c-testing --snapshot baseline \
  --ssh-host 192.168.122.50 --ssh-user tester --ssh-key-path /home/op/.ssh/vm_tester
```

The other two routes are one command each:

```bash
./sc remote add halo --host halo.internal --user jedi --key-path /home/op/.ssh/halo_shell
./sc ts init --ssh-user ops --allowed-host build-box --readonly-host blade   # tailnet route
```

### Link commands test the link

`./sc vm init`, `./sc remote add` and `./sc ts init` do three things, in this
order, and report each:

1. **Save** the block. It is durable before anything is tested.
2. **Start the broker** if it is not answering — the same `./sc vm-broker-up`
   (or `ts-broker-up`) step adoption runs, then a wait for the socket. From a
   sandbox the broker cannot be started, so the exact host command is printed
   instead.
3. **Test the link** and print pass/fail per check, with the next command to
   run for each failure:

| Command | Checks |
|---|---|
| `./sc vm init` | `domain` (libvirt knows it) · `ssh` (the guest answers with the key) · `snapshot` (the kept snapshot exists) · `toolchain` (the fork's declared `checks`; skipped when `ssh` failed) |
| `./sc remote add` | `ssh` (key path and mode, then one `echo ok` — this is also what pins the host key on first contact) |
| `./sc ts init`, `./sc ts add-host` | `daemon` · `auth` · `peer` · `ssh`, for the hosts the command names only; none named means the broker alone is checked — see the [tailnet broker](tailscale-broker.md) |

A failed check exits non-zero with `init_verify_failed` /
`remote_verify_failed` / `ts_verify_failed`, and the message says the block
**is saved**: fix the cause and re-run the same command. A sandboxed caller
runs the checks through the broker, and reports them skipped — never passed —
when the broker is not reachable.

**A powered-off guest is not a wrong link.** `./sc vm bake` leaves a seat
powered off, so re-linking a healthy seat meets a guest that cannot answer
SSH. `./sc vm init` reads the domain's power state first: when it is off, the
`domain` and `snapshot` checks still run, `ssh` and `toolchain` are reported
`not run: the guest is powered off`, and the result is
`init_guest_powered_off` rather than `init_verify_failed`. It still exits
non-zero, because SSH was not proven; the message names both ways forward —
`./sc vm start` then re-run, or `--no-verify` to link it while it is off.

`--no-verify` on any link command saves without testing the link or starting
the broker, for setting a seat up while it is offline; the result then says
`not verified`. It still reports whether the broker is already answering (one
read of the local socket) — no guest, remote or tailnet host is contacted.

`./sc remote list`, `./sc remote remove <name>`, and the GUI `PUT /vm` wizard
manage the blocks afterwards. `remotes` has no GUI surface yet.

## Routes

All JSON `{ok, ...}`. Verbs act on the saved blocks; `/validate` tests a
candidate `vm` block passed in the body.

| Method | Route | Does |
|---|---|---|
| `GET` | `/health` | liveness |
| `GET` | `/status` | read-only domain, SSH and tunnel state |
| `GET` / `PUT` | `/vm` | read / write the `vm` block |
| `POST` | `/start` | start only if off, then wait for SSH readiness |
| `POST` | `/stop` `{force?}` | `virsh shutdown`, waits for `shut off`; `virsh destroy` only with `force: true` |
| `POST` | `/restart` | graceful stop followed by start readiness |
| `GET` | `/snapshot/list` | names, creation time, current marker |
| `POST` | `/snapshot/create` `{name}` | `snapshot-create-as`; allowed in any state — a running domain gets a live internal snapshot, and a hypervisor that refuses one answers `snapshot_live_unsupported` |
| `POST` | `/snapshot/delete` `{name}` | `snapshot-delete`; refuses the configured baseline — redefine that with `/bake` |
| `POST` | `/bake` `{name?}` | graceful shutdown, then a replace-not-stack offline snapshot that becomes the new baseline; the `vm` block's `snapshot` is updated when `name` is given |
| `POST` | `/reset` `{snapshot?, running}` | `snapshot-revert` to the named or default snapshot; `running` chooses whether the domain is left running or powered off |
| `POST` | `/push` `{src, dest?}` | `scp` one file to the guest; `dest` is a guest path defaulting to `<workspace>\<basename>` |
| `POST` | `/pull` `{src, dest}` | `scp` one file from the guest into the repo or `.sc-state/local/` |
| `POST` | `/exec` `{command}` | ssh the guest → `{ok, exit, stdout, stderr}` |
| `POST` | `/capture` `{command?}` | optional exec plus a `virsh screenshot` (base64) |
| `POST` | `/mcp/up` · `/mcp/down` · `GET /mcp/status` | the GUI (dos-win-mcp) tunnel to the `vm` block's `mcp_port` |
| `GET` | `/remote/<name>/status` | SSH readiness with the broker-held key |
| `POST` | `/remote/<name>/exec` `{command}` | one command on the named remote |
| `POST` | `/remote/<name>/push` `{src, dest}` | scp one repo-contained file to the remote |
| `POST` | `/remote/<name>/pull` `{src, dest}` | scp into the repo or `.sc-state/local/` |
| `POST` | `/validate/<check>` `{vm}` | run one check (`domain`, `ssh`, `snapshot`, `toolchain`) against the CANDIDATE block in the body, before it is saved; an unknown check name is a 404 |

For both `./sc vm` and `./sc remote`, relative local paths (push source or
pull destination) start in the directory where you invoked the command,
including subdirectories of linked worktrees. The broker still enforces the
same roots and exclusions.

Guest-mutating routes share one mutation lock; a busy broker answers before
attempting the operation. Push sources must resolve inside the repo or
`.sc-state/local/`; pull destinations inside the repo or `.sc-state/local/`. An
undeclared remote name, a malformed name, a key with the wrong mode, or a path
outside those roots is refused with a structured error before any `ssh` or
`scp` runs.

Some sub-trees are carved back out of those roots, **identically for `./sc vm`
and `./sc remote`** — both resolve their local path through one helper
(`vm.transfer_path`):

| Sub-tree | Push source | Pull destination | Why |
|---|---|---|---|
| `.sc-state/local/vm/` | refused | refused | the adoption private key and the VM's pinned known-hosts file (decision #353) |
| `.sc-state/local/remotes/` | allowed | refused | the known-hosts files pinned for named remotes |
| `.super-coder/` | allowed | refused | seat bytes must not rewrite the running engine |
| `.git/` | allowed | refused | nor the repository's own object store |

A symlink aimed at any of them is refused too: the check runs on the resolved
path. This is hygiene — a key is never shipped to a seat or overwritten from
one — and it covers these directories only. A remote's `key_path` is wherever
the operator put it; keep it outside the repository.

Guest paths may be written with either separator (`C:\SubfloorTest\out.bin` or
`C:/SubfloorTest/out.bin`). The engine normalises to forward slashes on the
wire because `scp -s` speaks SFTP, where a backslash is an escape character.

## Structured errors

Every verb and route answers `{ok: false, error: {code, message}}` on failure.
Act on the code.

| Code | Meaning |
|---|---|
| `vm_not_linked` | no `vm` block exists, so a `./sc vm` verb has nothing to act on. `./sc vm-broker-up` starts nothing in this state (or is serving only `remotes`); the fix is to link a VM with `./sc vm adopt` or `./sc vm init`, not to start the broker |
| `broker_unreachable` | a seat **is** linked but the vm-broker is not answering; `./sc vm-broker-up` on the host is the fix |
| `init_guest_powered_off` | the block **is saved** and every check that works with the guest off passed, but the guest is powered off, so SSH was not tested — not a wrong link. `./sc vm start` and re-run `./sc vm init`, or pass `--no-verify` |
| `init_verify_failed`, `remote_verify_failed` | the block **is saved** but a link check failed; `error.details.checks[]` carries `check`, `ok`, `skipped`, `output` and `next` (the command to run), and `details.broker` the broker state. Re-run the link command once fixed, or pass `--no-verify` to save without testing |
| `init_write_failed`, `remote_write_failed` | the block could not be saved; nothing changed |
| `remote_not_found`, `remote_name_invalid` | the named remote is undeclared or malformed. `./sc remote` answers `remote_not_found`, not `broker_unreachable`, when the broker is down **and** the remote was never added |
| `remote_key_invalid`, `remote_config_invalid` | key path, mode, or block fields are wrong on the host; `remote_config_invalid` is also a user, host or path outside its [value shape](#value-shapes) |
| `argv_refused` | a broker verb reached a command builder with a value outside its [value shape](#value-shapes) without reporting it first. Nothing was run. Every verb reports the shape itself, so this code means an engine defect: fix the value, and report it |
| `remote_path_not_allowed` | a push source or a pull destination resolved outside the repo and `.sc-state/local/`, or inside one of the carved-out sub-trees above — for `./sc vm` and `./sc remote` alike |
| `remote_unreachable`, `remote_exec_failed` | SSH failed, or the command exited non-zero |
| `exec_failed`, `exec_validation_failed`, `exec_unavailable` | posture 1 `exec`: the guest command exited non-zero; the `vm` block is missing `ssh_host`/`ssh_user`/`ssh_key_path`, one of them is outside its [value shape](#value-shapes), or the command was empty; `ssh` itself is not installed on the host |
| `vm_busy` | another guest-mutating call holds the broker's single mutation lock; the reply names the wait budget and nothing was attempted |
| `snapshot_protected`, `snapshot_name_invalid` | a lifecycle guard tripped; the baseline is redefined with `bake`, not deleted |
| `snapshot_live_unsupported` | libvirt refused a live internal snapshot (UEFI pflash, non-migratable CPU flags); the normal case on many hosts. Checkpoint offline: `mcp down` if up, `stop`, `snapshot create <name>`, `start`; `reset <name> --running` restores it booted |
| `stop_timeout`, `reset_result_unknown` | the final state was not confirmed; read `status` |
| `adopt_guest_not_found` | no address resolved from the lease table, ARP, `--ssh-host` or the saved vm block |
| `adopt_ssh_timeout` | the guest never answered on TCP 22 inside the wait window — the bootstrap line has not run yet |
| `adopt_key_install_failed` | the password-authenticated key install did not take |
| `adopt_provision_failed` | `provision.ps1` reported a failed step |
| `adopt_verify_failed` | a declared `checks` entry or the MCP listener check failed |
| `adopt_harden_failed` | `PasswordAuthentication no` could not be set, or sshd did not come back after the restart |
| `adopt_host_key_changed` | the guest presented a different host key than the pinned one; the message names `.sc-state/local/vm/<domain>.known_hosts` and the `rm` that clears it. Expected after a guest reinstall — remove the pin and re-run adopt |
| `adopt_config_invalid` | a flag or the saved block is unusable before anything runs: no `--domain`, no `--ssh-user` and no saved block, a snapshot name outside `[a-z0-9][a-z0-9-]{0,31}`, or no TTY to read the password from and no `--password-file` |
| `adopt_block_write_failed` | the `vm` block could not be saved, or did not read back as written |
| `adopt_broker_failed` | `./sc vm-broker-up` failed, or the broker never answered after it. **The `vm` block IS written**: start the broker with `./sc vm-broker-up` and re-run adopt, which skips every satisfied phase |
| `adopt_baseline_failed` | the baseline snapshot was not taken (usually the guest did not shut down within the budget) |
| `adopt_sandboxed` | `adopt` is host-only; it needs `virsh`, `ssh-keygen`, `scp` and the operator's TTY |
| `push_failed`, `pull_failed` | `scp` itself failed; the message carries its output |
| `pull_source_invalid`, `pull_destination_invalid`, `push_source_invalid`, `push_destination_invalid` | a transfer path was empty or invalid |
| `scp_unsupported` | this host's `scp` rejects `-s` (force SFTP) — OpenSSH 8.7 or newer is the floor |
| `bake_config_write_failed` | the snapshot was baked but the `vm` block could not be updated to name it as the baseline |
| `<operation>_timeout` | generated per verb (`exec_timeout`, `push_timeout`, `bake_timeout`, …): the broker call exceeded that verb's client budget. The operation may still be running — read `status` before retrying |

## Running it (on the HOST — never in the sandbox)

```
./sc vm-broker            run the broker in the foreground (unix socket)
./sc vm-broker-up         start it backgrounded (nohup + pidfile); when nothing is linked it starts
                          nothing and says so, with the commands that link a seat
./sc vm-broker-down       stop the backgrounded broker
./sc vm-broker-sock       print the socket path
./sc vm-broker-install    supervise via a systemd --user unit (survives logout/reboot)
./sc vm-broker-uninstall  remove the systemd unit
```

`./sc launch` brings the broker up and `./sc down` stops it once a `vm` or
`remotes` block exists. A sandboxed shell reaches the same socket through the
engine bind mount and needs no SSH alias, key or known-hosts file; nothing
under `~/.config/subfloor` or `~/.ssh` is mounted.

## Client verbs

```
./sc vm adopt --domain D [--ssh-user U] [--ssh-host H] [--snapshot NAME] [--libvirt-uri URI]
              [--password-file P] [--bootstrap-url URL] [--no-provision] [--wait SECONDS] [--json]
./sc vm init [--no-verify]|status|start|stop [--force]|restart|snapshot list|create NAME|delete NAME|bake [NAME]|reset [NAME] (--off|--running)|push SRC [DEST]|pull SRC DEST|exec -- CMD|capture|mcp status|up|down
./sc vm lease status | take TASK [--for MINUTES] | give [--note TEXT]
./sc remote add NAME --host H --user U --key-path /abs [--port N] [--known-hosts-path /abs] [--no-verify] | remove NAME | list | status NAME | exec NAME -- CMD | push NAME SRC DEST | pull NAME SRC DEST
./sc vm-mcp-relay up|down|status      TCP 127.0.0.1:<vm_mcp_port> → the broker's vm-mcp.sock (run by `./sc vm mcp up`)
```

## Sharing one VM across forks

Forks whose `vm` blocks name the same libvirt domain share one host-wide lease
(`$XDG_STATE_HOME/subfloor/vm-lease/<domain>.lease`, or `$SC_VM_LEASE_DIR`).
Every broker verb that can change the guest (`start`, `stop`, `restart`,
`exec`, `push`, `pull`, `capture`, `reset`, `bake`, snapshot changes and
`mcp up`) first claims it for this fork. The broker sets the owner to the
fork's directory name, not the caller. Each claim extends the lease to at
least 60 minutes from now. `mcp up` and `lease take` default to 120 minutes.
A verb from another fork while the lease is held returns `vm_leased`, names
the holder and runs nothing.

`stop`, `reset --off` and `bake` release the lease when they succeed, and so
does `./sc vm lease give`. A lease that nobody extends expires, so a crashed
session blocks the other forks for its remaining time at most. Take a lease
explicitly for long GUI or MCP work that makes no broker calls:

```
./sc vm lease take "revit add-in QA" --for 180
./sc vm lease status
./sc vm lease give --note "clean"
```

Host tools can share the lease by reading and writing the same JSON file
(`guest`, `owner`, `task`, `since`, `expires`) under the directory's
`.mutex` flock. Each change is appended to `lease.log` in that directory.

`./sc vm bake [NAME]` is the broker route and the one shells use.
`./sc vm-bake [NAME]` is the same operation run HOST-DIRECT against libvirt in
the dispatcher's own process, with no broker in the path — the escape hatch for
when the broker is down, and the reason existing operator notes keep working.
Both are host-only for the same reason every `virsh` call is.

Every verb takes `--json` for one result object; failures carry
`{ok: false, error: {code, message}}`. `sc vm test` is gone: the fixed-target
Windows test controller and its Dev-to-Halo SSH route were retired outright
(decision #356); there is no second controller and no session token to hold.

## Skills

Grant them per shell with `sc skill grant <name> <shell>...`; all three are
opt-in (`common: false`).

- `remote_seats` — both postures, the three setup commands, the sharing rule,
  structured-error handling. Linux targets need nothing more.
- `windows_testing` — the Windows add-on: preparing a guest, the shell's
  authority over it, PowerShell exec conventions, capture, and the dos-win-mcp
  GUI transport (`observe`, `act`, `wait`, `execute_script`).
- `tailscale_diagnostics` — the tailnet route and its read-only tier for
  machines in real use; see the [tailnet broker](tailscale-broker.md).

## Limits

- A GUI surface for `remotes` — hand-run `./sc remote add` for now.
- Routing the GUI tunnel to a posture 2 remote — it stays bound to the
  `vm` block.
- Installing, licensing or activating Windows itself, unattended answer files,
  virtio driver download and VM creation. This is a bring-your-own-licence
  seat: the operator supplies a booted, licensed Windows 10 or 11 guest with a
  working network and an admin account, and the engine takes it from there.
  Guest provisioning above that line — OpenSSH, the key, the toolchain and
  dos-win-mcp — is `./sc vm adopt`'s job.
- `adopt` for Linux guests — the bootstrap is PowerShell; use `./sc vm init`.
- Multi-tenant scheduling or leases across shells — the mutation lock is the
  only concurrency control; the skill states the sharing rule.
