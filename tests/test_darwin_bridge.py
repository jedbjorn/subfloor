"""Verify the Darwin guard uses the real bridge and fails before publication."""
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"))
import darwin_bridge
import darwin_lima
import install
import instance_state
from state_relocation import RelocationError


def test_guard_uses_and_removes_prospective_bridge():
    docker = Mock()
    docker.scripts = Path("/checkout/.super-coder/scripts")
    provider = Mock()
    bridge = Mock()
    network = {"Id": "prospective-id"}
    bridge._network.side_effect = [None, network, network]
    with (
        patch.object(darwin_bridge.Lima, "load", return_value=provider),
        patch.object(darwin_bridge, "SandboxSidecar", return_value=bridge),
        patch.object(darwin_bridge, "_challenge") as challenge,
    ):
        assert darwin_bridge.validate(docker, {8810, 8811}) == network["Id"]
    bridge.ensure_network.assert_called_once_with()
    challenge.assert_called_once_with(docker, network, {8810, 8811})
    docker._invoke.assert_called_once_with("network", "rm", network["Id"])


@pytest.mark.parametrize("message", ["Mac loopback isolation failed", "DNS resolution failed"])
def test_refusal_cleans_the_prospective_bridge(message):
    docker = Mock()
    docker.scripts = Path("/checkout/.super-coder/scripts")
    bridge = Mock()
    network = {"Id": "prospective-id"}
    bridge._network.side_effect = [None, network]
    with (
        patch.object(darwin_bridge.Lima, "load"),
        patch.object(darwin_bridge, "SandboxSidecar", return_value=bridge),
        patch.object(darwin_bridge, "_challenge", side_effect=RelocationError(message)),
        pytest.raises(RelocationError, match=message),
    ):
        darwin_bridge.validate(docker, {8810}, keep_network=True)
    docker._invoke.assert_called_once_with("network", "rm", network["Id"])


def test_challenge_runs_without_mounts_or_credentials_and_cleans_failed_probe():
    docker = Mock(binding=SimpleNamespace(image="sha256:image"))
    network = {"Id": "bound-id", "IPAM": {"Config": [{"Gateway": "172.18.0.1"}]}}
    with (
        patch.object(darwin_bridge, "_inspect_probe", side_effect=["disposable-id", None]) as probe,
        pytest.raises(RelocationError, match="failed"),
    ):
        docker._invoke.side_effect = [RelocationError("failed"), b""]
        darwin_bridge._challenge(docker, network, {8810})
    run, removal = docker._invoke.call_args_list
    assert run.args[:2] == ("run", "--rm")
    assert run.args[run.args.index("--network") + 1] == "bound-id"
    assert "--mount" not in run.args and "-e" not in run.args
    assert removal.args == ("container", "rm", "-f", "disposable-id")
    assert probe.call_count == 2


@pytest.mark.parametrize("safe_bridge", [True, False])
def test_bootstrap_identity_only_persists_after_challenge(tmp_path, monkeypatch, safe_bridge):
    monkeypatch.setenv("SC_BOOTSTRAP_CHECKOUT", str(tmp_path))
    monkeypatch.setattr(install, "REPO_ROOT", tmp_path / ".sc-state/local/engine-bootstrap.test")
    check = Mock(return_value="0123456789abcdef0123456789abcdef")
    if not safe_bridge:
        check.side_effect = SystemExit("unsafe bridge")
    with (
        patch.object(install.platform, "system", return_value="Darwin"),
        patch.object(install, "require_supported_host"),
        patch.object(install, "report_host_runtime"),
        patch.object(install, "check_darwin_runtime", check),
        patch.object(install.instance_state, "ensure_instance_id") as publish,
    ):
        if safe_bridge:
            assert install.main(["--runtime", "sandbox", "--check-install-runtime"]) == 0
            assert publish.call_args.kwargs["id_factory"]() == check.return_value
        else:
            with pytest.raises(SystemExit, match="unsafe bridge"):
                install.main(["--runtime", "sandbox", "--check-install-runtime"])
            publish.assert_not_called()
    check.assert_called_once_with("sandbox", bootstrap_checkout=tmp_path)


def test_enrollment_refuses_mount_of_provider_or_private_record(tmp_path, monkeypatch):
    private = tmp_path / "state"
    provider = tmp_path / "provider"
    monkeypatch.setattr(darwin_lima, "_private_dir", lambda: private)
    binding = darwin_lima.Lima(str(provider), "test", str(provider / "test/ssh.config"), "", "", "", 1)
    binding.guard_mounts([str(tmp_path / "checkout")])
    for source in (tmp_path, private / "binding.json", provider / "test"):
        with pytest.raises(RelocationError, match="sandbox mount overlaps"):
            binding.guard_mounts([str(source)])


def _enroll(tmp_path, monkeypatch):
    """Run enrollment on a faked Mac with the provider checks stubbed out."""
    state_home = tmp_path / "state-home"
    state_home.mkdir(exist_ok=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.delenv("SC_SANDBOX", raising=False)
    monkeypatch.setattr(darwin_lima.sys, "platform", "darwin")
    monkeypatch.chdir(tmp_path)
    provider = tmp_path / "lima"
    binding = darwin_lima.Lima(
        str(provider), "test", str(provider / "test/ssh.config"),
        "unix:///fixture.sock", "fixture", "daemon", os.geteuid(),
    )
    with (
        patch.object(darwin_lima, "selected_context", return_value="fixture"),
        patch.object(darwin_lima.Lima, "_derive", return_value=binding),
        patch.object(darwin_lima.Lima, "check_ssh_config"),
        patch.object(darwin_lima.Lima, "guard_mounts"),
    ):
        darwin_lima.main(["enroll", str(provider), "test"])
    return state_home


def _mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def test_enrollment_on_a_fresh_state_home_leaves_directories_install_accepts(tmp_path, monkeypatch):
    # Flag #804: enroll is the first engine command on a new Mac. The default
    # umask must not decide the mode of the vendor directory it creates.
    previous = os.umask(0o022)
    try:
        state_home = _enroll(tmp_path, monkeypatch)
    finally:
        os.umask(previous)
    vendor = state_home / "subfloor"
    assert _mode(vendor) == 0o700
    assert _mode(vendor / "darwin-provider") == 0o700
    assert _mode(vendor / "darwin-provider/binding.json") == 0o600
    # The installer's own resolver, next in the documented order, accepts it.
    config = tmp_path / "checkout/.super-coder/instance.json"
    config.parent.mkdir(parents=True)
    state = instance_state.resolve(instance_config=config, state_home=state_home)
    assert state.root.parent.parent == vendor


def test_enrollment_refuses_a_vendor_directory_someone_else_left_readable(tmp_path, monkeypatch, capsys):
    vendor = tmp_path / "state-home/subfloor"
    vendor.mkdir(parents=True)
    vendor.chmod(0o755)
    with pytest.raises(SystemExit) as refusal:
        _enroll(tmp_path, monkeypatch)
    message = str(refusal.value)
    assert message.startswith("Darwin provider enrollment: refusing non-private private state namespace")
    assert f"chmod 700 {vendor}" in message and "\n" not in message
    assert _mode(vendor) == 0o755, "the engine reports the mode; it does not repair it"
    assert not (vendor / "darwin-provider").exists()


def test_install_reports_a_refused_state_directory_without_a_traceback(tmp_path, monkeypatch):
    vendor = tmp_path / "state-home/subfloor"
    vendor.mkdir(parents=True)
    vendor.chmod(0o755)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    config = tmp_path / "checkout/.super-coder/instance.json"
    config.parent.mkdir(parents=True)
    import sc_wrapper

    with (
        patch.object(install.platform, "system", return_value="Darwin"),
        patch.object(install, "require_supported_host"),
        patch.object(install, "report_host_runtime"),
        patch.object(install, "is_source_repo", return_value=False),
        patch.object(install, "already_installed", return_value=False),
        patch.object(sc_wrapper, "check_install"),
        patch.object(install, "validate_gitignore"),
        patch.object(install, "install_provenance", return_value=(None, None)),
        patch.object(install, "check_darwin_runtime", return_value="0123456789abcdef0123456789abcdef"),
        patch.object(install.ports_mod, "CONFIG", config),
        patch.object(install, "ensure_harnesses") as harnesses,
        pytest.raises(SystemExit) as refusal,
    ):
        install.main(["--skip-harness-install"])
    message = str(refusal.value)
    assert message.startswith("install: refusing non-private private state namespace")
    assert str(vendor) in message and f"chmod 700 {vendor}" in message and "\n" not in message
    assert _mode(vendor) == 0o755
    assert not (vendor / "instances").exists()
    harnesses.assert_not_called()


@pytest.mark.parametrize("reported", ["aarch64", "arm64"])
def test_daemon_architecture_is_accepted_under_either_name(reported):
    # `docker info` on the tested Lima provider prints linux/aarch64 while its
    # images say linux/arm64 (flag #804). The engine must not care which.
    import json

    import darwin_docker_state

    replies = [
        b"unix:///fixture.sock\n",
        json.dumps({"OSType": "linux", "Architecture": reported, "ID": "daemon"}).encode(),
    ]
    with (
        patch.object(darwin_docker_state, "_docker", side_effect=replies),
        patch.object(darwin_docker_state.platform, "machine", return_value="arm64"),
    ):
        assert darwin_docker_state._daemon("fixture") == ("unix:///fixture.sock", "daemon", "arm64")


def test_install_reports_a_refused_configuration_write_without_a_traceback(tmp_path):
    # The last instance.json write of an install sat outside any handler, so
    # a refusal there (a foreign-owned file, a lost identity) was a traceback.
    config = tmp_path / "instance.json"
    refusal = instance_state.InstanceStateError("refusing foreign-owned instance configuration")
    with (
        patch.object(install.ports_mod, "CONFIG", config),
        patch.object(install.instance_state, "update_bound_instance_config", side_effect=refusal) as update,
        pytest.raises(SystemExit) as stopped,
    ):
        install.record_installation({"harness": "claude"}, "0" * 32)
    assert str(stopped.value) == "install: refusing foreign-owned instance configuration"
    update.assert_called_once_with(config, {"harness": "claude"})


def test_install_reports_a_changed_identity_without_a_traceback(tmp_path):
    config = tmp_path / "instance.json"
    config.write_text('{"instance_id": "' + "1" * 32 + '"}\n')
    config.chmod(0o600)
    with patch.object(install.ports_mod, "CONFIG", config):
        stored = install.record_installation({"harness": "claude"}, "1" * 32)
        assert stored["harness"] == "claude" and stored["instance_id"] == "1" * 32
        with pytest.raises(SystemExit) as stopped:
            install.record_installation({"harness": "codex"}, "2" * 32)
    message = str(stopped.value)
    assert message.startswith("install: the installation identity in .super-coder/instance.json changed")
    assert "./sc install" in message and "\n" not in message


def test_install_main_has_no_bare_state_error_left():
    # Every InstanceStateError the installer's main can meet is turned into an
    # exit line where it is raised; none is thrown from main itself.
    import ast

    main = next(
        node for node in ast.parse(Path(install.__file__).read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    raised = [
        ast.unparse(node.exc) for node in ast.walk(main)
        if isinstance(node, ast.Raise) and node.exc is not None
    ]
    assert not [text for text in raised if "InstanceStateError" in text], raised
