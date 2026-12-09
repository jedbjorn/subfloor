"""An installation stays on the Docker provider that first held its sandbox state."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import darwin_docker_state
import darwin_lima
import instance_state
import state_switch
from state_relocation import RelocationError

LIMA_HOME = "/Users/operator/.lima"
BOUND = ("first", f"unix://{LIMA_HOME}/first/sock/docker.sock", "daemon-first")
OTHER = ("second", f"unix://{LIMA_HOME}/second/sock/docker.sock", "daemon-second")
UNREACHABLE = RelocationError(
    f"Docker info failed: failed to connect to the docker API at {BOUND[1]}"
)


def _lima(context: str, endpoint: str, daemon: str) -> darwin_lima.Lima:
    return darwin_lima.Lima(
        LIMA_HOME, context, f"{LIMA_HOME}/{context}/ssh.config", endpoint, context, daemon,
        os.geteuid(),
    )


@pytest.fixture
def installation(tmp_path, monkeypatch):
    """A checkout whose switch receipt binds it to the first provider."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    engine = tmp_path / "checkout" / ".super-coder"
    (engine / "scripts").mkdir(parents=True)
    native = instance_state.resolve(instance_config=engine / "instance.json")
    binding = state_switch.DockerBinding(
        *BOUND, volume=f"subfloor-state-{native.instance_id}", image="sha256:" + "1" * 64,
    )
    control = state_switch.SwitchControl(native)
    control.initialize()
    with control.fence(exclusive=True):
        control.begin("native", "docker", binding, previous=None)
    return engine, darwin_docker_state.DockerOwner(engine, native.instance_id, binding)


def _refusal(owner, *, daemon, selected="second", enrolled=OTHER, check=None):
    """The message of the refusal the bound provider check raises."""
    with (
        patch.object(darwin_docker_state, "_daemon", **daemon) as probe,
        patch.object(darwin_docker_state, "_image") as image,
        patch.object(darwin_docker_state, "selected_context", **(
            {"side_effect": selected} if isinstance(selected, Exception)
            else {"return_value": selected}
        )),
        patch.object(darwin_lima.Lima, "recorded",
                     return_value=_lima(*enrolled) if enrolled else None),
        pytest.raises(RelocationError) as raised,
    ):
        (check or owner.validate_backend)()
    # Only the bound context is ever asked, and nothing is read from it after.
    probe.assert_called_once_with("first")
    image.assert_not_called()
    return str(raised.value)


def test_a_stopped_bound_provider_is_refused_naming_both_providers_and_the_remedy(installation):
    _, owner = installation
    message = _refusal(owner, daemon={"side_effect": UNREACHABLE})
    first, *rest = message.splitlines()
    assert first == (
        "the Docker provider bound to this installation could not be verified: "
        + str(UNREACHABLE)
    )
    rest = "\n".join(rest)
    assert f"on Docker context 'first' at {BOUND[1]} (daemon daemon-first)" in rest
    assert "The selected Docker context is 'second'." in rest
    assert f"The enrolled Lima provider is 'second' on context 'second' at {OTHER[1]}" in rest
    assert "that enrollment does not apply to this installation" in rest
    assert "changing provider is not supported" in rest
    assert "`docker context use first`" in rest
    assert f"`./sc darwin-provider enroll {LIMA_HOME} first`" in rest


def test_a_bound_context_that_reaches_another_daemon_is_refused(installation):
    _, owner = installation
    message = _refusal(owner, daemon={"return_value": (OTHER[1], OTHER[2], "arm64")})
    assert message.splitlines()[0] == (
        "the Docker provider bound to this installation changed: context 'first' now "
        f"reaches {OTHER[1]} (daemon daemon-second)"
    )
    assert "changing provider is not supported" in message


def test_the_refusal_names_only_what_differs_from_the_binding(installation):
    _, owner = installation
    message = _refusal(owner, daemon={"side_effect": UNREACHABLE}, selected="first", enrolled=BOUND)
    assert "The selected Docker context" not in message
    assert "The enrolled Lima provider" not in message
    assert "`docker context use first`" in message

    message = _refusal(
        owner, daemon={"side_effect": UNREACHABLE},
        selected=RelocationError("Docker context failed"), enrolled=None,
    )
    assert "The selected Docker context" not in message
    assert "could not be verified" in message


def test_the_image_check_gives_the_same_refusal(installation):
    _, owner = installation
    message = _refusal(
        owner, daemon={"side_effect": UNREACHABLE},
        check=lambda: owner.runtime_image_id("sandbox-image"),
    )
    assert "The selected Docker context is 'second'." in message


def test_a_bound_provider_that_answers_as_bound_is_accepted(installation):
    _, owner = installation
    with (
        patch.object(darwin_docker_state, "_daemon", return_value=(BOUND[1], BOUND[2], "arm64")),
        patch.object(darwin_docker_state, "_image", return_value=owner.binding.image),
        patch.object(darwin_docker_state, "selected_context") as selected,
    ):
        owner.validate_backend()
    selected.assert_not_called()


def test_the_recorded_enrollment_is_read_without_checks_and_absent_when_unusable(
        tmp_path, monkeypatch):
    private = tmp_path / "darwin-provider"
    private.mkdir()
    monkeypatch.setattr(darwin_lima, "_private_dir", lambda: private)
    assert darwin_lima.Lima.recorded() is None
    record = private / "binding.json"
    record.write_text(json.dumps(darwin_lima.asdict(_lima(*OTHER))))
    assert darwin_lima.Lima.recorded() == _lima(*OTHER)
    record.write_text(json.dumps({"instance": "second"}))
    assert darwin_lima.Lima.recorded() is None
    record.unlink()
    record.symlink_to(tmp_path / "elsewhere.json")
    assert darwin_lima.Lima.recorded() is None


def test_enrolling_another_provider_says_the_installation_stays_bound(installation):
    engine, _ = installation
    with patch.object(instance_state, "darwin_owner_managed", return_value=True):
        notice = darwin_lima.bound_elsewhere(engine, _lima(*OTHER))
        assert darwin_lima.bound_elsewhere(engine, _lima(*BOUND)) is None
    assert f"the installation in {engine.parent} keeps its sandbox state" in notice
    assert f"Docker context 'first' at {BOUND[1]} (daemon daemon-first)" in notice
    assert "does not move it" in notice
    assert "changing an installation's provider is not supported" in notice
    # An installation that never selected the sandbox has no binding to name.
    with patch.object(instance_state, "darwin_owner_managed", return_value=False):
        assert darwin_lima.bound_elsewhere(engine, _lima(*OTHER)) is None


def test_enrollment_still_succeeds_and_prints_the_notice_to_stderr(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("SC_SANDBOX", raising=False)
    monkeypatch.setattr(darwin_lima.sys, "platform", "darwin")
    monkeypatch.chdir(tmp_path)
    binding = _lima(*OTHER)
    with (
        patch.object(darwin_lima, "selected_context", return_value="second"),
        patch.object(darwin_lima.Lima, "_derive", return_value=binding),
        patch.object(darwin_lima.Lima, "check_ssh_config"),
        patch.object(darwin_lima.Lima, "guard_mounts"),
        patch.object(darwin_lima, "bound_elsewhere", return_value="Note: bound elsewhere") as bound,
    ):
        assert darwin_lima.main(["enroll", LIMA_HOME, "second"]) == 0
    bound.assert_called_once_with(SCRIPTS.parent, binding)
    captured = capsys.readouterr()
    assert captured.out.startswith("Enrolled Lima second on context second")
    assert captured.err == "Note: bound elsewhere\n"
    assert darwin_lima.Lima.recorded() == binding
