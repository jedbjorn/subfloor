"""The Mac sandbox image step: a long bound for the build, a clear stop (flag #804)."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"))
import darwin_docker_state
import darwin_state_control
import install
import sandbox_devkit
from state_relocation import RelocationError

ENV = darwin_state_control.IMAGE_BUILD_SECONDS_ENV


class FakeDocker:
    """Stands in for subprocess.run under the context runner."""

    def __init__(self, *, expire=()):
        self.calls = []
        self.expire = set(expire)

    def __call__(self, argv, *, timeout, **kwargs):
        verb = argv[3]
        self.calls.append((verb, timeout))
        if verb in self.expire:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0, "", "")


def run_image_step(docker, monkeypatch, *, seconds=None):
    """Drive _sandbox_image through a cold build using the real context runner."""
    if seconds is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, seconds)

    def cold_build(plan, *, runner):
        runner(("docker", "pull", "parent"), check=False, text=True, capture_output=True)
        runner(("docker", "build", "-t", "base", "."), check=False, text=True)
        runner(("docker", "image", "inspect", "base"), check=False, text=True, capture_output=True)
        return "base"

    with (
        patch.object(darwin_docker_state.subprocess, "run", docker),
        patch.object(install, "harness_epoch", return_value="1"),
        patch.object(sandbox_devkit, "image_plan", return_value=SimpleNamespace()),
        patch.object(sandbox_devkit, "preflight_image", side_effect=sandbox_devkit.SandboxImageError("absent")),
        patch.object(sandbox_devkit, "build_images", side_effect=cold_build),
    ):
        return darwin_state_control._sandbox_image(Path("/checkout/.super-coder"), "fixture")


def test_a_cold_build_is_allowed_an_hour_and_other_steps_ten_minutes(monkeypatch):
    docker = FakeDocker()
    assert run_image_step(docker, monkeypatch) == "base"
    assert docker.calls == [("pull", 600), ("build", 3600), ("image", 600)]


def test_the_build_bound_can_be_raised_from_the_environment(monkeypatch):
    docker = FakeDocker()
    run_image_step(docker, monkeypatch, seconds="7200")
    assert docker.calls == [("pull", 600), ("build", 7200), ("image", 600)]


@pytest.mark.parametrize("value", ["0", "-5", "ten", "1.5", "600s", "604801", "1000000", "9" * 5000])
def test_an_unusable_build_bound_is_refused_before_the_image_step_runs_docker(monkeypatch, value):
    # Refused when the image step starts. Earlier steps of the same command,
    # such as the checkout probe, have already used Docker by then.
    docker = FakeDocker()
    with pytest.raises(RelocationError) as refused:
        run_image_step(docker, monkeypatch, seconds=value)
    message = str(refused.value)
    assert f"{ENV} must be a whole number of seconds from 1 to 604800 (one week)" in message
    assert len(message) < 200, "a very long value is not echoed back whole"
    assert docker.calls == []


def test_the_largest_build_bound_is_a_week_and_is_printed_in_whole_seconds(monkeypatch):
    docker = FakeDocker(expire={"build"})
    with pytest.raises(RelocationError) as stopped:
        run_image_step(docker, monkeypatch, seconds="604800")
    assert docker.calls[-1] == ("build", 604800)
    assert "still running after 604800 seconds" in str(stopped.value)
    assert "e+" not in str(stopped.value)


def test_a_build_that_hits_the_bound_says_so_and_names_the_recovery(monkeypatch):
    docker = FakeDocker(expire={"build"})
    with pytest.raises(RelocationError) as stopped:
        run_image_step(docker, monkeypatch)
    message = str(stopped.value)
    assert "sandbox image build was still running after 3600 seconds and was stopped" in message
    assert "./sc runtime sandbox" in message
    assert f"{ENV}=<seconds>" in message
    assert "\n" not in message and "--build-arg" not in message
    assert docker.calls[-1] == ("build", 3600), "nothing runs after the stopped build"


def test_a_wedged_daemon_is_reported_as_such_not_as_a_slow_build(monkeypatch):
    docker = FakeDocker(expire={"pull"})
    with pytest.raises(RelocationError) as stopped:
        run_image_step(docker, monkeypatch)
    message = str(stopped.value)
    assert "did not finish `docker pull` within 600 seconds" in message
    assert "docker --context fixture info" in message and "./sc runtime sandbox" in message
    assert ENV not in message


STOPPED = (
    "the sandbox image build was still running after 3600 seconds and was stopped. Docker keeps "
    "the build steps that finished, so ./sc runtime sandbox continues from them. If this machine "
    f"needs longer, allow it with {ENV}=<seconds> ./sc runtime sandbox"
)


def stopped_build(monkeypatch):
    """Stands in for the owner switch around the real image step, build timing out."""
    return lambda _engine, _mode: run_image_step(FakeDocker(expire={"build"}), monkeypatch)


def test_the_installer_prints_a_stopped_build_as_one_line(monkeypatch, capsys):
    with (
        patch.object(darwin_state_control, "select_runtime", side_effect=stopped_build(monkeypatch)),
        pytest.raises(SystemExit) as refusal,
    ):
        install.prepare_darwin_docker_owner("sandbox")
    assert str(refusal.value) == (
        f"install: Docker state setup failed: {STOPPED}. "
        "After resolving it, run ./sc runtime sandbox to finish setup."
    )
    assert "Preparing the Linux-local Docker state owner" in capsys.readouterr().out


def test_the_runtime_command_prints_a_stopped_build_as_one_line(monkeypatch):
    import runtime

    with (
        patch.object(darwin_state_control, "select_runtime", side_effect=stopped_build(monkeypatch)),
        pytest.raises(SystemExit) as refusal,
    ):
        runtime._mac_command("sandbox", [])
    assert str(refusal.value) == f"runtime: {STOPPED}"


def test_other_bounded_callers_keep_one_bound_for_every_command():
    docker = FakeDocker()
    with patch.object(darwin_docker_state.subprocess, "run", docker):
        runner = darwin_docker_state.bound_subprocess("fixture", timeout=60)
        runner(("docker", "build", "."), check=False)
        runner(("docker", "volume", "ls"), check=False)
    assert docker.calls == [("build", 60), ("volume", 60)]


def test_a_shared_tool_that_sets_its_own_timeout_runs_under_the_bound_runner():
    # The native-package proof passes timeout=60 to whatever runner it is
    # given. Under the Mac context runner that used to be a second `timeout`
    # keyword and a TypeError, on the first sandbox selection of any fork that
    # declares native packages.
    docker = FakeDocker()

    def dpkg(argv, *, timeout, **kwargs):
        docker(argv, timeout=timeout, **kwargs)
        return subprocess.CompletedProcess(argv, 0, "git\tarm64\t1:2.47\tinstall ok installed\n", "")

    package = sandbox_devkit.AptPackage("git", None)
    with patch.object(darwin_docker_state.subprocess, "run", dpkg):
        runner = darwin_docker_state.bound_subprocess("fixture", timeout=600, build_timeout=3600)
        observed, _digest, _argv = sandbox_devkit._prove_packages("sha256:image", (package,), runner=runner)
    assert [row["name"] for row in observed] == ["git"]
    assert docker.calls == [("run", 60)], "the tool's shorter timeout is the one that applies"


def test_a_tool_cannot_lengthen_the_runner_bound():
    docker = FakeDocker()
    with patch.object(darwin_docker_state.subprocess, "run", docker):
        runner = darwin_docker_state.bound_subprocess("fixture", timeout=60)
        runner(("docker", "run", "image"), check=False, timeout=900)
        runner(("docker", "run", "image"), check=False, timeout=None)
    assert docker.calls == [("run", 60), ("run", 60)]
