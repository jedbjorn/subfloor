"""Check the Darwin broker caller and private mount boundaries on any seat."""
import socket
import sys
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))

import broker_policy
import darwin_broker_code
import darwin_broker_forward
from broker_client_socket import DARWIN_ENDPOINTS, DARWIN_MARKER, client_socket
from broker_socket import UnixHTTPServer
from darwin_broker_forward import verify_mounts
from darwin_broker_listener import ROUTES, _forwarded_handler, guard_paths
from darwin_docker_state import _mount
from state_relocation import RelocationError
from ts_broker import Handler

SOURCE = "/dev/shm/subfloor-broker-" + "a" * 32 + "-abc123de"


def test_client_resolves_only_for_the_darwin_sandbox(monkeypatch):
    native = Path("/checkout/.super-coder/run/ts-broker.sock")
    monkeypatch.delenv(DARWIN_MARKER, raising=False)
    monkeypatch.setenv("SC_SANDBOX", "1")
    assert client_socket(native) == native
    monkeypatch.setenv(DARWIN_MARKER, "1")
    assert client_socket(native) == DARWIN_ENDPOINTS / native.name
    monkeypatch.delenv("SC_SANDBOX")
    assert client_socket(native) == native


def test_exact_readonly_private_mount():
    arguments = ["docker", "run", "--mount", _mount("bind", SOURCE, DARWIN_ENDPOINTS, "readonly"), "image"]
    verify_mounts(arguments, SOURCE)
    with pytest.raises(RelocationError, match="read-only broker mount"):
        verify_mounts(arguments, None)
    arguments[3] = _mount("bind", SOURCE, DARWIN_ENDPOINTS)
    with pytest.raises(RelocationError, match="read-only broker mount"):
        verify_mounts(arguments, SOURCE)
    arguments[3] = _mount("bind", SOURCE, Path("/another-location"), "readonly")
    with pytest.raises(RelocationError, match="private Lima endpoint"):
        verify_mounts(arguments, None)


@pytest.mark.parametrize(("uid", "message"), [
    ("501", "trusted release unavailable"),
    ("502", "UID does not match"),
])
def test_lease_checks_the_launcher_uid_against_the_enrolled_owner(monkeypatch, tmp_path, uid, message):
    def unavailable_release(_):
        raise RelocationError("trusted release unavailable")

    monkeypatch.setattr(broker_policy, "read", lambda service: {"enabled": True} if service == "ts" else None)
    monkeypatch.setattr(darwin_broker_forward, "_bound_provider", lambda binding: SimpleNamespace(uid=501))
    monkeypatch.setattr(darwin_broker_code, "entry", unavailable_release)
    docker = SimpleNamespace(
        binding=SimpleNamespace(context="fixture", endpoint="fixture", daemon="fixture"),
        instance_id="a" * 32,
        container="sc-" + "a" * 32,
    )
    with pytest.raises(RelocationError, match=f"ts-broker:.*{message}"):
        with darwin_broker_forward.lease(SimpleNamespace(root=tmp_path), docker, [], user="jed", uid=uid):
            pytest.fail("the lease started without a trusted broker release")


def test_symlink_to_code_in_a_mount_is_refused(tmp_path):
    mounted = tmp_path / "checkout"
    mounted.mkdir()
    code = mounted / "broker.py"
    code.touch()
    alias = tmp_path / "broker.py"
    alias.symlink_to(code)
    with pytest.raises(RelocationError, match="overlaps"):
        guard_paths([alias], [mounted])


def test_forwarded_routes_use_the_listener_caller_class(tmp_path):
    address = str(tmp_path / "broker.sock")
    with UnixHTTPServer(address, _forwarded_handler(Handler, ROUTES["ts"])) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            for verb, resource, response in (
                ("GET", "/health", b"200 OK"),
                ("GET", "/ts", b"403 Forbidden"),
                ("POST", "/validate/status", b"403 Forbidden"),
                ("PUT", "/ts", b"403 Forbidden"),
            ):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(2)
                    client.connect(address)
                    client.sendall(f"{verb} {resource} HTTP/1.1\r\nHost: ts-broker\r\n\r\n".encode())
                    assert response in client.recv(2048).splitlines()[0]
        finally:
            server.shutdown()
            thread.join(timeout=3)
