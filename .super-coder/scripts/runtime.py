#!/usr/bin/env python3
"""./sc runtime — which runtime this installation's lifecycle verbs drive.

Two runtimes exist on Linux. `sandbox` (the default) runs the review server
inside the docker container that `./sc launch` builds and starts; shells enter
it with `docker exec`. `host` runs the same review server as a transient
`systemd-run --user` service (pidfile and log under .super-coder/run/) and boots
shells directly on the host — no docker daemon, image, or container anywhere in
the lifecycle. A working systemd user manager is required; `./sc launch`
refuses without one.

macOS has one runtime, `host`: launchd supervises the services in the signed-in
user's login session. The Docker sandbox is not available there; a Mac operator
who wants isolation installs Subfloor inside a Linux VM.

The selection is one `instance.json` key, `runtime`, written by
`./sc install --runtime host` or `./sc runtime host` and read by the
dispatcher (`launch`, `enter`, `down`, `restart`, `logs`, `build`,
`update-harnesses`, `harness-status`), by `./sc doctor`, and by `./sc update`,
which stops and restarts whichever runtime is live around DB maintenance. On
Linux an absent key means `sandbox`, so every existing install keeps its
behavior.

Usage:
    ./sc runtime                 # print the selected runtime
    ./sc runtime host|sandbox    # select one (takes effect on the next launch)
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
INSTANCE = ENGINE / "instance.json"

SANDBOX = "sandbox"
HOST = "host"
MODES = (SANDBOX, HOST)
KEY = "runtime"

DARWIN_SANDBOX_UNAVAILABLE = (
    "the Docker sandbox is not available on macOS. A Mac runs Subfloor on the "
    "host runtime; for isolation, install Subfloor inside a Linux VM "
    "(docs/macos-quick-start.md)."
)
DARWIN_SANDBOX_REMOVED = (
    "this install last ran in the Docker sandbox, which is removed on macOS. "
    "Its engine state is not carried over to the host runtime, and nothing was "
    "changed. To start over on the host runtime, run ./sc remove, then install "
    "Subfloor again (docs/macos-quick-start.md)."
)


class RuntimeError_(ValueError):
    """An unsupported runtime selection."""


def validate(mode: str) -> str:
    value = (mode or "").strip().lower()
    if value not in MODES:
        raise RuntimeError_(
            f"unsupported runtime {mode!r} — choose one of: {', '.join(MODES)}"
        )
    return value


def read_mode(config_path: Path = INSTANCE) -> str:
    """Return the selected runtime; macOS always runs the host runtime.

    Unreadable config never escalates here: the dispatcher asks this question
    before it decides which lifecycle to run, and the sandbox path is the one
    every Linux install had before the key existed. This function reads no
    other engine module, so an older updater that imports it after
    materializing a newer engine gets the same answer.
    """
    if sys.platform == "darwin":
        return HOST
    try:
        payload = json.loads(Path(config_path).read_text())
    except (OSError, json.JSONDecodeError):
        return SANDBOX
    if not isinstance(payload, dict):
        return SANDBOX
    raw = payload.get(KEY)
    if not isinstance(raw, str):
        return SANDBOX
    try:
        return validate(raw)
    except RuntimeError_:
        return SANDBOX


def is_host(config_path: Path = INSTANCE) -> bool:
    return read_mode(config_path) == HOST


def darwin_sandbox_leftover(config_path: Path | None = None) -> bool:
    """Whether a Mac install's saved state names the removed Docker sandbox.

    It does when instance.json selects the sandbox runtime, or when the state
    owner receipt an earlier engine kept for the install names anything but
    the Mac itself as the settled owner. Reads only; moves nothing.
    """
    if sys.platform != "darwin":
        return False
    try:
        payload = json.loads(Path(config_path or INSTANCE).read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    receipt = None
    instance_id = payload.get("instance_id")
    if isinstance(instance_id, str) and instance_id.isalnum() and instance_id.isascii():
        import instance_state

        try:
            collection = instance_state._state_home(os.environ) / "subfloor" / "instances"
        except instance_state.InstanceStateError:
            collection = None
        if collection is not None:
            receipt = collection / f"{instance_id}.state-switch" / "switch.json"
            if not (receipt.exists() or receipt.is_symlink()):
                receipt = None
    if receipt is None and payload.get("darwin_owner_managed") is not True:
        return payload.get(KEY) == SANDBOX
    try:
        record = json.loads(receipt.read_text()) if receipt is not None else None
    except (OSError, json.JSONDecodeError):
        record = None
    return not (
        isinstance(record, dict)
        and record.get("operation") == "switch"
        and record.get("phase") == "ready"
        and record.get("destination") == "native"
    )


def require_darwin_host(config_path: Path | None = None, *, command: str) -> None:
    """Refuse a lifecycle verb on a Mac install left in the removed sandbox."""
    if darwin_sandbox_leftover(config_path):
        sys.exit(f"{command}: {DARWIN_SANDBOX_REMOVED}")


def write_mode(mode: str, config_path: Path = INSTANCE) -> str:
    """Persist the selection through the instance-state merge (locked, atomic)."""
    import instance_state  # noqa: PLC0415 — keep `get` importable on minimal floors

    value = validate(mode)
    instance_state.merge_instance_config(Path(config_path), {KEY: value})
    return value


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "show"
    if cmd in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    if cmd == "get":
        # Bare value on stdout for the dispatcher — never decorated.
        print(_read_cli_mode())
        return 0
    if cmd == "show":
        mode = _read_cli_mode()
        print(f"runtime: {mode}")
        if sys.platform == "darwin":
            print("  launchd supervises the review server; shells boot on this Mac")
            return 0
        if mode == HOST:
            print("  review server runs as a supervised host process; shells boot on the host")
        else:
            print("  review server runs in the docker sandbox; shells enter the container")
        print("  switch: ./sc runtime host | ./sc runtime sandbox   (then ./sc launch)")
        return 0
    if cmd == "set":
        if len(argv) < 2:
            sys.exit("runtime: set needs a mode (host · sandbox)")
        cmd = argv[1]
    try:
        value = validate(cmd)
    except RuntimeError_ as exc:
        sys.exit(f"runtime: {exc}")
    if sys.platform == "darwin":
        if value == SANDBOX:
            sys.exit(f"runtime: {DARWIN_SANDBOX_UNAVAILABLE}")
        require_darwin_host(command="runtime")
        print(f"runtime: already {HOST}")
        return 0
    current = _read_cli_mode()
    if not INSTANCE.exists():
        sys.exit(
            f"runtime: {INSTANCE} does not exist — run ./sc install "
            f"(--runtime {value}) first"
        )
    try:
        write_mode(value)
    except Exception as exc:  # instance_state raises its own typed errors
        sys.exit(f"runtime: could not record the selection: {exc}")
    if current == value:
        print(f"runtime: already {value}")
    else:
        print(f"runtime: {current} → {value}")
        print("  takes effect on the next ./sc launch; services started by the")
        print(f"  previous runtime are still running — stop them first (./sc runtime {current}; ./sc down)")
    return 0


def _read_cli_mode() -> str:
    require_darwin_host(command="runtime")
    try:
        return read_mode()
    except (RuntimeError, OSError) as exc:
        sys.exit(f"runtime: {exc}")


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
