#!/usr/bin/env python3
"""Host-private broker policy: what the tailnet, pm2 and DB brokers may do.

The ts, pm2 and db brokers run on the host as the operator's user and serve
sandboxed shells over sockets in the checkout. Their policy (which hosts and
processes may be reached, which binaries run, which health URL is fetched, which
DSN and access mode the DB broker uses) used to live in `instance.json`, which
the sandbox can write. Decision #479: only the host operator configures it,
through the host CLI, in host-private per-install state. This module is that
store.

The file is `broker-policy.json` in the engine-ops private directory
(`api/engine_ops.py` `private_dir`): named from the checkout's own path, never
from a file in the checkout; refused when it overlaps anything mounted into the
sandbox; owner-only. One JSON object, one key per service.

A `ts`, `pm2` or `db` block already in `instance.json` is never used by a
broker. The operator reviews it with `./sc broker-policy adopt <service>`,
which prints the block and its digest, and makes it the policy with
`./sc broker-policy adopt <service> --yes <digest>`: only the exact block that
was reviewed is saved, so the sandbox cannot swap it in between. It is left in
place so an older engine still finds it after a rollback.

Every write, whoever makes it, refuses an executable or file (`PATH_FIELDS`)
whose real path lies where a sandbox of this install can reach: a binary the
sandbox can replace would run as the operator. A path must be absolute as
written (a broker never expands `~` and may run from the checkout, so a `~`
or relative path would name a different file at run time); an executable may
instead be a bare command name, resolved on the broker's own PATH.

    ./sc broker-policy show [SERVICE]
    ./sc broker-policy set SERVICE JSON
    ./sc broker-policy adopt SERVICE [--yes DIGEST]
    ./sc broker-policy clear SERVICE
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib
import json
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

import ports

SERVICES = ("ts", "pm2", "db")
# Policy fields naming a file the host runs or reads. An executable may be a
# bare command name (no "/"), resolved by the broker's own PATH, which the
# sandbox does not set; every other value must be an absolute path.
EXECUTABLE_FIELDS = ("tailscale_bin", "pm2_bin")
PATH_FIELDS = (*EXECUTABLE_FIELDS, "broker_python", "dsn_env_file")
MODULES = {"ts": "ts", "pm2": "pm2", "db": "dbq"}
FILE_NAME = "broker-policy.json"
CONFIGURE = {
    "ts": "./sc ts init --ssh-user <user> --allowed-host <host>",
    "pm2": "./sc broker-policy set pm2 '{\"processes\": [\"<name>\"]}'",
    "db": "./sc db-init",
}

# Tests point this at a temporary file, in code. None = the engine-ops
# private directory of this checkout.
STORE: Path | None = None


class PolicyUnavailable(RuntimeError):
    """The host-private policy cannot be read or written from here."""


def _engine_ops():
    api = str(ports.ENGINE / "api")
    if api not in sys.path:
        sys.path.insert(0, api)
    import engine_ops  # noqa: PLC0415  (api/, added above)

    return engine_ops


def store_path() -> Path:
    if STORE is not None:
        return STORE
    ops = _engine_ops()
    if ops.in_sandbox():
        raise PolicyUnavailable(
            "broker policy is host-private: the sandbox can neither read nor "
            "change it. The host operator runs ./sc broker-policy on the host.")
    try:
        return ops.private_dir() / FILE_NAME
    except ops.StateError as exc:
        raise PolicyUnavailable(f"broker policy store unavailable: {exc}") from exc


def _load(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise PolicyUnavailable(f"cannot open {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise PolicyUnavailable(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyUnavailable(f"{path} is not a JSON object")
    return data


@contextmanager
def _locked(path: Path):
    lock = path.with_name(f".{path.name}.lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read(service: str) -> dict | None:
    """The operator's policy for one service, or None when none is set."""
    block = _load(store_path()).get(service)
    return block if isinstance(block, dict) else None


def path_error(block: dict) -> str | None:
    """Why a path field of `block` must not be saved, or None."""
    named = {}
    for key in PATH_FIELDS:
        value = block.get(key)
        if not isinstance(value, str) or not value or (
                key in EXECUTABLE_FIELDS and "/" not in value):
            continue  # unset/empty = the default; a bare name = the broker's PATH
        if not os.path.isabs(value):
            # Checked here against one directory, run elsewhere against
            # another (a broker's cwd may be the checkout): refuse outright.
            return (f"{key} {value!r} must be an absolute path"
                    + (" or a bare command name" if key in EXECUTABLE_FIELDS else "")
                    + "; a broker does not expand ~ or resolve it from here")
        named[key] = value
    if not named:
        return None
    ops = _engine_ops()
    try:
        roots = ops.sandbox_visible_roots()
    except ops.StateError as exc:
        raise PolicyUnavailable(f"cannot check policy paths: {exc}") from exc
    identities = {}
    for root in roots:
        try:
            info = os.stat(root)
        except OSError:
            continue
        identities[(info.st_dev, info.st_ino)] = root
    for key, value in named.items():
        if hit := _reaches_root(value, identities):
            visited, root = hit
            return (f"{key} {value!r} passes through {visited}, which is {root}, "
                    "reachable from a sandbox of this install; name a file "
                    "whose whole path, links included, lies outside the "
                    "checkout and the sandbox mounts")
    return None


MAX_LINK_HOPS = 40


def _reaches_root(value: str, identities: dict) -> tuple[str, Path] | None:
    """Resolve `value` one component at a time, following every link (and
    every link a link's target passes through), and return the first
    directory or file visited that IS a sandbox root, or None.

    Identity is the file itself (st_dev, st_ino), never its spelling: a
    case-insensitive volume or a bind mount names a root by another string,
    and a link the sandbox can re-point is only ever reached through its
    root. A component that does not exist ends the walk: only a directory
    already visited (and found clear) could create it.
    """
    parts = Path(value).parts
    current = Path(parts[0])
    pending = list(parts[1:])
    hops = 0
    while pending:
        name = pending.pop(0)
        if name in ("", "."):
            continue
        candidate = current.parent if name == ".." else current / name
        try:
            info = os.lstat(candidate)
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            hops += 1
            if hops > MAX_LINK_HOPS:
                return str(candidate), Path("a link loop")
            target = Path(os.readlink(candidate))
            if target.is_absolute():
                current = Path(target.parts[0])
                pending = list(target.parts[1:]) + pending
            else:
                pending = list(target.parts) + pending
            continue
        current = candidate
        root = identities.get((info.st_dev, info.st_ino))
        if root is not None:
            return str(candidate), root
    return None


def write(service: str, block: dict | None) -> dict | None:
    """Set (or, with a falsy block, clear) one service's policy. Callers
    validate their own fields first; this refuses sandbox-reachable paths
    (ValueError) and stores."""
    if service not in SERVICES:
        raise ValueError(f"unknown broker service: {service!r}")
    if block and (problem := path_error(block)):
        raise ValueError(problem)
    path = store_path()
    with _locked(path):
        data = _load(path)
        if block:
            data[service] = block
        else:
            data.pop(service, None)
        _engine_ops().write_private(path, data)
    return block or None


def checkout_block(service: str) -> dict | None:
    """The service's block in instance.json. Never policy; only a candidate
    for `adopt`."""
    block = ports.resolve(persist=False).get(service)
    return block if isinstance(block, dict) and block else None


def unconfigured(service: str) -> str:
    """Why a broker verb has no policy to act on, and the host command that
    gives it one."""
    try:
        pending = checkout_block(service) is not None
    except Exception:  # noqa: BLE001 - an unreadable checkout file adds no hint
        pending = False
    if pending:
        return (f"no host {service} broker policy is set. The `{service}` block "
                "in instance.json is not used until the host operator confirms "
                f"it: ./sc broker-policy adopt {service}")
    return (f"no host {service} broker policy is set; the host operator sets "
            f"it with {CONFIGURE[service]}")


# -- host CLI -----------------------------------------------------------------

def _module(service: str):
    return importlib.import_module(MODULES[service])


def _show(services: list[str]) -> dict:
    out = {}
    for service in services:
        policy = read(service)
        out[service] = {"policy": policy, "checkout_block_unconfirmed":
                        policy is None and checkout_block(service) is not None}
    return {"ok": True, "store": str(store_path()), "services": out}


def digest(block: dict) -> str:
    """A short digest of the block's canonical JSON: what `adopt --yes` names."""
    canonical = json.dumps(block, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _adopt(service: str, confirmed: str | None) -> dict:
    block = checkout_block(service)
    if block is None:
        return {"ok": False, "error": "no_checkout_block",
                "message": f"instance.json has no `{service}` block to adopt"}
    current = read(service)
    reviewed = digest(block)
    if confirmed is None:
        return {"ok": False, "error": "confirmation_required", "service": service,
                "checkout_block": block, "digest": reviewed, "replaces": current,
                "refused": path_error(block),
                "message": ("review the block above: it was read from "
                            "instance.json, which the sandbox can write. If it is "
                            "what you intend, run ./sc broker-policy adopt "
                            f"{service} --yes {reviewed}")}
    if confirmed != reviewed:
        return {"ok": False, "error": "block_changed", "service": service,
                "checkout_block": block, "digest": reviewed,
                "message": ("nothing was saved: the instance.json block is not "
                            f"the one reviewed as {confirmed} (it is now "
                            f"{reviewed}). Review it again with ./sc "
                            f"broker-policy adopt {service}")}
    saved = _module(service).write(block)
    return {"ok": True, "service": service, "policy": saved, "replaced": current}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="./sc broker-policy",
        description="Show and set the host-private ts, pm2 and db broker policy.")
    commands = parser.add_subparsers(dest="operation", required=True)
    show = commands.add_parser("show", help="print the policy and any unconfirmed instance.json block")
    show.add_argument("service", nargs="?", choices=SERVICES)
    put = commands.add_parser("set", help="replace one service's policy with a JSON object")
    put.add_argument("service", choices=SERVICES)
    put.add_argument("block", help="the policy as one JSON object")
    adopt = commands.add_parser("adopt", help="make the instance.json block the policy, after review")
    adopt.add_argument("service", choices=SERVICES)
    adopt.add_argument("--yes", metavar="DIGEST",
                       help="confirm the reviewed block by the digest its review printed")
    clear = commands.add_parser("clear", help="remove one service's policy (its broker then refuses every verb)")
    clear.add_argument("service", choices=SERVICES)
    pending = commands.add_parser("pending", help="exit 0 when instance.json holds an unconfirmed block")
    pending.add_argument("service", choices=SERVICES)
    args = parser.parse_args(argv)

    try:
        if args.operation == "pending":
            return 0 if checkout_block(args.service) and read(args.service) is None else 1
        if args.operation == "show":
            result = _show([args.service] if args.service else list(SERVICES))
        elif args.operation == "adopt":
            result = _adopt(args.service, args.yes)
        elif args.operation == "clear":
            _module(args.service).write(None)
            result = {"ok": True, "service": args.service, "policy": None}
        else:
            try:
                block = json.loads(args.block)
            except ValueError as exc:
                raise ValueError(f"not JSON: {exc}") from exc
            if not isinstance(block, dict) or not block:
                raise ValueError("the policy must be a non-empty JSON object")
            result = {"ok": True, "service": args.service,
                      "policy": _module(args.service).write(block)}
    except PolicyUnavailable as exc:
        result = {"ok": False, "error": "policy_unavailable", "message": str(exc)}
    except (OSError, RuntimeError) as exc:  # e.g. an unreadable instance.json
        result = {"ok": False, "error": "policy_unavailable",
                  "message": f"{type(exc).__name__}: {exc}"}
    except ValueError as exc:
        result = {"ok": False, "error": "policy_invalid",
                  "message": f"nothing was saved: {exc}"}
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
