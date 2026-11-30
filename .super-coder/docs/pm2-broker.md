# pm2 broker

**Posture: current operator runbook.** Applies to a fork with this optional
host broker configured. Host setup and lifecycle belong to its authorized
operator; Planner supplies fork-local shell guidance. Example names, ports and
application tables below are illustrative and do not grant access to another
fork. Exact CLI syntax remains in `sc help --all` and verb help.


The host-side authority that lets a sandboxed shell observe + manage the host's
pm2-supervised app stack without holding any host access. Third sibling of the
[VM and remotes broker](remote-seats.md) and the
[tailnet broker](tailscale-broker.md); same shape, different backend.

Upstreamed from a fork's deploy-confirmation gap
([super-coder#254](https://github.com/jedbjorn/subfloor/issues/254)): an
admin shell mandated to own its fork's infra could not see or bounce the pm2
stack it was responsible for.

## Why a broker, not pm2-in-the-container

A fork's shells run inside the sandbox container (`.super-coder/Dockerfile`):
no pm2 binary, and the host publishes its ports on `127.0.0.1` only — even a
read-only `curl host:8000/health` has no route. Isolation is deliberate. But an
admin/devops shell still needs the live-app half of its job: is the stack up,
did the deploy take, what do the error logs say, bounce the process that loaded
stale code. Two ways to give it that:

1. **Put pm2 / a host route in the container.** Rejected. The pm2 daemon is
   effectively arbitrary host code execution (`pm2 start <anything>`), and
   opening the host port bind widens every fork's network surface whether or
   not it uses pm2.

2. **A host-side broker over a unix socket.** Chosen. pm2 and the app stay on
   the **host**; the broker exposes whitelisted verbs over a unix socket in the
   bind-mounted engine dir; the container `curl`s the socket and holds nothing.
   As with VM and tailnet clients using their host brokers: one host process holds the capability so nothing downstream
   needs it.

The socket transport is filesystem-namespace, not network-namespace, so it works
from the container with **no route, no firewall, no new host surface**. It is
fs-perm gated (0600) — reachable only by processes sharing the bind mount.

## Scoping: declared processes only

Like the tailnet (N hosts), a pm2 daemon supervises N processes — some of them
none of the fork's business. So every verb, **including `status`**, is
fail-closed on the `pm2` block's `processes` allowlist: the sandbox sees and
acts on what the fork declared, and cannot enumerate the host's process table.
Empty/absent list denies all.

Lifecycle verbs are tiered:

- `restart` — allowlist only. It is the deploy verb (bounce a process so it
  runs what `make deploy` put on disk) and it heals; pm2 brings the process
  straight back.
- `stop` / `start` — allowlist **plus** `"allow_lifecycle": true`. A stopped
  app is an outage; that surface is an explicit second opt-in.
- `delete` — not a verb. Removing a process from supervision is topology
  change, not operation; it stays host-side with the operator.

## Link config — the `pm2` block

Lives under the `pm2` key of the host-private broker policy
(`scripts/broker_policy.py`, decision #479): `broker-policy.json` in the
engine-ops private directory, named from the checkout's own path, outside every
sandbox mount, owner-only. Only the host operator sets it, in a host terminal:

```
./sc broker-policy set pm2 '{"processes": ["myapp-api"], "health_url": "http://127.0.0.1:8000/health"}'
./sc broker-policy show pm2
./sc broker-policy clear pm2
```

The sandbox can neither read nor change it, and no broker or review-server
route writes it. A `pm2` block left in `.super-coder/instance.json` by an older
engine is **not** used until the operator reviews it and runs
`./sc broker-policy adopt pm2` and then `./sc broker-policy adopt pm2 --yes <digest>` with the digest the review printed (only that exact block is saved, so a block changed after the review is refused) (it stays in place so a rollback still
finds it). `set` and `adopt` refuse a malformed block: `processes` must be a
list of names, `health_url` an `http(s)://` URL, `pm2_bin` a string,
`allow_lifecycle` a boolean. Every write also refuses a `pm2_bin` (and in the other services `tailscale_bin`, `broker_python`, `dsn_env_file`) whose real path lies in the checkout or any other place a sandbox of this install can write; each must be an absolute path as written (a broker does not expand `~` and may run from the checkout), except that `pm2_bin`/`tailscale_bin` may be a bare command name, resolved on the broker's own `PATH`. It holds **no secret material**:

```json
"pm2": {
  "processes": ["myapp-api", "myapp-ui"],
  "health_url": "http://127.0.0.1:8000/health",
  "pm2_bin": "pm2",
  "allow_lifecycle": false
}
```

| Field | Meaning |
|---|---|
| `processes` | the pm2 process names this fork may see + act on (fail-closed scoping) |
| `health_url` | the app's local health endpoint — curled **host-side** by the broker (optional) |
| `pm2_bin` | path/name of the pm2 CLI (default `pm2`) |
| `allow_lifecycle` | opt-in for `stop`/`start` (default `false`; `restart` is always available) |

## Routes

All JSON `{ok, ...}`. Every route acts on the operator's **saved** `pm2`
policy; nothing a caller sends chooses the pm2 binary, the health URL or the
processes. With no policy saved, every verb refuses and runs nothing, naming
the `adopt` step when an unconfirmed `instance.json` block exists.

| Method | Route | Does |
|---|---|---|
| `GET` | `/health` | liveness (of the broker, not the app) |
| `GET` | `/pm2` | read the saved `pm2` policy |
| `PUT` | `/pm2` | refused: `403 {error: policy_host_only}`; nothing is written |
| `GET` | `/status` | parsed `pm2 jlist` → `{processes: [{name, status, pid, uptime_s, restarts, cpu, memory}], missing}` — declared processes only |
| `GET` | `/app-health` | curl `health_url` host-side → `{ok, code, body}` |
| `POST` | `/logs` `{proc, lines?}` | tail one process's out+err logs (capped 1000 lines) |
| `POST` | `/restart` `{proc}` | `pm2 restart` → `{ok, exit, stdout, stderr}` |
| `POST` | `/stop` / `/start` `{proc}` | same, gated by `allow_lifecycle` |
| `POST` | `/validate/{check}` | one live setup check of the saved policy: `daemon` · `procs` · `health`. A body carrying a candidate `pm2` block is refused, `403 policy_host_only` |

## Running it (on the HOST — never in the sandbox)

`pm2_broker.py` refuses to start under `SC_SANDBOX`. Same supervision model as
its siblings: `./sc launch` brings it up (and `./sc down` stops it)
automatically when a stack is linked, so it tracks the sandbox lifecycle.

```
./sc pm2-broker            run the broker in the foreground (unix socket)
./sc pm2-broker-up         start it backgrounded (nohup + pidfile); self-skips if unlinked/up
./sc pm2-broker-down       stop the backgrounded broker
./sc pm2-broker-sock       print the socket path
./sc pm2-broker-install    supervise via a systemd --user unit (survives logout/reboot)
./sc pm2-broker-uninstall  remove the systemd unit
```

A shell in the container reaches it exactly like the other brokers:

```bash
SOCK="$(./sc pm2-broker-sock)"
curl -s --unix-socket "$SOCK" http://pm2/health
curl -s --unix-socket "$SOCK" http://pm2/status
curl -s --unix-socket "$SOCK" http://pm2/restart -d '{"proc":"myapp-api"}'
```

## Limits

- **GUI wizard** for the `pm2` link — `GET /api/pm2` reads the policy and
  `POST /api/pm2/validate/{check}` checks it; `PUT /api/pm2` is refused
  (decision #479), so a form can show and test the policy, never set it.
- **`sc pm2 <verb>` CLI passthrough** — the skill curls the socket directly,
  matching how configured fork-local clients consume their brokers; a passthrough
  would be a second client for the same verbs.
- **`delete` / ecosystem edits** — supervision topology stays host-side.
- **Log streaming/follow** — verbs return; tails are capped. Re-poll instead.
