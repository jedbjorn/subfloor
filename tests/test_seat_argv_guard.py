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
import re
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
    "leading blank": " tester",
    "trailing blank": "tester ",
    "two blanks together": "Test  User",
    # A word that begins with a dash: OpenSSH itself rejects such a name
    # ("remote username contains invalid characters", seen with `ssh -G`).
    "dash-leading word": "a -b",
    "dash-leading last word": "Test User -x",
    "tab": "te\tster",
    "non-breaking space": "Test\u00a0User",
    "em space": "Test\u2003User",
    "zero-width space": "Test\u200bUser",
    "at sign": "tester@elsewhere",
    "newline": "tester\nPort 2222",
    "carriage return": "tester\rx",
    "nul": "tester\0",
    "escape": "tester\x1b[0m",
    "delete": "tester\x7f",
    "colon": "tester:x",
    "slash": "dom/tester",
    "backslash": "DOM\\tester",
    "double quote": 'te"ster',
    "single quote": "te'ster",
    "backtick": "te`ster",
    "dollar": "te$ter",
    "percent": "te%ster",
    "hash": "te#ster",
    "semicolon": "te;ster",
    "ampersand": "te&ster",
    "pipe": "te|ster",
    "equals": "te=ster",
    "comma": "te,ster",
    "parenthesis": "te(ster)",
    "combining mark alone": "te\u0301ster",
    "empty": "",
    "too long": "x" * 129,
    "not text": 501,
    "a list": ["tester"],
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
    "trailing dot": "guest.example.com.",
    "leading underscore": "_guest",
    "trailing underscore": "guest_",
    "non-ascii": "gäst",
    "empty": "",
    "not text": 22,
}
# Shapes that must keep working: a short name, an FQDN, an IPv4 address.
GOOD_HOSTS = ("guest", "win-test.lan", "build_box.example.com",
              "192.168.122.100", "127.0.0.1", "h")
GOOD_USERS = ("tester", "Administrator", "sc_test", "dev.user", "u-1", "_svc",
              # A Windows guest or any remote account: a space inside the
              # name, a letter outside ASCII, a plus sign.
              "Test User", "tést", "tester+x", "Ünï Çödé 9", "a b c",
              "a-b", "a b-c", "a- b",
              ".dot", "+plus", "x" * 128, "u")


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
    def test_the_user_rule_is_the_seats_own_and_the_host_rule_is_ts(self):
        self.assertIs(vm.ArgvRefused, ts.ArgvRefused)
        for user in GOOD_USERS:
            self.assertIsNone(vm.user_problem(user), user)
        for host in GOOD_HOSTS:
            self.assertIsNone(vm.host_problem(host), host)
            self.assertTrue(ts.valid_host(host), host)
        for label, user in BAD_USERS.items():
            self.assertIsNotNone(vm.user_problem(user), label)
        for label, host in BAD_HOSTS.items():
            self.assertIsNotNone(vm.host_problem(host), label)

    def test_the_tailnet_user_rule_is_unchanged(self):
        # `./sc ts` names stay ts.USER_NAME: the seats' wider rule is theirs
        # alone.
        for user in ("Test User", "tést", "tester+x"):
            self.assertIsNone(vm.user_problem(user), user)
            self.assertFalse(ts.valid_user(user), user)

    def test_a_refusal_names_the_field_and_says_what_is_allowed(self):
        user = vm.user_problem("te@ster", "remote user")
        self.assertTrue(user.startswith("remote user is not a valid account name"))
        for text in ("letters, digits", "_ . - +", "single spaces", "1 to 128",
                     "no '-' at the start of the name or of a word in it",
                     "'te@ster'"):
            self.assertIn(text, user)
        # A dash-leading word is refused with that same message.
        self.assertEqual(vm.user_problem("a -b", "remote user"),
                         user.replace("'te@ster'", "'a -b'"))
        for value in ("fe80::1", "guest.example.com."):
            host = vm.host_problem(value, "remote host")
            self.assertTrue(host.startswith("remote host is not a host name"))
            for text in ("IPv4", "letters, digits", "IPv6 address",
                         "trailing dot", "not supported", repr(value)):
                self.assertIn(text, host)

    def test_a_destination_is_one_user_and_one_host(self):
        self.assertEqual(vm.ssh_destination("tester", "guest"), "tester@guest")
        for label, block in hostile_blocks():
            with self.subTest(label), self.assertRaises(vm.ArgvRefused):
                vm.ssh_destination(block["ssh_user"], block["ssh_host"])

    def test_a_refusal_message_is_bounded(self):
        problem = vm.user_problem("-" + "x" * 5000)
        self.assertLess(len(problem), 300)
        self.assertLess(len(vm.host_problem("-" + "x" * 5000)), 300)

    def test_paths(self):
        for good in ("/host/key", "~/.ssh/id_ed25519", "/home/a b/key",
                     "/home/usér/key", "./-key", "relative/key"):
            self.assertIsNone(vm.path_problem("ssh_key_path", good), good)
        for bad in ("-oPort=2222", "-i", "", "   ", "/host/key\n", "/a\0b",
                    "/a\tb", "/a\rb", "/a\x1bb", None, 5, ["/host/key"]):
            self.assertIsNotNone(vm.path_problem("ssh_key_path", bad), repr(bad))

    def test_a_known_hosts_path_is_one_file_name_to_ssh(self):
        # It sits inside `-o UserKnownHostsFile=...`, which ssh reads as a
        # configuration line (each effect seen with `ssh -G`): a blank
        # splits it into two files, `#` after a blank cuts it, `%h` and
        # `${VAR}` are expanded, a backslash is an escape and a lone quote
        # makes ssh exit 255.
        for good in ("/host/state/win-test.known_hosts", "~/.ssh/known_hosts",
                     "/home/usér/kh", "/a/b-c_d.e+f,g=h:i@j"):
            self.assertIsNone(vm.known_hosts_problem("known_hosts_path", good), good)
        for bad in ("/a b", "/a\tb", "/a\u00a0b", "/a #b", "/a#b", "/a/%h",
                    "/a/%%", "/a/${HOME}", "/a/$HOME", '/a"b', "/a'b",
                    "/a\\b", "/a\nb", "/a\0", "-x", "", None, 5, ["/a"]):
            problem = vm.known_hosts_problem("known_hosts_path", bad)
            self.assertIsNotNone(problem, repr(bad))
            self.assertTrue(problem.startswith("known_hosts_path "), problem)
        said = vm.known_hosts_problem("known_hosts_path", "/a b")
        for text in ("whitespace", "#", "%", "$", '"', "'", "\\"):
            self.assertIn(text, said)
        # The key path is the value of `-i`, which ssh takes whole.
        for key in ("/home/a b/key", "/k/a#b", "/k/%h", '/k/a"b', "/k/$x"):
            self.assertIsNone(vm.path_problem("ssh_key_path", key), key)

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

    def test_a_saved_block_an_older_engine_accepted_names_its_repair(self):
        self.assertEqual(vm.saved_block_problems(SAVED), [])
        # Only fields the block holds are judged; a half-written block's
        # verbs already name what is missing.
        self.assertEqual(vm.saved_block_problems({"domain": "win-test"}), [])
        for uri, local in (
            ("qemu+unix:///system?socket=/run/libvirt/libvirt-sock", "qemu:///system"),
            ("qemu+unix:///session", "qemu:///session"),
            ("qemu+ssh://host/system", "qemu:///system"),
        ):
            with self.subTest(uri=uri):
                [(problem, repair)] = vm.saved_block_problems(
                    dict(SAVED, libvirt_uri=uri))
                self.assertIn("libvirt_uri must name a local hypervisor", problem)
                self.assertEqual(
                    repair, f"./sc vm init --libvirt-uri {local} --no-verify")
                # The repair command's value is one the verbs accept.
                self.assertIsNone(vm.libvirt_uri_problem(local))
        [(problem, repair)] = vm.saved_block_problems(dict(SAVED, ssh_user=OPTION))
        self.assertTrue(problem.startswith("ssh_user "), problem)
        self.assertEqual(repair, "./sc vm init --ssh-user VALUE --no-verify")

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
                           ("known_hosts_path", "/kh dir/pin"),
                           ("known_hosts_path", "/kh/%h"),
                           ("known_hosts_path", "/kh/${HOME}"),
                           ("known_hosts_path", '/kh/a"b'),
                           ("known_hosts_path", "/kh/a'b"),
                           ("known_hosts_path", "/kh/a\\b"),
                           ("known_hosts_path", "/kh/a #b"),
                           ("known_hosts_path", ["/kh"])):
            block = dict(SAVED, **{field: bad})
            for build in (lambda b: vm._ssh_argv(b, "x"),
                          lambda b: vm._scp_argv(b, "/a", "u@h:b"),
                          lambda b: vm._tunnel_argv(b, 8000)):
                with self.subTest(field=field, bad=bad), \
                        self.assertRaises(vm.ArgvRefused):
                    build(block)

    def test_a_key_path_with_a_space_still_builds(self):
        block = dict(SAVED, ssh_key_path="/home/a b/key")
        argv = vm._ssh_argv(block, "x")
        self.assertEqual(argv[argv.index("-i") + 1], "/home/a b/key")

    def test_a_user_with_a_space_is_one_argv_element(self):
        block = dict(SAVED, ssh_user="Test User")
        self.assertEqual(vm._ssh_argv(block, "x")[-3:],
                         ["Test User@192.168.122.100", "--", "x"])
        self.assertEqual(vm._tunnel_argv(block, 8000)[-1],
                         "Test User@192.168.122.100")
        self.assertEqual(vm._guest_spec(block, "C:\\a"),
                         "Test User@192.168.122.100:C:/a")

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
        self.assertEqual(vm._mcp_port({}), 8765)
        # The retired Windows-MCP default every adopted fork has saved reads
        # as the dos-win-mcp port; any other saved port is kept.
        self.assertEqual(vm._mcp_port({"mcp_port": 8000}), 8765)
        self.assertEqual(vm._mcp_port({"mcp_port": "8000"}), 8765)
        self.assertEqual(vm._mcp_port({"mcp_port": 8001}), 8001)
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

    def test_a_listed_snapshot_name_that_begins_with_a_dash_is_skipped(self):
        # A snapshot made outside the engine can be named anything. `--name`
        # and `--force` are engine flags by VALUE, so `_virsh` would let them
        # through; `--weird` it would refuse. None is handed back to virsh.
        calls = []

        def fake_run(argv, timeout=30):
            calls.append(argv)
            if "snapshot-list" in argv:
                return True, "clean\n--weird\n--name\n--force\n-x\n"
            if "snapshot-current" in argv:
                return True, "clean"
            return True, "Creation Time:  today"

        with self._saved(SAVED), mock.patch.object(vm, "_run", side_effect=fake_run):
            result = vm.do_snapshot_list()
        self.assertTrue(result["ok"])
        self.assertEqual([s["name"] for s in result["snapshots"]], ["clean"])
        self.assertEqual(result["skipped"], ["--weird", "--name", "--force", "-x"])
        for name in result["skipped"]:
            self.assertIn(name, result["output"])
        info = [argv for argv in calls if "snapshot-info" in argv]
        self.assertEqual([argv[-1] for argv in info], ["clean"])
        # The client keeps the skipped names and shows them.
        with mock.patch.object(vm, "broker_call", return_value=result):
            value = vm.run_operation("snapshot_list")
        self.assertEqual(value["result"]["skipped"], result["skipped"])
        self.assertIn("skipped (name begins with '-'): --weird, --name",
                      vm._human_result(value))

    def test_a_listing_without_such_names_is_unchanged(self):
        def fake_run(argv, timeout=30):
            if "snapshot-list" in argv:
                return True, "clean\n"
            if "snapshot-current" in argv:
                return True, "clean"
            return True, "Creation Time:  today"

        with self._saved(SAVED), mock.patch.object(vm, "_run", side_effect=fake_run):
            result = vm.do_snapshot_list()
        self.assertEqual(result, {"ok": True, "domain": "win-test", "snapshots": [
            {"name": "clean", "creation_time": "today", "current": True}]})

    def test_validate_reports_a_refusal_the_check_did_not(self):
        # Finding: `validate` is the only net on the bare-metal
        # /api/vm/validate/ path. With `_missing` out of the way the
        # builder's ArgvRefused is what reaches it, and it must come back as
        # a failed check, not as an exception.
        cases = {
            "ssh": dict(SAVED, ssh_user=OPTION),
            "toolchain": dict(SAVED, ssh_host=OPTION),
            "domain": dict(SAVED, libvirt_uri="qemu+ext:///system?command=/x"),
            "snapshot": dict(SAVED, domain="--help"),
        }
        with mock.patch.object(vm, "_missing", return_value=None), \
                mock.patch.object(vm.winbox, "load",
                                  return_value={"checks": ["dotnet --version"]}):
            for check, block in cases.items():
                with self.subTest(check=check):
                    result = vm.validate(check, block)
                    self.assertEqual(set(result), {"ok", "output", "check"})
                    self.assertEqual((result["ok"], result["check"]), (False, check))
                    self.assertRegex(
                        result["output"],
                        "ssh_user is not|ssh_host is not|libvirt_uri must|"
                        "domain is not")

    def test_a_vm_block_that_is_not_an_object_is_an_ordinary_failure(self):
        repo = Path(tempfile.mkdtemp(prefix="sc_argv_repo_")).resolve()
        (repo / "artifact.bin").write_bytes(b"x")
        verbs = {
            "status": vm.do_status, "exec": lambda: vm.do_exec("echo ok"),
            "start": vm.do_start, "stop": vm.do_stop, "restart": vm.do_restart,
            "snapshot list": vm.do_snapshot_list,
            "snapshot create": lambda: vm.do_snapshot_create("checkpoint"),
            "snapshot delete": lambda: vm.do_snapshot_delete("checkpoint"),
            "reset": vm.do_reset, "bake": vm.do_bake, "capture": vm.do_capture,
            "push": lambda: vm.do_push(str(repo / "artifact.bin")),
            "pull": lambda: vm.do_pull("C:\\a", str(repo / "out.bin")),
            "mcp up": vm.do_mcp_up,
        }
        with mock.patch.object(vm, "repo_root", return_value=repo):
            for block in ("win-test", ["win-test"], 5, True):
                with mock.patch.object(vm.ports, "resolve",
                                       return_value={"vm": block}):
                    self.assertEqual(vm.read(), {})
                    for verb, call in verbs.items():
                        with self.subTest(block=block, verb=verb):
                            self.assertIs(call()["ok"], False)
        # An absent block and a real one read as before.
        with mock.patch.object(vm.ports, "resolve", return_value={}):
            self.assertIsNone(vm.read())
        with mock.patch.object(vm.ports, "resolve", return_value={"vm": SAVED}):
            self.assertEqual(vm.read(), SAVED)

    def test_a_timeout_that_is_not_a_number_is_an_ordinary_failure(self):
        refused = {
            "ok": False, "error": "exec_validation_failed", "exit": -1, "stdout": "",
            "stderr": "exec: timeout must be a number of seconds from 1 to 86400"}
        for timeout in ("soon", "", None, [5], {"s": 5}, True, float("inf"),
                        float("nan"), "1e3x"):
            with self.subTest(timeout=timeout), self._saved(SAVED):
                result = vm.do_exec("echo ok", timeout)
            self.assertEqual(result, refused)
        # What `int()` took before is still taken, and reaches subprocess.
        done = mock.Mock(returncode=0, stdout="ok\n", stderr="")
        for timeout, seconds in ((120, 120), ("45", 45), (2.9, 2), (1, 1),
                                 (86400, 86400)):
            with self.subTest(timeout=timeout), self._saved(SAVED), \
                    mock.patch("subprocess.run", return_value=done) as run:
                self.assertTrue(vm.do_exec("echo ok", timeout)["ok"])
            self.assertEqual(run.call_args.kwargs["timeout"], seconds)

    def test_a_timeout_outside_one_second_to_one_day_is_refused(self):
        # Zero and negative values used to reach subprocess and time out at
        # once; a huge one would never time out. Both are refused before
        # anything is started.
        refused = "exec: timeout must be a number of seconds from 1 to 86400"
        for timeout in (0, -1, 2**31, 1e308, 86401, 0.5, "0", "-5", "99999999"):
            with self.subTest(timeout=timeout), self._saved(SAVED):
                result = vm.do_exec("echo ok", timeout)
            self.assertEqual(result["error"], "exec_validation_failed")
            self.assertEqual(result["stderr"], refused)
            self.assertNotIn("ran", result)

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

    def test_validate_answers_for_itself_when_the_check_did_not(self):
        # The reply is `validate`'s own failed check (it carries `check` and
        # no `error`), not the request guard's `argv_refused`.
        with mock.patch.object(vm, "_missing", return_value=None):
            status, body = self.call(
                "POST", "/validate/ssh", {"vm": dict(SAVED, ssh_user=OPTION)})
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"ok", "output", "check"})
        self.assertEqual((body["ok"], body["check"]), (False, "ssh"))
        self.assertIn("ssh_user is not", body["output"])

    def test_a_saved_block_that_is_not_an_object_is_a_200(self):
        routes = (
            ("GET", "/status", None), ("GET", "/snapshot/list", None),
            ("GET", "/vm", None),
            ("POST", "/exec", {"command": "echo ok"}),
            ("POST", "/start", None), ("POST", "/stop", None),
            ("POST", "/reset", None), ("POST", "/bake", None),
            ("POST", "/capture", None), ("POST", "/mcp/up", None),
            ("POST", "/snapshot/create", {"name": "checkpoint"}),
        )
        for block in ("win-test", ["win-test"], 5):
            with mock.patch.object(vm.ports, "resolve", return_value={"vm": block}):
                for method, path, body in routes:
                    with self.subTest(block=block, path=path):
                        status, answer = self.call(method, path, body)
                    self.assertEqual(status, 200)
                    if path == "/vm":
                        self.assertEqual(answer, {"vm": {}})
                    else:
                        self.assertIs(answer["ok"], False)

    def test_a_timeout_that_is_not_a_number_is_a_200(self):
        with mock.patch.object(vm, "read", return_value=SAVED):
            for timeout in ("soon", None, [5], {"s": 5}, True):
                with self.subTest(timeout=timeout):
                    status, answer = self.call(
                        "POST", "/exec", {"command": "echo ok", "timeout": timeout})
                self.assertEqual(status, 200)
                self.assertEqual(answer["error"], "exec_validation_failed")
                self.assertIn("timeout must be a number", answer["stderr"])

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

    def test_a_known_hosts_path_ssh_would_not_read_as_one_file_is_refused(self):
        for bad in ("/kh dir/pin", "/kh/a\tb", "/kh/a #b", "/kh/%h",
                    "/kh/${HOME}", '/kh/a"b', "/kh/a'b", "/kh/a\\b", 5, ["/kh"]):
            entry = dict(self.entry, known_hosts_path=bad)
            with self.subTest(bad=bad):
                with mock.patch.object(remote, "read_all",
                                       return_value={"devbox": entry}):
                    result = remote.do_exec("devbox", "echo ok")
                self.assertEqual(result["ok"], False)
                self.assertIn(result["error"], ("remote_config_invalid",
                                                "remote_known_hosts_invalid"))
                with self.assertRaises(vm.ArgvRefused):
                    remote._ssh_argv(entry, "x")
                with self.assertRaises(vm.ArgvRefused):
                    remote._scp_argv(entry, "/a", "tester@h:/b")
                with mock.patch.object(remote, "read_all", return_value={}), \
                        mock.patch.object(remote, "write_all") as write:
                    added = remote.add_remote("devbox", entry)
                self.assertEqual(added["ok"], False)
                write.assert_not_called()
        said = None
        with mock.patch.object(remote, "read_all", return_value={
                "devbox": dict(self.entry, known_hosts_path="/kh dir/pin")}):
            said = remote.do_exec("devbox", "echo ok")["output"]
        for text in ("remote known_hosts_path", "whitespace", "#", "%", "$"):
            self.assertIn(text, said)

    def test_a_key_path_with_a_space_is_still_one_argument(self):
        spaced = Path(self.temp.name).resolve() / "my keys"
        spaced.mkdir()
        key = spaced / "remote key"
        key.write_text("not-a-key")
        key.chmod(0o600)
        entry = dict(self.entry, key_path=str(key))
        with mock.patch.object(remote, "read_all", return_value={"devbox": entry}), \
                mock.patch.object(remote, "_run", return_value=(0, "ok\n", "")) as run:
            result = remote.do_exec("devbox", "echo ok")
        self.assertTrue(result["ok"], result)
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("-i") + 1], str(key))

    def test_a_user_with_a_space_is_one_argv_element(self):
        entry = dict(self.entry, user="Test User")
        self.assertEqual(remote._ssh_argv(entry, "x")[-3:],
                         ["Test User@remote.example", "--", "x"])
        self.assertEqual(remote._remote_spec(entry, "/tmp/a"),
                         "Test User@remote.example:/tmp/a")

    def test_the_managed_known_hosts_file_under_a_checkout_ssh_cannot_name(self):
        # No known_hosts_path: the broker keeps the file under the checkout.
        # A checkout path with a space in it is not one file to ssh, so the
        # verb says so (and creates nothing) instead of letting ssh pin the
        # host key in whatever the first word names.
        entry = {k: v for k, v in self.entry.items() if k != "known_hosts_path"}
        state = Path(self.temp.name).resolve() / "my checkout" / "remotes"
        with mock.patch.object(remote, "REMOTE_STATE_ROOT", state), \
                mock.patch.object(remote, "read_all", return_value={"devbox": entry}):
            result = remote.do_exec("devbox", "echo ok")
        self.assertEqual(result["ok"], False)
        self.assertEqual(result["error"], "remote_known_hosts_invalid")
        self.assertIn("known_hosts_path", result["output"])
        self.assertFalse(state.exists())
        # The link check's next step for THIS case cannot be "or omit it":
        # omitting the path is what led here.
        with mock.patch.object(remote, "REMOTE_STATE_ROOT", state), \
                mock.patch.object(remote, "read_all", return_value={"devbox": entry}), \
                mock.patch.dict(remote.os.environ, clear=False) as env:
            env.pop("SC_SANDBOX", None)
            managed = remote.verify_remote("devbox")["checks"][0]
        self.assertEqual(managed["ok"], False)
        self.assertNotIn("omit", managed["next"])
        for text in ("--known-hosts-path", "no whitespace", "# % $"):
            self.assertIn(text, managed["next"])
        # The same hint when a sandboxed caller asks the broker.
        with mock.patch.object(vm, "broker_call", return_value=result), \
                mock.patch.dict(remote.os.environ, {"SC_SANDBOX": "1"}):
            self.assertEqual(remote.verify_remote("devbox")["checks"][0]["next"],
                             managed["next"])
        # A configured path that is not absolute keeps the general hint.
        relative = dict(self.entry, known_hosts_path="relative/kh")
        with mock.patch.object(remote, "read_all", return_value={"devbox": relative}), \
                mock.patch.dict(remote.os.environ, clear=False) as env:
            env.pop("SC_SANDBOX", None)
            configured = remote.verify_remote("devbox")["checks"][0]
        self.assertEqual(configured["next"],
                         remote.LINK_NEXT["remote_known_hosts_invalid"])
        self.assertIn("omit", configured["next"])
        # An ordinary checkout path is managed as before.
        state = Path(self.temp.name).resolve() / "checkout" / "remotes"
        with mock.patch.object(remote, "REMOTE_STATE_ROOT", state), \
                mock.patch.object(remote, "read_all", return_value={"devbox": entry}), \
                mock.patch.object(remote, "_run", return_value=(0, "ok\n", "")) as run:
            result = remote.do_exec("devbox", "echo ok")
        self.assertTrue(result["ok"], result)
        self.assertIn(f"UserKnownHostsFile={state / 'devbox.known_hosts'}",
                      run.call_args.args[0])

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
        self.assertEqual((adoption.ssh_port, adoption.mcp_port), (22, 8765))
        adoption = self.adoption(saved={"ssh_port": 2222, "mcp_port": 9000})
        self.assertEqual((adoption.ssh_port, adoption.mcp_port), (2222, 9000))

    def test_a_saved_port_written_as_digits_is_still_that_port(self):
        # Adopt has always honoured a saved "2222". Only adopt: the broker
        # verbs read `ssh_port` as they did (a string there is 22).
        adoption = self.adoption(saved={"ssh_port": "2222", "mcp_port": "9000"})
        self.assertEqual((adoption.ssh_port, adoption.mcp_port), (2222, 9000))
        self.assertEqual(adoption._password_ssh_argv("x")[-5:-3], ["-p", "2222"])
        self.assertEqual(adoption._keyscan_argv()[1:3], ["-p", "2222"])
        self.assertEqual(adoption._ssh_cfg()["ssh_port"], 2222)
        for unusable in ("0", "70000", "22 ", "0x16", "-22", "", None, True, 2.5):
            with self.subTest(unusable=unusable):
                self.assertEqual(
                    self.adoption(saved={"ssh_port": unusable}).ssh_port, 22)
        self.assertEqual(vm._ssh_port({"ssh_port": "2222"}), 22)

    def test_a_network_name_that_begins_with_a_dash_is_not_used(self):
        # It comes from `virsh domiflist` and would go back to virsh as an
        # argument; `--live` is one of the engine's own flags by value.
        for network in ("--live", "-x"):
            adoption = self.adoption()
            adoption.ssh_host = None
            listing = (" Interface  Type     Source   Model   MAC\n"
                       "-----------------------------------------\n"
                       f" vnet0      network  {network}  virtio  52:54:00:aa:bb:cc\n")
            seen = []

            def fake_run(argv, timeout=30, listing=listing, seen=seen):
                seen.append(argv)
                return ("domiflist" in argv), (listing if "domiflist" in argv else "")

            with self.subTest(network=network), \
                    mock.patch.object(vm_adopt, "_tcp_open", return_value=False), \
                    mock.patch.object(vm, "_start_domain",
                                      return_value=(True, "running", False, "")), \
                    mock.patch.object(vm, "_run", side_effect=fake_run):
                with self.assertRaises(vm_adopt.AdoptFailure):
                    adoption.phase_locate()  # no lease, no ARP, no --ssh-host
                self.assertIsNone(adoption.network)
                self.assertEqual(adoption.mac, "52:54:00:aa:bb:cc")
                self.assertFalse(any(network in argv for argv in seen))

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

    def test_a_checkout_path_ssh_cannot_name_is_refused_before_any_phase(self):
        # The guest's pinned host key lives under the checkout and is named
        # to ssh inside `-o UserKnownHostsFile=...`. Refused at the start:
        # not after a key has been installed in the guest.
        for folder in ("my checkout", "check#out", "100%", "a$b", "it's"):
            state = Path(tempfile.mkdtemp(prefix="sc_argv_adopt_")) / folder / "vm"
            ran = []
            with self.subTest(folder=folder), \
                    mock.patch.object(vm_adopt, "_state_dir", return_value=state), \
                    mock.patch.object(vm, "read", return_value=None), \
                    mock.patch.object(vm_adopt.Adoption, "run",
                                      side_effect=lambda: ran.append(1)), \
                    mock.patch.dict(vm_adopt.os.environ, clear=False) as env:
                env.pop("SC_SANDBOX", None)
                value = vm_adopt.run_adopt(
                    domain="win-test", ssh_user="sctest",
                    password_file="/nonexistent")
                self.assertEqual(value["ok"], False)
                self.assertEqual(value["error"]["code"], "adopt_config_invalid")
                self.assertIn("adoption known-hosts path", value["error"]["message"])
                self.assertEqual(value["phases"], [])
                self.assertEqual(ran, [])
                self.assertFalse(state.exists())
        # An ordinary checkout path goes on to the phases.
        state = Path(tempfile.mkdtemp(prefix="sc_argv_adopt_")) / "checkout" / "vm"
        with mock.patch.object(vm_adopt, "_state_dir", return_value=state), \
                mock.patch.object(vm, "read", return_value=None), \
                mock.patch.object(vm_adopt.Adoption, "run",
                                  return_value={"ok": True}) as run, \
                mock.patch.dict(vm_adopt.os.environ, clear=False) as env:
            env.pop("SC_SANDBOX", None)
            self.assertEqual(vm_adopt.run_adopt(
                domain="win-test", ssh_user="sctest",
                password_file="/nonexistent"), {"ok": True})
        run.assert_called_once_with()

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


# -- the source: host command argvs are written in the builders only ----------

# (file under .super-coder/, enclosing function) for every place an argv of
# `ssh`, `scp`, `sftp`, `virsh` or `ssh-keyscan`, or a `tailscale ssh`, is
# written out. Adding a call site means adding it here, which is the moment to
# ask where its values come from and to route them through the checked
# builders (`vm.ssh_destination`, `vm._virsh`).
KNOWN_BUILDERS = {
    ("scripts/vm.py", "_ssh_argv"),
    ("scripts/vm.py", "_scp_argv"),
    ("scripts/vm.py", "_tunnel_argv"),
    ("scripts/vm.py", "_virsh"),
    ("scripts/remote.py", "_ssh_argv"),
    ("scripts/remote.py", "_scp_argv"),
    ("scripts/vm_adopt.py", "_password_ssh_argv"),
    ("scripts/vm_adopt.py", "_keyscan_argv"),
    ("scripts/ts.py", "_ssh_argv"),
    # `ssh -T git@github.com` with pinned options: a fixed destination.
    ("scripts/github_auth.py", "_probe_ssh_transport"),
    # The Mac's Lima provider. None takes a vm or remotes value. In all four
    # the destination is `lima-<instance>`: fixed text, then a name that
    # `Lima._derive` holds to `[a-zA-Z0-9][a-zA-Z0-9_.-]*`, read from the
    # host-private, owner-only enrollment record. The config path after
    # `-F` is derived from that record too, and every option is engine text.
    # `ssh -G` only: it reads the resolved configuration, connects nowhere.
    ("scripts/darwin_lima.py", "check_ssh_config"),
    # The shared options above; no destination of its own.
    ("scripts/darwin_broker_endpoint.py", "ssh_arguments"),
    # The remote argv after the destination is a fixed program, a fixed
    # verb, the uid and tokens checked against LEASE_ID / VM_NAME.
    ("scripts/darwin_broker_endpoint.py", "endpoint"),
    # The `-R` forwards; each spec is the value of its own `-R`.
    ("scripts/darwin_broker_forward.py", "_run_worker"),
}
PROGRAMS = {"ssh", "scp", "sftp", "virsh", "ssh-keyscan"}
# Words that run the command that follows them.
WRAPPERS = {"timeout", "env", "sudo", "nice"}


def _program_word(text: str | None) -> str | None:
    """`ssh` for "ssh" and for "/usr/bin/ssh": the program a word names."""
    name = (text or "").rsplit("/", 1)[-1]
    return name if name in PROGRAMS else None


def _wrapped_program(words: list[str | None]) -> str | None:
    """The program in `timeout 5 ssh ...`: a wrapper word first, a program
    somewhere after it."""
    if not words or words[0] not in WRAPPERS:
        return None
    return next(filter(None, map(_program_word, words[1:])), None)
# Words that are check names or transports, not commands.
NOT_COMMANDS = {"domain", "ssh", "snapshot", "toolchain", "daemon", "auth",
                "peer", "https"}
# Calls that start a process from, or split, their first argument.
SPAWNERS = ("subprocess.", "os.system", "os.popen", "os.exec", "os.spawn",
            "os.posix_spawn", "asyncio.create_subprocess_", "shlex.split")
# Functions in the seat modules that put a user and a host into text shown to
# a person, never into an argv.
SHOWN_TO_A_PERSON = {"_report", "_password", "phase_install_key",
                     "phase_write_block"}


def _text(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(
        node.value, str) else None


class Programs:
    """What a name or a call stands for, where that is one of PROGRAMS.

    `names` are simple assignments (`SSH = "/usr/bin/ssh"`,
    `exe = shutil.which("scp")`), `helpers` are functions that only ever
    return a program (`_ssh_executable`) and `argv_helpers` are functions
    that return an argv of one (`ssh_arguments`). All three are read from
    the source itself, and a `from module import NAME` is followed into
    `modules`, so the detector follows a program through one level of
    naming.
    """

    def __init__(self, tree: ast.AST, helpers: dict[str, str] | None = None,
                 modules: dict[str, "Programs"] | None = None,
                 argv_helpers: set[str] | None = None):
        self.names: dict[str, str] = {}
        self.helpers: dict[str, str] = dict(helpers or {})
        self.argv_helpers: set[str] = set(argv_helpers or ())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in (modules or {}):
                exported = modules[node.module]
                for alias in node.names:
                    if alias.name in exported.names:
                        self.names[alias.asname or alias.name] = exported.names[alias.name]
        for _ in range(2):  # a helper may be named through a variable
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    returns = [r.value for r in ast.walk(node)
                               if isinstance(r, ast.Return) and r.value is not None]
                    found = {self.of(value) for value in returns}
                    if returns and len(found) == 1 and None not in found:
                        self.helpers[node.name] = found.pop()
                    if any(_is_argv(value, self) for value in returns):
                        self.argv_helpers.add(node.name)
                elif isinstance(node, ast.Assign) and len(node.targets) == 1 \
                        and isinstance(node.targets[0], ast.Name):
                    if program := self.of(node.value):
                        self.names[node.targets[0].id] = program
                elif isinstance(node, ast.AnnAssign) and node.value is not None \
                        and isinstance(node.target, ast.Name):
                    if program := self.of(node.value):
                        self.names[node.target.id] = program

    def of(self, node: ast.AST) -> str | None:
        """The program `node` evaluates to, or None."""
        text = _text(node)
        if text is not None:
            return _program_word(text)
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        if isinstance(node, ast.BoolOp):  # shutil.which("ssh") or "ssh"
            return next(filter(None, map(self.of, node.values)), None)
        if isinstance(node, ast.Call):
            callee = ast.unparse(node.func)
            if callee.rsplit(".", 1)[-1] == "which" and node.args:
                return self.of(node.args[0])
            return self.helpers.get(callee.rsplit(".", 1)[-1])
        return None

    def starts_with_an_argv(self, node: ast.AST) -> bool:
        """`*ssh_arguments(provider)`: the argv another function built."""
        return (isinstance(node, ast.Starred) and isinstance(node.value, ast.Call)
                and ast.unparse(node.value.func).rsplit(".", 1)[-1]
                in self.argv_helpers)


def _is_argv(node: ast.AST, programs: Programs) -> bool:
    """A list or tuple written as the argv of a program, or a `tailscale ssh`.

    A concatenation (`["ssh"] + options + [destination]`) is caught through
    its first operand, which is such a list."""
    if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
        return False
    words = [_text(element) for element in node.elts]
    if len(words) > 1 and all(
            word in NOT_COMMANDS or word in PROGRAMS for word in words):
        return False  # ("peer", "ssh"), ("ssh", "scp"): names, not an argv
    if programs.of(node.elts[0]) or programs.starts_with_an_argv(node.elts[0]):
        return True
    if _wrapped_program(words):  # ["timeout", "5", "ssh", ...]
        return True
    # [<the tailscale binary>, "ssh", target, ...]
    return len(words) > 2 and words[1] == "ssh" and (
        words[0] is None or words[0] == "tailscale")


def _is_spawned_command(node: ast.AST, programs: Programs) -> bool:
    """A spawner or `shlex.split` whose first argument is a program, or one
    string that begins with a program: `create_subprocess_exec("ssh", ...)`,
    `subprocess.run(f"ssh {host} true", shell=True)`, `shlex.split("scp a b")`.
    A list or tuple there is already an argv (see `_is_argv`)."""
    if not isinstance(node, ast.Call) or not node.args:
        return False
    if not ast.unparse(node.func).startswith(SPAWNERS):
        return False
    first = node.args[0]
    if isinstance(first, (ast.List, ast.Tuple)):
        return False
    if programs.of(first):
        return True
    if isinstance(first, ast.JoinedStr) and first.values:
        first = first.values[0]
    words = (_text(first) or "").split()
    return bool(words) and bool(
        _program_word(words[0]) or _wrapped_program(words))


def argv_sites(source: str, helpers: dict[str, str] | None = None,
               modules: dict[str, Programs] | None = None,
               argv_helpers: set[str] | None = None) -> list[tuple[str, int]]:
    """(enclosing function, line) of every host command argv in `source`."""
    tree = ast.parse(source)
    programs = Programs(tree, helpers, modules, argv_helpers)
    sites: list[tuple[str, int]] = []

    def walk(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if _is_argv(node, programs) or _is_spawned_command(node, programs):
            sites.append((function, node.lineno))
        for child in ast.iter_child_nodes(node):
            walk(child, function)

    walk(tree, "<module>")
    return sites


def _added(node: ast.AST) -> list[ast.AST]:
    """The operands of `a + b + c`, in order."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _added(node.left) + _added(node.right)
    return [node]


def _joins_with_at(node: ast.AST) -> bool:
    """Two values joined by `@`: an f-string, `+`, `.format`, `%` or `join`."""
    if isinstance(node, ast.JoinedStr):
        parts = node.values
        return any(
            (_text(part) or "").startswith("@") and 0 < index < len(parts) - 1
            and isinstance(parts[index - 1], ast.FormattedValue)
            and isinstance(parts[index + 1], ast.FormattedValue)
            for index, part in enumerate(parts))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = _added(node)
        return any(
            _text(part) == "@" and 0 < index < len(parts) - 1
            and _text(parts[index - 1]) is None
            and _text(parts[index + 1]) is None
            for index, part in enumerate(parts))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return bool(re.search(r"%(\([^)]*\))?[sr]@%", _text(node.left) or ""))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        target = _text(node.func.value) or ""
        if node.func.attr == "format":
            return bool(re.search(r"\{[^{}]*\}@\{[^{}]*\}", target))
        if node.func.attr == "join":
            return target == "@"
    return False


def at_join_sites(source: str) -> list[tuple[str, int]]:
    """(function, line) of every place a function joins two values with `@`.
    `ssh_destination` is the one place that may; text shown to a person is
    not an argv."""
    sites = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if function.name == "ssh_destination" or function.name in SHOWN_TO_A_PERSON:
            continue
        nested = {id(inner) for child in ast.iter_child_nodes(function)
                  for inner in ast.walk(child)
                  if isinstance(inner, (ast.BinOp, ast.JoinedStr))
                  and _joins_with_at(inner)}
        # `a + "@" + b + c` is one join, not one per `+`.
        seen_lines = set()
        for node in ast.walk(function):
            if id(node) in nested and node.lineno not in seen_lines:
                seen_lines.add(node.lineno)
                sites.append((function.name, node.lineno))
            elif isinstance(node, ast.Call) and _joins_with_at(node) \
                    and node.lineno not in seen_lines:
                seen_lines.add(node.lineno)
                sites.append((function.name, node.lineno))
    return sites


class SourceTests(unittest.TestCase):
    def test_the_detector_sees_an_argv_however_it_is_written(self):
        which = 'def _exe():\n    return shutil.which("ssh") or "ssh"\n'
        cases = {
            # A literal list or tuple.
            'def f(h):\n    return ["ssh", h, "true"]\n': 1,
            'def f(h):\n    return ("scp", "--", a, b)\n': 1,
            'def f(h):\n    run(["ssh", *opts, f"{u}@{h}"])\n': 1,
            'def f(h):\n    return shlex.join(("ssh", *args))\n': 1,
            'def f(h):\n    return ["git", h, "status"]\n': 0,
            # `tailscale ssh`.
            'def f(h):\n    return [binary, "ssh", h, cmd]\n': 1,
            'def f(h):\n    return ["tailscale", "ssh", h, cmd]\n': 1,
            'def f(h):\n    return ["tailscale", "status", "--json"]\n': 0,
            # The other host commands.
            'def f(d):\n    return ["virsh", "dominfo", d]\n': 1,
            'def f(h):\n    return ["ssh-keyscan", "-p", "22", h]\n': 1,
            'def f(h):\n    return ["ssh-keygen", "-t", "ed25519"]\n': 0,
            # The program behind a helper call.
            which + 'def f(o, d):\n    return [_exe(), *o, d]\n': 1,
            which + 'def f(o, d):\n    return [vm._exe(), *o, d]\n': 1,
            'def _exe():\n    return "git"\ndef f(o):\n    return [_exe(), *o]\n': 0,
            # The program behind `shutil.which`.
            'def f(d):\n    return [shutil.which("ssh"), d]\n': 1,
            'def f(d):\n    return [shutil.which("ssh") or "ssh", d]\n': 1,
            'def f(d):\n    return [shutil.which("git"), d]\n': 0,
            # The program behind a name.
            'SSH = "ssh"\ndef f(d):\n    return [SSH, d]\n': 1,
            'def f(a, b):\n    exe = shutil.which("scp")\n    return [exe, a, b]\n': 1,
            'GIT = "git"\ndef f(d):\n    return [GIT, d]\n': 0,
            'def f(exe, d):\n    return [exe, d]\n': 0,
            # Concatenation.
            'def f(o, d):\n    return ["ssh"] + o + [d]\n': 1,
            'def f(o, d):\n    argv = ["scp"]\n    argv += o\n': 1,
            'def f(o, d):\n    return ["git"] + o + [d]\n': 0,
            # One string, started or split.
            'def f(h):\n    subprocess.run(f"ssh {h} true", shell=True)\n': 1,
            'def f(h):\n    os.system("scp a b")\n': 1,
            'def f(h):\n    return shlex.split(f"ssh {h} true")\n': 1,
            'def f(h):\n    return shlex.split("virsh list")\n': 1,
            'def f(h):\n    subprocess.run("git status", shell=True)\n': 0,
            'def f(text):\n    return shlex.split(text)\n': 0,
            # A first positional argument that is the program.
            'async def f(d):\n    await asyncio.create_subprocess_exec("ssh", d)\n': 1,
            'def f(a):\n    os.execvp("ssh", a)\n': 1,
            'SSH = "ssh"\ndef f(a):\n    subprocess.Popen(SSH)\n': 1,
            'async def f():\n    await asyncio.create_subprocess_exec("git", "x")\n': 0,
            'def f(a):\n    os.execvp("git", a)\n': 0,
            # The program written as a path.
            'def f(d):\n    return ["/usr/bin/ssh", "-G", d]\n': 1,
            'SSH = "/usr/bin/ssh"\ndef f(d):\n    return [SSH, "-F", c, d]\n': 1,
            'def f(h):\n    subprocess.run(f"/usr/bin/scp a {h}:b", shell=True)\n': 1,
            'def f(d):\n    return ["/usr/bin/git", "status"]\n': 0,
            'def f(d):\n    return ["/etc/ssh/ssh_config", d]\n': 0,
            'GIT = "/usr/bin/git"\ndef f(d):\n    return [GIT, d]\n': 0,
            # An argv another function built, extended.
            ('def opts(p):\n    return ["/usr/bin/ssh", "-F", p]\n'
             'def f(p, d):\n    return [*opts(p), "-N", d]\n'): 2,
            ('def opts(p):\n    return ["git", "-C", p]\n'
             'def f(p, d):\n    return [*opts(p), "status"]\n'): 0,
            'def f(o, d):\n    return [*o, d]\n': 0,
            # The program after a wrapper word.
            'def f(h):\n    return ["timeout", "5", "ssh", h, "true"]\n': 1,
            'def f(h):\n    return ["env", "LC_ALL=C", "/usr/bin/scp", a, h]\n': 1,
            'def f(d):\n    return ["sudo", "-n", "virsh", "list"]\n': 1,
            'def f(h):\n    return ["nice", "ssh", h]\n': 1,
            'def f(h):\n    os.system("timeout 5 ssh host true")\n': 1,
            'def f(h):\n    return ["timeout", "5", "git", "fetch"]\n': 0,
            'def f(h):\n    return ["env", "GIT_SSH=ssh", "git", "fetch"]\n': 0,
            'def f(h):\n    os.system("sudo systemctl restart nginx")\n': 0,
            'def f(h):\n    return ["git", "timeout", "ssh"]\n': 0,
            # Not commands.
            'CHECKS = ("domain", "ssh", "snapshot", "toolchain")\n': 0,
            'def f(c):\n    return c in ("ssh", "toolchain")\n': 0,
            'def f(c):\n    return c in ("peer", "ssh")\n': 0,
            'TOOLS = ("ssh", "scp", "virsh")\n': 0,
            'def f():\n    return shutil.which("ssh") or "ssh"\n': 0,
            'def f():\n    return {"ssh": 1}\n': 0,
            'def f():\n    return {"ssh", "scp"}\n': 0,
        }
        for source, expected in cases.items():
            self.assertEqual(len(argv_sites(source)), expected, source)

    def test_a_helper_from_another_module_is_followed(self):
        source = 'def f(o, d):\n    return [vm._ssh_executable(), *o, d]\n'
        self.assertEqual(len(argv_sites(source)), 0)
        self.assertEqual(len(argv_sites(source, {"_ssh_executable": "ssh"})), 1)

    def test_a_program_or_an_argv_from_another_module_is_followed(self):
        lima = Programs(ast.parse('SSH = "/usr/bin/ssh"\nGIT = "/usr/bin/git"\n'))
        for imported, expected in (("SSH", 1), ("SSH as S", 1), ("GIT", 0)):
            name = imported.rsplit(" ", 1)[-1]
            source = (f"from darwin_lima import {imported}\n"
                      f"def f(c, d):\n    return [{name}, '-F', c, d]\n")
            with self.subTest(imported=imported):
                self.assertEqual(len(argv_sites(source)), 0)
                self.assertEqual(
                    len(argv_sites(source, modules={"darwin_lima": lima})), expected)
        source = 'def f(p, d):\n    return [*ssh_arguments(p), "-N", d]\n'
        self.assertEqual(len(argv_sites(source)), 0)
        self.assertEqual(
            len(argv_sites(source, argv_helpers={"ssh_arguments"})), 1)

    def test_no_host_command_argv_is_written_outside_the_known_builders(self):
        sources = {
            path.relative_to(ENGINE).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(ENGINE.rglob("*.py"))
            if "/node_modules/" not in path.as_posix()
        }
        # What each module names, so an import of it can be followed: read
        # once on their own, then again with each other's names in hand.
        trees = {relative.rsplit("/", 1)[-1][:-3]: ast.parse(source)
                 for relative, source in sources.items()}
        modules = {name: Programs(tree) for name, tree in trees.items()}
        modules = {name: Programs(tree, modules=modules)
                   for name, tree in trees.items()}
        helpers: dict[str, str] = {}
        argv_helpers: set[str] = set()
        for programs in modules.values():
            helpers.update(programs.helpers)
            argv_helpers.update(programs.argv_helpers)
        # The engine's own "which ssh" helper, its absolute-path ssh and the
        # function that hands its options on are among them.
        self.assertEqual(helpers.get("_ssh_executable"), "ssh")
        self.assertEqual(modules["darwin_lima"].names.get("SSH"), "ssh")
        self.assertIn("ssh_arguments", argv_helpers)
        found = {
            (relative, function, line)
            for relative, source in sources.items()
            for function, line in argv_sites(source, helpers, modules, argv_helpers)
        }
        unknown = sorted(
            f"{relative}:{line} in {function}()"
            for relative, function, line in found
            if (relative, function) not in KNOWN_BUILDERS
        )
        self.assertEqual(
            unknown, [],
            "an ssh/scp/virsh/ssh-keyscan argv is written outside the known "
            "builders. Build it with vm._ssh_argv / vm._scp_argv / vm._virsh "
            "/ remote._ssh_argv (or take the destination from "
            "vm.ssh_destination), then add the builder to KNOWN_BUILDERS in "
            "this test.",
        )
        # And every builder named above still exists, so the list cannot rot.
        self.assertEqual(
            {(relative, function) for relative, function, _ in found},
            KNOWN_BUILDERS,
        )

    def test_the_detector_sees_two_values_joined_with_an_at_sign(self):
        cases = {
            'def f(u, h):\n    return f"{u}@{h}"\n': 1,
            'def f(u, h, p):\n    return f"{u}@{h}:{p}"\n': 1,
            'def f(u, h):\n    return u + "@" + h\n': 1,
            'def f(u, h, p):\n    return u + "@" + h + ":" + p\n': 1,
            'def f(u, h):\n    return "{}@{}".format(u, h)\n': 1,
            'def f(u, h):\n    return "{user}@{host}:{p}".format(user=u, host=h, p=1)\n': 1,
            'def f(u, h):\n    return "%s@%s" % (u, h)\n': 1,
            'def f(d):\n    return "%(u)s@%(h)s" % d\n': 1,
            'def f(u, h):\n    return "@".join([u, h])\n': 1,
            # Not a user joined to a host.
            'def f(u, h):\n    return f"{u} at {h}"\n': 0,
            'def f(n):\n    return f"{n}@example.com"\n': 0,
            'def f(n):\n    return n + "@example.com"\n': 0,
            'def f():\n    return "user@host"\n': 0,
            'def f(u, h):\n    return "{} {}".format(u, h)\n': 0,
            'def f(n):\n    return "%s items" % n\n': 0,
            'def f(x):\n    return ",".join(x)\n': 0,
            # The one place that may, and text shown to a person.
            'def ssh_destination(u, h):\n    return f"{u}@{h}"\n': 0,
            'def _report(u, h):\n    return u + "@" + h\n': 0,
        }
        for source, expected in cases.items():
            self.assertEqual(len(at_join_sites(source)), expected, source)

    def test_every_destination_comes_from_the_one_checked_place(self):
        # `user@host` is assembled in exactly one function. A second place
        # that joins a user and a host with `@`, however it is spelled, would
        # be a destination nobody checked.
        for name in ("vm.py", "remote.py", "vm_adopt.py"):
            source = (ENGINE / "scripts" / name).read_text(encoding="utf-8")
            self.assertEqual(
                [f"{name}:{line} in {function}()"
                 for function, line in at_join_sites(source)],
                [],
                "a user and a host are joined outside vm.ssh_destination",
            )
        # The detector does see the one that is allowed.
        tree = ast.parse((ENGINE / "scripts" / "vm.py").read_text(encoding="utf-8"))
        allowed = [node for node in ast.walk(tree)
                   if isinstance(node, ast.FunctionDef)
                   and node.name == "ssh_destination"]
        self.assertTrue(any(_joins_with_at(node) for node in ast.walk(allowed[0])))


if __name__ == "__main__":
    unittest.main()
