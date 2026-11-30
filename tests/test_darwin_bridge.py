"""Verify the Darwin guard uses the real bridge and fails before publication."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"))
import darwin_bridge
import darwin_lima
import install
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
