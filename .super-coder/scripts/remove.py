#!/usr/bin/env python3
"""Safely remove an installed subfloor engine from its host repository.

The removal backup is the one intentional residue:

    .sc-state/db_backups/removal/<timestamp>/

Everything destructive is gated on an exact target, clean shell worktrees, a
quiesced repo runtime, and a verified WAL-safe database backup.  Machine-wide
harnesses, credentials, shared engine-base images, project files, branches, and
unrelated Git configuration are outside this command's ownership boundary.
Install-labeled fork-extension images and dependency volumes are removed only
after the verified backup gate.  An install that shows no sign of ever having
used Docker does not need it: when a Docker CLI is present but its daemon does
not answer, the container check and that cleanup are left out and reported,
never claimed.  An install that has used Docker is refused until it answers.
Managed Mac installs retain the verified owner archive outside the checkout.

Usage:
    ./sc remove [--dry-run] [--yes]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
STATE_DIR = REPO_ROOT / ".sc-state"
BACKUP_ROOT = STATE_DIR / "db_backups" / "removal"

sys.path.insert(0, str(ENGINE / "scripts"))
import db_backup
import engine_manifest
import install
import instance_state
import make_cleanup
import sandbox_devkit
import sc_wrapper
import state_relocation

BACKUP_IGNORE = "/.sc-state/db_backups/"
BACKUP_IGNORE_COMMENT = "# subfloor removal backup — preserved after make dos-remove"
MANAGED_WORKTREES = ".sc-worktrees"
VISUAL_QA_WORKFLOW = Path(".github/workflows/subfloor-visual-qa.yml")
VISUAL_QA_MARKER = "# managed-by: subfloor — visual-qa shim "

DOCKER_PROBE_SECONDS = 20

_ACTIVE_MANIFEST: Path | None = None
_ACTIVE_DATA: dict | None = None


class RemoveError(RuntimeError):
    """A safety gate failed; no further teardown may proceed."""


def _run(
    *args: str,
    cwd: Path,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        list(args), cwd=cwd, capture_output=True, text=True, check=False
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RemoveError(f"{' '.join(args)} failed: {detail or result.returncode}")
    return result


def _inside(path: Path, root: Path) -> bool:
    try:
        path.absolute().relative_to(root.absolute())
        return True
    except ValueError:
        return False


def validate_target(repo_root: Path = REPO_ROOT) -> Path:
    root = repo_root.resolve()
    if root in {Path("/"), Path.home().resolve()}:
        raise RemoveError(f"refusing unsafe repository root: {root}")
    if (repo_root / ".git").is_file():
        raise RemoveError(
            "remove must run from the main checkout, not a linked worktree"
        )
    top = _run("git", "rev-parse", "--show-toplevel", cwd=repo_root)
    if top.returncode != 0:
        raise RemoveError("remove requires the installed host to be a Git repository")
    git_root = Path(top.stdout.strip()).resolve()
    if git_root != root:
        raise RemoveError(f"engine root and Git root disagree: {root} != {git_root}")

    origin = _run("git", "remote", "get-url", "origin", cwd=root)
    if origin.returncode == 0:
        name = origin.stdout.strip().rstrip("/").split("/")[-1].removesuffix(".git")
        if name in install.SOURCE_REPO_NAMES:
            raise RemoveError(
                "this is the subfloor source repository; remove is fork-only"
            )
    return root


def _parse_worktrees(text: str) -> list[Path]:
    paths: list[Path] = []
    for line in text.splitlines():
        if line.startswith("worktree "):
            paths.append(Path(line.removeprefix("worktree ")))
    return paths


def managed_worktrees(repo_root: Path) -> list[Path]:
    result = _run("git", "worktree", "list", "--porcelain", cwd=repo_root, check=True)
    managed = (repo_root / MANAGED_WORKTREES).absolute()
    return [path for path in _parse_worktrees(result.stdout) if _inside(path, managed)]


def dirty_worktrees(worktrees: list[Path]) -> list[Path]:
    dirty: list[Path] = []
    for path in worktrees:
        result = _run("git", "status", "--porcelain", "--untracked-files=all", cwd=path)
        if result.returncode != 0 or result.stdout.strip():
            dirty.append(path)
    return dirty


def remove_worktrees(repo_root: Path, worktrees: list[Path]) -> None:
    newly_dirty = dirty_worktrees(worktrees)
    if newly_dirty:
        joined = "\n  - ".join(str(path) for path in newly_dirty)
        raise RemoveError(f"worktree became dirty; refusing removal:\n  - {joined}")
    for path in worktrees:
        _run("git", "worktree", "remove", str(path), cwd=repo_root, check=True)
        print(f"  removed clean worktree {path}")
    _run("git", "worktree", "prune", cwd=repo_root, check=True)


def engine_drift(repo_root: Path) -> tuple[dict[str, str], list[str]]:
    edits = engine_manifest.local_edits()
    manifest = ENGINE / "engine.manifest"
    known: set[str] = set()
    try:
        known = set(json.loads(manifest.read_text()))
    except (OSError, json.JSONDecodeError):
        pass
    added: list[str] = []
    engine_root = repo_root / ".super-coder"
    if engine_root.is_dir() and known:
        for path in engine_root.rglob("*"):
            if not path.is_file() or path.name == "engine.manifest":
                continue
            engine_rel = path.relative_to(engine_root)
            if (
                engine_rel.parts[0] in {"run", "logs"}
                or path.name == "instance.json"
                or path.name.startswith("shell_db.db")
            ):
                continue
            rel = str(path.relative_to(repo_root))
            if rel not in known and "__pycache__" not in path.parts:
                added.append(rel)
    return edits, sorted(added)


def show_plan(
    repo_root: Path,
    database: Path | str,
    worktrees: list[Path],
    edits: dict[str, str],
    added: list[str],
    *,
    mac_archive: Path | None = None,
    docker_note: list[str] | None = None,
) -> None:
    print("subfloor remove — teardown plan")
    print(f"  repository : {repo_root}")
    display = "(no live DB)" if isinstance(database, Path) and not database.exists() else database
    print(f"  database   : {display}")
    if mac_archive is None:
        print(f"  backups    : {instance_state.removal_backup_root(repo_root) / 'removal'}/<UTC timestamp>/")
    else:
        print(f"  backups    : verified Mac archive under {mac_archive}")
    print(f"  worktrees  : {len(worktrees)} clean managed worktree(s)")
    if edits or added:
        print(f"  engine drift: {len(edits)} changed + {len(added)} added file(s)")
        for path, state in sorted(edits.items()):
            print(f"    {state:8} {path}")
        for path in added:
            print(f"    added    {path}")
    print("  remove     : repo runtime, engine, generated state, shell worktrees,")
    print("               install-owned extension images/volumes and integration")
    if docker_note:
        print(f"  docker     : {docker_note[0]}")
        for line in docker_note[1:]:
            print(f"               {line}")
    print("  scaffolds  : remove only unchanged installer-owned placeholders")
    print("  preserve   : project files, branches, unrelated Git config, shared")
    print("               machine tools, harness profiles,")
    print("               credentials, engine-base images, and backups")


def confirm(repo_root: Path) -> None:
    phrase = f"REMOVE {repo_root.name}"
    if not sys.stdin.isatty():
        raise RemoveError(
            f"non-interactive stdin requires --yes (confirmation is {phrase!r})"
        )
    try:
        answer = input(f"Type '{phrase}' to continue: ").strip()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer != phrase:
        raise RemoveError("remove aborted; nothing was stopped or deleted")


def ensure_backup_ignore(repo_root: Path) -> None:
    gitignore = repo_root / ".gitignore"
    text = install._read_gitignore(gitignore) if gitignore.exists() else ""
    install.gitignore_without_managed(text)  # validate before first mutation
    lines = text.splitlines()
    if BACKUP_IGNORE in {line.strip() for line in lines}:
        return
    suffix = "" if not text or text.endswith(("\n", "\r")) else "\n"
    install._write_gitignore(
        gitignore,
        text + suffix + f"\n{BACKUP_IGNORE_COMMENT}\n{BACKUP_IGNORE}\n"
    )


def new_backup_dir(repo_root: Path, *, mac_archive: Path | None = None) -> Path:
    if mac_archive is not None:
        root = mac_archive / "removal"
        state_relocation._ensure_private_directory(root)
    else:
        private_state = instance_state._bound_private_state(repo_root / ".super-coder")
        if private_state is not None and instance_state.active_database_path(
            repo_root / ".super-coder", private_state=private_state
        ) == private_state.database:
            root = state_relocation.prepare_removal_archive(private_state) / "removal"
        else:
            root = instance_state.removal_backup_root(repo_root) / "removal"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    destination = root / stamp
    destination.mkdir(parents=True, mode=0o700)
    os.chmod(destination, 0o700)
    db_backup._probe_writable(destination)
    return destination


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _db_metadata(path: Path) -> tuple[int, str]:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        version = int(con.execute("PRAGMA user_version").fetchone()[0])
        integrity = str(con.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        con.close()
    return version, integrity


def write_manifest(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def removal_manifest(repo_root: Path, destination: Path) -> dict:
    engine_ref_path = repo_root / ".sc-state" / "engine.ref"
    engine_ref = ""
    try:
        engine_ref = engine_ref_path.read_text().strip()
    except OSError:
        pass
    return {
        "format_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "repository": str(repo_root),
        "engine_ref": engine_ref or None,
        "status": "preparing",
        "removed": [],
        "skipped": [],
        "preserved": [str(destination)],
        "errors": [],
    }


def backup_database(
    repo_root: Path,
    destination: Path,
    source: Path,
) -> tuple[Path | None, dict]:
    data = removal_manifest(repo_root, destination)
    if not source.exists():
        data["database"] = None
        data["status"] = "backed_up"
        return None, data

    source_version, _ = _db_metadata(source)
    backup = db_backup.backup_database(source, destination, "removal", keep=1_000_000)
    if backup is None:
        raise RemoveError("live database disappeared before backup")
    os.chmod(backup, 0o600)
    backup_version, integrity = _db_metadata(backup)
    if integrity != "ok":
        raise RemoveError(f"backup integrity check failed: {integrity}")
    if backup_version != source_version:
        raise RemoveError(
            f"backup user_version mismatch: {backup_version} != {source_version}"
        )
    data["database"] = {
        "source": str(source),
        "file": backup.name,
        "bytes": backup.stat().st_size,
        "sha256": _sha256(backup),
        "user_version": backup_version,
        "integrity_check": integrity,
    }
    data["status"] = "backed_up"
    return backup, data


def stop_running_jobs(repo_root: Path) -> None:
    jobs = repo_root / ".super-coder" / "run" / "jobs"
    if not jobs.is_dir():
        return
    for jobdir in sorted(path for path in jobs.iterdir() if path.is_dir()):
        try:
            meta = json.loads((jobdir / "meta.json").read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get("finished_at") is not None:
            continue
        pid = meta.get("pid")
        if not pid:
            continue
        result = _run(str(repo_root / "sc"), "job", "kill", jobdir.name, cwd=repo_root)
        if result.returncode != 0 and "already finished" not in result.stderr:
            raise RemoveError(
                f"could not stop durable job {jobdir.name}: "
                f"{(result.stderr or result.stdout).strip()}"
            )


def _pg_configured(repo_root: Path) -> bool:
    try:
        instance = json.loads(
            (repo_root / ".super-coder" / "instance.json").read_text()
        )
    except (OSError, json.JSONDecodeError):
        return False
    return "pg" in instance


def quiesce_runtime(
    repo_root: Path, *, mac_phase: str | None = None, container_check: bool = True,
) -> None:
    """Stop this install's runtime and prove it stopped.

    `container_check=False` is for the one case main has already decided and
    reported: no Docker daemon answers and nothing shows this install ever
    used Docker. Otherwise a container listing that fails is a refusal.
    """
    docker = shutil.which("docker")
    if mac_phase not in ("removing", "removed"):
        stop_running_jobs(repo_root)
        result = _run(str(repo_root / "sc"), "down", cwd=repo_root)
        if result.stdout:
            print(result.stdout.rstrip())
        if result.returncode != 0:
            # A no-Docker Linux host cannot run the sidecar absence check.
            if sys.platform != "darwin" and docker is None and not _pg_configured(repo_root):
                print("→ no Docker CLI and no configured PG sidecar; checking host listener")
            else:
                raise RemoveError(
                    "runtime shutdown failed: "
                    + ((result.stderr or result.stdout).strip() or str(result.returncode))
                )
    if sys.platform == "darwin":
        from launchd_services import BROKERS, Job, ServiceError

        try:
            for kind in BROKERS:
                Job(kind).stop(uninstall=True)
        except (OSError, ValueError, ServiceError, subprocess.SubprocessError) as exc:
            raise RemoveError(f"launchd broker shutdown failed: {exc}") from exc
    if docker and mac_phase is None and container_check:
        names = _run(
            docker,
            "ps",
            "-a",
            "--format",
            "{{.Names}}",
            cwd=repo_root,
        )
        if names.returncode != 0:
            raise RemoveError(
                "cannot list Docker containers to prove the runtime is stopped: "
                + ((names.stderr or names.stdout).strip().splitlines() or [str(names.returncode)])[0]
                + ". Start Docker, then retry ./sc remove"
            )
        remaining = set(install_container_names(repo_root)) & set(names.stdout.splitlines())
        if remaining:
            raise RemoveError(
                "runtime shutdown left container(s): "
                + ", ".join(sorted(remaining))
            )
    port_result = _run(
        sys.executable,
        str(repo_root / ".super-coder" / "scripts" / "ports.py"),
        "port",
        cwd=repo_root,
    )
    if port_result.returncode == 0 and port_result.stdout.strip().isdigit():
        port = int(port_result.stdout.strip())
        try:
            connection = socket.create_connection(("127.0.0.1", port), timeout=0.25)
        except OSError:
            pass
        else:
            connection.close()
            raise RemoveError(
                f"runtime shutdown left a listener on 127.0.0.1:{port}; "
                "stop the foreground server and retry"
            )


def cleanup_makefile(repo_root: Path) -> bool:
    # Legacy forks may still carry the retired make-alias include; the same
    # unwiring `./sc make-cleanup` performs, so a remove never leaves it behind.
    return make_cleanup.cleanup_makefile(repo_root)


def cleanup_gitignore(repo_root: Path) -> bool:
    path = repo_root / ".gitignore"
    existing = install._read_gitignore(path) if path.exists() else ""
    try:
        updated = install.gitignore_without_managed(existing)
    except install.GitignoreError as exc:
        raise RemoveError(str(exc)) from exc
    if BACKUP_IGNORE not in {line.strip() for line in updated.splitlines()}:
        separator = "" if not updated or updated.endswith(("\n", "\r")) else "\n"
        updated += separator + f"{BACKUP_IGNORE_COMMENT}\n{BACKUP_IGNORE}\n"
    if updated == existing:
        return False
    install._write_gitignore(path, updated)
    return True


def cleanup_hooks(repo_root: Path) -> bool:
    current = _run("git", "config", "--get", "core.hooksPath", cwd=repo_root)
    if current.returncode != 0:
        return False
    raw = current.stdout.strip()
    configured = Path(raw).expanduser()
    if not configured.is_absolute():
        configured = repo_root / configured
    if configured.resolve() != (repo_root / ".super-coder" / "hooks").resolve():
        return False
    _run("git", "config", "--unset", "core.hooksPath", cwd=repo_root, check=True)
    return True


def cleanup_upstream_remotes(repo_root: Path) -> list[str]:
    remotes = _run("git", "remote", cwd=repo_root, check=True).stdout.splitlines()
    removed: list[str] = []
    for remote in remotes:
        if remote == "origin":
            continue
        url = _run("git", "remote", "get-url", remote, cwd=repo_root)
        if url.returncode != 0:
            continue
        name = url.stdout.strip().rstrip("/").split("/")[-1].removesuffix(".git")
        if name not in install.SOURCE_REPO_NAMES:
            continue
        _run("git", "remote", "remove", remote, cwd=repo_root, check=True)
        removed.append(remote)
    return removed


def _remove_path(path: Path, repo_root: Path) -> bool:
    if not _inside(path, repo_root):
        raise RemoveError(f"refusing path outside repository: {path}")
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return True
    if path.is_dir():
        if not path.resolve().is_relative_to(repo_root.resolve()):
            raise RemoveError(f"refusing directory outside repository: {path}")
        shutil.rmtree(path)
        return True
    return False


def cleanup_visual_qa(repo_root: Path) -> bool:
    path = repo_root / VISUAL_QA_WORKFLOW
    if not path.is_file():
        return False
    try:
        first = path.read_text().splitlines()[0]
    except (OSError, IndexError):
        return False
    if not first.startswith(VISUAL_QA_MARKER):
        return False
    path.unlink()
    return True


def cleanup_shared_scaffolds(repo_root: Path) -> list[str]:
    removed: list[str] = []
    receipt = repo_root / install.SCAFFOLD_RECEIPT
    if receipt.resolve() != receipt or not receipt.is_file():
        return removed
    owned = receipt.read_text().splitlines()
    for relative in reversed(install.SHARED_SCAFFOLDS):
        directory = repo_root / relative
        keep = directory / ".gitkeep"
        if keep.resolve() != keep or not keep.is_file() or keep.stat().st_size:
            continue
        if install.scaffold_identity(repo_root, relative) in owned and list(directory.iterdir()) == [keep]:
            keep.unlink()
            directory.rmdir()
            removed.append(str(relative))
    return removed


def cleanup_state(repo_root: Path) -> list[str]:
    state = repo_root / ".sc-state"
    removed: list[str] = []
    if not state.is_dir():
        return removed
    for child in list(state.iterdir()):
        if child.name == "db_backups":
            continue
        if _remove_path(child, repo_root):
            removed.append(str(child.relative_to(repo_root)))
    return removed


def remove_installation(repo_root: Path) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    preserved: list[str] = []
    if cleanup_hooks(repo_root):
        removed.append("git config core.hooksPath")
    removed.extend(f"git remote {name}" for name in cleanup_upstream_remotes(repo_root))
    if cleanup_makefile(repo_root):
        removed.append("Makefile subfloor alias integration")
    if cleanup_gitignore(repo_root):
        removed.append(".gitignore subfloor rules")
    if cleanup_visual_qa(repo_root):
        removed.append(str(VISUAL_QA_WORKFLOW))
    elif (repo_root / VISUAL_QA_WORKFLOW).exists():
        preserved.append(str(VISUAL_QA_WORKFLOW))
    removed.extend(cleanup_shared_scaffolds(repo_root))
    # Git removes each checkout but leaves its enclosing directory behind.
    parent = repo_root / MANAGED_WORKTREES
    if not parent.is_symlink() and parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()
        removed.append(MANAGED_WORKTREES)

    for relative in install.GENERATED_INSTALL_PATHS:
        if _remove_path(repo_root / relative, repo_root):
            removed.append(str(relative))
    removed.extend(cleanup_state(repo_root))

    # Engine and dispatcher are last: every fallible engine-backed operation
    # above must finish while the installed command still exists.
    for relative in (Path(".super-coder"), Path("sc")):
        if _remove_path(repo_root / relative, repo_root):
            removed.append(str(relative))
    return removed, preserved


def install_container_names(repo_root: Path) -> tuple[str, str]:
    """The sandbox and Postgres sidecar containers of the install at `repo_root`."""
    return f"sc-{repo_root.name}", f"sc-pg-{repo_root.name}"


def docker_use_evidence(repo_root: Path) -> list[str]:
    """What this install records about having used Docker; empty when nothing does.

    The `runtime` key is one sign among several and is never trusted alone.
    It can be switched to host while the sandbox container still exists, and
    it lives in instance.json, which a sandboxed shell can write. Anything
    unreadable counts as evidence: the question is whether removal may go on
    without asking Docker, so doubt answers no.
    """
    import runtime

    engine = repo_root / ".super-coder"
    try:
        config = json.loads((engine / "instance.json").read_text())
    except (OSError, json.JSONDecodeError):
        config = None
    if not isinstance(config, dict):
        return ["instance.json cannot be read, so its runtime is unknown"]
    evidence: list[str] = []
    if runtime.read_mode(engine / "instance.json") != runtime.HOST:
        evidence.append("the sandbox runtime is selected")
    if "pg" in config:
        evidence.append("a Postgres sidecar is configured (pg in instance.json)")
    if "sandbox_resources" in config:
        evidence.append("a sandbox memory limit is configured (sandbox_resources in instance.json)")
    if config.get(instance_state.DARWIN_OWNER_MANAGED):
        evidence.append("a Docker state owner is bound (darwin_owner_managed in instance.json)")
    # Directories only the sandbox lifecycle creates. The first is made by
    # every image build and every --no-build preflight, so it is there after
    # any sandbox launch; the second holds the image status, the provisioning
    # receipt and the package proof; the third is made by a sandbox `enter`.
    # Their existence is the evidence, empty or not.
    local = repo_root / ".sc-state" / "local"
    for path, label in (
        (local / "runtime-flags", "a sandbox image step has run (.sc-state/local/runtime-flags)"),
        (local / "dev-kit", "sandbox image or provisioning records exist (.sc-state/local/dev-kit)"),
        (engine / "run" / "enter-leases",
         "a shell has entered the sandbox (.super-coder/run/enter-leases)"),
    ):
        if path.is_symlink() or path.exists():
            evidence.append(label)
    return evidence


def docker_daemon_problem(repo_root: Path) -> str | None:
    """Why the Docker daemon cannot be asked anything, in one line.

    None when there is no Docker CLI (nothing to ask with) or the daemon
    answers. Uses the caller's own Docker selection, the one the container
    check and the dev-kit cleanup would use. The line is Docker's own and may
    name the endpoint: it is for the terminal, never for the manifest.
    """
    docker = shutil.which("docker")
    if docker is None:
        return None
    try:
        result = subprocess.run(
            [docker, "version", "--format", "{{.Server.Version}}"], cwd=repo_root,
            capture_output=True, text=True, check=False, timeout=DOCKER_PROBE_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return f"the daemon did not answer within {DOCKER_PROBE_SECONDS} seconds"
    except OSError as exc:
        return f"cannot run docker: {exc}"
    if result.returncode == 0 and result.stdout.strip():
        return None
    lines = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()]
    return lines[0] if lines else f"docker version exited {result.returncode}"


def skipped_docker_checks(repo_root: Path) -> list[tuple[str, str]]:
    """Each Docker step removal leaves out, with the command that checks it later."""
    sandbox, sidecar = install_container_names(repo_root)
    volumes, images = sandbox_devkit.owned_resource_queries(repo_root / ".super-coder")
    listing = "docker ps -a --format '{{.Names}}' | grep -x " + " ".join(
        f"-e {shlex.quote(name)}" for name in (sandbox, sidecar)
    )
    return [
        (f"the check that no {sandbox} or {sidecar} container remains", listing),
        ("the removal of dev-kit volumes this install owns", volumes),
        ("the removal of fork images this install owns", images),
    ]


def skipped_docker_note(repo_root: Path, problem: str) -> list[str]:
    """The lines that say which Docker steps are not done, and why."""
    checks = skipped_docker_checks(repo_root)
    return [
        f"Docker checks NOT performed: the Docker daemon is not reachable ({problem}).",
        "Nothing this install records shows it ever used Docker, so removal continues without:",
        *(f"  {step}" for step, _command in checks),
        "With Docker running, confirm nothing is left with:",
        *(f"  {command}" for _step, command in checks),
    ]


def docker_refusal_note(problem: str, evidence: list[str]) -> list[str]:
    """The lines that say removal needs Docker and cannot have it."""
    return [
        f"removal will be refused: the Docker daemon is not reachable ({problem}).",
        "This install has used Docker, so its containers, volumes and images must be checked",
        "and removed through it: " + "; ".join(evidence) + ".",
        "Start Docker, then retry.",
    ]


def mac_provider_problem(engine: Path, record) -> str | None:
    """Why a managed Mac install's bound Docker provider cannot be used, in one line.

    Removal archives and removes the install's Docker state volume through
    that provider, whichever runtime is selected now, so it is asked before
    anything is stopped. None when it answers as the daemon that was bound.
    """
    from darwin_docker_state import DockerOwner

    try:
        DockerOwner(engine, record.instance_id, record.binding).validate_backend(require_image=False)
    except (state_relocation.RelocationError, OSError, ValueError, subprocess.SubprocessError) as exc:
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        return lines[0] if lines else type(exc).__name__
    return None


def mac_provider_refusal(record, problem: str) -> list[str]:
    """The lines that say a managed Mac install cannot be removed yet."""
    context = record.binding.context
    return [
        f"removal will be refused: the Docker provider bound to this install is not reachable ({problem}).",
        f"Its state volume {record.binding.volume} is archived and removed through Docker context",
        f"'{context}'. Start that provider, check `docker --context {context} info`, then retry.",
    ]


def cleanup_devkit_resources(repo_root: Path, *, docker_binding=None) -> list[str]:
    if shutil.which("docker") is None:
        return []
    runner = subprocess.run
    if docker_binding is not None:
        from darwin_docker_state import DockerOwner, bound_subprocess

        engine = repo_root / ".super-coder"
        native = instance_state.resolve(instance_config=engine / "instance.json", create=False)
        docker = DockerOwner(engine, native.instance_id, docker_binding)
        docker.validate_backend(require_image=False)
        runner = bound_subprocess(docker.binding.context, timeout=60)
    try:
        return sandbox_devkit.cleanup_owned_resources(repo_root / ".super-coder", runner=runner)
    except sandbox_devkit.SandboxImageError as exc:
        raise RemoveError(f"could not remove owned dev-kit resources: {exc}") from exc


def inspect_mac_removal(engine: Path, private_state: instance_state.InstanceState | None):
    if not instance_state.darwin_owner_managed(engine):
        return None
    from state_switch import SwitchControl

    if private_state is None:
        raise RemoveError("cannot establish the Mac installation's state identity")
    control = SwitchControl(private_state)
    with control.fence(exclusive=False):
        record = control.read()
        if record.operation != "remove":
            _ = record.active
    return control, record


def backup_and_remove_mac_owner(repo_root: Path, destination: Path, record) -> dict:
    import darwin_state_control
    import state_transfer

    archive = darwin_state_control.remove_docker_state(repo_root / ".super-coder")
    verified = state_transfer.verify_archive(archive, record.instance_id)
    backup = archive / state_transfer.DATABASE
    data = removal_manifest(repo_root, destination)
    data["preserved"].append(str(archive))
    data["database"] = {
        "file": str(backup),
        "bytes": backup.stat().st_size,
        "sha256": verified["files"][state_transfer.DATABASE],
        "user_version": verified["database"]["user_version"],
        "integrity_check": verified["database"]["integrity"],
    }
    data["removed"].append(f"docker volume {record.binding.volume}")
    data["status"] = "backed_up"
    return data


def verify_removed(repo_root: Path) -> list[str]:
    remaining: list[str] = []
    for relative in (
        Path(".super-coder"),
        Path(".sc-worktrees"),
        Path("sc"),
        *install.GENERATED_INSTALL_PATHS,
    ):
        if (repo_root / relative).exists() or (repo_root / relative).is_symlink():
            remaining.append(str(relative))
    if make_cleanup.makefile_still_wired(repo_root):
        remaining.append("Makefile alias include")
    return remaining


def _signal_handler(signum: int, _frame: object) -> None:
    if _ACTIVE_MANIFEST is not None and _ACTIVE_DATA is not None:
        _ACTIVE_DATA["status"] = "partial"
        _ACTIVE_DATA.setdefault("errors", []).append(f"interrupted by signal {signum}")
        try:
            write_manifest(_ACTIVE_MANIFEST, _ACTIVE_DATA)
        except OSError:
            pass
        print(
            f"\nremove interrupted; backup manifest: {_ACTIVE_MANIFEST}",
            file=sys.stderr,
        )
    raise SystemExit(128 + signum)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="./sc remove",
        description="Safely remove subfloor from this host repository.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show the removal plan; change nothing"
    )
    parser.add_argument(
        "--yes", action="store_true", help="skip the typed confirmation only"
    )
    return parser


def main(argv: list[str]) -> int:
    global _ACTIVE_DATA, _ACTIVE_MANIFEST
    args = build_parser().parse_args(argv)
    manifest_path: Path | None = None
    data: dict | None = None
    maintenance = ExitStack()
    try:
        if os.environ.get("SC_SANDBOX") and os.environ.get(instance_state.DARWIN_VOLUME_STATE_ENV):
            raise RemoveError("remove this installation from the Mac host's main checkout")
        repo_root = validate_target()
        engine = repo_root / ".super-coder"
        private_state = instance_state._bound_private_state(engine)
        managed_mac = inspect_mac_removal(engine, private_state)
        if managed_mac is None:
            database = instance_state.active_database_path(engine)
            show_database = database
            mac_archive = None
        else:
            control, record = managed_mac
            mac_archive = control.root
            owner = record.source if record.operation == "remove" else record.active
            show_database = f"Docker volume {record.binding.volume}" if owner == "docker" else private_state.database
        worktrees = managed_worktrees(repo_root)
        dirty = dirty_worktrees(worktrees)
        if dirty:
            joined = "\n  - ".join(str(path) for path in dirty)
            raise RemoveError(
                f"dirty managed worktree(s) must be resolved first:\n  - {joined}"
            )
        edits, added = engine_drift(repo_root)
        try:
            install.validate_gitignore(repo_root)
        except install.GitignoreError as exc:
            raise RemoveError(str(exc)) from exc
        # A managed Mac install removes its bound Docker state volume, so it
        # always needs its provider. Any other install needs the daemon it
        # used, if it used one.
        docker_note = refusal = None
        skip_docker = False
        if managed_mac is None:
            problem = docker_daemon_problem(repo_root)
            if problem is not None:
                # Only an install that shows no sign of Docker use may be
                # removed without asking Docker; decided once, here, and
                # carried through so the report matches what is done.
                evidence = docker_use_evidence(repo_root)
                if evidence:
                    docker_note = refusal = docker_refusal_note(problem, evidence)
                else:
                    skip_docker = True
                    docker_note = skipped_docker_note(repo_root, problem)
        else:
            problem = mac_provider_problem(engine, record)
            if problem is not None:
                docker_note = refusal = mac_provider_refusal(record, problem)
        show_plan(
            repo_root, show_database, worktrees, edits, added,
            mac_archive=mac_archive, docker_note=docker_note,
        )
        if args.dry_run:
            print("dry-run: no services stopped and no files changed")
            return 0
        if refusal is not None:
            # Known before anything is stopped: refuse here, with every
            # service still running and nothing uninstalled.
            raise RemoveError(" ".join(refusal).removeprefix("removal will be refused: "))
        if not args.yes:
            confirm(repo_root)

        if managed_mac is None:
            maintenance.enter_context(instance_state.native_owner_fence(engine))
        ensure_backup_ignore(repo_root)
        destination = new_backup_dir(repo_root, mac_archive=mac_archive)
        print(f"→ backup destination ready: {destination}")
        if managed_mac is None:
            quiesce_runtime(repo_root, container_check=not skip_docker)
            lease_state = private_state or instance_state.maintenance_state(engine)
            maintenance.enter_context(
                state_relocation.exclusive_maintenance(lease_state, command="remove")
            )
            state_relocation.refuse_live_database_owners(database)
            remove_worktrees(repo_root, worktrees)
            _backup, data = backup_database(repo_root, destination, database)
        else:
            quiesce_runtime(repo_root, mac_phase=record.phase)
            data = backup_and_remove_mac_owner(repo_root, destination, record)
        manifest_path = destination / "manifest.json"
        _ACTIVE_DATA = data
        _ACTIVE_MANIFEST = manifest_path
        write_manifest(manifest_path, data)
        if data["database"] is None:
            print("→ no live DB existed; recorded database: null")
        else:
            print(
                f"→ verified WAL-safe DB backup: {destination / data['database']['file']}"
            )

        if managed_mac is None:
            if skip_docker:
                # The manifest outlives the checkout. It names each step that
                # was left out and its check, and no Docker endpoint.
                data["skipped"].extend(
                    f"docker: {step} was not performed because the Docker daemon did not "
                    f"answer; check with: {command}"
                    for step, command in skipped_docker_checks(repo_root)
                )
                print("→ " + "\n  ".join(docker_note))
            else:
                data["removed"].extend(cleanup_devkit_resources(repo_root))
        else:
            from darwin_state_control import clear_removed_native_state

            remove_worktrees(repo_root, worktrees)
            data["removed"].extend(cleanup_devkit_resources(repo_root, docker_binding=record.binding))
            data["preserved"].append(str(clear_removed_native_state(engine)))
        removed, preserved = remove_installation(repo_root)
        data["removed"].extend(removed)
        data["preserved"].extend(preserved)
        if managed_mac is None and private_state is not None and database == private_state.database:
            if _backup is None:
                raise RemoveError("private live state disappeared before removal")
            state_relocation.remove_private_state(
                private_state,
                verified_backup=_backup,
                lease_held=True,
            )
            data["removed"].append(str(private_state.root))
        remaining = verify_removed(repo_root)
        if remaining:
            data["status"] = "partial"
            data["errors"].append("remaining install surfaces: " + ", ".join(remaining))
            write_manifest(manifest_path, data)
            raise RemoveError(
                "teardown incomplete; remaining surfaces: " + ", ".join(remaining)
            )

        try:
            wrapper_result = sc_wrapper.unregister_install(repo_root)
        except sc_wrapper.WrapperError as exc:
            raise RemoveError(str(exc)) from exc
        print(f"→ managed host sc wrapper: {wrapper_result}")

        data["status"] = "removed"
        write_manifest(manifest_path, data)
        _ACTIVE_DATA = None
        _ACTIVE_MANIFEST = None
        print("→ subfloor removed from this repository")
        print(f"  preserved backup: {destination}")
        print("  review and commit the teardown with: git status")
        return 0
    except (
        RemoveError, instance_state.InstanceStateError,
        state_relocation.RelocationError, OSError, sqlite3.Error, subprocess.SubprocessError,
    ) as exc:
        if manifest_path is not None and data is not None:
            data["status"] = "partial"
            data.setdefault("errors", []).append(str(exc))
            try:
                write_manifest(manifest_path, data)
            except OSError:
                pass
            print(f"  backup manifest: {manifest_path}", file=sys.stderr)
        print(f"remove: {exc}", file=sys.stderr)
        return 1
    finally:
        maintenance.close()


if __name__ == "__main__":
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, _signal_handler)
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
