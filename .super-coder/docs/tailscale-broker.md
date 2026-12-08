# Tailnet broker

**Posture: current operator runbook.** Applies to a fork with this optional
host broker configured. Host setup and lifecycle belong to its authorized
operator; Planner supplies fork-local shell guidance. Example names, ports and
application tables below are illustrative and do not grant access to another
fork. Exact CLI syntax remains in `sc help --all` and verb help.


The host-side process that lets a shell run commands on declared tailnet
hosts through the host's own Tailscale node. Sibling of the
[VM and remotes broker](remote-seats.md); same shape, different backend.

## What matters is the machine, not the route

The tailnet is a **transport**. What a shell may do is decided by the **class
of machine** at the other end:

| Class | Examples | Posture | How it is declared |
|---|---|---|---|
| Test seat | a VM kept for testing, including one that travels with the owner and is only reachable over the tailnet | Disposable and **not protected**. A mistake costs a snapshot restore, so a shell may run anything there and reset it to the kept snapshot without asking. Refreshing a shared snapshot is the owner's call (decision #434). | `allowed_hosts` |
| Machine in real use | the owner's workstations, servers, production | No undo, so shells get read-only diagnostics. | `readonly_hosts` |

Reaching a test seat over the tailnet is an ordinary, allowed use of this
broker — the route does not make a seat any more or less disposable.

The read-only tier is a precaution against accidents, not a statement of
distrust: these guards are confusion rails, not containment (decisions #427,
#428). This page describes only what is actually enforced:

- **Enforced by the broker:** `exec` is refused for a host the `ts` block does
  not declare, and a `readonly_hosts` entry accepts only the diagnostic
  command table below.
- **Not enforced by the broker:** anything a process does outside it. A
  bare-metal shell runs as the operator's own account, where the `tailscale`
  CLI is in reach; nothing in the engine stops it being run directly.
- **What actually protects a real machine:** the tailnet policy (the ACL/SSH
  policy JSON in the Tailscale admin console). Which node may open an SSH
  session to which machine, as which user, is decided there. Keep real
  machines out of reach of the node's SSH grants, or grant a low-privilege
  user, if the read-only table is not enough for them.

> Canonical architecture decision: the host-side-broker-over-in-container choice
> is recorded in CC's `shell_decisions` (the substrate's memory DB). This doc is
> the repo-facing mirror, not the source of record.

## Why a broker, not tailscale-in-the-container

A fork's shells run inside the sandbox container (`.super-coder/Dockerfile`): no
ssh, no host network path, bound to `sc-net`/127.0.0.1 only — isolation is
deliberate. A devops shell still needs to reach hosts over the tailnet. Two ways
to give it that:

1. **Bake `tailscaled` into the image.** Rejected. It would (a) put a reusable
   **tailnet node credential inside every fork's sandbox** (`tailscaled.state`),
   and (b) require `CAP_NET_ADMIN` + `/dev/net/tun` to bring up the interface — a
   real isolation regression for every fork, whether or not it uses tailscale.

2. **A host-side broker over a unix socket.** Chosen. `tailscaled` + the tailnet
   identity stay on the **host** (already `tailscale up`, authenticated once).
   The broker exposes verbs over a unix socket in the bind-mounted engine dir;
   the container `curl`s the socket and holds nothing. As with the typed VM
   client using `vm-broker`, the credential has one home: it is never copied
   into a container or a fork.

The socket transport is filesystem-namespace, not network-namespace, so it works
from the container with **no route, no firewall, no new host surface**. It is
fs-perm gated (0600) — reachable only by processes sharing the bind mount.

## Two tiers of declared hosts

A tailnet has many hosts, so the loop verbs are parameterized by
`{host, command}` rather than acting on one saved target, and the broker
refuses `exec` for any host the `ts` block does not declare (fail-closed), so
a mistyped or guessed name never reaches a machine nobody listed. Declared
hosts come in two tiers, one per class above:

- `allowed_hosts` — test seats: unrestricted exec as the host's user.
- `readonly_hosts` — machines in real use: implicitly allowed, but `/exec`
  accepts only the fixed diagnostic verb table below (decision #354). A host
  in both lists is read-only.

## Link config — the `ts` block: `allowed_hosts` and `readonly_hosts`

Lives under the `ts` key of the host-private broker policy
(`scripts/broker_policy.py`, decision #479): `broker-policy.json` in the
engine-ops private directory, named from the checkout's own path, outside every
sandbox mount, owner-only. Only the host operator sets it, with the verbs below
in a host terminal; the sandbox can neither read nor change it, and no broker
or review-server route writes it. A `ts` block left in `.super-coder/instance.json`
by an older engine is **not** used until the operator reviews it and runs
`./sc broker-policy adopt ts` and then `./sc broker-policy adopt ts --yes <digest>` with the digest the review printed (only that exact block is saved, so a block changed after the review is refused) (it stays in place so a rollback still finds
it). It holds **no secret material** — the host node's identity is the credential
and it never leaves the host:

```json
"ts": {
  "ssh_user": "tester",
  "allowed_hosts": ["build-box", "deploy-target"],
  "readonly_hosts": ["blade"],
  "ssh_users": {"deploy-target": "deploy"},
  "tailscale_bin": "tailscale"
}
```

| Field | Meaning |
|---|---|
| `ssh_user` | default remote user for `tailscale ssh` (`user@host`) |
| `ssh_users` | optional `{host: user}` map: that host's own remote user, overriding `ssh_user`. Absent on a block that never needed it; a host without an entry uses `ssh_user` |
| `allowed_hosts` | the tailnet hosts this fork may `exec` against without restriction (fail-closed scoping) |
| `readonly_hosts` | hosts limited to the diagnostic verb table; implicitly allowed |
| `tailscale_bin` | path/name of the tailscale CLI (default `tailscale`) |

Write it with the client, not by hand:

```bash
./sc ts init --ssh-user tester --allowed-host build-box --readonly-host blade
./sc ts add-host deploy@deploy-target      # one more test seat, with its own user
./sc ts add-host blade2 --readonly         # one more machine in real use
./sc ts remove-host build-box              # stop declaring one host
```

- **Hosts are added, never dropped as a side effect.** `init` folds the hosts
  it is given into the saved lists and reports `hosts.added`, `hosts.kept` and
  `hosts.removed`. Pass `--replace-hosts` to replace each list that is named
  (the behaviour `init` had before); the hosts it drops are listed in
  `hosts.removed`. `add-host` and `remove-host` change one host and nothing
  else.
- **`[USER@]HOST`** on `--allowed-host`, `--readonly-host` and `add-host`
  records that host's own user in `ssh_users`.
- **Names are validated wherever a block is written** — these verbs and
  `./sc broker-policy set|adopt ts` alike. A host is a tailnet machine name, MagicDNS name or IPv4
  address (`[A-Za-z0-9._-]`, starting and ending alphanumeric); a user is a
  plain account name (`[A-Za-z0-9_.-]`, not starting with `.` or `-`).
  Neither may begin with a dash: both become one argument of `tailscale ssh`,
  where a leading dash would be read as an option. A bad name is refused with
  `host_invalid` (client) or `ts_block_invalid` (any write) and nothing is
  saved; `exec` also refuses a bad name that reached the file by hand edit.
- **Tiers only tighten.** Naming an allowed host read-only moves it to
  `readonly_hosts`. Naming a host that is read-only in the saved block as
  allowed is **refused** — by `init` and `add-host` alike, with
  `host_is_readonly` — and a refused command changes nothing: no list, no
  per-host user, nothing else it named. Loosening a host is two deliberate
  commands: `remove-host`, then `add-host`.
- **No host is ever saved in both tiers.** Every write drops a read-only host
  from `allowed_hosts`. A block that already lists one in both (a hand edit)
  is read as read-only, so replacing `readonly_hosts` removes that host
  instead of leaving it behind as allowed.
- **The link is tested when it is declared.** `init` and `add-host` save the
  block, start the broker if it is not answering (on the host; from a sandbox
  they print the exact command instead), then test **only the hosts the
  command named**: `daemon`, `auth`, then `peer` and `ssh` for those hosts,
  with pass/fail per check and the next command for each failure. A check
  that depends on a failed one is reported skipped, not failed again. A
  command that names no host (`./sc ts init --ssh-user X`) probes nothing on
  the tailnet — it checks the broker only and says so — so it never opens a
  session to every machine in real use and never fails because one of them is
  asleep. To test a host that is already declared, repeat `add-host` for it.
  A failed check exits non-zero with `ts_verify_failed` and `saved: true` —
  the block **is** saved, so fix the cause and re-run.
- **`--no-verify`** saves without testing the link or starting the broker,
  for offline setup. It still reports whether the broker is already answering
  (one read of the local socket); nothing is sent to any tailnet host.
- Every command writes only the `ts` block and keeps values it was not given.

## Read-only tier

For a host in `readonly_hosts` the broker accepts a command only when its first
tokens match `READONLY_COMMANDS` in `ts.py` (kept as data so a test can
enumerate it), the string contains none of `; & | > < $ \` ( )`, a newline or a
carriage return, and `sudo` appears nowhere:

| Verb | Permitted forms |
|---|---|
| `systemctl` | `status`, `is-active`, `list-units`, `list-timers` |
| `journalctl` | any flags except `--vacuum*` and `--rotate` |
| `pm2` | `status`, `list`, `describe`, `logs --nostream` |
| `docker` | `ps`, `logs`, `inspect`, `stats --no-stream`, `images` |
| host facts | `df`, `free`, `uptime`, `ps`, `ss`, `ip`, `nproc`, `hostname`, `whoami`, `id` |
| files | `ls`, `stat`, `cat`, `head`, `tail`, `du` |

Anything else returns `{ok: false, error: "readonly_refused", token: "<what>"}`
naming the offending token. A host only in `allowed_hosts` is not checked
against the table. The table is enforced inside the broker and nowhere else:
the `tailscale_diagnostics` skill tells the shell that it never reaches a
read-only host with `tailscale` or `ssh` directly and that a refusal is a
stop, and that instruction — not a mechanism — is what keeps a bare-metal
shell on the broker path. Device-side enforcement on the target is deferred,
not rejected.

## Exit status

`exit` is the exit status of the command itself, as the remote side reports
it. It is not the return code of `tailscale ssh`, which cannot be trusted on
every host: a macOS node's Tailscale SSH server runs the command under
`login(1)`, and `login` exits 0 whatever the command returned, so every
command on such a host used to come back as `exit: 0`.

The broker therefore sends the command inside a small wrapper. The wrapper
runs the command and then prints one trailer line as the last thing on stdout,
`sc-ts-exit:<nonce>:<status>`. The broker reads the status from that line and
removes the line, so `stdout` and `stderr` are what the command wrote.

- The nonce is random per call. Output that only looks like a trailer is left
  in `stdout` and cannot set the status. This guards against accident, not
  against the caller, who chooses the command and so its status anyway.
- With no trailer there is no proof, and the result is a failure:
  `{ok: false, exit: -1, error: "exit_status_unknown", message,
  transport_exit, stdout, stderr}`. `transport_exit` is what `tailscale ssh`
  returned; `stdout` and `stderr` hold whatever arrived. This is what a
  refused or dropped session looks like, and also a host whose login shell
  cannot run the wrapper.
- A command killed by a signal reports `128 + signal` (137 for `SIGKILL`).
- The timeout (`exit: 124`) and a missing `tailscale` binary (`exit: 127`) are
  reported by the broker itself, as before.
- The read-only table is applied to the command the caller sent, never to the
  wrapper.
- A command that begins with `-` is sent to the remote side like any other.
  The ssh client that `tailscale ssh` runs keeps reading options after the
  destination, so the broker never lets a caller's text start an argument:
  the wrapper begins with fixed text, and the one function that builds the
  argv refuses a remote string that begins with a dash and a host or user
  name that is not a valid name.
- The wrapped command must fit in one argument of `tailscale ssh`: 131072
  bytes on Linux. The wrapper holds the command twice and quotes it, so it is
  2 to about 11 times the command's length plus about 450 bytes (a plain
  command can be about 65,000 bytes; every single quote or backslash costs
  more). A longer one is refused: `{ok: false, exit: -1, error:
  "command_too_long"}`. Put the long part in a file on the host and run that.

The remote login shell still interprets the command. The wrapper is two
lines that `sh`, `bash`, `zsh` and `fish` all parse:

| Login shell | How the command runs |
|---|---|
| `sh`, `bash`, `zsh`, `dash` | in a subshell of that same login shell (`( eval '<command>' )`). It starts with the shell options, functions, variables, `$0`, `$?`, `$$` and `$PPID` the bare command had, and what the command sets itself works as it did bare: `set -e` stops it at the first failure, `pipefail` and an `ERR` or `EXIT` trap behave the same. An `exit` or `exec` in the command ends only the subshell |
| `fish` | in a child of the same `fish` binary (`fish -c '<command>'`, with `-l` when the outer shell is a login shell), which reads the same `config.fish`. `fish` has no subshell, so the command is one process deeper (`$fish_pid` differs) and the config has been read twice |
| anything else (`csh`, `nu`, …) | not supported and not tested: the wrapper is not expected to run there, and with no trailer every `exec` reports `exit_status_unknown` |

Differences from the bare command on `sh`/`bash`/`zsh` that a caller can see:

- A syntax error is reported by `eval` instead of `-c` in the shell's
  message (and exits 1 instead of 2 in bash 3.2, the `/bin/bash` of macOS),
  and `bash` prints its usual `Killed` line when the command dies by a
  signal.
- The command is in a subshell: `$BASH_SUBSHELL` / `$ZSH_SUBSHELL` is 1, and
  `$PIPESTATUS` / `$pipestatus` holds `0` instead of being empty before the
  command's first pipeline.
- `$$` is still the login shell, which is now the wrapper and not the
  command. `kill $$` therefore ends the wrapper while the command runs on;
  no trailer is printed and the result is `exit_status_unknown`.
- A trap the login shell's startup files set: an `EXIT` trap still runs, after
  the command; in `bash` an `ERR` trap set there is not inherited by the
  subshell.
- A login shell whose startup files turn on `nounset` fails every command at
  the wrapper's `$FISH_VERSION` test, and one that turns on `errexit` exits
  before the trailer when the command fails. Both report
  `exit_status_unknown`; neither can report success.

The `ssh` link check uses the same wrapper, so `./sc ts add-host` fails for a
host whose status cannot be read instead of leaving that for the first
`exec`.

When no status comes back, the return code of `tailscale ssh` decides what
`exec` and the link check say, and they say the same thing:

- **255** is what ssh itself exits with when the session could not be set up
  or was cut off (refused, unreachable, denied by the tailnet policy). The
  message says the session failed, and the link check keeps its advice about
  the tailnet policy.
- **Anything else** (0, 1, 2, 127, ...) has two possible causes that the code
  cannot tell apart, so the message names both and says to read stderr:
  either the login shell on that host is not sh, bash, zsh or fish, or
  `tailscale` itself failed before a session started (tailscaled not running,
  no ssh client on the host, a usage error). A macOS node returns 0 for every
  session; any other host passes its login shell's own status through, so a
  shell that cannot run the wrapper shows up as 1 or 2. The link check
  carries `error: "exit_status_unknown"` and its `next` names both fixes.

## Routes

All JSON `{ok, ...}`. Every route acts on the operator's **saved** `ts` policy
+ a caller-named host; nothing a caller sends chooses the binary, the hosts or
the users. With no policy saved, every verb refuses and runs nothing.

| Method | Route | Does |
|---|---|---|
| `GET` | `/health` | liveness |
| `GET` | `/ts` | read the saved `ts` policy |
| `PUT` | `/ts` | refused: `403 {error: policy_host_only}`; nothing is written |
| `GET` | `/status` | `tailscale status --json` → self + peers summary |
| `POST` | `/exec` `{host, command, timeout?}` | `tailscale ssh` → `{ok, exit, stdout, stderr}`, where `exit` is the command's own status ([Exit status](#exit-status)); on a `readonly_hosts` entry, off-table input → `{error: readonly_refused, token}`; status not established → `{error: exit_status_unknown}` |
| `POST` | `/validate/{check}` `{hosts?}` | one live setup check of the saved policy: `daemon` · `auth` · `peer` · `ssh`; `hosts` narrows `peer`/`ssh` to the named declared hosts (without it `ssh` probes the first declared host). A body carrying a candidate `ts` block is refused, `403 policy_host_only` |

## Running it (on the HOST — never in the sandbox)

`ts_broker.py` refuses to start under `SC_SANDBOX`. Same supervision model as
vm-broker: `./sc launch` brings it up (and `./sc down` stops it) automatically
when a tailnet is linked, so it tracks the sandbox lifecycle.

```
./sc ts-broker            run the broker in the foreground (unix socket)
./sc ts-broker-up         start it backgrounded (nohup + pidfile); when no tailnet is linked it
                          starts nothing and says so, with the command that links one
./sc ts-broker-down       stop the backgrounded broker
./sc ts-broker-sock       print the socket path
./sc ts-broker-install    supervise via a systemd --user unit (survives logout/reboot)
./sc ts-broker-uninstall  remove the systemd unit
```

## Client verbs

Shells use the typed client instead of raw socket routes:

```bash
./sc ts status                          # backend state, self, peers
./sc ts exec build-box -- uptime        # one command; policy-checked on readonly_hosts
./sc ts exec blade -- journalctl -u app --since -1h
./sc ts init --ssh-user tester --allowed-host build-box --readonly-host blade
./sc ts add-host [USER@]HOST [--readonly] [--no-verify]
./sc ts remove-host HOST
```

`init`, `add-host` and `remove-host` are described under
[Link config](#link-config--the-ts-block-allowed_hosts-and-readonly_hosts).
Each verb prints one JSON object and exits non-zero on `ok: false`. The socket
is still there for liveness checks (`curl -s --unix-socket "$(./sc
ts-broker-sock)" http://ts/health`), and a sandboxed shell reaches it through
the engine bind mount exactly like the VM broker.

## Error codes

The `error` field of a failed result. Act on the code.

| Code | Meaning | Next |
|---|---|---|
| `ts_not_linked` | no `ts` policy is saved, so there is nothing for the broker to serve — `./sc ts-broker-up` starts nothing in this state | `./sc ts init --ssh-user <user> --allowed-host <host>` |
| `broker_unreachable` | a tailnet **is** linked but the broker is not answering; the result names the operation, the transport error and `start_command` | `./sc ts-broker-up` on the host |
| `ts_verify_failed` | the block is saved (`saved: true`) but a setup check failed; `verify.checks[]` carries `check`, `ok`, `skipped`, `output` and `next` | the `next` of each failed check |
| `ts_write_failed` | the block could **not** be saved; the previous policy is still in effect | read the message; the policy store must be writable by the operator |
| `policy_unavailable` | the policy store cannot be reached from here — always the case in the sandbox | run the command in a host terminal |
| `policy_host_only` | a broker or review-server route was asked to write the policy or check a candidate block | the host operator uses the CLI verbs above |
| `host_not_declared` | `remove-host` named a host in neither list; nothing changed | `./sc ts init` output or `GET /ts` lists the declared hosts |
| `host_is_readonly` | `init --allowed-host` or `add-host` named a host that is read-only in the saved block; nothing changed (`host` names it) | `./sc ts remove-host <host>`, then `add-host` |
| `host_invalid` | a `[USER@]HOST` argument or `--ssh-user` is not a valid name (see the rules above); nothing changed | fix the argument |
| `ts_block_invalid` | a block being written carries an invalid host or user name; nothing was saved. Also how a client verb reports an invalid entry already in the file | fix the name; a bad saved entry is dropped with `./sc ts remove-host -- <entry>` |
| `readonly_refused` | `exec` on a `readonly_hosts` entry used input outside the diagnostic table; `token` names what was refused | a refusal is a stop, not something to rephrase around |
| `exit_status_unknown` | `exec` reached `tailscale ssh` but the command's exit status did not come back (`exit: -1`); `transport_exit` is the return code of `tailscale ssh` and `message` says so in words. The command may or may not have run. Also the `error` of a failed `ssh` link check when no status came back and `tailscale ssh` did not return 255: either the login shell on that host is not sh, bash, zsh or fish, or `tailscale` itself failed before a session started | read `stderr` for the transport's own error; do not treat the command as having succeeded. With `transport_exit: 255` the session failed and `stderr` has the reason; with any other value either the login shell on that host is not supported or `tailscale` itself failed before a session, and `stderr` says which. See [Exit status](#exit-status) |
| `command_too_long` | `exec` could not start `tailscale ssh` because the wrapped command does not fit in one argument (`exit: -1`); nothing ran | send a shorter command: put the long part in a file on the host. See [Exit status](#exit-status) |

A refused `exec` for an undeclared host answers `{ok: false, exit: -1,
stderr: "host '<h>' is not in allowed_hosts or readonly_hosts"}` with no
`error` code.

## Limits

- **GUI wizard** for the `ts` link — not built. Link from the CLI with
  `./sc ts init` / `./sc ts add-host`. `GET /api/ts` reads the policy and
  `POST /api/ts/validate/{check}` checks it; `PUT /api/ts` is refused
  (decision #479), so a form can show and test the policy, never set it.
- **`/push`** (artifact transfer over the tailnet) — `exec` closes the primary loop.
- **`tailscale up` / node provisioning** from the broker — stays **link-only**, like
  vm; the operator authenticates the host node once.
- Device-side read-only enforcement (an observer account or Tailscale SSH
  ACLs) is not set up by the engine — deferred by decision #354. What the
  engine enforces today is the broker's command table; what protects a real
  machine beyond that is the tailnet policy the owner maintains.
