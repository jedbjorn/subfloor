#!/usr/bin/env python3
"""Flag #806: no value from a `vm` or `remotes` block, or from a request
body, can be read as an option of a host command.

The blocks live in instance.json, which a sandboxed shell can write, and the
vm broker also takes a candidate block on `/validate`. Their values become
argv elements of `ssh`, `scp`, `virsh` and `ssh-keyscan` on the host. What
this pins:

* every builder refuses (ArgvRefused) a user, host, path, domain or URI of
  the wrong shape before an argv exists;
* every verb reports that as its own ordinary failure result, with nothing
  started, and the broker answers 200, never 500;
* a legitimate block still produces exactly the argv it produced before;
* no `ssh` or `scp` argv is written anywhere but the known builders.

Nothing here starts a process: the seat seam guard fails any test that does.

Run:
    python3 tests/test_seat_argv_guard.py
"""
from __future__ import annotations

import ast
import http.client
import io
import json
import socket
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))

import remote  # noqa: E402
import ts  # noqa: E402
import vm  # noqa: E402
import vm_adopt  # noqa: E402
import vm_broker  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seat_seam_guard  # noqa: E402

# Every test in this module: no real ssh/scp/virsh/tailscale/dispatcher child
# process and no call on a real broker socket. See tests/seat_seam_guard.py.
seat_seam_guard.install(globals())

SAVED = {
    "domain": "win-test",
    "snapshot": "clean",
    "libvirt_uri": "qemu:///system",
    "ssh_host": "192.168.122.100",
    "ssh_user": "tester",
    "ssh_key_path": "/host/key",
    "ssh_port": 2222,
    "mcp_port": 8000,
    "known_hosts_path": "/host/state/win-test.known_hosts",
    "workspace": "C:\\SubfloorTest",
}

# The only option a hostile value carries here is one `ssh -G` would merely
# print. Nothing in this file is ever handed to a real client anyway.
OPTION = "-oPort=2222"
BAD_USERS = {
    "leading dash": OPTION,
    "leading dash, short": "-p2222",
    "whitespace": "te ster",
    "leading blank": " tester",
    "at sign": "tester@elsewhere",
    "newline": "tester\nPort 2222",
    "carriage return": "tester\rx",
    "tab": "te\tster",
    "nul": "tester\0",
    "escape": "tester\x1b[0m",
    "delete": "tester\x7f",
    "colon": "tester:x",
    "empty": "",
    "not text": 501,
}
BAD_HOSTS = {
    "leading dash": OPTION,
    "leading dash, short": "-p2222",
    "whitespace": "guest box",
    "at sign": "other@192.168.122.100",
    "newline": "guest\nPort 2222",
    "carriage return": "guest\rx",
    "tab": "guest\tbox",
    "nul": "guest\0",
    "escape": "guest\x1b[0m",
    "colon": "guest:22",
    "bracketed ipv6": "[fe80::1]",
    "bare ipv6": "fe80::1",
    "trailing dash": "guest-",
    "empty": "",
    "not text": 22,
}
# Shapes that must keep working: a short name, an FQDN, an IPv4 address.
GOOD_HOSTS = ("guest", "win-test.lan", "build_box.example.com",
              "192.168.122.100", "127.0.0.1", "h")
GOOD_USERS = ("tester", "Administrator", "sc_test", "dev.user", "u-1", "_svc")


def hostile_blocks():
    """(label, vm block) for every bad user and every bad host."""
    for label, user in BAD_USERS.items():
        yield f"user: {label}", dict(SAVED, ssh_user=user)
    for label, host in BAD_HOSTS.items():
        yield f"host: {label}", dict(SAVED, ssh_host=host)


def nothing_runs():
    """Patches that fail the test if any child process is started."""
    boom = AssertionError("a process was started for a refused value")
    return (
        mock.patch.object(vm, "_run", side_effect=boom),
        mock.patch.object(remote, "_run", side_effect=boom),
        mock.patch.object(vm_adopt, "_capture", side_effect=boom),
        mock.patch.object(vm_adopt, "_run_env", side_effect=boom),
        mock.patch("subprocess.run", side_effect=boom),
        mock.patch("subprocess.Popen", side_effect=boom),
    )


class NothingRuns(unittest.TestCase):
    """Base: every test proves nothing was started."""

    def setUp(self):
        # The tunnel's lock, pidfile and socket live in the engine's run/
        # directory; keep every test out of it.
        run_dir = Path(tempfile.mkdtemp(prefix="sc_argv_run_"))
        tunnel = [
            mock.patch.object(vm, "MCP_SOCKET", run_dir / "vm-mcp.sock"),
            mock.patch.object(vm, "MCP_PIDFILE", run_dir / "vm-mcp-tunnel.pid"),
            mock.patch.object(vm, "MCP_LOCKFILE", run_dir / "vm-mcp-tunnel.lock"),
            mock.patch.object(vm, "MCP_LOG", run_dir / "vm-mcp-tunnel.log"),
        ]
        for patcher in (*nothing_runs(), *tunnel):
            patcher.start()
            self.addCleanup(patcher.stop)


# -- the shapes ---------------------------------------------------------------

class ShapeTests(unittest.TestCase):
    def test_user_and_host_are_the_ts_patterns(self):
        # One definition for every seat: the names `./sc ts` already holds.
        self.assertIs(vm.ArgvRefused, ts.ArgvRefused)
        for user in GOOD_USERS:
            self.assertIsNone(vm.user_problem(user), user)
        for host in GOOD_HOSTS:
            self.assertIsNone(vm.host_problem(host), host)
        for label, user in BAD_USERS.items():
            self.assertIsNotNone(vm.user_problem(user), label)
        for label, host in BAD_HOSTS.items():
            self.assertIsNotNone(vm.host_problem(host), label)

    def test_a_destination_is_one_user_and_one_host(self):
        self.assertEqual(vm.ssh_destination("tester", "guest"), "tester@guest")
        for label, block in hostile_blocks():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                vm.ssh_destination(block["ssh_user"], block["ssh_host"])

    def test_a_refusal_message_is_bounded(self):
        problem = vm.user_problem("-" + "x" * 5000)
        self.assertLess(len(problem), 200)

    def test_paths(self):
        for good in ("/host/key", "~/.ssh/id_ed25519", "/home/a b/key",
                     "/home/usér/key", "./-key", "relative/key"):
            self.assertIsNone(vm.path_problem("ssh_key_path", good), good)
        for bad in ("-oPort=2222", "-i", "", "   ", "/host/key\n", "/a\0b",
                    "/a\tb", "/a\rb", "/a\x1bb", None, 5, ["/host/key"]):
            self.assertIsNotNone(vm.path_problem("ssh_key_path", bad), repr(bad))

    def test_libvirt_uri_names_a_local_hypervisor_only(self):
        for good in (None, "", "  ", "qemu:///system", "qemu:///session",
                     " qemu:///system ", "xen:///", "lxc:///", "test:///default"):
            self.assertIsNone(vm.libvirt_uri_problem(good), repr(good))
        # A remote URI names a program for virsh to start on this host (its
        # `ext` transport, its `command` parameter), so none is admitted.
        for bad in ("qemu+ext:///system?command=/x", "qemu+ssh://host/system",
                    "qemu+ssh://host/system?command=/x", "qemu://host/system",
                    "qemu:///system?socket=/x", "qemu+unix:///system",
                    "-c", "--connect", "qemu:///system\nx", "qemu:///sys tem",
                    "QEMU:///system", "qemu:///system#x", 5, ["qemu:///system"]):
            self.assertIsNotNone(vm.libvirt_uri_problem(bad), repr(bad))

    def test_domain_names(self):
        for good in ("win-test", "w10c-testing", "Win11", "win_11.2", "a", "0a"):
            self.assertIsNone(vm._domain_problem({"domain": good}), good)
        for bad in ("-win", "--help", "win test", "win/../x", "win\ntest",
                    "win\0", "", "..", ".hidden", None, 5):
            self.assertIsNotNone(vm._domain_problem({"domain": bad}), repr(bad))


# -- the vm builders ----------------------------------------------------------

class VmBuilderTests(unittest.TestCase):
    def test_a_legitimate_block_builds_the_argv_it_always_did(self):
        self.assertEqual(vm._ssh_argv(SAVED, "echo ok"), [
            "ssh", "-i", "/host/key",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "UserKnownHostsFile=/host/state/win-test.known_hosts",
            "-o", "StrictHostKeyChecking=yes",
            "-p", "2222", "tester@192.168.122.100", "--", "echo ok",
        ])
        self.assertEqual(
            vm._guest_spec(SAVED, "C:\\dir\\a file.bin"),
            "tester@192.168.122.100:C:/dir/a file.bin",
        )
        self.assertEqual(
            vm._scp_argv(SAVED, "/repo/a", vm._guest_spec(SAVED, "C:\\a")),
            ["scp", "-i", "/host/key",
             "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
             "-o", "UserKnownHostsFile=/host/state/win-test.known_hosts",
             "-o", "StrictHostKeyChecking=yes",
             "-s", "-P", "2222", "--", "/repo/a", "tester@192.168.122.100:C:/a"],
        )
        self.assertEqual(vm._tunnel_argv(SAVED, 8000), [
            "ssh", "-i", "/host/key",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "UserKnownHostsFile=/host/state/win-test.known_hosts",
            "-o", "StrictHostKeyChecking=yes",
            "-p", "2222",
            "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30",
            "-o", "StreamLocalBindUnlink=yes", "-o", "StreamLocalBindMask=0177",
            "-N", "-L", f"{vm.MCP_SOCKET}:127.0.0.1:8000",
            "tester@192.168.122.100",
        ])
        self.assertEqual(
            vm._virsh(SAVED, "snapshot-info", "win-test", "--snapshotname", "clean"),
            ["virsh", "--connect", "qemu:///system", "snapshot-info", "win-test",
             "--snapshotname", "clean"],
        )
        self.assertEqual(vm._virsh({"domain": "d"}, "dominfo", "d"),
                         ["virsh", "dominfo", "d"])

    def test_every_good_name_is_admitted(self):
        for user in GOOD_USERS:
            for host in GOOD_HOSTS:
                block = dict(SAVED, ssh_user=user, ssh_host=host)
                self.assertEqual(vm._ssh_argv(block, "x")[-3], f"{user}@{host}")

    def test_ssh_argv_refuses_before_an_argv_exists(self):
        for label, block in hostile_blocks():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                vm._ssh_argv(block, "echo ok")

    def test_guest_spec_refuses(self):
        for label, block in hostile_blocks():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                vm._guest_spec(block, "C:\\file")

    def test_tunnel_argv_refuses(self):
        for label, block in hostile_blocks():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                vm._tunnel_argv(block, 8000)

    def test_no_element_built_from_a_block_begins_with_a_dash(self):
        # The engine's own flags aside, for every block that is admitted.
        fixed = {"-i", "-o", "-p", "-P", "-s", "-N", "-L", "--"}
        for user in GOOD_USERS:
            for host in GOOD_HOSTS:
                block = dict(SAVED, ssh_user=user, ssh_host=host)
                for argv in (vm._ssh_argv(block, "x"),
                             vm._tunnel_argv(block, 8000),
                             vm._scp_argv(block, "/a", vm._guest_spec(block, "b"))):
                    dashed = [a for a in argv if a.startswith("-")]
                    self.assertTrue(set(dashed) <= fixed, argv)

    def test_the_key_and_known_hosts_paths_are_checked_where_they_are_used(self):
        for field, bad in (("ssh_key_path", OPTION), ("ssh_key_path", "/k\n"),
                           ("ssh_key_path", "/k\0"), ("ssh_key_path", 5),
                           ("known_hosts_path", "/kh\nPort 2222"),
                           ("known_hosts_path", "/kh\0"),
                           ("known_hosts_path", "-x"),
                           ("known_hosts_path", ["/kh"])):
            block = dict(SAVED, **{field: bad})
            for build in (lambda b: vm._ssh_argv(b, "x"),
                          lambda b: vm._scp_argv(b, "/a", "u@h:b"),
                          lambda b: vm._tunnel_argv(b, 8000)):
                with self.subTest(field=field, bad=bad), \
                        self.assertRaises(vm.ArgvRefused):
                    build(block)

    def test_a_nul_in_a_command_or_a_path_is_refused(self):
        with self.assertRaises(vm.ArgvRefused):
            vm._ssh_argv(SAVED, "echo\0ok")
        with self.assertRaises(vm.ArgvRefused):
            vm._scp_argv(SAVED, "/a\0", "tester@h:b")
        with self.assertRaises(vm.ArgvRefused):
            vm._scp_argv(SAVED, "/a", "tester@h:b\0")

    def test_virsh_refuses_a_uri_that_is_not_local(self):
        for uri in ("qemu+ext:///system?command=/x", "qemu+ssh://h/system", "-c"):
            with self.subTest(uri=uri), self.assertRaises(vm.ArgvRefused):
                vm._virsh(dict(SAVED, libvirt_uri=uri), "dominfo", "win-test")

    def test_virsh_refuses_a_name_it_would_read_as_an_option(self):
        for bad in ("--help", "-x", "--file", "", "a\nb", "a\0", 5):
            with self.subTest(bad=bad), self.assertRaises(vm.ArgvRefused):
                vm._virsh(SAVED, "dominfo", bad)
        # The engine's own flags are still its to pass.
        for flag in vm.VIRSH_FLAGS:
            self.assertEqual(vm._virsh({}, "x", flag), ["virsh", "x", flag])

    def test_the_domain_is_checked_where_it_is_handed_to_virsh(self):
        for bad in ("--help", "win/../../x", "win test", "", None):
            with self.subTest(bad=bad), self.assertRaises(vm.ArgvRefused):
                vm._domain(dict(SAVED, domain=bad))
        self.assertEqual(vm._domain(SAVED), "win-test")

    def test_the_mcp_port_is_a_port_number(self):
        self.assertEqual(vm._mcp_port({}), 8000)
        self.assertEqual(vm._mcp_port({"mcp_port": 9000}), 9000)
        self.assertEqual(vm._mcp_port({"mcp_port": "9000"}), 9000)
        for bad in (0, -1, 65536, True, "x", "-9", "9000 ", "9000\n", 1.5,
                    None, "", "0x50", "９０００"):
            self.assertIsNone(vm._mcp_port({"mcp_port": bad}), repr(bad))


# -- the vm verbs: a refused value is an ordinary failure ---------------------

class VmVerbTests(NothingRuns):
    def _saved(self, block):
        return mock.patch.object(vm, "read", return_value=block)

    def test_exec(self):
        for label, block in hostile_blocks():
            with self.subTest(label), self._saved(block):
                result = vm.do_exec("echo ok")
            self.assertEqual(
                {k: result[k] for k in ("ok", "error", "exit", "stdout")},
                {"ok": False, "error": "exec_validation_failed", "exit": -1,
                 "stdout": ""},
            )
            self.assertTrue(result["stderr"])
            self.assertNotIn("ran", result)

    def test_capture_reports_the_refused_exec_and_still_takes_the_screenshot(self):
        # The ssh half is refused; the domain is valid, so virsh is still
        # asked for the screenshot, with an argv built from checked values.
        block = dict(SAVED, ssh_user=OPTION)
        with self._saved(block), mock.patch.object(
                vm, "_run", return_value=(False, "no screenshot")) as run:
            result = vm.do_capture("echo ok")
        self.assertEqual(result["exec"]["error"], "exec_validation_failed")
        self.assertIs(result["ok"], False)
        (argv,), _ = run.call_args
        self.assertEqual(argv[:5], ["virsh", "--connect", "qemu:///system",
                                    "screenshot", "win-test"])

    def test_exec_refuses_a_nul_in_the_command(self):
        with self._saved(SAVED):
            result = vm.do_exec("echo\0ok")
        self.assertEqual(result["error"], "exec_validation_failed")
        self.assertIn("NUL", result["stderr"])

    def test_status_start_push_pull_and_the_tunnel(self):
        repo = Path(tempfile.mkdtemp(prefix="sc_argv_repo_")).resolve()
        (repo / "artifact.bin").write_bytes(b"x")
        verbs = {
            "status": vm.do_status,
            "start": vm.do_start,
            "push": lambda: vm.do_push(str(repo / "artifact.bin")),
            "pull": lambda: vm.do_pull("C:\\out.bin", str(repo / "out.bin")),
            "mcp up": vm.do_mcp_up,
        }
        with mock.patch.object(vm, "repo_root", return_value=repo):
            for label, block in hostile_blocks():
                for verb, call in verbs.items():
                    with self.subTest(label, verb=verb), self._saved(block):
                        result = call()
                    self.assertIs(result["ok"], False)
                    message = result.get("output") or result.get("stderr")
                    self.assertRegex(message, "ssh_user|ssh_host|missing required")

    def test_the_candidate_block_on_validate(self):
        with mock.patch.object(vm.winbox, "load",
                               return_value={"checks": ["dotnet --version"]}):
            for label, block in hostile_blocks():
                for check in ("ssh", "toolchain"):
                    with self.subTest(label, check=check):
                        result = vm.validate(check, block)
                    self.assertEqual(result["ok"], False)
                    self.assertEqual(result["check"], check)
                    self.assertRegex(result["output"],
                                     "ssh_user|ssh_host|missing required")

    def test_a_candidate_that_is_not_an_object_is_a_failed_check(self):
        for candidate in (["x"], "x", 5, None):
            result = vm.validate("ssh", candidate)
            self.assertEqual(result["ok"], False)
            self.assertIn("missing required", result["output"])

    def test_a_uri_or_domain_of_the_wrong_shape_fails_every_virsh_verb(self):
        blocks = {
            "uri": dict(SAVED, libvirt_uri="qemu+ext:///system?command=/x"),
            "domain": dict(SAVED, domain="--help"),
            "domain path": dict(SAVED, domain="../../x"),
        }
        verbs = {
            "status": vm.do_status,
            "start": vm.do_start,
            "stop": vm.do_stop,
            "snapshot list": vm.do_snapshot_list,
            "snapshot create": lambda: vm.do_snapshot_create("checkpoint"),
            "snapshot delete": lambda: vm.do_snapshot_delete("checkpoint"),
            "reset": vm.do_reset,
            "bake": vm.do_bake,
            "capture": vm.do_capture,
            "validate domain": lambda: vm.validate("domain", block),
            "validate snapshot": lambda: vm.validate("snapshot", block),
        }
        for label, block in blocks.items():
            for verb, call in verbs.items():
                with self.subTest(label, verb=verb), self._saved(block):
                    result = call()
                self.assertIs(result["ok"], False)
                message = result.get("output") or result.get("screenshot_error")
                self.assertRegex(message, "libvirt_uri|domain is not a valid")

    def test_the_configured_snapshot_is_held_to_the_snapshot_name_shape(self):
        block = dict(SAVED, snapshot="--disk-only")
        with self._saved(block):
            baked = vm.do_bake()
            checked = vm.validate("snapshot", block)
        self.assertEqual(baked["error"], "snapshot_name_invalid")
        self.assertFalse(checked["ok"])
        self.assertIn("snapshot name must match", checked["output"])

    def test_a_bad_mcp_port_fails_the_tunnel(self):
        for port in ("x", -1, 0, 70000, True, "80 -oPort=1"):
            with self.subTest(port=port), self._saved(dict(SAVED, mcp_port=port)):
                result = vm.do_mcp_up()
            self.assertEqual(result, {"ok": False,
                                      "output": "mcp_port must be 1..65535"})

    def test_a_nul_in_a_transfer_path(self):
        repo = Path(tempfile.mkdtemp(prefix="sc_argv_repo_")).resolve()
        (repo / "artifact.bin").write_bytes(b"x")
        with mock.patch.object(vm, "repo_root", return_value=repo), \
                self._saved(SAVED):
            results = (
                vm.do_push(str(repo / "artifact.bin"), "C:\\a\0b"),
                vm.do_push(str(repo / "artifact\0.bin")),
                vm.do_pull("C:\\a\0b", str(repo / "out.bin")),
                vm.do_pull("C:\\a", str(repo / "out\0.bin")),
            )
        for result in results:
            self.assertIs(result["ok"], False)
            self.assertIn("NUL", result["output"])

    def test_readiness_helpers_report_instead_of_raising(self):
        block = dict(SAVED, ssh_user=OPTION)
        self.assertEqual(vm._ssh_ready(block)[0], False)
        self.assertEqual(vm._domain_state(dict(SAVED, domain="--help"))[0], False)

    def test_a_snapshot_name_virsh_would_read_as_an_option_is_listed_not_queried(self):
        calls = []

        def fake_run(argv, timeout=30):
            calls.append(argv)
            if "snapshot-list" in argv:
                return True, "clean\n--weird\n"
            if "snapshot-current" in argv:
                return True, "clean"
            return True, "Creation Time:  today"

        with self._saved(SAVED), mock.patch.object(vm, "_run", side_effect=fake_run):
            result = vm.do_snapshot_list()
        self.assertTrue(result["ok"])
        self.assertEqual([s["name"] for s in result["snapshots"]],
                         ["clean", "--weird"])
        self.assertIsNone(result["snapshots"][1]["creation_time"])
        self.assertFalse(any("--weird" in argv for argv in calls))

    def test_init_refuses_the_shape_before_it_saves(self):
        good = {"--domain": "win-test", "--snapshot": "clean",
                "--ssh-host": "192.168.122.100", "--ssh-user": "tester",
                "--ssh-key-path": "/host/key"}
        for field, bad in (("--ssh-user", OPTION), ("--ssh-host", OPTION),
                           ("--domain", "--help"),
                           ("--libvirt-uri", "qemu+ext:///system?command=/x")):
            # `--flag=value`, so argparse hands the value through as written.
            argv = ["init", "--no-verify", "--json"] + [
                f"{flag}={value}" for flag, value in {**good, field: bad}.items()]
            out = io.StringIO()
            with self.subTest(field=field), \
                    mock.patch.object(vm, "read", return_value=None), \
                    mock.patch.object(vm, "write") as write, \
                    mock.patch.object(vm, "write_block_and_confirm") as confirm, \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = vm.client_main(argv)
            self.assertNotEqual(code, 0)
            value = json.loads(out.getvalue())
            self.assertEqual(value["error"]["code"], "init_config_invalid")
            write.assert_not_called()
            confirm.assert_not_called()


# -- the vm broker ------------------------------------------------------------

class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=10)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(self._path)


class BrokerNever500Tests(NothingRuns):
    """Over the real socket transport: a refused value is a 200 result."""

    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory(prefix="sc_argv_")
        self.addCleanup(self.dir.cleanup)
        self.sock = Path(self.dir.name) / "b.sock"
        self.server = vm_broker.UnixHTTPServer(str(self.sock), vm_broker.Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        quiet = mock.patch.object(vm_broker.sys, "stderr", new_callable=io.StringIO)
        quiet.start()
        self.addCleanup(quiet.stop)

    def call(self, method: str, path: str, body: dict | None = None):
        connection = _UnixConnection(str(self.sock))
        try:
            payload = json.dumps(body).encode() if body is not None else None
            connection.request(method, path, body=payload,
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_a_hostile_candidate_block_on_validate(self):
        for label, block in hostile_blocks():
            with self.subTest(label):
                status, body = self.call("POST", "/validate/ssh", {"vm": block})
            self.assertEqual(status, 200)
            self.assertEqual(body["ok"], False)
            self.assertEqual(body["check"], "ssh")
        status, body = self.call("POST", "/validate/domain", {"vm": dict(
            SAVED, libvirt_uri="qemu+ext:///system?command=/x")})
        self.assertEqual((status, body["ok"]), (200, False))
        self.assertIn("libvirt_uri", body["output"])

    def test_a_hostile_saved_block_on_every_route(self):
        routes = (
            ("GET", "/status", None),
            ("POST", "/exec", {"command": "echo ok"}),
            ("POST", "/start", None),
            ("POST", "/push", {"src": "artifact.bin"}),
            ("POST", "/pull", {"src": "C:\\a", "dest": "out.bin"}),
            ("POST", "/mcp/up", None),
        )
        repo = Path(self.dir.name) / "repo"
        repo.mkdir()
        (repo / "artifact.bin").write_bytes(b"x")
        with mock.patch.object(vm, "repo_root", return_value=repo.resolve()):
            for label, block in hostile_blocks():
                with mock.patch.object(vm, "read", return_value=block):
                    for method, path, body in routes:
                        with self.subTest(label, path=path):
                            status, answer = self.call(method, path, body)
                        self.assertEqual(status, 200)
                        self.assertIs(answer["ok"], False)

    def test_a_builder_reached_without_its_check_is_still_a_200(self):
        # No verb does this today. If one ever does, the broker answers with
        # the refusal instead of "broker request failed".
        def unchecked():
            return {"ok": True, "argv": vm._ssh_argv(dict(SAVED, ssh_user=OPTION), "x")}

        with mock.patch.object(vm, "do_status", side_effect=unchecked):
            status, body = self.call("GET", "/status")
        self.assertEqual(status, 200)
        self.assertEqual(body["ok"], False)
        self.assertEqual(body["error"], "argv_refused")
        self.assertIn("ssh_user", body["output"])

    def test_a_hostile_remote_entry_on_every_remote_route(self):
        key = Path(self.dir.name) / "key"
        key.write_text("not-a-key")
        key.chmod(0o600)
        good = {"host": "remote.example", "user": "tester", "port": 22,
                "key_path": str(key),
                "known_hosts_path": str(Path(self.dir.name) / "kh")}
        repo = Path(self.dir.name) / "repo2"
        repo.mkdir()
        (repo / "artifact.bin").write_bytes(b"x")
        routes = (
            ("GET", "/remote/devbox/status", None),
            ("POST", "/remote/devbox/exec", {"command": "echo ok"}),
            ("POST", "/remote/devbox/push", {"src": "artifact.bin", "dest": "/tmp/a"}),
            ("POST", "/remote/devbox/pull", {"src": "/tmp/a", "dest": "out.bin"}),
        )
        entries = [dict(good, user=user) for user in BAD_USERS.values()]
        entries += [dict(good, host=host) for host in BAD_HOSTS.values()]
        with mock.patch.object(vm, "repo_root", return_value=repo.resolve()):
            for entry in entries:
                with mock.patch.object(remote, "read_all",
                                       return_value={"devbox": entry}):
                    for method, path, body in routes:
                        with self.subTest(entry=entry, path=path):
                            status, answer = self.call(method, path, body)
                        self.assertEqual(status, 200)
                        self.assertEqual(answer["ok"], False)
                        self.assertEqual(answer["error"], "remote_config_invalid")


# -- the remote seat ----------------------------------------------------------

class RemoteTests(NothingRuns):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / "artifact.bin").write_bytes(b"x")
        self.key = root / "key"
        self.key.write_text("not-a-key")
        self.key.chmod(0o600)
        self.entry = {
            "host": "remote.example", "user": "tester", "port": 2222,
            "key_path": str(self.key), "known_hosts_path": str(root / "kh"),
        }
        patcher = mock.patch.object(vm, "repo_root", return_value=self.repo)
        patcher.start()
        self.addCleanup(patcher.stop)

    def hostile_entries(self):
        for label, user in BAD_USERS.items():
            yield f"user: {label}", dict(self.entry, user=user)
        for label, host in BAD_HOSTS.items():
            yield f"host: {label}", dict(self.entry, host=host)

    def test_a_legitimate_entry_builds_the_argv_it_always_did(self):
        options = ["-i", str(self.key), "-o", "BatchMode=yes",
                   "-o", "ConnectTimeout=10",
                   "-o", "StrictHostKeyChecking=accept-new",
                   "-o", f"UserKnownHostsFile={self.entry['known_hosts_path']}"]
        self.assertEqual(
            remote._ssh_argv(self.entry, "uname -a"),
            ["ssh", *options, "-p", "2222", "tester@remote.example", "--",
             "uname -a"],
        )
        self.assertEqual(remote._remote_spec(self.entry, "/tmp/a b"),
                         "tester@remote.example:/tmp/a b")
        self.assertEqual(
            remote._scp_argv(self.entry, "/repo/a", "tester@remote.example:/tmp/a"),
            ["scp", *options, "-P", "2222", "--", "/repo/a",
             "tester@remote.example:/tmp/a"],
        )

    def test_ssh_argv_refuses(self):
        for label, entry in self.hostile_entries():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                remote._ssh_argv(entry, "echo ok")

    def test_the_scp_spec_refuses(self):
        for label, entry in self.hostile_entries():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                remote._remote_spec(entry, "/tmp/a")

    def test_the_builders_refuse_a_bad_path_port_or_nul(self):
        for change in ({"key_path": OPTION}, {"key_path": "/k\n"},
                       {"known_hosts_path": "/kh\nPort 2222"},
                       {"known_hosts_path": "/kh\0"}, {"port": "22"},
                       {"port": -1}, {"port": True}, {"port": "-oPort=1"}):
            entry = dict(self.entry, **change)
            with self.subTest(change=change):
                with self.assertRaises(vm.ArgvRefused):
                    remote._ssh_argv(entry, "x")
                with self.assertRaises(vm.ArgvRefused):
                    remote._scp_argv(entry, "/a", "tester@h:/b")
        with self.assertRaises(vm.ArgvRefused):
            remote._ssh_argv(self.entry, "echo\0")
        with self.assertRaises(vm.ArgvRefused):
            remote._scp_argv(self.entry, "/a\0", "tester@h:/b")

    def test_every_verb_reports_remote_config_invalid(self):
        verbs = {
            "status": lambda: remote.do_status("devbox"),
            "exec": lambda: remote.do_exec("devbox", "echo ok"),
            "push": lambda: remote.do_push(
                "devbox", str(self.repo / "artifact.bin"), "/tmp/a"),
            "pull": lambda: remote.do_pull(
                "devbox", "/tmp/a", str(self.repo / "out.bin")),
        }
        for label, entry in self.hostile_entries():
            with mock.patch.object(remote, "read_all",
                                   return_value={"devbox": entry}):
                for verb, call in verbs.items():
                    with self.subTest(label, verb=verb):
                        result = call()
                    self.assertEqual(result["ok"], False)
                    self.assertEqual(result["error"], "remote_config_invalid")
                    self.assertRegex(result["output"],
                                     "remote user|remote host|missing required")

    def test_a_key_or_known_hosts_path_with_a_newline_is_refused(self):
        for change in ({"key_path": str(self.key) + "\n"},
                       {"known_hosts_path": "/kh\nPort 2222"},
                       {"known_hosts_path": "/kh\0"}):
            entry = dict(self.entry, **change)
            with self.subTest(change=change), mock.patch.object(
                    remote, "read_all", return_value={"devbox": entry}):
                result = remote.do_exec("devbox", "echo ok")
            self.assertEqual(result["error"], "remote_config_invalid")

    def test_a_nul_in_a_command_or_a_path(self):
        with mock.patch.object(remote, "read_all",
                               return_value={"devbox": self.entry}):
            results = (
                remote.do_exec("devbox", "echo\0ok"),
                remote.do_push("devbox", str(self.repo / "artifact.bin"), "/t\0"),
                remote.do_push("devbox", str(self.repo / "artifact\0"), "/t"),
                remote.do_pull("devbox", "/t\0", str(self.repo / "out.bin")),
                remote.do_pull("devbox", "/t", str(self.repo / "out\0")),
            )
        for result in results:
            self.assertEqual(result["ok"], False)
            self.assertIn("NUL", result["output"])

    def test_add_refuses_the_shape_before_it_saves(self):
        for label, entry in self.hostile_entries():
            with self.subTest(label), \
                    mock.patch.object(remote, "read_all", return_value={}), \
                    mock.patch.object(remote, "_broker_health", return_value={}), \
                    mock.patch.object(remote, "write_all") as write:
                value = remote.add_remote("devbox", entry)
            self.assertEqual(value["ok"], False)
            self.assertEqual(value["error"]["code"], "remote_config_invalid")
            write.assert_not_called()


# -- adopt --------------------------------------------------------------------

class AdoptBuilderTests(NothingRuns):
    def adoption(self, **changes) -> vm_adopt.Adoption:
        state = Path(tempfile.mkdtemp(prefix="sc_argv_adopt_"))
        with mock.patch.object(vm_adopt, "_state_dir", return_value=state):
            adoption = vm_adopt.Adoption(
                domain="win-test", ssh_user="sctest", snapshot="baseline",
                libvirt_uri="qemu:///system", ssh_host=None, password_file=None,
                bootstrap_url=None, provision=False, wait=1,
                saved=changes.pop("saved", None),
            )
        adoption.ssh_host = "192.168.122.50"
        for name, value in changes.items():
            setattr(adoption, name, value)
        return adoption

    def test_the_password_ssh_ends_option_parsing_before_its_command(self):
        argv = self.adoption()._password_ssh_argv("-V")
        self.assertEqual(argv[-3:], ["sctest@192.168.122.50", "--", "-V"])
        self.assertEqual(argv[0], "ssh")

    def test_the_password_ssh_refuses_a_destination_of_the_wrong_shape(self):
        for label, user in BAD_USERS.items():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                self.adoption(ssh_user=user)._password_ssh_argv("x")
        for label, host in BAD_HOSTS.items():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                self.adoption(ssh_host=host)._password_ssh_argv("x")

    def test_keyscan_takes_nothing_but_a_host_name(self):
        self.assertEqual(
            self.adoption()._keyscan_argv(),
            ["ssh-keyscan", "-p", "22", "-t", "ed25519,ecdsa,rsa",
             "192.168.122.50"],
        )
        for label, host in BAD_HOSTS.items():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                self.adoption(ssh_host=host)._keyscan_argv()

    def test_the_saved_ports_are_read_as_port_numbers(self):
        adoption = self.adoption(saved={"ssh_port": "-oPort=1", "mcp_port": "x"})
        self.assertEqual((adoption.ssh_port, adoption.mcp_port), (22, 8000))
        adoption = self.adoption(saved={"ssh_port": 2222, "mcp_port": 9000})
        self.assertEqual((adoption.ssh_port, adoption.mcp_port), (2222, 9000))

    def test_run_adopt_refuses_before_any_phase(self):
        cases = {
            "user from the flag": ({"ssh_user": OPTION}, None),
            "user from the saved block": ({}, {"ssh_user": OPTION}),
            "host from the flag": ({"ssh_user": "sctest", "ssh_host": OPTION}, None),
            "domain": ({"ssh_user": "sctest", "domain": "--help"}, None),
            "uri": ({"ssh_user": "sctest",
                     "libvirt_uri": "qemu+ext:///system?command=/x"}, None),
        }
        for label, (options, saved) in cases.items():
            arguments = {"domain": "win-test", "password_file": "/nonexistent"}
            arguments.update(options)
            with self.subTest(label), \
                    mock.patch.dict(vm_adopt.os.environ, clear=False) as env, \
                    mock.patch.object(vm, "read", return_value=saved):
                env.pop("SC_SANDBOX", None)
                value = vm_adopt.run_adopt(**arguments)
            self.assertEqual(value["ok"], False)
            self.assertEqual(value["error"]["code"], "adopt_config_invalid")
            self.assertEqual(value["phases"], [])

    def test_a_saved_host_of_the_wrong_shape_is_never_probed(self):
        adoption = self.adoption(saved={"ssh_host": OPTION})
        adoption.ssh_host = None
        probed = []
        with mock.patch.object(vm_adopt, "_tcp_open",
                               side_effect=lambda h, p: probed.append(h) or True), \
                mock.patch.object(vm, "_start_domain",
                                  return_value=(False, "unknown", False, "stop")):
            with self.assertRaises(vm_adopt.AdoptFailure):
                adoption.phase_locate()
        self.assertEqual(probed, [])
        self.assertIsNone(adoption.ssh_host)

    def test_a_refusal_inside_a_phase_is_the_ordinary_failure_envelope(self):
        adoption = self.adoption()
        with mock.patch.object(vm_adopt, "_state_dir",
                               return_value=Path(tempfile.mkdtemp())), \
                mock.patch.object(adoption, "phase_locate",
                                  side_effect=vm.ArgvRefused("ssh_key_path is bad")):
            value = adoption.run()
        self.assertEqual(value["ok"], False)
        self.assertEqual(value["error"]["code"], "adopt_config_invalid")
        self.assertIn("ssh_key_path", value["error"]["message"])


# -- the source: ssh and scp argvs are written in the builders only -----------

# (file under .super-coder/, enclosing function) for every place an argv that
# starts `ssh`, `scp` or `sftp`, or a `tailscale ssh`, is written out. Adding
# a call site means adding it here, which is the moment to ask where its
# destination comes from and to route it through `vm.ssh_destination`.
KNOWN_BUILDERS = {
    ("scripts/vm.py", "_ssh_argv"),
    ("scripts/vm.py", "_scp_argv"),
    ("scripts/vm.py", "_tunnel_argv"),
    ("scripts/remote.py", "_ssh_argv"),
    ("scripts/remote.py", "_scp_argv"),
    ("scripts/vm_adopt.py", "_password_ssh_argv"),
    ("scripts/ts.py", "_ssh_argv"),
    # `ssh -T git@github.com` with pinned options: a fixed destination.
    ("scripts/github_auth.py", "_probe_ssh_transport"),
}
PROGRAMS = {"ssh", "scp", "sftp"}
# Tuples of words that are check names or transports, not commands.
NOT_COMMANDS = {"domain", "ssh", "snapshot", "toolchain", "daemon", "auth",
                "peer", "https"}


def _text(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(
        node.value, str) else None


def _is_ssh_argv(node: ast.AST) -> bool:
    """A list or tuple written as the argv of ssh/scp/sftp or `tailscale ssh`."""
    if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
        return False
    words = [_text(element) for element in node.elts]
    if all(word in NOT_COMMANDS for word in words):
        return False  # ("peer", "ssh"), ("ssh", "toolchain"): names of checks
    if words[0] in PROGRAMS:
        return True
    # [<the tailscale binary>, "ssh", target, ...]
    return len(words) > 2 and words[1] == "ssh" and (
        words[0] is None or words[0] == "tailscale")


def _is_ssh_command_string(node: ast.AST) -> bool:
    """A process started from one string that begins `ssh ` or `scp `."""
    if not isinstance(node, ast.Call) or not node.args:
        return False
    callee = ast.unparse(node.func)
    if not callee.startswith(("subprocess.", "os.system", "os.popen")):
        return False
    first = node.args[0]
    if isinstance(first, ast.JoinedStr) and first.values:
        first = first.values[0]
    text = _text(first)
    return bool(text) and text.split(" ", 1)[0] in PROGRAMS


def ssh_argv_sites(source: str) -> list[tuple[str, int]]:
    """(enclosing function, line) of every ssh/scp argv written in `source`."""
    sites: list[tuple[str, int]] = []

    def walk(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if _is_ssh_argv(node) or _is_ssh_command_string(node):
            sites.append((function, node.lineno))
        for child in ast.iter_child_nodes(node):
            walk(child, function)

    walk(ast.parse(source), "<module>")
    return sites


class SourceTests(unittest.TestCase):
    def test_the_detector_sees_an_argv_however_it_is_written(self):
        cases = {
            'def f(h):\n    return ["ssh", h, "true"]\n': 1,
            'def f(h):\n    return ("scp", "--", a, b)\n': 1,
            'def f(h):\n    run(["ssh", *opts, f"{u}@{h}"])\n': 1,
            'def f(h):\n    return [binary, "ssh", h, cmd]\n': 1,
            'def f(h):\n    return ["tailscale", "ssh", h, cmd]\n': 1,
            'def f(h):\n    subprocess.run(f"ssh {h} true", shell=True)\n': 1,
            'def f(h):\n    os.system("scp a b")\n': 1,
            'def f(h):\n    return shlex.join(("ssh", *args))\n': 1,
            # Not commands.
            'CHECKS = ("domain", "ssh", "snapshot", "toolchain")\n': 0,
            'def f(c):\n    return c in ("ssh", "toolchain")\n': 0,
            'def f(c):\n    return c in ("peer", "ssh")\n': 0,
            'def f():\n    return shutil.which("ssh") or "ssh"\n': 0,
            'def f():\n    return {"ssh": 1}\n': 0,
        }
        for source, expected in cases.items():
            self.assertEqual(len(ssh_argv_sites(source)), expected, source)

    def test_no_ssh_or_scp_argv_is_written_outside_the_known_builders(self):
        found = set()
        for path in sorted(ENGINE.rglob("*.py")):
            relative = path.relative_to(ENGINE).as_posix()
            if "/node_modules/" in f"/{relative}":
                continue
            for function, line in ssh_argv_sites(path.read_text(encoding="utf-8")):
                found.add((relative, function, line))
        unknown = sorted(
            f"{relative}:{line} in {function}()"
            for relative, function, line in found
            if (relative, function) not in KNOWN_BUILDERS
        )
        self.assertEqual(
            unknown, [],
            "an ssh/scp argv is written outside the known builders. Build "
            "it with vm._ssh_argv / vm._scp_argv / remote._ssh_argv (or take "
            "the destination from vm.ssh_destination), then add the builder "
            "to KNOWN_BUILDERS in this test.",
        )
        # And every builder named above still exists, so the list cannot rot.
        self.assertEqual(
            {(relative, function) for relative, function, _ in found},
            KNOWN_BUILDERS,
        )

    def test_every_destination_comes_from_the_one_checked_place(self):
        # `user@host` is assembled in exactly one function. A second
        # f-string that joins a user and a host with `@` would be a
        # destination nobody checked.
        for name in ("vm.py", "remote.py", "vm_adopt.py"):
            tree = ast.parse((ENGINE / "scripts" / name).read_text(encoding="utf-8"))
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if function.name in ("ssh_destination", "_report", "_password",
                                     "phase_install_key", "phase_write_block"):
                    continue  # the builder itself, and text shown to a person
                for node in ast.walk(function):
                    if not isinstance(node, ast.JoinedStr):
                        continue
                    parts = node.values
                    joins = any(
                        _text(part) is not None and _text(part).startswith("@")
                        and index > 0
                        and isinstance(parts[index - 1], ast.FormattedValue)
                        and index + 1 < len(parts)
                        and isinstance(parts[index + 1], ast.FormattedValue)
                        for index, part in enumerate(parts)
                    )
                    self.assertFalse(
                        joins,
                        f"{name}:{node.lineno} in {function.name}() joins a "
                        "user and a host itself; use vm.ssh_destination",
                    )


if __name__ == "__main__":
    unittest.main()
