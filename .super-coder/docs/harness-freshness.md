---
title: Harness freshness — keeping shells on current CLIs and models
tags: [subfloor, sandbox, harness, docker, models, runbook]
date: 2026-07-26
project: subfloor
purpose: Why a shell cannot reach a model that exists, and the commands that fix it — the harness epoch, what rolls it, and what a restart does
---

# Harness freshness — keeping shells on current CLIs and models

[![Open in md-converter](https://img.shields.io/badge/Open%20in-md--converter-6b46c1?style=flat-square)](https://md-converter.designs-os.com/?url=https://github.com/jedbjorn/subfloor/blob/main/.super-coder/docs/harness-freshness.md)

## Applicability

**Posture: current operator runbook.** Applies to installed harness discovery,
refresh and runtime compatibility. Sandbox executables belong to the image;
under host runtime, inspect and refresh the host installation instead.

A missing model may reflect CLI version, stale discovery, account availability,
or route compatibility. Start with `sc harness-status` and the model resolver.
A vendor's latest CLI is not automatically a tested Subfloor baseline.

## Where harnesses actually live

**Harness executables belong to the sandbox image, never the host mount.** This
is the fact every wrong guess about this system comes from.

`./sc launch` bind-mounts harness state homes — `~/.claude`, `~/.claude.json`,
`~/.codex`, `~/.vibe`, `~/.kimi-code`, opencode's two dirs — so authentication,
sessions, goals, plugins, and other durable state survive container replacement.
The launchers must still resolve image-owned executables from
`.super-coder/Dockerfile`.

Reasons it must stay that way, each of which has already bitten someone:

- **Host binaries are not portable into the Linux container.** Mounting a host
  install can shadow the baked executable with an incompatible binary. The
  Dockerfile installs kimi to `/usr/local` for exactly this reason — its native
  home, `~/.kimi-code`, is a mounted credential directory.
- **vibe is not relocatable.** `~/.local/bin/vibe` is a script whose shebang is
  an absolute path into a host uv-managed interpreter. Mounting the binary
  without that interpreter tree gives you a dangling shebang.
- **libc baselines differ.** Linux host distributions can differ from the
  Debian container. Auth is portable JSON; native binaries are not.
- **State homes can grow packages.** Codex's installer now stores its standalone
  package under `~/.codex/packages`, inside the state tree we mount. The
  Dockerfile copies the installed executable to image-owned
  `~/.local/libexec/codex` and repoints its launcher there, so an older host
  package cannot mask a newer image package.

The cost of baking is that the CLIs are only as new as the image, and docker
serves those installer layers from cache indefinitely. Hence the epoch.

## The harness epoch

`SC_HARNESS_EPOCH` is the **cache key on the image's harness layers**. It is
referenced in the harness installation layers, so changing it re-runs the
vendor installers. It sits below the node/playwright/pip layers, so rolling
it costs the harness downloads and nothing else.

OpenCode managed installs and explicit refreshes remain pinned to **1.19.5**.
Runtime support is separate: the v1 envelope is **>=1.18.9,<1.20.0** and the
v2 protocol envelope is **>=2.6.3,<2.7.0**. Earlier v2 and 2.7+/3+ fail closed
pending protocol validation. A supported 2.6.3 installation does not require
a downgrade merely because it is v2. See [OpenCode 2 support](opencode-v2.md)
for the API routes, variant syntax and validation limits.

An ordinary engine update leaves existing host CLIs alone. Explicit host
`./sc update-harnesses` runs all installers and replaces the user-level
OpenCode binary with the managed 1.19.5 default. Sandbox rebuilds install that
same pinned default; they do not upgrade OpenCode to v2. Choose a refresh with
that effect in mind, rather than treating it as recovery for every v2 binary.

Check `./sc harness-status` in the active runtime, then run
`./sc models refresh` and `./sc models list opencode` to verify fresh routes.
Installed 2.6.3 discovery and native create/prompt/read execution were validated;
the successful minimal real-model smoke used native API polling. Patched
browser SSE, live tools, interruption and compaction remain unverified. Protocol
fixtures cover these browser contracts; 2.6.3 is not a maintained live canary.

| | |
|---|---|
| Stored at | `${XDG_CONFIG_HOME:-~/.config}/super-coder/harness-epoch` |
| Scope | **The machine**; image identity also incorporates engine build inputs |
| Value | A unique UTC token for every explicit refresh |
| Unrolled | `0` — the Dockerfile default, so an untouched machine builds exactly what it always did |
| Recorded in the image | `LABEL sc.harness_epoch`, which is how `harness-status` knows whether a build is owed |

## Commands

| Command | What it does |
|---|---|
| `./sc harness-status` / `subfloor harness-status` | Versions **inside the sandbox** + whether the image owes a rebuild |
| `./sc restart` / `subfloor restart` | Roll a fresh epoch, rebuild the image, then bounce into it |
| `./sc restart --no-build` | Deliberately reuse the existing image; no refresh and no build |
| `./sc update-harnesses` / `subfloor update-harnesses` | Sandbox: roll and rebuild without bouncing; activate that exact build with `restart --no-build`. Host runtime: run the vendor installers and fail if any update fails. |
| `./sc build --harnesses` | Same staged refresh without the rest of `update-harnesses`' output |
| `./sc build` | Ordinary rebuild — passes the **stored** epoch, so it stays cache-warm |
| `./sc update` / `subfloor update` | Marks harness layers stale as part of the update; the normal restart refreshes and activates them |

## Routine cadence

On a normal restart Subfloor runs the official installers and finishes the
image build before it tears down the running sandbox.

```
subfloor update             # update the engine floor
subfloor restart            # fresh harnesses + safe bounce
subfloor harness-status     # confirm
```

To stage the potentially slow/networked build while the old sandbox keeps
running, use `subfloor update-harnesses`, then activate that exact image later
with `./sc restart --no-build`.

## Runbook: a shell cannot reach a model that exists

**1. Ask what the sandbox is actually running.**

```
./sc harness-status
```

This probes inside the container, which is the only answer that matters. Your
host's own `claude --version` is irrelevant on the docker path — nothing mounts
it in.

**2. Inspect local route evidence.** Use `./sc models list <harness>` and
`./sc models resolve --help`. Refresh the catalogue when needed. A string
missing from a compiled binary is not proof that the model is unavailable.
Read route status and compatibility evidence before choosing a recovery.

**3. Refresh and bounce.**

```
subfloor restart            # refreshes harnesses, builds, then safely bounces
subfloor harness-status     # verify the new build is what shells got
```

**4. If the CLI is current and the model still is not offered**, it is no longer
a freshness problem — look at the model catalogue (`./sc models list claude`,
`./sc models refresh`) and then at account entitlements. `model_routes` marks
CLI-probed routes `available` and models.dev-sourced ones `advisory`. On a
sandbox install `./sc models refresh` and `resolve` run inside the running
container — route evidence is bound to the runtime shells launch in.

## Gotchas

- **A rebuilt image is not a refreshed sandbox.** Running containers keep the
  image they started with until a bounce. After a staged
  `update-harnesses`/`build --harnesses`, use `restart --no-build` to activate
  exactly that image without downloading the harnesses again.
- **Restart discards in-container installs.** `launch`/`restart` do
  `docker rm -f`, destroying the writable layer. Installing a harness inside a
  running container "works" and then evaporates at the next bounce — which is
  exactly how a fixed sandbox appears to un-fix itself. Let normal restart
  rebuild the image instead.
- **Normal restart needs the network.** It refreshes all official installers
  before teardown. If that build fails, the healthy container remains running
  and the stored epoch records that a build is still owed. Use `--no-build`
  only when deliberately pinning/reusing the existing image.
- **Host runtime updates the host CLIs.** There the host *is* the runtime, so
  `update-harnesses` runs the vendor installers against `$HOME`. A sandbox
  runtime with Docker unavailable fails the preflight instead of updating
  binaries that its shells cannot use.
- **An unlabelled image means unknown, not current.** Images built before this
  seam carry no `sc.harness_epoch`, and `harness-status` reports a rebuild owed
  rather than assuming the best.
- **A fork needs the engine change before any of this exists.** Forks get it
  through their own `./sc update`; that same update rolls their epoch.

## Several forks on one machine

Image layers can be reused across forks with matching build inputs. Each
container retains its original image until replaced; forks with different
engine inputs may use different image identities. A normal restart requests
fresh harness installation before replacing that fork's running container.

To see the fleet's drift at a glance:

```
for c in $(docker ps --format '{{.Names}}' | grep '^sc-'); do
  printf '%-18s ' "$c"; docker exec "$c" claude --version 2>/dev/null | head -1
done
```

Containers running an older image report older CLIs until each is restarted.
That is expected, not a fault — restarts are per-fork and kill live sessions, so
they stay an operator decision.

## Why the regression was invisible

Worth keeping in mind when judging a future report. Before `harness-status`
existed, **nothing anywhere printed the harness CLI version**. The picker and the
model catalogue show aliases (`opus`, `sonnet`); the launch banner showed ports.
A sandbox one release behind a new model looked identical to a current one, and
three separate commands (`update`, `update-harnesses`, `restart`) each reported
success while changing nothing a shell could see. Normal restart now expires
the installer layers; `./sc launch` names the Claude build in its banner, and
`harness-status` answers the rest.
