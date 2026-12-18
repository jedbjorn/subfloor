#!/usr/bin/env python3
"""List a project's declared dependencies, computed on demand from manifests.

The GUI's Dependencies view calls ``scan()`` per request. Nothing is indexed,
persisted, scheduled or exposed as a CLI: every call reads the manifests the
project currently tracks in git and returns the rows.

Scope and safety:

* The project is the declared ``work_repo`` of an external-work install, else
  the home repo. A declared work repo this process cannot reach is reported,
  never swapped for the home repo. Inside the Docker sandbox (``SC_SANDBOX``)
  only mounted paths are reachable, so the report says the sandbox cannot see
  the path rather than that it does not exist.
* Only git-tracked files named like a supported manifest are read, at any
  depth (``web/package.json`` counts).
* A manifest that is a symlink, or that resolves outside the project, is
  skipped unread.
* Manifests are parsed as data (JSON, TOML, line patterns). Nothing in the
  project is imported, executed, or handed to a package manager.
* An empty manifest yields no rows; a malformed, oversized or unreadable one
  is reported by path and the scan continues.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

import toml_compat

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_MANIFESTS = 2000


class MalformedManifest(ValueError):
    """The manifest is not the shape its format requires."""


def _mapping(value, what: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise MalformedManifest(f"{what} is not a table")
    return value


def deps_package_json(text: str) -> list[tuple]:
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MalformedManifest(f"invalid JSON: {exc.msg}") from exc
    data = _mapping(data, "package.json")
    out = []
    for key, kind in (("dependencies", "runtime"), ("devDependencies", "dev")):
        for name, ver in _mapping(data.get(key), key).items():
            out.append(("npm", name, str(ver), kind))
    return out


_REQUIREMENT = re.compile(r"^([A-Za-z0-9_.\-\[\]]+)\s*([=<>!~]=?.*)?$")


def deps_requirements(text: str) -> list[tuple]:
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = _REQUIREMENT.match(line)
        if m:
            out.append(("pip", m.group(1), (m.group(2) or "").strip(), "runtime"))
    return out


def _toml(text: str) -> dict:
    if not text.strip():
        return {}
    if not toml_compat.AVAILABLE:
        raise MalformedManifest("TOML parsing is unavailable on this interpreter")
    try:
        return toml_compat.loads(text)
    except Exception as exc:  # tomllib.TOMLDecodeError and its kin
        raise MalformedManifest(f"invalid TOML: {exc}") from exc


def deps_pyproject(text: str) -> list[tuple]:
    data = _toml(text)
    out = []
    project = _mapping(data.get("project"), "[project]")
    declared = project.get("dependencies") or []
    if not isinstance(declared, list):
        raise MalformedManifest("[project].dependencies is not an array")
    for dep in declared:
        if not isinstance(dep, str):
            raise MalformedManifest("[project].dependencies holds a non-string")
        name = re.split(r"[=<>!~ \[]", dep, maxsplit=1)[0]
        out.append(("pip", name, dep[len(name):].strip(), "runtime"))
    poetry = _mapping(_mapping(data.get("tool"), "[tool]").get("poetry"), "[tool.poetry]")
    for name, ver in _mapping(poetry.get("dependencies"), "[tool.poetry.dependencies]").items():
        if name.lower() != "python":
            out.append(("poetry", name, str(ver), "runtime"))
    return out


def deps_go_mod(text: str) -> list[tuple]:
    return [("go", m.group(1), m.group(2), "runtime")
            for m in re.finditer(r"^\s*([\w./\-]+)\s+(v[\w.\-]+)", text, re.M)]


def deps_cargo(text: str) -> list[tuple]:
    data = _toml(text)
    return [("cargo", name, ver if isinstance(ver, str) else str(ver), "runtime")
            for name, ver in _mapping(data.get("dependencies"), "[dependencies]").items()]


MANIFESTS = {
    "package.json": deps_package_json, "requirements.txt": deps_requirements,
    "pyproject.toml": deps_pyproject, "go.mod": deps_go_mod, "Cargo.toml": deps_cargo,
}


def project_root() -> tuple[Path | None, str | None]:
    """Return the project to read, or an explanation of why there is none."""
    import install

    declared = install.work_repo()
    if not declared:
        return REPO_ROOT, None
    root = Path(declared)
    if not root.is_dir():
        if os.environ.get("SC_SANDBOX"):
            # The API server runs inside the Docker sandbox here, so a path
            # that is missing for it may still exist on the host. Say what
            # this process can see, never that the host path is absent.
            return None, (
                f"configured work repo {declared} is not accessible from inside "
                "the Docker sandbox. The sandbox reads only the paths mounted "
                "into it; a separate repository can exist on the host and still "
                "sit outside those mounts.")
        return None, f"configured work repo {declared} is not an accessible directory here"
    return root, None


def _git_env() -> dict[str, str]:
    # The server's own git context (GIT_DIR, GIT_WORK_TREE, injected config)
    # must not redirect which repository is read or how. Only the ceiling,
    # which can stop the upward search, is kept.
    return {k: v for k, v in os.environ.items()
            if not k.startswith("GIT_") or k == "GIT_CEILING_DIRECTORIES"}


def tracked_manifests(root: Path) -> list[str]:
    """Repo-relative POSIX paths of tracked files named like a manifest."""
    result = subprocess.run(
        # fsmonitor is the one index-reading hook a project's git config can
        # point at an executable; keep it off so listing runs nothing.
        ["git", "-c", "core.fsmonitor=false", "-C", str(root),
         "ls-files", "--cached", "-z"],
        capture_output=True, env=_git_env(), check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(detail or f"git ls-files failed in {root}")
    paths = sorted({
        entry for entry in result.stdout.decode(errors="surrogateescape").split("\0")
        if entry and PurePosixPath(entry).name in MANIFESTS
    })
    return paths


def _read_inside(root: Path, rel: str) -> str:
    """Read one tracked manifest without following a link out of the project."""
    resolved_root = root.resolve()
    path = root / rel
    if path.is_symlink():
        raise MalformedManifest("symlink, not read")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise MalformedManifest(f"unreadable: {exc.strerror or exc}") from exc
    if resolved_root not in resolved.parents:
        raise MalformedManifest("resolves outside the project, not read")
    if not resolved.is_file():
        raise MalformedManifest("not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError as exc:
        raise MalformedManifest(f"unreadable: {exc.strerror or exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(MAX_MANIFEST_BYTES + 1)
    if len(data) > MAX_MANIFEST_BYTES:
        raise MalformedManifest(f"larger than {MAX_MANIFEST_BYTES} bytes, not read")
    return data.decode("utf-8", errors="replace")


def scan(root: Path | None = None) -> dict:
    """Return the project's dependencies and any manifest it could not read."""
    error = None
    if root is None:
        root, error = project_root()
    payload = {"root": str(root) if root else None, "dependencies": [],
               "manifests": [], "problems": [], "error": error, "truncated": False}
    if root is None:
        return payload
    try:
        manifests = tracked_manifests(root)
    except (OSError, RuntimeError) as exc:
        payload["error"] = f"cannot list tracked files: {exc}"
        return payload
    if len(manifests) > MAX_MANIFESTS:
        manifests = manifests[:MAX_MANIFESTS]
        payload["truncated"] = True
    rows = []
    for rel in manifests:
        parser = MANIFESTS[PurePosixPath(rel).name]
        try:
            found = parser(_read_inside(root, rel))
        except MalformedManifest as exc:
            payload["problems"].append({"source_file": rel, "problem": str(exc)})
            continue
        payload["manifests"].append(rel)
        rows.extend((*row, rel) for row in found)
    rows.sort(key=lambda r: (r[0], r[1].lower(), r[4]))
    payload["dependencies"] = [
        dict(zip(("manager", "name", "version", "kind", "source_file"), row))
        for row in rows
    ]
    return payload
