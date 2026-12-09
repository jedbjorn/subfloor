#!/usr/bin/env python3
"""Install Subfloor into a fork — first-launch bootstrap.

Run once, in a host repo that has just pulled the engine
(`git checkout super-coder/main -- .super-coder sc`). It takes that repo
from "engine present" to "a team you can launch":

    1. Guard   — refuse to run in the Subfloor SOURCE repo, or on a fork that
                 is already installed (both would destroy content). --force skips.
    2. Require — python3 + sqlite3 (+ a heads-up if git/curl missing, and a
                 Docker preflight for the sandbox run path).
    3. Harness — ensure the managed harness CLIs are installed through their
                 official native installers. Pick the terminal launch default
                 → instance.json.
    4. Strip   — Subfloor's own per-instance content; a fork inherits the
                 SYSTEM (schema + skill catalogue + render chain), never the memory.
    5. Build   — the system DB (schema + migrations; no per-instance content yet).
    6. Seed    — the fork's first user + starting TEAM (delegates to init_fork:
                 two planners, four dev, two reviewers, an admin, and the singleton
                 cartographer). The designated primary alone receives CC lineage +
                 a genesis seed; roster/operational shells are role-only. Shells
                 ship pre-named, so install asks only for a username; no shell-naming
                 interview.
    7. Persist — `./sc snapshot` (serialize the team) + `./sc render` (flat _sc).
    8. Done    — print how to launch.

Usage:
    ./sc install                      # interactive (prompts for your username only)
    python3 .super-coder/scripts/install.py [init_fork flags] [--force]
        e.g. … --username Sam         # fully non-interactive
        # The team ships pre-named; per-shell overrides (--name/--flavor/…) are
        # optional and never prompted — see init_fork.py.
"""
from __future__ import annotations

import json
import os
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
PY = sys.executable
HELP_FLAGS = frozenset(("-h", "--help"))
INSTALLER_OWN_FLAGS = frozenset((
    *HELP_FLAGS,
    "--force",
    "--manager",
    "--skip-harness-install",
    "--ensure-harness",
    "--update-harnesses",
    "--check-docker",
    "--check-install-runtime",
    "--harness-epoch",
    "--roll-harness-epoch",
))
# Value-taking installer flag: `--runtime <mode>` / `--runtime=<mode>`. The
# selection lives in instance.json under RUNTIME_KEY (scripts/runtime.py owns
# the vocabulary); the constants here keep the installer readable.
RUNTIME_FLAG = "--runtime"
RUNTIME_KEY = "runtime"
RUNTIME_HOST = "host"
RUNTIME_SANDBOX = "sandbox"


def _runtime_module():
    """Lazy import: minimal maintenance fixtures copy install.py without it."""
    import runtime  # noqa: PLC0415

    return runtime


def _host_runtime_selected() -> bool:
    """Whether this install's instance.json selects the host runtime.

    An engine copy without runtime.py predates the selection and can only be
    a sandbox install, so the missing module answers `False`, never an error.
    """
    try:
        return _runtime_module().is_host()
    except ImportError:
        return False


def help_requested(argv: list[str]) -> bool:
    return any(arg in HELP_FLAGS for arg in argv)


def split_runtime_flag(argv: list[str]) -> tuple[str | None, list[str]]:
    """Pull `--runtime <mode>` out of argv; return (mode, remaining argv).

    The mode is returned as typed and validated by the caller, so a bad value
    fails with the installer's own message instead of reaching init_fork's
    parser as an unknown option. None means the flag was not given.
    """
    mode: str | None = None
    remaining: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == RUNTIME_FLAG:
            if i + 1 >= len(argv):
                raise SystemExit(
                    f"install: {RUNTIME_FLAG} needs a value (host · sandbox)"
                )
            mode = argv[i + 1]
            i += 2
            continue
        if arg.startswith(RUNTIME_FLAG + "="):
            mode = arg.split("=", 1)[1]
            i += 1
            continue
        remaining.append(arg)
        i += 1
    return mode, remaining


def print_help() -> None:
    print("""Usage: ./sc install [options]

Install subfloor into a fresh Linux or macOS repository and seed its starting team.

Options:
  -h, --help                  show this help and exit without changing state
  --force                     override source/already-installed safety guards
  --skip-harness-install      detect harnesses without installing them
  --manager                   enable the optional per-user Subfloor Manager after install
  --runtime MODE              lifecycle runtime: sandbox (default — docker container)
                              or host (per-user native service, no docker);
                              recorded in instance.json, later: ./sc runtime <mode>
  --username NAME             active operator username (required without a TTY)
  --name NAME                 override the primary shell display name
  --shortname NAME            override the primary shell shortname
  --flavor FLAVOR             primary shell flavor (default: planner)
  --role TEXT                 override the primary shell role
  --mandate TEXT              override the primary shell mandate
  --partner NAME              override the primary shell partner
""")


def require_supported_host() -> None:
    """Refuse unsupported hosts before installer imports or repository writes."""
    kernel = platform.system()
    if kernel in ("Linux", "Darwin"):
        return
    raise SystemExit(
        "✗ subfloor refused: unsupported host.\n"
        f"  detected kernel: {kernel or 'unknown'}\n"
        "  subfloor runs on Linux and macOS.\n"
        "  Create a Linux VM, keep the checkout on the guest filesystem, "
        "then run ./sc install inside the guest.\n"
        "  The rejected command was not run and no native compatibility path exists."
    )


# Direct execution reaches this module before `main`, so enforce the boundary
# before loading engine modules that could otherwise create local bytecode. An
# imported installer remains inspectable by tests and maintenance tooling; its
# action entry point enforces the same boundary below.
if __name__ == "__main__":
    if help_requested(sys.argv[1:]):
        print_help()
        raise SystemExit(0)
    require_supported_host()

sys.path.insert(0, str(ENGINE / "scripts"))
import callable_floor  # noqa: E402
import engine_manifest  # noqa: E402
from engine_paths import GENERATED_INSTALL_PATHS  # noqa: E402
import global_pointer  # noqa: E402
import instance_state  # noqa: E402
import ports as ports_mod  # noqa: E402
import shell_alias  # noqa: E402


# super-coder's own per-instance content — present in a freshly-pulled fork
# because the git checkout brought it along. A fork must not inherit it.
STRIP = [
    REPO_ROOT / ".sc-state" / "content.sql",
    ENGINE / "snapshot" / "content.sql",  # legacy pre-B7 location (one-release)
    ENGINE / "assets" / "seed" / "super-coder-founding-spec.md",
]


def sh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True)


def report_host_runtime(*, report: bool = True) -> None:
    """Validate and report the exact interpreter before installer mutation."""
    version = platform.python_version()
    executable = str(Path(sys.executable).resolve())
    if sys.version_info[:2] != (3, 14):
        raise SystemExit(
            f"install: Python 3.14.x required; selected {executable} reports {version}.\n"
            "  recovery: install Python 3.14.x with sqlite3, then set "
            "SC_PYTHON=/absolute/path/to/python3"
        )
    try:
        import sqlite3
    except ImportError:
        raise SystemExit(
            f"install: selected Python {executable} ({version}) cannot import sqlite3.\n"
            "  recovery: install Python 3.14.x with sqlite3, then set "
            "SC_PYTHON=/absolute/path/to/python3"
        )
    if report:
        print(
            f"  python    {executable} · {version} · "
            f"sqlite3 {sqlite3.sqlite_version} ✓"
        )


def run_critical_phase(
    name: str,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
) -> None:
    """Stream one required installer phase and stop truthfully on failure."""
    step(name)
    sys.stdout.flush()
    sys.stderr.flush()
    completed = subprocess.run(argv, env=env, check=False)
    if completed.returncode == 0:
        return
    print(f"install: critical phase failed: {name}", file=sys.stderr)
    print(f"  interpreter: {Path(PY).resolve()}", file=sys.stderr)
    print(f"  argv: {shlex.join(argv)}", file=sys.stderr)
    print(f"  exit code: {completed.returncode}", file=sys.stderr)
    print("  repair the reported cause, then retry: ./sc install", file=sys.stderr)
    raise SystemExit(completed.returncode)


# Repo basenames that identify the SOURCE repo (canonical set — update.py and
# map_repo.py key off this too). Both names stay valid through the
# super-coder → subfloor rename: GitHub redirects the old URL, so either can
# appear in a checkout's origin. Getting this wrong is not cosmetic — a source
# repo misread as a fork gets its tracked engine `git rm --cached`-ed by the
# B7 untrack migration (this fired on the dogfood repo the day of the rename).
SOURCE_REPO_NAMES = ("super-coder", "subfloor")

def origin_basename() -> str | None:
    p = sh("git", "-C", str(REPO_ROOT), "remote", "get-url", "origin")
    if p.returncode != 0:
        return None
    return p.stdout.strip().rstrip("/").split("/")[-1].removesuffix(".git")


def is_source_repo() -> bool:
    """The source repo's origin is …/super-coder or …/subfloor. A fork's origin
    is its own repo (the engine upstream is a separate, differently-named
    remote)."""
    return origin_basename() in SOURCE_REPO_NAMES


def work_repo() -> str | None:
    """Return this install's declared work project, if it has one.

    An external-work install keeps its engine, local map database, and hooks in
    the home repo but directs shells to maintain a different project.
    """
    cfg = ENGINE / "instance.json"
    try:
        raw = (json.loads(cfg.read_text()).get("work_repo") or "").strip()
    except (OSError, json.JSONDecodeError):
        return None
    return str(Path(raw).expanduser()) if raw else None


def already_installed() -> bool:
    if not ports_mod.CONFIG.exists():
        return False
    try:
        return "installed_at" in json.loads(ports_mod.CONFIG.read_text())
    except json.JSONDecodeError:
        return False


def starting_team_exists() -> bool:
    """Whether a prior install persisted the complete starting team."""
    db = instance_state.active_database_path(ENGINE)
    if not db.exists():
        return False
    import sqlite3

    con = None
    try:
        con = sqlite3.connect(db)
        with con:
            users = con.execute(
                "SELECT COUNT(*) FROM users WHERE is_active=1"
            ).fetchone()[0]
            shells = con.execute(
                "SELECT COUNT(*) FROM shells WHERE COALESCE(is_deleted,0)=0"
            ).fetchone()[0]
            return users == 1 and shells == 10
    except sqlite3.Error:
        return False
    finally:
        if con is not None:
            con.close()


def detect_harness() -> str | None:
    for h in ("claude", "opencode", "codex", "vibe", "kimi"):
        if _harness_installed(h):
            return h
    return None


# Official distributions. Claude Code dropped npm as the primary path
# (https://code.claude.com/docs/en/setup); opencode + codex + vibe + kimi ship
# their own native scripts.
# Every install remains best-effort: one unavailable vendor tool must not block
# installation of the rest of Subfloor.
HARNESS_INSTALL = {
    "claude":   "curl -fsSL https://claude.ai/install.sh | bash",
    "opencode": "curl -fsSL https://opencode.ai/install | bash",
    "codex":    "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
    "vibe":     "curl -LsSf https://mistral.ai/vibe/install.sh | bash",
    "kimi":     "curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash",
}
# Where each installer drops its binary. Checked post-install because the new
# bin dir is NOT on this process's PATH — the installer edits shell rc files,
# which only a fresh shell picks up. shutil.which alone would miss a just-
# installed CLI. Codex's native installer drops a launcher into ~/.local/bin,
# but its standalone package lives under ~/.codex; the Dockerfile relocates
# that executable because the runtime mounts ~/.codex for durable state.)
HARNESS_BIN = {
    "claude":   Path.home() / ".local" / "bin" / "claude",
    "opencode": Path.home() / ".opencode" / "bin" / "opencode",
    "codex":    Path.home() / ".local" / "bin" / "codex",
    "vibe":     Path.home() / ".local" / "bin" / "vibe",
    "kimi":     Path.home() / ".kimi-code" / "bin" / "kimi",
}

def _harness_installed(name: str) -> bool:
    return bool(shutil.which(name)) or HARNESS_BIN.get(
        name, Path("/nonexistent")
    ).exists()


# ── Harness epoch (sandbox harness freshness) ────────────────────────────────
# The functions above install harnesses on THIS machine's $HOME. That is the
# right thing on the no-docker path, where the host IS the runtime — and a no-op
# for shells on the docker path, where the harness binaries are baked into the
# `super-coder-sandbox` image. The container mounts harness state homes
# (~/.claude, ~/.codex, …), but an image launcher must never resolve a binary
# from those mounts. Binaries cannot be host-selected: they are host-ABI
# artifacts (a foreign-ABI binary is fatal in a Linux container, vibe's entry point
# carries an absolute shebang into a host uv interpreter, glibc baselines differ
# across the distros we support), which is why the Dockerfile bakes them.
#
# Baking froze them: docker serves the installer RUNs from layer cache forever,
# so `./sc launch|restart` — which DO run `docker build` — could never make a
# harness newer, and `docker rm -f` on every launch discards any in-container
# update. A claude one release behind Opus 5 therefore stayed one release behind
# through an update, a harness update, and a restart.
#
# The epoch is that layer's cache key. `./sc restart`, `./sc update`, and
# `./sc update-harnesses` roll it; `./sc build` passes it as
# SC_HARNESS_EPOCH; the Dockerfile references it inside both harness RUNs, so a
# changed value re-runs the installers (which resolve "latest" themselves —
# the epoch is an expiry token, never a version pin).
#
# MACHINE-scoped, not per-repo: every fork on a host shares the image tag, so
# the harness layer is a machine fact and a per-repo file would let one fork
# roll an epoch its neighbours never see. Every explicit refresh gets a unique
# UTC token: a normal restart means "ask every installer for current now", even
# after another refresh earlier the same day. Plain launch/build remain
# cache-warm; restart --no-build deliberately pins the existing image. The path
# follows the engine's existing host-state idiom (XDG_CONFIG_HOME).
HARNESS_EPOCH_UNSET = "0"  # the Dockerfile's default — "never rolled here"


def harness_epoch_path() -> Path:
    """Where the rolled epoch is stored. SC_HARNESS_EPOCH_FILE overrides (tests)."""
    override = os.environ.get("SC_HARNESS_EPOCH_FILE")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "super-coder" / "harness-epoch"


def harness_epoch() -> str:
    """The stored epoch, or "0" when never rolled — so an untouched machine
    builds exactly the image an un-instrumented build would have produced."""
    try:
        value = harness_epoch_path().read_text().strip()
    except OSError:
        return HARNESS_EPOCH_UNSET
    return value or HARNESS_EPOCH_UNSET


def roll_harness_epoch() -> str:
    """Give the image's harness layers a fresh cache key and return it.

    Each explicit refresh must be unique: restart is the operator's convergence
    boundary, so a second restart on the same day still asks the official
    installers for current releases. Microseconds make sequential calls unique
    while keeping the image label human-readable."""
    value = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    path = harness_epoch_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n")
    return value


# ── Harness install progress ─────────────────────────────────────────────────
# A real %-bar isn't possible: the work is third-party installer scripts
# (curl | bash) whose duration + byte counts we don't know. Instead, run each
# with a live spinner + elapsed seconds so it never looks frozen, capture the
# installer's (noisy) output, and surface it only on failure. TTY-gated: under
# a pipe / CI we drop to plain "installing… / done" lines (no escape codes).

_SPIN_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _spin(name: str, label: str, stop: threading.Event, t0: float) -> None:
    """Animate one spinner line in place until `stop` is set. TTY only."""
    i = 0
    while not stop.is_set():
        frame = _SPIN_FRAMES[i % len(_SPIN_FRAMES)]
        elapsed = int(time.monotonic() - t0)
        sys.stdout.write(f"\r  {frame} {name:9} {label}…  {elapsed}s ")
        sys.stdout.flush()
        i += 1
        stop.wait(0.1)


def _run_harness_install(name: str, cmd: str, label: str) -> tuple[int, str, int]:
    """Run one installer with a spinner (TTY) or a plain line (non-TTY). Captures
    combined stdout+stderr (drained safely via communicate, so a chatty installer
    can't deadlock on a full pipe). Returns (rc, captured_output, elapsed_s).
    Prints no outcome line — the caller decides success and reports it."""
    tty = sys.stdout.isatty()
    t0 = time.monotonic()
    if not tty:
        print(f"  · {name:9} {label}…  ($ {cmd})", flush=True)
    proc = subprocess.Popen(["bash", "-o", "pipefail", "-c", cmd], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    stop = threading.Event()
    spinner = None
    if tty:
        spinner = threading.Thread(target=_spin, args=(name, label, stop, t0), daemon=True)
        spinner.start()
    out, _ = proc.communicate()
    stop.set()
    if spinner:
        spinner.join()
        sys.stdout.write("\r" + " " * 48 + "\r")  # wipe the spinner line
        sys.stdout.flush()
    return proc.returncode, out or "", int(time.monotonic() - t0)


def _report_install(name: str, ok: bool, rc: int, out: str, elapsed: int,
                    done: str, cmd: str) -> None:
    """Print the per-harness outcome: a ✓ line on success, or a ✗ line plus the
    tail of the captured installer output (the error usually lands last) + a
    by-hand retry hint on failure."""
    if ok:
        print(f"  ✓ {name:9} {done}   {elapsed}s")
        return
    print(f"  ✗ {name:9} failed (rc={rc}) — installer output:")
    for line in out.strip().splitlines()[-20:]:
        print(f"  | {line}")
    print(f"    ↪ retry by hand: {cmd}")


def update_harnesses() -> dict[str, str]:
    """Refresh all harness CLIs through their managed distributions.

    Unlike :func:`ensure_harnesses`, this never skips an installed harness.
    Native installers self-update through their vendor-owned channels.
    """
    status: dict[str, str] = {}
    for name, cmd in HARNESS_INSTALL.items():
        tool = "curl"
        if not shutil.which(tool):
            print(f"  ⚠ {name:9} {tool} unavailable — update by hand: {cmd}")
            status[name] = f"no-{tool}"
            continue
        present = _harness_installed(name)
        label = "updating" if present else "installing"
        done = "updated" if present else "installed"
        rc, out, elapsed = _run_harness_install(name, cmd, label)
        ok = rc == 0 and _harness_installed(name)
        _report_install(name, ok, rc, out, elapsed, done, cmd)
        status[name] = done if ok else "failed"
    global_pointer.reconcile()
    return status


def ensure_harnesses() -> dict[str, str]:
    """Install every missing managed harness from its official distribution.

    Native installers resolve their own current release. A failed install warns
    and continues because any one harness can be repaired independently.
    Returns ``{name: status}``.
    """
    status: dict[str, str] = {}
    for name, cmd in HARNESS_INSTALL.items():
        if _harness_installed(name):
            print(f"  ✓ {name:9} already installed")
            status[name] = "present"
            continue
        tool = "curl"
        if not shutil.which(tool):
            print(
                f"  ⚠ {name:9} missing, and {tool} is unavailable — "
                f"install by hand: {cmd}"
            )
            status[name] = f"no-{tool}"
            continue
        rc, out, elapsed = _run_harness_install(name, cmd, "installing")
        ok = rc == 0 and _harness_installed(name)
        _report_install(name, ok, rc, out, elapsed, "installed", cmd)
        status[name] = "installed" if ok else "failed"
    fresh = [n for n, s in status.items() if s == "installed"]
    if fresh:
        dirs = sorted({str(HARNESS_BIN[n].parent) for n in fresh})
        print(f"  ↪ new CLIs live in {', '.join(dirs)} — open a NEW shell (or update "
              f"PATH) before `./sc launch`, since this shell's PATH predates them.")
    global_pointer.reconcile()
    return status


# ── Docker preflight (the default run mode is a sandbox container) ────────────
# Advisory only: real docker setup needs root + a re-login, so install GUIDES with
# the right commands for the state it finds, never mutates. Mirrors the git/curl
# warnings — a missing/under-configured docker is not fatal, because the host
# runtime (`./sc runtime host`) runs the server and shells with no docker at all.

def docker_status() -> dict:
    """Docker availability + mode. 'absent' (no CLI) · 'no-daemon' (CLI but no
    reachable daemon / no socket access) · 'rootless' · 'rootful'."""
    if not shutil.which("docker"):
        return {"state": "absent"}
    p = sh("docker", "info", "--format", "{{.SecurityOptions}}")
    if p.returncode != 0:
        tail = (p.stderr or "").strip().splitlines()
        return {"state": "no-daemon", "detail": tail[-1] if tail else ""}
    return {"state": "rootless" if "rootless" in (p.stdout or "").lower() else "rootful"}


def report_docker() -> dict:
    """Print the docker preflight block for the sandbox run path. Returns status."""
    st = docker_status()
    user = os.environ.get("USER", "$USER")
    state = st["state"]
    if platform.system() == "Darwin":
        if state == "absent":
            print("  docker    ✗ Mac Docker CLI unavailable. Install and start Docker Desktop or a local provider.")
        elif state == "no-daemon":
            print("  docker    ✗ Mac Docker daemon unavailable. Start your local provider and check docker info.")
            if st.get("detail"):
                print(f"            ({st['detail']})")
        else:
            print("  docker    ✓ selected context answers docker info")
        if state in ("absent", "no-daemon"):
            print("            For native use: ./sc install --runtime host")
    elif state == "rootless":
        print("  docker    ✓ rootless — the default, nothing to set up. The sandbox runs")
        print("            the container as root, which under rootless maps to YOU, so repo")
        print("            writes come out yours (no phantom-uid problem). Only wart: claude")
        print("            runs as root inside (its --dangerously-skip-permissions flag is")
        print("            blocked — the sandbox replaces the need for it).")
    elif state == "rootful":
        print("  docker    ✓ rootful — also fine: 1:1 uid bind-mounts, harness runs as you")
        print("            (no claude-as-root wart). Either mode works; duser() adapts.")
    elif state == "no-daemon":
        print("  docker    ⚠ CLI present but no daemon reachable. Start one:")
        print(f"            rootful : sudo usermod -aG docker {user} && sudo systemctl enable --now docker.socket  (re-login)")
        print("            rootless: dockerd-rootless-setuptool.sh install && systemctl --user enable --now docker")
        if st.get("detail"):
            print(f"            ({st['detail']})")
    else:  # absent
        print("  docker    ⚠ not found — the default run mode is a sandbox container.")
        print("            Install it with your Linux package manager (e.g. Arch: sudo pacman -S docker),")
        print("            then `./sc doctor`.")
        print("            Or run without docker: ./sc runtime host, then ./sc launch + ./sc enter")
        print("            (needs a systemd user manager; records the host as this install's runtime).")
    return st


def report_host_runtime_selected() -> None:
    """Print the runtime block for a host-runtime install (docker unused)."""
    if platform.system() == "Darwin":
        print("  runtime   ✓ host — launchd supervises services in this user's macOS login session")
        return
    print("  runtime   ✓ host — the review server runs under the systemd user manager")
    print("            (transient systemd user service + pidfile) and shells boot directly")
    print("            on this host with the harness's normal permission prompts.")
    print("            docker is not probed, built, or started. Switch: ./sc runtime sandbox")


def check_darwin_runtime(selected_runtime: str, *, bootstrap_checkout: Path | None = None) -> str | None:
    if selected_runtime == RUNTIME_HOST:
        import launchd_services

        try:
            launchd_services.require_login()
        except (launchd_services.ServiceError, OSError, subprocess.SubprocessError) as exc:
            sys.exit(f"install: {exc}")
        return None
    from darwin_bridge import installation_ports, validate
    from darwin_docker_state import DockerOwner, ShareListingError, check_checkout, selected_context
    from darwin_lima import REMEDY, Lima
    from sandbox_devkit import DEFAULT_PARENT_IMAGE
    from state_switch import SwitchControl

    try:
        checkout = bootstrap_checkout or REPO_ROOT
        config = ports_mod.resolve() if bootstrap_checkout is None else ports_mod.prospective(checkout)
        targets = installation_ports(config, checkout=checkout)
        if ports_mod.CONFIG.exists() and instance_state.darwin_owner_managed(ENGINE):
            native = instance_state.resolve(instance_config=ports_mod.CONFIG, create=False)
            control = SwitchControl(native)
            with control.fence(exclusive=False):
                record = control.read()
                _ = record.active
                docker = DockerOwner(ENGINE, native.instance_id, record.binding)
                docker.validate_backend()
                docker.verify_volume()
                validate(docker, targets)
                check_checkout(checkout, context=docker.binding.context, image=docker.binding.image)
                candidate = native.instance_id
        else:
            context = selected_context()
            provider = Lima.load(context)
            provider.guard_mounts([str(checkout)])
            uid = os.geteuid()
            stored = instance_state._read_instance_config(ports_mod.CONFIG, uid)
            candidate = instance_state._persisted_instance_id(stored) or secrets.token_hex(16)
            check_checkout(checkout, context=context, image=DEFAULT_PARENT_IMAGE, pull="missing")
            docker = DockerOwner.discover(ENGINE, candidate, DEFAULT_PARENT_IMAGE, context=context)
            validate(docker, targets)
    except ShareListingError as exc:
        # The provider is enrolled and answering; its share is the fault, so
        # the enrollment remedy would mislead.
        sys.exit(f"install: Mac Docker checkout check failed: {exc}, "
                 "or use ./sc install --runtime host.")
    except (RuntimeError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"install: Mac Docker checkout check failed: {exc}. "
                 f"{REMEDY}, or use ./sc install --runtime host.")
    print("  docker    ✓ Linux checkout ownership and isolated production bridge")
    return candidate


# ── Harness login preflight ──────────────────────────────────────────────────
# The sandbox mounts your host harness creds in (binaries are baked in the image;
# auth is host-mounted so you don't re-login on every restart). So a one-time
# host login is what makes those cred files exist. We detect + guide; the login
# itself is an interactive oauth flow we can't script.

def _opencode_credentials_saved() -> bool:
    """Whether opencode's own credential store, auth.json, holds anything."""
    oc = Path.home() / ".local" / "share" / "opencode" / "auth.json"
    return oc.exists() and oc.stat().st_size > 2


def harness_login_status() -> dict:
    """Heuristic 'logged in?' per harness, from the host cred files the sandbox
    mounts. claude stores an oauthAccount in ~/.claude.json; opencode writes
    ~/.local/share/opencode/auth.json on `auth login`."""
    claude = False
    cj = Path.home() / ".claude.json"
    if cj.exists():
        try:
            claude = "oauthAccount" in json.loads(cj.read_text())
        except (json.JSONDecodeError, OSError):
            claude = False
    opencode = _opencode_credentials_saved()
    # codex writes ~/.codex/auth.json on ChatGPT/API login (unless using the
    # system keyring, which we can't probe — false negative is safe: it only
    # downgrades the ✓ to a ⚠ reminder).
    cx = Path.home() / ".codex" / "auth.json"
    codex = cx.exists() and cx.stat().st_size > 2
    return {"claude": claude, "opencode": opencode, "codex": codex}


def report_logins() -> dict:
    """Print the harness-login preflight. The sandbox can't run a harness you
    haven't logged into; the login lives on the host and gets mounted in."""
    st = harness_login_status()
    if st["claude"]:
        print("  claude    ✓ logged in")
    else:
        print("  claude    ⚠ not logged in — run `claude` then `/login` once on the host")
        print("            (creates ~/.claude.json, which the sandbox mounts in).")
    if st["opencode"]:
        print("  opencode  ✓ logged in")
    else:
        print("  opencode  ⚠ not logged in — run `opencode auth login` once on the host")
        print("            (creates ~/.local/share/opencode/auth.json, mounted in).")
    if st["codex"]:
        print("  codex     ✓ logged in")
    else:
        print("  codex     ⚠ not logged in — run `codex` then sign in with ChatGPT once on the host")
        print("            (creates ~/.codex/auth.json, which the sandbox mounts in).")
    return st


# ── Harness sign-in on a host runtime ────────────────────────────────────────
# On a host runtime the harness runs in the account session that runs `sc`, so
# a saved Claude or Codex file proves nothing: on macOS the sign-in may sit in
# a Keychain that this session cannot open. Ask each of those harnesses, and
# say unknown when it gives no verdict. opencode has no status command, and
# auth.json is the store it reads, so it is reported as that file and no more.

HOST_LOGIN_TIMEOUT = 10  # seconds allowed for one harness status command
HOST_LOGIN_COMMANDS = {
    # harness: (status command it is asked, sign-in command to recommend)
    "claude": ("claude auth status", "claude auth login"),
    "codex": ("codex login status", "codex login"),
}
OPENCODE_AUTH_DISPLAY = "~/.local/share/opencode/auth.json"
SIGNED_IN = "signed-in"
SIGNED_OUT = "signed-out"
SIGN_IN_UNKNOWN = "unknown"
SIGN_IN_TIMED_OUT = "timed-out"
CREDENTIAL_FILE = "credential-file"
NO_CREDENTIAL_FILE = "no-credential-file"
NOT_INSTALLED = "not-installed"


def _harness_executable(name: str) -> str | None:
    """The harness binary this session would run, or None when it has none."""
    found = shutil.which(name)
    if found:
        return found
    candidate = HARNESS_BIN.get(name)
    if candidate is not None and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def host_login_status() -> dict:
    """Sign-in state per harness for the account session running this command.

    Claude and Codex answer through their own status commands; one that gives
    no verdict is `unknown`, or `timed-out` when it ran out of time. opencode
    is reported by whether its credential file exists.
    """
    import harness_cli  # imported here because harness_cli imports this module

    status = {}
    for name in ("claude", "opencode", "codex"):
        executable = _harness_executable(name)
        if executable is None:
            status[name] = NOT_INSTALLED
        elif name == "opencode":
            status[name] = CREDENTIAL_FILE if _opencode_credentials_saved() else NO_CREDENTIAL_FILE
        else:
            verdict, timed_out = harness_cli.login_check(
                name, executable, timeout=HOST_LOGIN_TIMEOUT)
            if timed_out:
                status[name] = SIGN_IN_TIMED_OUT
            else:
                status[name] = {True: SIGNED_IN, False: SIGNED_OUT}.get(verdict, SIGN_IN_UNKNOWN)
    return status


def _darwin_ssh_session() -> bool:
    return platform.system() == "Darwin" and any(
        os.environ.get(key) for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
    )


def report_host_logins() -> dict:
    """Print each harness's sign-in state for this account session."""
    st = host_login_status()
    for name, state in st.items():
        label = f"  {name:9} "
        if state == NOT_INSTALLED:
            print(f"{label}– not installed — run ./sc ensure-harness")
        elif state == CREDENTIAL_FILE:
            print(f"{label}✓ credential file present — {OPENCODE_AUTH_DISPLAY}, the store")
            print("            opencode reads. It has no sign-in status command, so this is")
            print("            not a verified sign-in.")
        elif state == NO_CREDENTIAL_FILE:
            print(f"{label}⚠ no credential file — {OPENCODE_AUTH_DISPLAY}, the store")
            print("            opencode reads, is missing or empty. Run `opencode auth login` here.")
        elif state == SIGNED_IN:
            print(f"{label}✓ signed in for this account session (`{HOST_LOGIN_COMMANDS[name][0]}`)")
        elif state == SIGNED_OUT:
            if name == "claude" and _darwin_ssh_session():
                print(f"{label}⚠ signed out in this account session")
                print("            A desktop sign-in stored in the macOS Keychain is usable only")
                print("            from the desktop login session, not from this SSH session.")
                print("            Run the turn from the desktop login session where Claude is")
                print("            signed in, or sign in from the session that will run the turn.")
            else:
                print(f"{label}⚠ signed out in this account session — "
                      f"run `{HOST_LOGIN_COMMANDS[name][1]}` here")
        else:
            check = HOST_LOGIN_COMMANDS[name][0]
            if state == SIGN_IN_TIMED_OUT:
                print(f"{label}? sign-in unknown — `{check}` did not answer within "
                      f"{HOST_LOGIN_TIMEOUT}s;")
            else:
                print(f"{label}? sign-in unknown — `{check}` gave no verdict;")
            print("            run it in this session to check.")
    return st


# Ignore lines a fork needs — the rebuilt/derived artifacts. The git checkout
# that brings the engine in doesn't carry subfloor's .gitignore, so install and
# update own one exact sentinel-bounded range in the mixed host file.
_GITIGNORE_BEGIN = "# >>> subfloor managed ignores >>>"
_GITIGNORE_END = "# <<< subfloor managed ignores <<<"
_LEGACY_GITIGNORE_MARKER = "# super-coder — rebuilt/derived; never commit"
_LEGACY_GITIGNORE_TOPUP = "# super-coder — engine ignore rules added by `./sc update`"
_LEGACY_GITIGNORE_PATTERNS = {
    "/.super-coder/shell_db.db",
    "/.super-coder/shell_db.db-wal",
    "/.super-coder/shell_db.db-shm",
    "/.super-coder/instance.json",
}
_GITIGNORE_MARKER = _GITIGNORE_BEGIN  # compatibility for callers/tests
_GITIGNORE_BLOCK = f"""{_GITIGNORE_BEGIN}
# The engine is a materialized, gitignored DEPENDENCY (B7) — fetched from
# upstream, refreshed by `./sc update`, never committed to the fork. Your project
# is everything ELSE in this repo.
/.super-coder/
# Boot artifacts + per-shell skill render — rebuilt at launch from the DB.
/CLAUDE.md
/AGENTS.md
/opencode.json
/.claude/skills/
/.agents/skills/
/.opencode/skills/
# Engine-managed harness config re-emitted each launch (per-harness branch-guard
# hook and managed MCP servers); kept apart from a fork's own tracked config
# (claude settings.json / codex config.toml / Kimi project config).
/.claude/settings.local.json
/.codex/hooks.json
/.kimi-code/mcp.json
# Shell worktrees — one per shell, linked inside the repo root.
/.sc-worktrees/
# The engine pin + source provenance are tracked. Every generated instance
# artifact is local-only.
/.sc-state/engine.ref.prev
/.sc-state/content.sql
/.sc-state/map_content.sql
/.sc-state/map.config.json
/.sc-state/skills_retired.json
/.sc-state/local/
/roadmap_sc.md
/docs_sc/
/specs_sc/
/skills_sc/
# Map DB — derived cache of the repo (dr_*), rebuilt by `./sc map`.
/.sc-state/map.db
/.sc-state/map.db-wal
/.sc-state/map.db-shm
/.sc-state/db_backups/
{_GITIGNORE_END}
"""


def _required_ignores() -> list[str]:
    """The ignore patterns inside the canonical managed range."""
    return [ln.strip() for ln in _GITIGNORE_BLOCK.splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


class GitignoreError(ValueError):
    """The mixed host file cannot be changed without guessing ownership."""


def _gitignore_lines(text: str) -> list[tuple[int, int, int, str]]:
    """Return (line number, start, end, content) without normalizing bytes."""
    result = []
    offset = 0
    for number, raw in enumerate(text.splitlines(keepends=True), 1):
        content = raw
        if content.endswith("\r\n"):
            content = content[:-2]
        elif content.endswith(("\n", "\r")):
            content = content[:-1]
        end = offset + len(raw)
        result.append((number, offset, end, content))
        offset = end
    return result


def _sentinel_span(text: str) -> tuple[int, int] | None:
    lines = _gitignore_lines(text)
    begins = [line for line in lines if line[3] == _GITIGNORE_BEGIN]
    ends = [line for line in lines if line[3] == _GITIGNORE_END]
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1:
        begin_lines = ", ".join(str(line[0]) for line in begins) or "none"
        end_lines = ", ".join(str(line[0]) for line in ends) or "none"
        raise GitignoreError(
            "malformed subfloor managed ignore sentinels: "
            f"begin lines {begin_lines}; end lines {end_lines}; "
            "expected exactly one ordered pair"
        )
    begin, end = begins[0], ends[0]
    if begin[0] >= end[0]:
        raise GitignoreError(
            "malformed subfloor managed ignore sentinels: "
            f"begin line {begin[0]} follows end line {end[0]}"
        )
    return begin[1], end[2]


def _legacy_span(text: str) -> tuple[int, int] | None:
    lines = _gitignore_lines(text)
    initial = [i for i, line in enumerate(lines) if line[3] == _LEGACY_GITIGNORE_MARKER]
    topups = [i for i, line in enumerate(lines) if line[3] == _LEGACY_GITIGNORE_TOPUP]
    if not initial and not topups:
        return None
    if len(initial) != 1:
        locations = ", ".join(str(lines[i][0]) for i in initial) or "none"
        raise GitignoreError(
            "ambiguous legacy subfloor ignore range: "
            f"initial marker lines {locations}; expected exactly one"
        )
    start_i = initial[0]
    before = [i for i in topups if i < start_i]
    if before:
        locations = ", ".join(str(lines[i][0]) for i in before)
        raise GitignoreError(
            "ambiguous legacy subfloor ignore range: "
            f"update marker before initial marker at lines {locations}"
        )

    final_marker_i = topups[-1] if topups else start_i
    patterns = set(_required_ignores()) | _LEGACY_GITIGNORE_PATTERNS
    ambiguous = []
    seen = set()
    for line in lines[start_i + 1:final_marker_i]:
        content = line[3].strip()
        if content in patterns:
            seen.add(content)
        elif content and not content.startswith("#"):
            ambiguous.append((line[0], line[3]))

    last_pattern = None
    pending_ambiguous = []
    for line in lines[final_marker_i + 1:]:
        content = line[3].strip()
        if content in patterns:
            if content in seen:
                break
            seen.add(content)
            ambiguous.extend(pending_ambiguous)
            pending_ambiguous.clear()
            last_pattern = line
            continue
        if content and not content.startswith("#"):
            pending_ambiguous.append((line[0], line[3]))
    if ambiguous:
        detail = "; ".join(f"line {number}: {content}" for number, content in ambiguous)
        raise GitignoreError(f"ambiguous legacy subfloor ignore range: {detail}")
    if last_pattern is None:
        marker_line = lines[final_marker_i][0]
        raise GitignoreError(
            "ambiguous legacy subfloor ignore range: "
            f"marker at line {marker_line} has no recognized managed pattern"
        )
    return lines[start_i][1], last_pattern[2]


def _managed_gitignore_span(text: str) -> tuple[int, int] | None:
    sentinel = _sentinel_span(text)
    return sentinel if sentinel is not None else _legacy_span(text)


def gitignore_without_managed(text: str) -> str:
    """Remove only the canonical or bounded legacy engine-owned range."""
    span = _managed_gitignore_span(text)
    if span is None:
        return text
    return text[:span[0]] + text[span[1]:]


def _read_gitignore(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="surrogateescape")


def _write_gitignore(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8", errors="surrogateescape"))


SHARED_SCAFFOLDS = (Path("shared"), Path("shared/redlines"))
SCAFFOLD_RECEIPT = Path(".sc-state/local/install-scaffolds")


def scaffold_identity(repo_root: Path, relative: Path) -> str:
    stat = (repo_root / relative / ".gitkeep").lstat()
    return f"{relative}\t{stat.st_dev}:{stat.st_ino}:{stat.st_ctime_ns}"


def create_shared_scaffolds(repo_root: Path) -> None:
    for relative in SHARED_SCAFFOLDS:
        directory = repo_root / relative
        if directory.resolve() != directory or (directory.exists() and not directory.is_dir()):
            raise ValueError(f"Expected a project directory at {directory}")
        if directory.exists():
            continue
        directory.mkdir()
        (directory / ".gitkeep").touch(exist_ok=False)
        # Append after creation so retries keep prior ownership and legacy
        # installations without a receipt conservatively retain their files.
        receipt = repo_root / SCAFFOLD_RECEIPT
        if receipt.resolve() != receipt:
            raise ValueError(f"Unexpected scaffold receipt path: {receipt}")
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open("a") as stream:
            stream.write(scaffold_identity(repo_root, relative) + "\n")
        print(f"  created {relative}/")


def validate_gitignore(repo_root: Path = REPO_ROOT) -> None:
    """Fail closed on malformed ownership without changing the host file."""
    path = repo_root / ".gitignore"
    if path.exists():
        _managed_gitignore_span(_read_gitignore(path))


def ensure_gitignore(repo_root: Path = REPO_ROOT) -> bool:
    """Install or refresh the one canonical engine-owned ignore range."""
    gi = repo_root / ".gitignore"
    existing = _read_gitignore(gi) if gi.exists() else ""
    span = _managed_gitignore_span(existing)
    if span is None:
        separator = "" if not existing or existing.endswith(("\n", "\r")) else "\n"
        updated = existing + separator + _GITIGNORE_BLOCK
    else:
        updated = existing[:span[0]] + _GITIGNORE_BLOCK + existing[span[1]:]
    if updated == existing:
        return False
    _write_gitignore(gi, updated)
    return True


def sc_remote() -> str | None:
    """The remote pointing at the engine upstream (the bootstrap checkout
    added it) — matched by either name across the super-coder → subfloor
    rename."""
    named = None
    for line in sh("git", "-C", str(REPO_ROOT), "remote", "-v").stdout.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[-1] != "(fetch)":
            continue
        name, url = parts[0], parts[1]
        basename = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git")
        if basename in SOURCE_REPO_NAMES:
            return name
        if name in SOURCE_REPO_NAMES:
            named = name
    return named


def untrack_engine() -> bool:
    """B7: the engine is a gitignored materialized dependency, not fork source.
    The bootstrap `git checkout super-coder/<ref> -- .super-coder sc` staged it
    into the fork's index; drop it (files stay on disk, only git stops tracking).
    Idempotent: a no-op once already untracked."""
    tracked = sh("git", "-C", str(REPO_ROOT), "ls-files", "--error-unmatch",
                 ".super-coder").returncode == 0
    if not tracked:
        return False
    sh("git", "-C", str(REPO_ROOT), "rm", "-r", "--cached", "--quiet", ".super-coder")
    return True


def install_provenance() -> tuple[str | None, str | None]:
    """Use the materialized bootstrap revision, or discover a legacy checkout's remote."""
    state = REPO_ROOT / ".sc-state"
    source_file = state / "engine.source"
    if source_file.exists():
        source = source_file.read_text().strip()
        pinned = callable_floor.read_engine_ref(REPO_ROOT)
        if not pinned or pinned != pinned.lower() or not valid_engine_source(source):
            sys.exit("install: invalid bootstrap engine.ref or engine.source")
        return pinned, source

    remote = sc_remote()
    if not remote:
        return None, None
    # rev-parse on an unfetched ref echoes the ref name and exits non-zero — guard
    # on BOTH (a clean exit AND a 40-hex SHA) so a miss leaves the pin for update.
    r = sh("git", "-C", str(REPO_ROOT), "rev-parse", f"{remote}/main")
    sha = r.stdout.strip()
    if r.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None, None
    result = sh("git", "-C", str(REPO_ROOT), "remote", "get-url", remote)
    source = result.stdout.strip()
    return sha, source if result.returncode == 0 and valid_engine_source(source) else None


def valid_engine_source(source: str) -> bool:
    """Accept only one absolute Git transport locator without whitespace."""
    if not source or any(character.isspace() for character in source):
        return False
    if source.startswith(("https://", "ssh://", "git://", "file://")):
        return True
    return bool(re.fullmatch(r"git@[^:]+:.+", source))


def write_engine_provenance(sha: str, source: str) -> None:
    """Publish source first, then the atomic ref pointer as the commit point."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("engine SHA must be a lowercase 40-character SHA-1")
    if not valid_engine_source(source):
        raise ValueError("engine source is not a supported absolute Git locator")
    state = REPO_ROOT / ".sc-state"
    state.mkdir(parents=True, exist_ok=True)
    pending_source = state / "engine.source.pending"
    pending_ref = state / "engine.ref.pending"
    pending_source.write_text(source + "\n")
    pending_ref.write_text(sha + "\n")
    os.replace(pending_source, state / "engine.source")
    os.replace(pending_ref, state / "engine.ref")


def write_engine_ref(sha: str) -> None:
    """Compatibility helper for callers that can only publish a pin."""
    state = REPO_ROOT / ".sc-state"
    state.mkdir(parents=True, exist_ok=True)
    pending = state / "engine.ref.pending"
    pending.write_text(sha + "\n")
    os.replace(pending, state / "engine.ref")


def record_installation(changes: dict, instance_id: str) -> dict:
    """Write the installer's own fields to the bound instance.json.

    A refusal here is an operator fix like the one at the identity step, so it
    leaves as one `install:` line and a non-zero exit, never a traceback.
    """
    try:
        stored = instance_state.update_bound_instance_config(ports_mod.CONFIG, changes)
    except instance_state.InstanceStateError as exc:
        sys.exit(f"install: {exc}")
    if stored.get(instance_state.INSTANCE_ID_KEY) != instance_id:
        sys.exit(
            "install: the installation identity in .super-coder/instance.json changed while "
            "the installer was running; check that file, then retry ./sc install"
        )
    return stored


def prepare_darwin_docker_owner(selected_runtime: str) -> None:
    """The last step of a Mac sandbox install: build the image, bind the volume."""
    from darwin_state_control import select_runtime

    step("Preparing the Linux-local Docker state owner")
    try:
        select_runtime(ENGINE, selected_runtime)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"install: Docker state setup failed: {exc}. "
                 "After resolving it, run ./sc runtime sandbox to finish setup.")


def step(msg: str) -> None:
    print(f"\n\033[1m→ {msg}\033[0m")


def main(argv: list[str]) -> int:
    if help_requested(argv):
        print_help()
        return 0
    require_supported_host()
    force = "--force" in argv
    skip_harness = "--skip-harness-install" in argv
    # super-coder's own flags — strip them so they don't reach init_fork's parser.
    requested_runtime, argv_without_runtime = split_runtime_flag(argv)
    fork_args = [a for a in argv_without_runtime if a not in INSTALLER_OWN_FLAGS]
    if requested_runtime is not None:
        try:
            requested_runtime = _runtime_module().validate(requested_runtime)
        except ValueError as exc:
            sys.exit(f"install: {exc}")

    # Standalone, machine-readable: the sandbox harness epoch. `sc` shells out to
    # these rather than reimplementing the file format, so there is one owner of
    # it. Bare values on stdout — no step banner — because callers capture them.
    if "--harness-epoch" in argv:
        print(harness_epoch())
        return 0
    if "--roll-harness-epoch" in argv:
        print(roll_harness_epoch())
        return 0

    report_host_runtime(report=any(flag in argv for flag in (
        "--update-harnesses", "--ensure-harness", "--check-docker"
    )))
    selected_runtime = requested_runtime or RUNTIME_SANDBOX
    darwin = platform.system() == "Darwin"
    if darwin and "--manager" in argv:
        sys.exit("install: the optional systemd-managed Subfloor Manager is unavailable on macOS")
    if "--check-install-runtime" in argv:
        if darwin:
            staged = os.environ.get("SC_BOOTSTRAP_CHECKOUT")
            checkout = Path(staged).resolve(strict=True) if staged else None
            if checkout is not None and (
                REPO_ROOT.parent != checkout / ".sc-state" / "local"
                or not REPO_ROOT.name.startswith("engine-bootstrap.")
            ):
                sys.exit("install: invalid staged bootstrap checkout")
            candidate = check_darwin_runtime(selected_runtime, bootstrap_checkout=checkout)
            if staged and candidate:
                # Publish the challenged ID with the staged engine, never an
                # untested production bridge chosen after materialization.
                instance_state.ensure_instance_id(ports_mod.CONFIG, id_factory=lambda: candidate)
        return 0

    # Standalone: refresh every harness through its managed distribution.
    if "--update-harnesses" in argv:
        step("Updating managed harness CLIs")
        status = update_harnesses()
        import seat_conversion
        conversion = seat_conversion.ensure()
        print(f"  Claude GUI conversion: {conversion['tier']}")
        if any(result not in ("updated", "installed") for result in status.values()):
            print("install: one or more harness updates failed; see results above", file=sys.stderr)
            return 1
        return 0

    # Standalone: just ensure the harness CLIs and exit (for an already-installed
    # fork). Runs before the guards so it works anywhere.
    if "--ensure-harness" in argv:
        step("Ensuring managed harness CLIs")
        ensure_harnesses()
        return 0

    # Standalone preflight (re-run after configuring docker / logging in) —
    # `./sc doctor`: is the sandbox ready to launch + boot a harness?
    if "--check-docker" in argv:
        if _host_runtime_selected():
            step("Runtime (host)")
            if darwin:
                check_darwin_runtime(RUNTIME_HOST)
            report_host_runtime_selected()
            step("Harness sign-in (this account session — the host IS the runtime)")
            report_host_logins()
        else:
            step("Sandbox runtime (docker)")
            if darwin:
                check_darwin_runtime(RUNTIME_SANDBOX)
            else:
                report_docker()
            step("Harness login (host creds the sandbox mounts in)")
            report_logins()
        return 0

    # Wrapper lifecycle is install-only. Keep the import below the standalone
    # harness/doctor exits so minimal maintenance fixtures and older engines
    # can run those independent commands without the newly added module.
    import sc_wrapper

    # 1. Guards ---------------------------------------------------------------
    if is_source_repo() and not force:
        sys.exit("install: this is the Subfloor SOURCE repo — the installer is "
                 "for forks. (Run it in a host repo that pulled the engine.) "
                 "Use --force only if you really mean to re-init the source.")
    installed = already_installed()
    if installed and not force:
        sys.exit("install: this fork is already installed (.super-coder/instance.json "
                 "has installed_at). Re-installing destroys content — pass --force "
                 "to override, or just `./sc launch`.")
    if darwin and ports_mod.CONFIG.exists() and instance_state.darwin_owner_managed(ENGINE):
        try:
            if instance_state.darwin_active_owner(ENGINE) != "native":
                sys.exit("install: switch to the Mac state owner with ./sc runtime host before reinstalling")
        except instance_state.MaintenanceCutoverRequired as exc:
            sys.exit(f"install: {exc}")
    if darwin and installed and requested_runtime is None:
        selected_runtime = _runtime_module().read_mode(ports_mod.CONFIG)
    try:
        sc_wrapper.check_install()
    except sc_wrapper.WrapperError as exc:
        sys.exit(f"install: {exc}")
    try:
        validate_gitignore(REPO_ROOT)
    except GitignoreError as exc:
        sys.exit(f"install: {exc}")
    pinned, source = install_provenance()
    candidate = check_darwin_runtime(selected_runtime) if darwin else None

    # Bind this installation before creating any database, snapshot, map, or
    # other per-instance artifact. Retries and --force validate and retain the
    # same identity instead of deriving a second private root.
    step("Establishing installation identity")
    try:
        installation_state = instance_state.resolve(
            instance_config=ports_mod.CONFIG,
            id_factory=(lambda: candidate) if candidate is not None else None,
        )
    except instance_state.InstanceStateError as exc:
        # A refused private state directory is an operator fix, not a crash:
        # the message names the directory and the command.
        sys.exit(f"install: {exc}")
    if candidate is not None and installation_state.instance_id != candidate:
        sys.exit("install: installation identity changed during the bridge challenge; retry")
    print(f"  instance : {installation_state.instance_id}")

    # 2. Requirements ---------------------------------------------------------
    step("Checking requirements")
    report_host_runtime()
    if not shutil.which("git"):
        print("  ⚠ git not on PATH — needed for the commit→PR flow later.")
    if not shutil.which("curl"):
        print("  ⚠ curl not on PATH — needed to auto-install a missing harness.")
    # Docker is the default run path (the sandbox); guide if it's missing or
    # under-configured. Never fatal — `./sc serve`+`boot` run without it. A
    # host-runtime install never needs docker, so it is not even probed.
    if selected_runtime == RUNTIME_HOST:
        report_host_runtime_selected()
    elif not darwin:
        report_docker()

    # 3. Ensure harness CLIs --------------------------------------------------
    # Install every managed harness if missing. The picker only offers surfaces
    # each manifest has proved.
    # instance.json's harness is the launch default; the picker overrides it
    # per-launch.
    step("Ensuring managed harness CLIs")
    if skip_harness:
        print("  --skip-harness-install set — detecting only, not installing")
        for n in HARNESS_INSTALL:
            print(f"  {n:9} {'✓ present' if _harness_installed(n) else 'absent'}")
        global_pointer.reconcile()
    else:
        ensure_harnesses()
    harness = detect_harness() or "claude"  # claude preferred; both should be present
    print(f"  → default harness for instance.json: {harness}")

    # 3.1 Harness login — the sandbox mounts host creds in, so a one-time host
    # login is what populates them. Detect + guide; the oauth flow isn't scriptable.
    # A host runtime uses the installing session's own sign-in, so ask the harness.
    if selected_runtime == RUNTIME_HOST:
        step("Harness sign-in (this account session — the host IS the runtime)")
        report_host_logins()
    else:
        step("Harness login (one-time, on the host — the sandbox mounts these creds in)")
        report_logins()

    # 3.5 Wire the host repo's .gitignore -------------------------------------
    step("Wiring .gitignore")
    try:
        changed_gitignore = ensure_gitignore()
    except GitignoreError as exc:
        sys.exit(f"install: {exc}")
    print("  installed canonical subfloor ignore block" if changed_gitignore
          else "  (already canonical)")

    # 3.55 Engine = gitignored dependency (B7) — untrack it + pin its version ---
    # The bootstrap checkout staged .super-coder/ into the fork's index; drop it
    # so the fork's git surfaces show only the project, and record the upstream
    # SHA so `./sc rollback` has an engine version to restore to.
    step("Making the engine a dependency (untrack + pin)")
    print("  git rm -r --cached .super-coder (files kept on disk)" if untrack_engine()
          else "  (engine already untracked)")
    callable_floor.require_callable_floor(
        REPO_ROOT,
        expected_ref=pinned,
        allow_unpinned=pinned is None,
        context="install",
    )
    if pinned is not None and source is not None:
        write_engine_provenance(pinned, source)
        print(f"  pinned engine.ref at {pinned[:12]} with tracked source provenance")
    elif pinned is not None:
        write_engine_ref(pinned)
        print(f"  pinned engine.ref at {pinned[:12]}")
        print("  (engine source is unavailable — fresh clones will refuse install)")
    else:
        print("  (could not resolve upstream ref — `./sc update` will pin it)")
    # First engine hash manifest: the checkout just brought the engine in, so
    # disk == upstream right now. From here, `./sc update` detects (and refuses
    # to silently overwrite) any local edit to an engine file.
    n = engine_manifest.write_manifest(engine_manifest.ENGINE_PATHS)
    print(f"  engine manifest written ({n} files) — local engine edits now detected on update")

    # 3.6 Create the shared scratch / handoff dir -----------------------------
    # A host-repo dir for screenshots, drafts, quick handoffs. The CONNECTIONS
    # boot block states its path by convention (<repo_root>/shared) — create it
    # so the path it points at exists.
    step("Creating shared/ (scratch + handoff dir)")
    create_shared_scaffolds(REPO_ROOT)

    # 4. Strip super-coder's per-instance content -----------------------------
    step("Stripping Subfloor's per-instance content (a fork inherits the system, not the memory)")
    for p in STRIP:
        if p.exists():
            p.unlink()
            print(f"  removed {p.relative_to(REPO_ROOT)}")
        else:
            print(f"  (already absent) {p.relative_to(REPO_ROOT)}")

    # 5. Build the system DB --------------------------------------------------
    run_critical_phase(
        "Building the system DB (schema + migrations)",
        [PY, str(ENGINE / "scripts/rebuild.py")],
    )

    # 6. Seed the starting team (interactive: username only) ------------------
    if starting_team_exists():
        step("Seeding this fork's starting team")
        print("  (already seeded by an incomplete prior install)")
    else:
        run_critical_phase(
            "Seeding this fork's starting team",
            [PY, str(ENGINE / "scripts/init_fork.py"), *fork_args],
        )
    if not starting_team_exists():
        sys.exit(
            "install: starting team is incomplete — expected one active user "
            "and ten active shells; repair the seed failure, then retry: ./sc install"
        )

    # 7. Wire the auto-remap hooks + map the host repo --------------------------
    # map-setup points core.hooksPath at the tracked hooks so the dr_* catalogue
    # stays fresh on every pull/checkout/rebase, then runs the initial map. The
    # Cartographer shell (seeded above) tunes map.config.json + heals later.
    # install maintains the instance itself: its children run as the engine,
    # not as a launched shell whose token the installing terminal may carry
    # (the same child environment update gives map-setup).
    import engine_identity  # lazy: install.py is also copied standalone

    admin_env = engine_identity.engine_internal_env()
    run_critical_phase(
        "Wiring map automation + mapping the repo (dr_* catalogue)",
        [PY, str(ENGINE / "scripts/map_setup.py")],
        env=admin_env,
    )

    # 8. Persist: snapshot + render ------------------------------------------
    run_critical_phase(
        "Serializing the installed state",
        [PY, str(ENGINE / "scripts/snapshot.py")],
        env=admin_env,
    )
    run_critical_phase(
        "Rendering installed shell surfaces",
        [PY, str(ENGINE / "scripts/render.py"), "flat"],
        env=admin_env,
    )

    # 8.5 Install the `subfloor` operator command — a bash + fish shell function
    # shared by every checkout this host user owns (shell_alias.py). It replaces
    # the retired make-alias surface; the fork's own Makefile is never touched.
    step("Installing the subfloor command (bash + fish)")
    try:
        for line in shell_alias.install():
            print(f"  {line}")
    except shell_alias.AliasError as exc:
        print(f"  ⚠ {exc}")
        print("  re-run `./sc alias` after fixing it; `./sc <verb>` works meanwhile")

    # The user-local command is shared by every installed checkout. Register
    # only after all checkout setup phases have succeeded, and revalidate the
    # target while holding the lifecycle lock so a concurrent install/remove
    # cannot replace or steal it between preflight and commit.
    step("Wiring managed host sc wrapper")
    try:
        print(f"  {sc_wrapper.register_install(REPO_ROOT)}")
    except sc_wrapper.WrapperError as exc:
        sys.exit(f"install: {exc}")

    # Record harness + installed marker in instance.json ---------------------
    cfg = ports_mod.resolve(persist=False)
    cfg["harness"] = harness
    cfg["installed_at"] = datetime.now(timezone.utc).date().isoformat()
    # The runtime key is written only when the operator chose one: an absent
    # key reads as sandbox everywhere, and a --force re-install without the
    # flag keeps whatever runtime the install already selected.
    if darwin:
        cfg[RUNTIME_KEY] = selected_runtime
    elif requested_runtime is not None:
        cfg[RUNTIME_KEY] = requested_runtime
    installer_changes = {
        key: cfg[key]
        for key in (*ports_mod.PORT_KEYS, "harness", "installed_at", RUNTIME_KEY)
        if key in cfg
    }
    stored = record_installation(installer_changes, installation_state.instance_id)

    if darwin and selected_runtime == RUNTIME_SANDBOX:
        prepare_darwin_docker_owner(selected_runtime)

    # 9. Done -----------------------------------------------------------------
    step("Installed ✓")
    print(f"  harness : {harness}")
    print(f"  runtime : {stored.get(RUNTIME_KEY) or RUNTIME_SANDBOX}")
    print(f"  GUI port: {cfg['port']}  (http://127.0.0.1:{cfg['port']})")
    print("\nNext:")
    print("  git add -A && git commit --no-verify -m 'chore: install subfloor'")
    print(f"  {shell_alias.activation_hint()}")
    if (stored.get(RUNTIME_KEY) or RUNTIME_SANDBOX) == RUNTIME_HOST:
        print("  subfloor launch     # starts the host review server + GUI")
        print("  subfloor enter      # boot your shell on the host")
    else:
        print("  subfloor launch     # starts the sandbox + GUI")
        print("  subfloor enter      # attach + boot your shell")
    print("  (`./sc launch` / `./sc enter` from this directory are the same commands)")
    if "--manager" in argv:
        step("Enabling the optional Subfloor Manager")
        return subprocess.call([str(REPO_ROOT / "sc"), "manager", "install", "--root", str(REPO_ROOT.parent)])
    print("  ./sc manager install   # optional per-user installation manager")
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
