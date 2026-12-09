"""The Darwin sandbox refuses a file share whose directory listings restart."""
import csv
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"))
import darwin_docker_runtime
import darwin_docker_state as state
import install
from state_relocation import RelocationError

# Stands in for the faulty share: once `threshold` files have been opened
# during a listing, the listing returns every entry again instead of ending.
FAULTY_SHARE = """
import builtins
import os

real_open, real_scandir, opened = builtins.open, os.scandir, [0]


def counting_open(*args, **kwargs):
    opened[0] += 1
    return real_open(*args, **kwargs)


class Listing:
    def __init__(self, path):
        self.entries = list(real_scandir(path))

    def __enter__(self):
        return self.read()

    def __exit__(self, *exc):
        return False

    def read(self):
        before = opened[0]
        yield from self.entries
        if opened[0] - before >= THRESHOLD:
            yield from self.entries


builtins.open, os.scandir = counting_open, Listing
"""


def _checkout(tmp_path):
    for directory in ("docs", ".git/worktrees/dev1", ".git/worktrees/dev2"):
        (tmp_path / directory).mkdir(parents=True)
    for name in ("sc", "docs/a.md", "docs/b.md", ".git/HEAD", ".git/worktrees/dev1/gitdir",
                 ".git/worktrees/dev2/gitdir"):
        (tmp_path / name).write_text(name)
    return tmp_path


def _probe(checkout, prelude=""):
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", prelude + state.LISTING_PROBE, str(checkout), "40"],
        capture_output=True, text=True, timeout=60, check=False,
    )


def test_probe_passes_a_share_whose_listings_end(tmp_path):
    result = _probe(_checkout(tmp_path))
    assert (result.returncode, result.stdout.strip()) == (0, state.LISTING_ENDS), result.stderr


@pytest.mark.parametrize("threshold", [1, 2, 4])
def test_probe_reports_a_listing_that_restarts_after_other_files_are_read(tmp_path, threshold):
    # The observed provider needed two opens between the reads, so the probe
    # must not rely on a single one.
    result = _probe(_checkout(tmp_path), FAULTY_SHARE.replace("THRESHOLD", str(threshold)))
    verdict, _, directory = result.stdout.strip().partition(" ")
    assert (result.returncode, verdict) == (0, state.LISTING_RESTARTS), result.stderr
    assert (tmp_path / directory).is_dir()


def test_probe_is_inconclusive_without_files_to_read(tmp_path):
    (tmp_path / "empty").mkdir()
    result = _probe(tmp_path)
    assert result.returncode != 0 and "too few readable files" in result.stderr


def _check(tmp_path, docker):
    with (
        patch.object(state, "_daemon", return_value=("unix:///fixture.sock", "daemon", "arm64")),
        patch.object(state, "_docker", docker),
    ):
        state.check_listing(tmp_path, context="fixture", image="sha256:image")


def test_check_reads_only_the_checkout_and_accepts_a_passing_share(tmp_path):
    docker = Mock(return_value=f"{state.LISTING_ENDS}\n".encode())
    _check(tmp_path, docker)
    docker.assert_called_once()
    argv = docker.call_args.args[0]
    mount, = (argv[index + 1] for index, arg in enumerate(argv) if arg == "--mount")
    assert next(csv.reader([mount])) == ["type=bind", f"source={tmp_path}", "target=/probe", "readonly"]
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--pull") + 1] == "never"
    assert not {"-v", "-e", "--volume", "--env", "--env-file", "--privileged"} & set(argv)
    assert docker.call_args.kwargs == {"context": "fixture", "timeout": state.LISTING_TIMEOUT}


def test_check_refuses_a_restarting_share_with_cause_and_remedy(tmp_path):
    docker = Mock(return_value=f"{state.LISTING_RESTARTS} .git/worktrees\n".encode())
    with pytest.raises(state.ShareListingError) as refusal:
        _check(tmp_path, docker)
    message = str(refusal.value)
    assert "restarts directory listings" in message and "'.git/worktrees'" in message
    assert "Git never finishes" in message and str(tmp_path) in message
    assert "vmType vz and mountType virtiofs" in message
    assert "\n" not in message


def test_check_refuses_an_inconclusive_probe_without_blaming_the_share(tmp_path):
    with pytest.raises(RelocationError, match="inconclusive") as refusal:
        _check(tmp_path, Mock(return_value=b"something else\n"))
    assert not isinstance(refusal.value, state.ShareListingError)


def test_check_is_bounded_and_removes_the_probe_that_did_not_finish(tmp_path):
    def docker(argv, **kwargs):
        if argv[0] == "run":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return b""

    calls = Mock(side_effect=docker)
    with pytest.raises(state.ShareListingError, match="did not finish within 120 seconds") as refusal:
        _check(tmp_path, calls)
    assert "vmType vz and mountType virtiofs" in str(refusal.value)
    run, removal = calls.call_args_list
    name = run.args[0][run.args[0].index("--name") + 1]
    assert removal.args[0] == ["rm", "-f", name]


def test_checkout_check_refuses_before_writing_into_the_checkout(tmp_path):
    with (
        patch.object(state, "check_listing", side_effect=state.ShareListingError("restarts")) as listing,
        patch.object(state, "_docker") as docker,
        pytest.raises(state.ShareListingError),
    ):
        state.check_checkout(tmp_path, context="fixture", image="sha256:image", pull="missing")
    listing.assert_called_once_with(tmp_path, context="fixture", image="sha256:image", pull="missing")
    docker.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_launch_preflight_checks_the_share_before_the_bridge(tmp_path):
    docker = Mock(
        scripts=tmp_path / ".super-coder/scripts",
        binding=SimpleNamespace(context="fixture", image="sha256:image"),
    )
    with (
        patch.object(darwin_docker_runtime, "check_listing", side_effect=state.ShareListingError("restarts")) as listing,
        patch("darwin_bridge.validate") as bridge,
        pytest.raises(state.ShareListingError),
    ):
        darwin_docker_runtime.preflight(docker)
    listing.assert_called_once_with(tmp_path, context="fixture", image="sha256:image")
    bridge.assert_not_called()


def test_install_names_the_share_and_not_the_enrollment_remedy(tmp_path, monkeypatch):
    monkeypatch.setattr(install.ports_mod, "CONFIG", tmp_path / "instance.json")
    refusal = state.ShareListingError("the share restarts directory listings. Use another share, then retry")
    with (
        patch.object(install.ports_mod, "prospective", return_value={"port": 8810, "dev_port": 8811}),
        patch("darwin_bridge.installation_ports", return_value={8810, 8811}),
        patch("darwin_docker_state.selected_context", return_value="fixture"),
        patch("darwin_lima.Lima.load"),
        patch("darwin_docker_state.check_checkout", side_effect=refusal),
        pytest.raises(SystemExit) as stopped,
    ):
        install.check_darwin_runtime(install.RUNTIME_SANDBOX, bootstrap_checkout=tmp_path)
    message = str(stopped.value)
    assert message == (
        "install: Mac Docker checkout check failed: the share restarts directory listings. "
        "Use another share, then retry, or use ./sc install --runtime host."
    )
    assert "darwin-provider enroll" not in message
