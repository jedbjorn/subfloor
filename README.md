---
title: Subfloor
tags: [substrate, shells, agentic-coding, harness-agnostic]
date: 2026-09-07
project: subfloor
purpose: Product overview and installation entry
---

[![tests](https://img.shields.io/github/actions/workflow/status/jedbjorn/subfloor/tests.yml?style=flat-square&label=tests)](https://github.com/jedbjorn/subfloor/actions/workflows/tests.yml)
[![Recorded Git clones since Nov 13, 2026](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fjedbjorn%2Fsubfloor%2Fclone-traffic%2Fcounts.json&query=%24.total&label=clones%20since%20Nov%2013%2C%202026&color=blue&style=flat-square)](https://github.com/jedbjorn/subfloor/blob/clone-traffic/counts.json)
[![Unique cloners in the last 14 days](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fjedbjorn%2Fsubfloor%2Fclone-traffic%2Funique-cloners.json&query=%24%5B%27subfloor%27%5D.unique_cloners_14d&label=unique%20cloners%20%2814d%29&color=blue&style=flat-square)](https://github.com/jedbjorn/subfloor/blob/clone-traffic/unique-cloners.json)
[![license: MIT](https://img.shields.io/badge/license-MIT-6b46c1?style=flat-square)](LICENSE)
[![Installer downloads](https://img.shields.io/github/downloads/jedbjorn/subfloor/subfloor-bootstrap.tar.gz?displayAssetName=false&label=installer%20downloads&style=flat-square)](https://github.com/jedbjorn/subfloor/releases)

# Subfloor

## Overview

**An AI development team that stays with your repository.** Subfloor gives
agents durable identity, memory, specifications and handoffs, then runs them
through your coding harness. Install it into an existing Git project and work
with a standing team from the terminal or local browser UI.

**[Website](https://subfloor.designs-os.com) · [Quick start](docs/quick-start.md) · [User and operator guide](docs/README.md) · [Promo film](https://www.youtube.com/watch?v=1mCHFYCI7LI)**

![Subfloor terminal demo: select a shell and harness, then enter its session](https://raw.githubusercontent.com/jedbjorn/subfloor/main/docs/demo.gif)

_Recorded with an earlier roster that included a since-removed map shell; a fresh install now seeds nine shells._

## What you get

- **A standing team.** A fresh installation seeds nine shells: two Planners,
  four Developers, two Reviewers and one Admin. Their memory and decisions
  survive sessions. Five flavors are available, including DevOps. Git hooks
  keep the repository map current without a dedicated shell.
- **Durable browser conversations.** Chats keeps message history, queues,
  exact session resume, Stop/Close controls and read-only Diff review.
  [Continue a conversation](docs/README.md#browser-conversations).
- **Sprints v2.** Have a Planner prepare independent work lanes, choose routes
  and assign reviewers. Arm the Sprint to authorize coordinated execution,
  monitor its Board, and follow review through authorized merge and cleanup.
  [Run a Sprint](docs/README.md#sprints).
- **Five harness adapters.** Claude Code, Codex, OpenCode, Mistral Vibe and
  Kimi Code share the same shell context. Supported surfaces differ by adapter;
  the current picker and route checks show what is available.
  [Harnesses and models](docs/README.md#harnesses--models).
- **Guarded worktrees.** Developers work on branches in separate worktrees.
  Outside an armed Sprint, a merge needs your explicit directive naming the PR;
  inside one, the owning Developer needs live authorization under your recorded
  Sprint grant. [The development loop](docs/README.md#the-loop).
- **Recoverable lifecycle.** Update the engine in place, roll back a bad
  engine/DB pair, or remove Subfloor through its guarded lifecycle. Private
  instance state stays separate from your project history.
  [Maintain an installation](docs/README.md#update-a-fork).

Subfloor owns the team's context and coordination; the harness owns the model,
tools and agent loop. The ten-tab Review GUI gives you a local view of both
ongoing work and durable records.

## Install

The Linux steps below use Arch Linux (including CachyOS) or Ubuntu LTS, Git, curl,
Python 3.14.x with `sqlite3`, and a reachable Docker daemon for the default sandbox.
Select `./sc install --runtime host` for the systemd-supervised Linux host runtime.
On Apple Silicon macOS, Subfloor runs on the host runtime only; see the [macOS CLI quick start](docs/macos-quick-start.md).
On Windows, use a Linux VM and keep the checkout on guest storage.
Set `SC_PYTHON` to an absolute interpreter path if needed.
Claude Code 2.1.304 or later is the supported minimum; older versions are not
supported (and are not blocked).

For a tagged installation, open [Subfloor releases](https://github.com/jedbjorn/subfloor/releases) and follow the install command for your chosen version. GitHub counts downloads of the attached bootstrap.

To install from the development branch, run these commands from your own host terminal:

```bash
cd your-repo
git remote add -t main super-coder https://github.com/jedbjorn/subfloor.git
git fetch super-coder
git checkout super-coder/main -- .super-coder sc
./sc install
git add -A && git commit --no-verify -m "chore: install subfloor"
# Open a new bash, fish or macOS zsh session to load the subfloor function.
# In other shells (including Linux zsh), use ./sc launch and ./sc enter
# from the repo root.
subfloor launch
# Sign in to your chosen harness on the host before entering.
subfloor enter
```

The installer prompts for your operator username and seeds the team. It
installs missing harness CLIs; account sign-in remains yours. The bootstrap
commit above is an operator-owned exception on the default branch because
installation has already activated the branch guard. Subsequent shell work
uses feature branches.

Follow the **[quick start](docs/quick-start.md)** for harness sign-in, the first
Planner session, and your first reviewed PR. Use
`subfloor admin` from the host checkout for maintenance.

For the optional per-user installation inventory, run `./sc manager install` from
a primary checkout, or choose `./sc install --manager` during fresh setup.
[Manager setup and private access](.super-coder/docs/manager.md)

## Native agent sessions

Native `claude`, `codex`, `opencode`, `kimi` and `vibe` commands from a normal
terminal in an unrelated directory remain independent of Subfloor. Inside an
installed repository, its subdirectories or shell worktrees, native sessions
can still load Subfloor's local instructions, skills, hooks and MCP settings,
and appear in repository analytics. Sharing a Git remote or application name
with an installed repository does not enroll an unrelated checkout.

For an older installation, update every Subfloor installation sharing your OS
user, then run `./sc harness-cleanup --check`, `--apply`, and `--check` again
from an updated checkout on the host. No running API or shell identity is
needed. Cleanup removes only complete recognized legacy global pointers,
restores unambiguous user backups and preserves edited files for operator
review. Add repeated `--config-root codex=/absolute/legacy-home` options for
known nondefault roots (also supports `claude` and `opencode`). Start a fresh
native conversation afterward; existing conversation context is retained.
Old releases can recreate pointers, including after rollback.

## Browser driving

Opt in with `./sc feature enable browser`, then use **Scripts → Browser** to
link a dedicated Chromium profile named **Subfloor** with the Playwright
Extension. You create the profile, sign in to the intended accounts, and
approve each new shell connection, or opt in to automatic connections with
`sc browser token-set` in your host terminal. Agents can launch it with
`sc browser open`. Claude, Codex, and OpenCode
on bare metal can then use `drive_browser` for a named task or logged-in preview
check. Kimi, Vibe, and container seats are unsupported.

`./sc browser setup --json` detects and links the existing profile.
`./sc browser doctor --json` checks capabilities, repairs packages, and separates
setup readiness from an observed extension connection.
`./sc browser disarm` suspends access; `./sc feature disable browser` stops the
services and removes the feature grants. See the
[browser design and operator checklist](.super-coder/docs/browser-driving.md)
for setup, boundaries, and the separate operator-run real-extension acceptance.

## Documentation

| Start here | Purpose |
|---|---|
| [Quick start](docs/quick-start.md) | Installation through the first reviewed PR |
| [macOS CLI quick start](docs/macos-quick-start.md) | Native host setup, isolation in a Linux VM, terminal sessions, maintenance and tested combinations |
| [User and operator guide](docs/README.md) | Everyday concepts, Sprints, browser conversations and lifecycle |
| [Dev kit reference](docs/dev-kit.md) | The `.subfloor/dev-kit.json` schema: hooks, provisioning and sandbox extension |
| [Environment variables](docs/environment.md) | Every variable the engine reads, by audience |
| [Engine reference](.super-coder/README.md) | Source layout, private state, rendering and focused runbooks |
| `sc help --all` and each verb's `--help` | Current command inventory and exact syntax |

The guide is themed Markdown: read it on GitHub or
[open its tabbed presentation](https://md-converter.designs-os.com/?url=https://github.com/jedbjorn/subfloor/blob/main/docs/README.md).

## Reusable skills

[Create a presentation](skills/create-presentation/SKILL.md) is a portable,
style-neutral skill for offline HTML decks, animated SVGs, authentic demo
footage, presenter notes, and short video exports. Copy the complete
`skills/create-presentation/` folder, including its references, into your
harness's supported skill directory. This package is not yet installed or
granted automatically by Subfloor.

## More projects

Subfloor is part of [Designs/OS](https://designs-os.com). Other open-source projects by the same author:

- **[FAI Browser](https://jedbjorn.github.io/fai-browser/)** — lets a coding agent work in one browser tab you approve, with permission levels, secret redaction and compact page summaries. ([source](https://github.com/jedbjorn/fai-browser))
- **[RST](https://jedbjorn.github.io/rst-c/)** — a native Revit add-in for curated ribbon profiles: admins build them, users load them with one click. ([source](https://github.com/jedbjorn/rst-c))
- **[Gantt-It](https://jedbjorn.github.io/gantt-it/)** — a Revit add-in that draws Gantt charts in your project, ready to place on sheets. ([source](https://github.com/jedbjorn/gantt-it))
- **[Splash-It](https://jedbjorn.github.io/splash-it/)** — a Revit add-in that colors view tabs by file, so open models and families are easy to tell apart. ([source](https://github.com/jedbjorn/splash-it))
- **[md-converter](https://md-converter.designs-os.com)** — a static web app that renders themed Markdown into styled, shareable HTML. ([source](https://github.com/jedbjorn/md-converter))
- **[Storybench](https://designs-os.com/storybench/)** — plan videos and slides together, then review each draft with your coding agent. ([source](https://github.com/jedbjorn/storybench-next))
- **[AnJ Cloud](https://jedbjorn.github.io/anj-cloud/)** — household file sync from a gateway you host yourself, with clients for Linux, macOS, Windows and Android. ([source](https://github.com/jedbjorn/anj-cloud))
- **[Pick-It](https://jedbjorn.github.io/pick-it/)** — a Revit add-in that picks any colour on screen, shows its RGB values on the ribbon button and adds it to Revit's custom colours. ([source](https://github.com/jedbjorn/pick-it))

## License

[MIT](LICENSE) © 2026 jedbjorn.
