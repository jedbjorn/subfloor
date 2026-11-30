"""Install an operator-selected broker release outside the sandbox mounts."""
from __future__ import annotations

import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

import instance_state
from state_relocation import RelocationError

UPSTREAM = "https://github.com/jedbjorn/subfloor.git"
PIN = re.compile(r"[0-9a-f]{40}")
ENTRY = ".super-coder/scripts/darwin_broker_forward.py"


def install(root: Path, ref: str) -> None:
    if not PIN.fullmatch(ref):
        raise RelocationError("--broker-ref requires a full commit SHA from the Subfloor source repository")
    path = root / ref
    if not path.exists():
        with tempfile.TemporaryDirectory(prefix="broker-release-", dir=root) as name:
            tmp = Path(name)
            repository = tmp / "source.git"
            destination = tmp / "release"
            destination.mkdir(mode=0o700)
            archive = tmp / "release.tar"
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")

            def git(*args: str) -> str:
                return subprocess.run(
                    ["/usr/bin/git", *args], env=env, cwd=tmp, text=True, capture_output=True,
                    check=True, timeout=90,
                ).stdout.strip()

            git("init", "--bare", str(repository))
            prefix = ("--git-dir", str(repository))
            git(*prefix, "-c", "fetch.fsckObjects=true", "fetch", "--no-tags", UPSTREAM, ref)
            if git(*prefix, "rev-parse", "FETCH_HEAD") != ref:
                raise RelocationError("the fetched broker release does not match the selected commit")
            git(*prefix, "archive", f"--output={archive}", ref, ".super-coder/scripts", ".super-coder/api")
            with tarfile.open(archive) as source:
                for item in source.getmembers():
                    if not (item.isfile() or item.isdir()):
                        raise RelocationError("the broker release contains a linked or special entry")
                source.extractall(destination, filter="data")
            if not (destination / ENTRY).is_file():
                raise RelocationError("the selected Subfloor commit does not contain the Darwin broker service")
            os.rename(destination, path)
    instance_state._ensure_owned_directory(path, "Darwin broker release", os.geteuid(), create=False)
    instance_state._atomic_write_json(root / "broker-code.json", {"ref": ref}, os.geteuid(), label="broker release")


def entry(root: Path) -> Path:
    marker = root / "broker-code.json"
    instance_state._lstat_owned_regular(marker, "Darwin broker release marker", os.geteuid())
    state = instance_state._load_json_object(marker, "Darwin broker release")
    ref = state.get("ref")
    if not isinstance(ref, str) or not PIN.fullmatch(ref):
        raise RelocationError("invalid Darwin broker release")
    path = root / ref
    instance_state._ensure_owned_directory(path, "Darwin broker release", os.geteuid(), create=False)
    script = path / ENTRY
    if script.resolve(strict=True) != script or not script.is_file():
        raise RelocationError("the Darwin broker release has an unsafe entry point")
    return script
