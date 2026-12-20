"""Native launch ownership shared by process supervisors.

Only an owner with a proven, storage-only route may mint a disposable store.
Shared native homes are evidence sources, never deletion authority. This module
has no engine DB access and never copies a harness's credentials or transcripts.
"""

from __future__ import annotations

import math
import os
import re
import selectors
import signal
import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import conversation_retention as policy
import instance_state
import native_session_retention as native

StorageRoute = Callable[[Path, Mapping[str, str]], dict[str, str]]
_REF = re.compile(r"[A-Za-z0-9_-]+")
_MAX_CANDIDATES = 4096
_KIMI_LOOKUP_TIMEOUT = 5.0
_VERSION_BYTES = 4096
_VERSION_TIMEOUT = 3.0
SHARED_REASONS = {
    "claude": "config_auth_and_session_home_coupled",
    "codex": "config_auth_rollouts_and_indexes_coupled",
    "kimi": "config_auth_and_session_home_coupled",
    "opencode": "database_contains_auth_and_session_state",
    "vibe": "native_history_and_credentials_not_separable",
}


def observed_version(
    harness: str,
    binary: str,
    env: Mapping[str, str],
    cwd: Path,
    *,
    cancelled: Callable[[], bool] = lambda: False,
) -> str | None:
    """Bound probe output and lifetime, including startup cancellation."""
    patterns = {
        "claude": r"(\d+\.\d+\.\d+)(?: \(Claude Code\))?",
        "codex": r"(?:codex-cli )?(\d+\.\d+\.\d+)",
        "kimi": r"(?:kimi(?:-code)? )?(\d+\.\d+\.\d+)",
        "opencode": r"(\d+\.\d+\.\d+)",
        "vibe": r"(?:vibe )?(\d+\.\d+\.\d+)",
    }
    if harness not in patterns or cancelled():
        return None
    deadline = time.monotonic() + _VERSION_TIMEOUT
    output = [bytearray(), bytearray()]
    try:
        with (
            selectors.DefaultSelector() as selector,
            subprocess.Popen(
                [binary, "--version"],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            ) as child,
        ):
            complete = False
            try:
                selector.register(child.stdout, selectors.EVENT_READ, 0)
                selector.register(child.stderr, selectors.EVENT_READ, 1)
                while not cancelled() and time.monotonic() < deadline:
                    if not selector.get_map():
                        try:
                            code = child.wait(
                                timeout=min(0.05, max(0, deadline - time.monotonic()))
                            )
                        except subprocess.TimeoutExpired:
                            continue
                        complete = True
                        if code or cancelled():
                            return None
                        break
                    for key, _ in selector.select(timeout=0.05):
                        remaining = _VERSION_BYTES - sum(map(len, output))
                        chunk = os.read(key.fd, remaining + 1)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        elif len(chunk) > remaining:
                            return None
                        else:
                            output[key.data].extend(chunk)
                if not complete:
                    return None
            finally:
                if not complete:
                    # The probe has its own process group. Stop it before
                    # reaping the leader, including children holding a pipe.
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
    except (OSError, ValueError):
        return None
    lines = (output[0] or output[1]).decode(errors="replace").strip().splitlines()
    if not lines:
        return None
    match = re.fullmatch(patterns[harness], lines[0].strip())
    return match[1] if match and len(match[1]) <= 64 else None


def stores_for_launch(engine: Path) -> native.NativeStores | None:
    """Use the same validated instance namespace as the retention worker."""
    try:
        state = instance_state.resolve(
            instance_config=engine / "instance.json", create=False
        )
        return native.NativeStores(state)
    except (instance_state.InstanceStateError, native.StoreRefusal, OSError):
        return None


def _absolute(value: str, home: Path, cwd: Path) -> Path:
    if value == "~":
        return home
    if value.startswith("~/"):
        return home / value[2:]
    path = Path(value)
    return path if path.is_absolute() else cwd / path


def _shared_locations(harness: str, env: Mapping[str, str], cwd: Path):
    """Lexical locations only. A configured home is not ownership evidence."""
    home = Path(env.get("HOME") or str(Path.home()))
    if harness == "claude":
        root = _absolute(
            env.get("CLAUDE_CONFIG_DIR") or str(home / ".claude"), home, cwd
        )
        return root, (
            "projects",
            "history.jsonl",
            "file-history",
            "session-env",
            "todos",
            "tasks",
        )
    if harness == "codex":
        root = _absolute(env.get("CODEX_HOME") or str(home / ".codex"), home, cwd)
        sqlite_home = _absolute(env.get("CODEX_SQLITE_HOME") or str(root), home, cwd)
        return root, (
            "sessions",
            "archived_sessions",
            "history.jsonl",
            "session_index.jsonl",
            str(sqlite_home / "state_*.sqlite*"),
            str(sqlite_home / "logs_*.sqlite*"),
        )
    if harness == "kimi":
        root = _absolute(
            env.get("KIMI_CODE_HOME") or str(home / ".kimi-code"), home, cwd
        )
        return root, ("sessions", "logs")
    if harness == "opencode":
        root = (
            _absolute(env.get("XDG_DATA_HOME") or str(home / ".local/share"), home, cwd)
            / "opencode"
        )
        database = env.get("OPENCODE_DB") or "opencode.db"
        if database == ":memory:":
            return root, (database, "storage", "snapshot", "log")
        db_path = str(root / Path(database))
        return root, (
            db_path,
            db_path + "-wal",
            db_path + "-shm",
            db_path + "-journal",
            "storage",
            "snapshot",
            "log",
        )
    root = _absolute(env.get("VIBE_HOME") or str(home / ".vibe"), home, cwd)
    save_dir = env.get("VIBE_SESSION_LOGGING__SAVE_DIR")
    return root, (
        str(_absolute(save_dir, home, cwd)) if save_dir else "logs/session",
        "logs/vibe.log",
        "vibehistory",
        "plans",
    )


def _candidate_paths(
    harness: str, root: Path, ref: str, cwd: Path, started: datetime, *, archived=False
):
    """Inspect directory names only in bounded, relevant native layouts.

    Never open a different session's primary. No recursive shared-home scan.
    """
    if harness == "claude":
        project = re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        yield root / "projects" / project / f"{ref}.jsonl"
        return
    if harness == "codex":
        if archived:
            directories = [root / "archived_sessions"]
        else:
            days = {started.date() + timedelta(days=n) for n in (-1, 0, 1)}
            directories = [
                root / "sessions" / day.strftime("%Y/%m/%d") for day in sorted(days)
            ]
    else:
        return
    remaining = _MAX_CANDIDATES
    for directory in directories:
        try:
            with native._directory(directory) as fd, os.scandir(fd) as entries:
                for entry in entries:
                    remaining -= 1
                    if remaining < 0:
                        raise native.StoreRefusal("shared_lookup_budget")
                    if (
                        entry.name.startswith("rollout-")
                        and entry.name.endswith(f"-{ref}.jsonl")
                    ):
                        yield directory / entry.name
        except FileNotFoundError:
            continue


def _kimi_shared_primary(root, ref, cwd, version, *, cancelled):
    """Find one exact native reference across workspace buckets, in bounded time.

    Kimi 2.5.3 resolves resume IDs globally, and older/imported workspace
    keys can differ from the current deterministic cwd slug. Probe only the
    requested basename via directory descriptors. Full path and metadata
    validation is needed only for a hit, not for thousands of misses.
    """
    deadline = time.monotonic() + _KIMI_LOOKUP_TIMEOUT

    def check():
        if cancelled():
            raise native.StoreRefusal("shared_lookup_cancelled")
        if time.monotonic() >= deadline:
            raise native.StoreRefusal("shared_lookup_budget")

    check()
    expected_cwd = cwd.resolve(strict=True)
    found = None
    with ExitStack() as stack:
        try:
            root_fd = stack.enter_context(native._directory(root))
            sessions = os.open("sessions", native._DIR, dir_fd=root_fd)
        except FileNotFoundError:
            check()
            return None, None
        stack.callback(os.close, sessions)
        view = native.ArtifactDirectory(root, root_fd)
        buckets = stack.enter_context(os.scandir(sessions))
        for entry in buckets:
            check()
            if entry.is_symlink():
                raise native.StoreRefusal("unsafe_native_artifact")
            if not entry.is_dir(follow_symlinks=False):
                continue
            try:
                bucket = os.open(entry.name, native._DIR, dir_fd=sessions)
            except FileNotFoundError as exc:
                raise native.StoreRefusal("shared_session_unverified") from exc
            try:
                try:
                    info = os.stat(ref, dir_fd=bucket, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    raise native.StoreRefusal("unsafe_native_artifact")
                if found is not None:
                    raise native.StoreRefusal("ambiguous_shared_reference")
                path = root / "sessions" / entry.name / ref / "state.json"
                try:
                    native._native_path(view, "kimi", ref, path)
                    actual, birth = native._metadata(
                        view, path, "kimi", version, expected_cwd=expected_cwd
                    )
                except FileNotFoundError as exc:
                    raise native.StoreRefusal("shared_session_unverified") from exc
                if actual != ref:
                    raise native.StoreRefusal("session_identity_mismatch")
                found = (path, birth)
            finally:
                os.close(bucket)
        check()
    return found or (None, None)


def _unique_shared_primary(harness, version, root, ref, paths):
    """Verify every candidate in one bounded location before accepting it."""
    found = None
    for path in paths:
        try:
            # Descriptor-relative no-follow opens and metadata-only parsing.
            # A shared root descriptor is not an exclusive lease and is never
            # entered into the disposable-store index.
            if not path.is_relative_to(root):
                continue
            with native._directory(root) as fd:
                view = native.ArtifactDirectory(root, fd)
                native._native_path(view, harness, ref, path)
                actual, birth = native._metadata(view, path, harness, version)
                if actual != ref:
                    if harness == "codex":
                        raise native.StoreRefusal("session_identity_mismatch")
                    continue
                if found is not None:
                    raise native.StoreRefusal("ambiguous_shared_reference")
                found = (path, birth)
        except FileNotFoundError:
            continue
    return found or (None, None)


def _shared_primary(
    harness, version, root, ref, cwd, started, reported_path, *, prior_path=None,
    cancelled=lambda: False,
):
    """Read bounded birth metadata of an exact ref, never a shared native DB."""
    if (
        version not in native.VERSIONS.get(harness, ())
        or not ref
        or not _REF.fullmatch(ref)
        or harness == "opencode"
    ):
        return None, None
    if harness == "kimi":
        path, birth = _kimi_shared_primary(root, ref, cwd, version, cancelled=cancelled)
        if reported_path is not None and path != reported_path:
            raise native.StoreRefusal("session_identity_mismatch")
        return path, birth
    if reported_path is not None:
        return _unique_shared_primary(harness, version, root, ref, [reported_path])
    current = _unique_shared_primary(
        harness, version, root, ref, _candidate_paths(harness, root, ref, cwd, started)
    )
    if current[0] is not None or harness != "codex":
        return current
    # Current rollouts are authoritative. Only when the bounded current-date
    # search finds no exact ref may we consult a prior exact path or the flat
    # archive. Unrelated archive entries cannot consume the current budget.
    if prior_path is not None:
        prior = _unique_shared_primary(harness, version, root, ref, [prior_path])
        if prior[0] is not None:
            return prior
    return _unique_shared_primary(
        harness, version, root, ref,
        _candidate_paths(harness, root, ref, cwd, started, archived=True),
    )


def _coverage(
    harness: str, env: Mapping[str, str], cwd: Path
) -> tuple[Path, list[str]]:
    root, locations = _shared_locations(harness, env, cwd)
    paths = [
        str(root / location) if location != ":memory:" else location
        for location in locations
    ]
    return root, [path for path in paths if _recordable_path(path)]


def _recordable_path(path: str) -> bool:
    return (
        (path == ":memory:" or path.startswith("/"))
        and len(path) <= 4096
        and all(ord(c) >= 32 for c in path)
    )


def _stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _verify_shared_prior(
    harness, root, ref, cwd, started_at, prior, *, cancelled=lambda: False
) -> str:
    # The original native build's metadata remains the evidence after a CLI
    # update. A moved Codex rollout may be found in its flat archive.
    try:
        path, birth = _shared_primary(
            harness,
            prior.get("version"),
            root,
            ref,
            cwd,
            started_at,
            None if harness in {"codex", "kimi"} else Path(prior["native_path"]),
            prior_path=Path(prior["native_path"]) if harness == "codex" else None,
            cancelled=cancelled,
        )
        if path is None and harness not in {"codex", "kimi"}:
            path, birth = _shared_primary(
                harness, prior.get("version"), root, ref, cwd, started_at, None
            )
        if (
            path is None
            or not _recordable_path(str(path))
            or _stamp(birth) != prior["created_at"]
        ):
            raise native.StoreRefusal("shared_session_identity_changed")
        return str(path)
    except (OSError, sqlite3.Error) as exc:
        raise native.StoreRefusal("shared_session_unverified") from exc


@dataclass
class NativeLaunch:
    harness: str
    version: str | None
    surface: str
    owner_ref: str
    started_at: datetime
    cwd: Path
    env: dict[str, str]
    stores: native.NativeStores | None
    lease: native.Lease | None = None
    binding: native.Binding | None = None
    reason: str | None = None
    prior: dict | None = None

    @property
    def pass_fds(self) -> tuple[int, ...]:
        return (self.lease.fd,) if self.lease else ()

    def evidence(
        self, session_ref: str | None, *, native_path: Path | None = None, now=None
    ) -> dict:
        """Capture only identity metadata. Call after writers exit, under lease.

        An unbound owned allocation is durable even if the native output is
        missing. A resume must recover it or fail closed, never create anew.
        """
        receipt = {
            "mode": "owned" if self.lease else "shared",
            "owner_ref": self.owner_ref,
            "harness": self.harness,
            "version": self.version,
            "session_ref": session_ref,
            "native_path": None,
            "created_at": None,
            "store_id": None,
            "reason": self.reason,
            "uncovered": [],
        }
        if self.lease:
            receipt["store_id"] = self.lease.store_id
            try:
                binding = (
                    self.stores.verify_binding(self.lease, self.binding, self.harness)
                    if self.binding
                    else self.stores.bind_observed(self.lease, session_ref, now=now)
                )
                if session_ref is not None and binding.session_ref != session_ref:
                    raise native.StoreRefusal("session_identity_mismatch")
                path = str(self.lease.path / binding.native_path)
                receipt.update(
                    session_ref=binding.session_ref,
                    native_path=path if _recordable_path(path) else None,
                    created_at=_stamp(binding.created_at),
                    reason=None
                    if _recordable_path(path)
                    else "native_path_unrepresentable",
                )
            except (native.StoreRefusal, OSError, sqlite3.Error) as exc:
                receipt["reason"] = (
                    str(exc)
                    if isinstance(exc, native.StoreRefusal)
                    else "native_evidence_unavailable"
                )
            return receipt

        root, receipt["uncovered"] = _coverage(self.harness, self.env, self.cwd)
        if (
            self.prior
            and self.prior.get("mode") == "shared"
            and self.prior.get("session_ref") == session_ref
            and self.prior.get("created_at")
        ):
            receipt["created_at"] = self.prior["created_at"]
            if self.prior.get("native_path"):
                try:
                    receipt["native_path"] = _verify_shared_prior(
                        self.harness,
                        root,
                        session_ref,
                        self.cwd,
                        self.started_at,
                        self.prior,
                    )
                except native.StoreRefusal as exc:
                    receipt["reason"] = str(exc)
            return receipt
        try:
            path, birth = _shared_primary(
                self.harness,
                self.version,
                root,
                session_ref,
                self.cwd,
                self.started_at,
                native_path,
            )
            if path is not None:
                now = policy.utcnow() if now is None else now
                if birth > math.ceil(now.timestamp()):
                    raise native.StoreRefusal("invalid_creation_evidence")
                if not _recordable_path(str(path)):
                    raise native.StoreRefusal("native_path_unrepresentable")
                receipt.update(native_path=str(path), created_at=_stamp(birth))
                if birth < math.floor(self.started_at.timestamp()):
                    receipt["reason"] = "shared_reference_predates_launch"
            elif (
                self.harness == "kimi"
                and session_ref is not None
                and self.version in native.VERSIONS["kimi"]
            ):
                receipt["reason"] = "shared_evidence_unavailable"
        except (native.StoreRefusal, OSError, sqlite3.Error):
            # Shared launch compatibility is independent of evidence capture.
            receipt["reason"] = "shared_evidence_unavailable"
        return receipt


@contextmanager
def prepare_launch(
    *,
    stores: native.NativeStores | None,
    harness: str,
    version: str | None,
    surface: str,
    owner_ref: str,
    cwd: Path,
    env: Mapping[str, str],
    started_at: datetime,
    session_ref: str | None = None,
    prior: dict | None = None,
    ownership_ref: str | None = None,
    route: StorageRoute | None = None,
    now=None,
    cancelled: Callable[[], bool] = lambda: False,
):
    """Allocate/lease a session family, or explicitly record shared coverage.

    `route` is an internal launch-owner capability, not a user environment
    switch. It must route a single family and all native persistence into the
    minted directory while preserving auth/config/hooks/telemetry externally.
    The shipped job owners have no such safe capability for their four CLIs.
    """
    if harness not in SHARED_REASONS or surface not in native.SURFACES:
        raise native.StoreRefusal("invalid_launch_owner")
    if not isinstance(owner_ref, str) or not owner_ref or len(owner_ref) > 512:
        raise native.StoreRefusal("invalid_launch_owner")
    if surface == "agent" and not re.fullmatch(r"[1-9][0-9]*", owner_ref):
        raise native.StoreRefusal("invalid_agent_owner")
    if ownership_ref is not None and (
        surface != "agent"
        or not re.fullmatch(re.escape(owner_ref) + r":[0-9a-f]{64}", ownership_ref)
    ):
        raise native.StoreRefusal("invalid_agent_owner")
    index_owner = ownership_ref or owner_ref
    policy.cutoff(started_at)
    now = policy.utcnow() if now is None else now
    if session_ref is not None and started_at <= policy.cutoff(now):
        raise native.StoreRefusal("session_retired")
    if (
        prior
        and prior.get("created_at")
        and session_ref is not None
        and datetime.fromisoformat(prior["created_at"]) <= policy.cutoff(now)
    ):
        raise native.StoreRefusal("session_retired")
    if prior and prior.get("reason") == "shared_reference_predates_launch":
        raise native.StoreRefusal("stale_shared_reference")
    if session_ref is not None and prior and prior.get("reason") == "shared_evidence_unavailable":
        raise native.StoreRefusal("shared_session_unverified")
    if (
        prior
        and session_ref is not None
        and prior.get("session_ref") not in (None, session_ref)
    ):
        raise native.StoreRefusal("session_identity_mismatch")
    tracked = bool(prior and prior.get("mode") == "owned")
    reason = SHARED_REASONS[harness]
    binding = None
    if stores is not None:
        try:
            binding = stores.binding(
                harness,
                surface,
                index_owner,
                session_ref=session_ref,
                # The parent can atomically recover an interrupted first
                # index publication before an explicitly routed fresh launch.
                initialize=(
                    route is not None
                    and session_ref is None
                    and not tracked
                    and version in native.VERSIONS.get(harness, ())
                ),
            )
        except (OSError, sqlite3.Error, native.StoreRefusal) as exc:
            if isinstance(exc, native.StoreRefusal) and str(exc) in {
                "ambiguous_owner_allocation",
                "session_identity_mismatch",
            }:
                raise
            if session_ref is not None or tracked or route is not None:
                raise native.StoreRefusal("ownership_index_unavailable") from exc
            reason = "ownership_index_unavailable"
    if stores is not None and ownership_ref is not None and session_ref is not None and binding is None:
        # Numeric-only allocations predate registration identity. A receipt
        # naming that exact store is the only positive legacy ownership proof.
        try:
            legacy = stores.binding(harness, surface, owner_ref, session_ref=session_ref)
        except (OSError, sqlite3.Error, native.StoreRefusal) as exc:
            raise native.StoreRefusal("legacy_owner_unverified") from exc
        if legacy is not None:
            if tracked and prior.get("store_id") == legacy.store_id:
                binding = legacy
                index_owner = owner_ref
            elif legacy.session_ref in (None, session_ref) or prior is None:
                raise native.StoreRefusal("legacy_owner_unverified")
        if binding is None:
            try:
                if stores.reference_bound(harness, session_ref):
                    raise native.StoreRefusal("session_identity_mismatch")
            except (OSError, sqlite3.Error) as exc:
                raise native.StoreRefusal("ownership_index_unavailable") from exc
    if binding is not None or tracked:
        if binding is None or stores is None:
            raise native.StoreRefusal("tracked_store_unavailable")
        if prior and prior.get("store_id") and prior["store_id"] != binding.store_id:
            raise native.StoreRefusal("session_identity_mismatch")
        if binding.status != "owned":
            raise native.StoreRefusal("session_retired")
        if session_ref is None or route is None or version != binding.version:
            raise native.StoreRefusal("tracked_storage_route_or_version_unavailable")
        if binding.session_ref is None:
            binding = stores.recover_binding(binding.store_id, session_ref, now=now)
        if binding.session_ref != session_ref:
            raise native.StoreRefusal("session_identity_mismatch")
        store_id = binding.store_id
    elif (
        route is not None
        and session_ref is None
        and stores is not None
        and version in native.VERSIONS.get(harness, ())
    ):
        store_id = stores.allocate(harness, version, surface, index_owner, now=now)
    else:
        if route is not None and session_ref is None:
            reason = (
                "instance_state_unavailable" if stores is None else "unknown_version"
            )
        if prior and prior.get("mode") == "shared":
            root, current = _coverage(harness, env, cwd)
            if prior.get("uncovered") != current:
                raise native.StoreRefusal("shared_storage_changed")
            if prior.get("created_at") and session_ref is not None:
                if not prior.get("native_path"):
                    raise native.StoreRefusal("shared_session_unverified")
                path = _verify_shared_prior(
                    harness, root, session_ref, cwd, started_at, prior, cancelled=cancelled
                )
                prior = {**prior, "native_path": path}
        # A known receipt build is still usable if the current version probe
        # failed, but an unsupported build cannot supply Kimi birth evidence.
        kimi_version = (prior or {}).get("version")
        if kimi_version not in native.VERSIONS["kimi"]:
            kimi_version = version
        if (
            harness == "kimi" and session_ref is not None
            and kimi_version in native.VERSIONS["kimi"]
            and not (prior and prior.get("created_at"))
        ):
            # A pre-upgrade or incomplete receipt cannot bypass Kimi's global
            # ambiguity and native-birth checks on the supported builds.
            root, _ = _coverage(harness, env, cwd)
            path, birth = _shared_primary(
                harness, kimi_version, root, session_ref, cwd, started_at, None, cancelled=cancelled
            )
            if path is None or not _recordable_path(str(path)):
                raise native.StoreRefusal("shared_session_unverified")
            if birth <= policy.cutoff(now).timestamp():
                raise native.StoreRefusal("session_retired")
            if birth < math.floor(started_at.timestamp()):
                raise native.StoreRefusal("stale_shared_reference")
            if birth > math.ceil(now.timestamp()):
                raise native.StoreRefusal("invalid_creation_evidence")
            prior = {
                **(prior or {}),
                "mode": "shared",
                "version": kimi_version,
                "session_ref": session_ref,
                "native_path": str(path),
                "created_at": _stamp(birth),
            }
        yield NativeLaunch(
            harness,
            version,
            surface,
            owner_ref,
            started_at,
            cwd,
            dict(env),
            stores,
            reason=reason,
            prior=prior,
        )
        return
    with stores.lease(
        store_id,
        harness=harness,
        version=version,
        surface=surface,
        owner_ref=index_owner,
        session_ref=session_ref,
        now=now,
    ) as lease:
        if binding is not None:
            binding = stores.verify_binding(lease, binding, harness)
        projected = route(lease.path, dict(env))
        if (
            not isinstance(projected, dict)
            or projected.get("HOME") != env.get("HOME")
            or any(
                projected.get(key) != value
                for key, value in env.items()
                if key.startswith("SC_")
            )
        ):
            raise native.StoreRefusal("launch_environment_identity_changed")
        yield NativeLaunch(
            harness,
            version,
            surface,
            owner_ref,
            started_at,
            cwd,
            projected,
            stores,
            lease,
            binding,
            prior=prior,
        )


def vibe_session_route(
    path: Path, env: Mapping[str, str], *, session_prefix: str, enabled: bool
) -> dict[str, str]:
    """Vibe 2.22 session logging location override, for a verified Vibe owner.

    This projects only the session logging table. The caller must establish
    all other native content paths, credential exclusion, effective settings,
    writer lifetime and telemetry before opting in. No production terminal
    owner has that capability for 2.22.0.
    """
    # This version's session_logging is a replace-merge table. Carry the
    # owner's effective non-path settings through the environment layer too.
    if enabled is not True or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_prefix):
        raise native.StoreRefusal("vibe_session_logging_unavailable")
    overrides = {
        "VIBE_SESSION_LOGGING__SAVE_DIR": str(path / "logs/session"),
        "VIBE_SESSION_LOGGING__SESSION_PREFIX": session_prefix,
        "VIBE_SESSION_LOGGING__ENABLED": "true",
    }
    return {
        **{key: value for key, value in env.items() if key.upper() not in overrides},
        **overrides,
    }
