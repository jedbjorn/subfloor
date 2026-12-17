"""Named remotes keep SSH authority behind the host vm-broker."""
from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))

import remote
import vm
import vm_broker

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seat_seam_guard  # noqa: E402

# Every test in this module: no real ssh/scp/virsh/tailscale/dispatcher child
# process and no call on a real broker socket. See tests/seat_seam_guard.py.
seat_seam_guard.install(globals())


class RemoteVerbTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = self.root / "remote-key"
        self.key.write_text("not-real-key")
        self.key.chmod(0o600)
        self.known_hosts = self.root / "known_hosts"
        self.entry = {
            "host": "remote.example",
            "user": "tester",
            "port": 2222,
            "key_path": str(self.key),
            "known_hosts_path": str(self.known_hosts),
        }

    def test_exec_uses_host_key_and_pinned_known_hosts_without_a_shell(self):
        with mock.patch.object(remote, "read_all", return_value={"devbox": self.entry}), \
             mock.patch.object(remote, "_run", return_value=(0, "ok\n", "")) as run:
            result = remote.do_exec("devbox", "uname -a")
        self.assertTrue(result["ok"])
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "ssh")
        self.assertIn(str(self.key), argv)
        self.assertIn(f"UserKnownHostsFile={self.known_hosts}", argv)
        self.assertEqual(argv[-3:], ["tester@remote.example", "--", "uname -a"])

    def test_a_command_can_never_be_read_as_an_ssh_option(self):
        # Flag #806: ssh keeps reading options after the destination. `--`
        # ends that; the client consumes it and the remote receives the
        # command unchanged.
        for command in ("-V", "-oProxyCommand=x", "-F/tmp/x", "--", " -V"):
            with self.subTest(command=command), \
                 mock.patch.object(remote, "read_all",
                                   return_value={"devbox": self.entry}), \
                 mock.patch.object(remote, "_run", return_value=(0, "", "")) as run:
                remote.do_exec("devbox", command)
                argv = run.call_args.args[0]
                destination = argv.index("tester@remote.example")
                self.assertEqual(argv[destination + 1:], ["--", command])

    def test_status_and_transfers_end_option_parsing_too(self):
        with mock.patch.object(remote, "read_all", return_value={"devbox": self.entry}), \
             mock.patch.object(remote, "_run", return_value=(0, "ok\n", "")) as run:
            remote.do_status("devbox")
        self.assertEqual(run.call_args.args[0][-3:],
                         ["tester@remote.example", "--", "echo ok"])
        argv = remote._scp_argv(
            {**self.entry, "known_hosts_path": str(self.known_hosts)},
            "-oProxyCommand=x", "tester@remote.example:-F")
        self.assertEqual(
            argv[-3:], ["--", "-oProxyCommand=x", "tester@remote.example:-F"])

    def test_key_must_be_absolute_regular_and_mode_0600(self):
        relative = {**self.entry, "key_path": "relative-key"}
        with mock.patch.object(remote, "read_all", return_value={"devbox": relative}), \
             mock.patch.object(remote, "_run") as run:
            result = remote.do_status("devbox")
        self.assertEqual(result["error"], "remote_key_invalid")
        run.assert_not_called()

        self.key.chmod(0o644)
        with mock.patch.object(remote, "read_all", return_value={"devbox": self.entry}), \
             mock.patch.object(remote, "_run") as run:
            result = remote.do_exec("devbox", "id")
        self.assertEqual(result["error"], "remote_key_invalid")
        run.assert_not_called()

    def test_undeclared_and_invalid_names_are_refused(self):
        with mock.patch.object(remote, "read_all", return_value={}):
            self.assertEqual(remote.do_status("missing")["error"], "remote_not_found")
            self.assertEqual(remote.do_status("../escape")["error"], "remote_name_invalid")

    def test_managed_known_hosts_stays_under_local_state(self):
        entry = dict(self.entry)
        del entry["known_hosts_path"]
        state_root = self.root / "state" / "remotes"
        with mock.patch.object(remote, "read_all", return_value={"devbox": entry}), \
             mock.patch.object(remote, "REMOTE_STATE_ROOT", state_root), \
             mock.patch.object(remote, "_run", return_value=(0, "ok", "")) as run:
            result = remote.do_status("devbox")
        self.assertTrue(result["ok"])
        self.assertIn(
            f"UserKnownHostsFile={state_root / 'devbox.known_hosts'}",
            run.call_args.args[0],
        )
        self.assertEqual(state_root.stat().st_mode & 0o777, 0o700)

    def test_push_source_must_resolve_inside_repo(self):
        outside = self.root / "outside.txt"
        outside.write_text("secret")
        with mock.patch.object(remote, "read_all", return_value={"devbox": self.entry}), \
             mock.patch.object(remote, "_run") as run:
            result = remote.do_push("devbox", str(outside), "/tmp/outside.txt")
        self.assertEqual(result["error"], "remote_path_not_allowed")
        run.assert_not_called()

    def test_push_and_pull_build_guarded_scp_argv(self):
        source = ENGINE / "scripts" / "remote.py"
        local_destination = ROOT / ".sc-state" / "local" / "remote-test" / "out.txt"
        with mock.patch.object(remote, "read_all", return_value={"devbox": self.entry}), \
             mock.patch.object(remote, "_run", return_value=(0, "", "")) as run:
            pushed = remote.do_push("devbox", str(source), "/tmp/remote.py")
            pulled = remote.do_pull(
                "devbox", "/tmp/result.txt", str(local_destination)
            )
        self.assertTrue(pushed["ok"])
        self.assertTrue(pulled["ok"])
        push_argv = run.call_args_list[0].args[0]
        pull_argv = run.call_args_list[1].args[0]
        self.assertEqual(push_argv[0], "scp")
        self.assertEqual(push_argv[-2:], [str(source), "tester@remote.example:/tmp/remote.py"])
        self.assertEqual(
            pull_argv[-2:],
            ["tester@remote.example:/tmp/result.txt", str(local_destination)],
        )

    def test_pull_destination_outside_allowed_roots_is_refused(self):
        destination = self.root / "outside-result.txt"
        with mock.patch.object(remote, "read_all", return_value={"devbox": self.entry}), \
             mock.patch.object(remote, "_run") as run:
            result = remote.do_pull("devbox", "/tmp/result", str(destination))
        self.assertEqual(result["error"], "remote_path_not_allowed")
        run.assert_not_called()


class RemoteTransferExclusionTests(unittest.TestCase):
    """`./sc remote` push/pull apply the SAME carved-out sub-trees as `./sc vm`.

    They used to check only "inside the repo", so a remote pull could land in
    `.git/` or the engine and a push could ship the adoption key.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name).resolve() / "repo"
        for parts in (
            (".sc-state", "local", "vm"), (".sc-state", "local", "remotes"),
            (".sc-state", "local", "out"), (".super-coder",), (".git",), ("src",),
        ):
            self.repo.joinpath(*parts).mkdir(parents=True)
        (self.repo / ".sc-state" / "local" / "vm" / "id_ed25519").write_text("k")
        (self.repo / "src" / "artifact.bin").write_text("a")
        key = Path(self.temp.name) / "key"
        key.write_text("not-real-key")
        key.chmod(0o600)
        self.entry = {
            "host": "remote.example", "user": "tester", "port": 22,
            "key_path": str(key),
            "known_hosts_path": str(Path(self.temp.name) / "known_hosts"),
        }
        for target, value in (
            (vm, self.repo),
        ):
            patcher = mock.patch.object(target, "repo_root", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            remote, "read_all", return_value={"devbox": self.entry})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _refused(self, result, run):
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "remote_path_not_allowed")
        run.assert_not_called()

    def test_push_refuses_the_vm_key_directory(self):
        with mock.patch.object(remote, "_run") as run:
            result = remote.do_push(
                "devbox", ".sc-state/local/vm/id_ed25519", "/tmp/k")
        self._refused(result, run)

    def test_push_refuses_a_symlink_into_the_key_directory(self):
        link = self.repo / "src" / "innocent.txt"
        link.symlink_to(self.repo / ".sc-state" / "local" / "vm" / "id_ed25519")
        with mock.patch.object(remote, "_run") as run:
            result = remote.do_push("devbox", "src/innocent.txt", "/tmp/k")
        self._refused(result, run)

    def test_pull_refuses_every_excluded_destination(self):
        for destination in (
            ".sc-state/local/vm/id_ed25519",
            ".sc-state/local/remotes/devbox.known_hosts",
            ".super-coder/scripts/vm.py",
            ".git/hooks/pre-commit",
        ):
            with self.subTest(destination=destination), \
                 mock.patch.object(remote, "_run") as run:
                self._refused(
                    remote.do_pull("devbox", "/tmp/x", destination), run)

    def test_ordinary_transfers_still_work(self):
        with mock.patch.object(remote, "_run", return_value=(0, "", "")) as run:
            pushed = remote.do_push("devbox", "src/artifact.bin", "/tmp/a")
            pulled = remote.do_pull(
                "devbox", "/tmp/out", ".sc-state/local/out/result.txt")
            in_repo = remote.do_pull("devbox", "/tmp/out", "src/result.txt")
        self.assertTrue(pushed["ok"])
        self.assertTrue(pulled["ok"])
        self.assertTrue(in_repo["ok"])
        self.assertEqual(run.call_count, 3)

    def test_vm_and_remote_share_one_exclusion_helper(self):
        for direction, value in (
            ("push", ".sc-state/local/vm/id_ed25519"),
            ("pull", ".git/config"),
            ("pull", ".sc-state/local/remotes/x.known_hosts"),
        ):
            with self.subTest(direction=direction, value=value):
                path, error = vm.transfer_path(value, direction)
                self.assertIsNone(path)
                self.assertEqual(error["error"], "remote_path_not_allowed")
        with mock.patch.object(
            vm, "read",
            return_value={"ssh_host": "h", "ssh_user": "u", "ssh_key_path": "/k"},
        ), mock.patch.object(vm, "_run") as run:
            result = vm.do_pull("C:/x", ".sc-state/local/remotes/x.known_hosts")
        self.assertEqual(result["error"], "remote_path_not_allowed")
        run.assert_not_called()


class RemoteLinkTests(unittest.TestCase):
    """`./sc remote add` tests the link it just saved, and says what is next."""

    ENTRY = {"host": "remote.example", "user": "tester", "port": 22,
             "key_path": "/host/private/key"}

    def setUp(self):
        self.saved = {}
        for target, name, kwargs in (
            (remote, "read_all", {"side_effect": lambda: dict(self.saved)}),
            (remote, "write_all",
             {"side_effect": lambda value: self.saved.update(value)}),
            # Never start a real broker from a test.
            (vm, "_dispatch_broker_up",
             {"side_effect": AssertionError("unexpected real broker start")}),
        ):
            patcher = mock.patch.object(target, name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(remote.os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        remote.os.environ.pop("SC_SANDBOX", None)

    def test_add_verifies_over_ssh_and_reports_the_passing_check(self):
        status = {"ok": True, "error": None, "output": "ok", "reachable": True}
        with mock.patch.object(vm, "broker_call", return_value={"ok": True}), \
             mock.patch.object(remote, "do_status", return_value=status) as check:
            value = remote.link_remote("devbox", dict(self.ENTRY))
        self.assertTrue(value["ok"])
        check.assert_called_once_with("devbox")
        self.assertTrue(value["result"]["verify"]["passed"])
        self.assertTrue(value["result"]["broker"]["ready"])
        self.assertNotIn("key_path", value["result"]["remote"])
        self.assertIn("link verified", remote._human_result(value))

    def test_a_failed_link_says_the_remote_is_saved_and_what_to_run_next(self):
        status = {"ok": False, "error": "remote_key_invalid",
                  "output": "remote key_path must be a regular mode-0600 file"}
        with mock.patch.object(vm, "broker_call", return_value={"ok": True}), \
             mock.patch.object(remote, "do_status", return_value=status):
            value = remote.link_remote("devbox", dict(self.ENTRY))
        self.assertFalse(value["ok"])
        self.assertEqual(value["error"]["code"], "remote_verify_failed")
        self.assertIn("devbox", self.saved)
        self.assertIn("IS saved", value["error"]["message"])
        check = value["error"]["details"]["checks"][0]
        self.assertFalse(check["ok"])
        self.assertIn("chmod 600", check["next"])
        self.assertNotIn("/host/private/key", json.dumps(value))
        rendered = remote._human_result(value)
        self.assertIn("✗ ssh", rendered)
        self.assertIn("next: ", rendered)

    def test_add_starts_a_down_broker_the_way_adopt_does(self):
        started = []

        def broker(method, path, body=None, timeout=130):
            if not started:
                raise vm.BrokerConnectionError("down", request_sent=False)
            return {"ok": True}

        def start():
            started.append(True)
            return True, "up"

        status = {"ok": True, "error": None, "output": "ok"}
        with mock.patch.object(vm, "broker_call", side_effect=broker), \
             mock.patch.object(vm, "_dispatch_broker_up", side_effect=start) as up, \
             mock.patch.object(remote, "do_status", return_value=status):
            value = remote.link_remote("devbox", dict(self.ENTRY))
        up.assert_called_once_with()
        self.assertTrue(value["result"]["broker"]["started"])

    def test_no_verify_saves_without_testing_or_starting_anything(self):
        with mock.patch.object(
            vm, "broker_call", side_effect=vm.BrokerConnectionError("down", request_sent=False)
        ), mock.patch.object(remote, "do_status") as check, \
             redirect_stdout(io.StringIO()) as out:
            code = remote.client_main([
                "add", "devbox", "--host", "remote.example", "--user", "tester",
                "--key-path", "/host/private/key", "--no-verify",
            ])
        self.assertEqual(code, 0)
        check.assert_not_called()
        self.assertIn("devbox", self.saved)
        self.assertIn("not verified", out.getvalue())
        self.assertIn("./sc vm-broker-up", out.getvalue())

    def test_a_sandboxed_add_verifies_through_the_broker(self):
        remote.os.environ["SC_SANDBOX"] = "1"
        response = {"ok": True, "output": "ok", "reachable": True}
        with mock.patch.object(vm, "broker_call", return_value=response) as call, \
             mock.patch.object(remote, "do_status") as direct:
            value = remote.link_remote("devbox", dict(self.ENTRY))
        self.assertTrue(value["ok"])
        direct.assert_not_called()
        call.assert_any_call("GET", "/remote/devbox/status", None, timeout=30)


class RemoteStatusTruthTests(unittest.TestCase):
    """A dead socket is "not declared" or "broker down" - never one for both."""

    def test_an_undeclared_remote_is_not_reported_as_a_broker_problem(self):
        with mock.patch.object(remote, "read_all", return_value={}), \
             mock.patch.object(
                 vm, "broker_call", side_effect=vm.BrokerConnectionError("down", request_sent=False)):
            value = remote.run_broker_operation("status", "devbox")
        self.assertEqual(value["error"]["code"], "remote_not_found")
        self.assertIn("./sc remote add", value["error"]["message"])
        self.assertNotIn("vm-broker-up", value["error"]["message"])

    def test_a_declared_remote_with_no_broker_names_the_start_command(self):
        with mock.patch.object(remote, "read_all", return_value={"devbox": {}}), \
             mock.patch.object(
                 vm, "broker_call", side_effect=vm.BrokerConnectionError("down", request_sent=False)):
            value = remote.run_broker_operation("status", "devbox")
        self.assertEqual(value["error"]["code"], "broker_unreachable")
        self.assertIn("./sc vm-broker-up", value["error"]["message"])


class RemoteConfigClientTests(unittest.TestCase):
    def test_invalid_transfer_operands_never_reach_the_broker(self):
        with mock.patch.object(vm, "broker_call") as call:
            for operation, key, guest_code, remote_code in (
                ("push", "src", "push_source_invalid", "remote_push_invalid"),
                ("push", "dest", "push_destination_invalid", "remote_push_invalid"),
                ("pull", "src", "pull_source_invalid", "remote_pull_invalid"),
                ("pull", "dest", "pull_destination_invalid", "remote_pull_invalid"),
            ):
                for bad in ("", "  ", "bad\0path", 42):
                    paths = {"src": "source", "dest": "destination"}
                    paths[key] = bad
                    with self.subTest(operation=operation, key=key, bad=bad):
                        guest = vm.run_operation(operation, **paths)
                        self.assertEqual(guest["error"]["code"], guest_code)
                        named = remote.run_broker_operation(operation, "box", **paths)
                        self.assertEqual(named["error"]["code"], remote_code)
            missing = remote.run_broker_operation("push", "box", src="source")
            self.assertEqual(missing["error"]["code"], "remote_push_invalid")
            with mock.patch.object(vm.project_root, "invocation_path", side_effect=RuntimeError):
                self.assertFalse(vm.run_operation("push", src="~/x")["ok"])
                self.assertFalse(remote.run_broker_operation(
                    "pull", "box", src="there", dest="~/x")["ok"])
            call.assert_not_called()

    def test_absolute_local_paths_and_optional_guest_destination(self):
        local = "/repo/Δ with spaces"
        with mock.patch.object(vm, "broker_call", return_value={"ok": False}) as call:
            vm.run_operation("push", src=local)
            self.assertEqual(call.call_args.args[2], {"src": local, "dest": None})
            remote.run_broker_operation("pull", "box", src="~/a b", dest=local)
            self.assertEqual(call.call_args.args[2], {"src": "~/a b", "dest": local})

    def test_add_remove_and_list_preserve_public_boundaries(self):
        entry = {
            "host": "remote.example",
            "user": "tester",
            "port": 22,
            "key_path": "/host/private/key",
        }
        saved = {}
        with mock.patch.object(remote, "read_all", return_value={}), \
             mock.patch.object(
                 remote, "write_all", side_effect=lambda value: saved.update(value)
             ), \
             mock.patch.object(
                 remote, "_broker_health",
                 return_value={
                     "ready": True,
                     "start_command": "./sc vm-broker-up",
                 },
             ):
            added = remote.add_remote("devbox", entry)
        self.assertTrue(added["ok"])
        self.assertEqual(saved, {"devbox": entry})
        self.assertNotIn("key_path", added["result"]["remote"])

        with mock.patch.object(remote, "read_all", return_value={"devbox": entry}), \
             mock.patch.object(remote, "write_all") as write:
            removed = remote.remove_remote("devbox")
        self.assertTrue(removed["ok"])
        write.assert_called_once_with({})

        with mock.patch.object(remote, "read_all", return_value={"devbox": entry}):
            listed = remote.list_remotes()
        self.assertEqual(listed["result"]["remotes"][0]["name"], "devbox")
        self.assertNotIn("key_path", listed["result"]["remotes"][0])

    def test_add_rejects_relative_key_before_writing(self):
        entry = {
            "host": "remote.example",
            "user": "tester",
            "port": 22,
            "key_path": "relative",
        }
        with mock.patch.object(remote, "write_all") as write:
            result = remote.add_remote("devbox", entry)
        self.assertEqual(result["error"]["code"], "remote_key_invalid")
        write.assert_not_called()

    def test_broker_client_uses_named_routes(self):
        response = {
            "ok": True,
            "remote": "devbox",
            "exit": 0,
            "stdout": "ok\n",
            "stderr": "",
        }
        with mock.patch.object(vm, "broker_call", return_value=response) as call:
            result = remote.run_broker_operation(
                "exec", "devbox", command="echo ok"
            )
        self.assertTrue(result["ok"])
        call.assert_called_once_with(
            "POST",
            "/remote/devbox/exec",
            {"command": "echo ok"},
            timeout=remote.SSH_TIMEOUT + 15,
        )


class RemoteClientHelpTests(unittest.TestCase):
    """`./sc remote --help` must describe its verbs, not merely name them."""

    EXPECTED = ("add", "remove", "status", "list", "exec", "push", "pull")

    def _subparser_action(self):
        parser = remote.build_client_parser()
        actions = [
            action for action in parser._actions  # noqa: SLF001 — argparse has no public reader
            if isinstance(action, argparse._SubParsersAction)  # noqa: SLF001
        ]
        self.assertEqual(len(actions), 1)
        return actions[0]

    def test_every_subcommand_carries_non_empty_help(self):
        action = self._subparser_action()
        named = {choice.dest: choice.help for choice in action._choices_actions}  # noqa: SLF001
        self.assertEqual(tuple(named), self.EXPECTED)
        for operation, text in named.items():
            with self.subTest(operation=operation):
                self.assertIsNotNone(text)
                self.assertTrue(text.strip())

    def test_help_output_lists_each_verb_with_its_description(self):
        rendered = remote.build_client_parser().format_help()
        for operation in self.EXPECTED:
            with self.subTest(operation=operation):
                self.assertIn(operation, rendered)
        self.assertIn("forget a named remote", rendered)

    # Per action: dest, option strings, nargs, required, default, type name.
    # Help strings are deliberately excluded — they are what this change adds;
    # everything else about the parser must survive the loop restructure.
    HELP = ("help", ("-h", "--help"), 0, False, argparse.SUPPRESS, None)
    NAME = ("name", (), None, True, None, None)
    JSON = ("json", ("--json",), 0, False, False, None)
    EXPECTED_SHAPES = {
        "add": (
            HELP,
            NAME,
            ("host", ("--host",), None, True, None, None),
            ("user", ("--user",), None, True, None, None),
            ("port", ("--port",), None, False, 22, "int"),
            ("key_path", ("--key-path",), None, True, None, None),
            ("known_hosts_path", ("--known-hosts-path",), None, False, None, None),
            ("no_verify", ("--no-verify",), 0, False, False, None),
            JSON,
        ),
        "remove": (HELP, NAME, JSON),
        "status": (HELP, NAME, JSON),
        "list": (HELP, JSON),
        "exec": (
            HELP,
            NAME,
            ("command_file", ("--command-file",), None, False, None, None),
            JSON,
            ("command", (), "*", False, None, None),
        ),
        "push": (
            HELP,
            NAME,
            ("src", (), None, True, None, None),
            ("dest", (), None, True, None, None),
            JSON,
        ),
    }
    EXPECTED_SHAPES["pull"] = EXPECTED_SHAPES["push"]

    @staticmethod
    def _action_shape(action):
        return (
            action.dest,
            tuple(action.option_strings),
            action.nargs,
            action.required,
            action.default,
            getattr(action.type, "__name__", None),
        )

    def test_argument_shapes_are_unchanged(self):
        action = self._subparser_action()
        observed = {
            name: tuple(self._action_shape(item) for item in sub._actions)  # noqa: SLF001
            for name, sub in action.choices.items()
        }
        self.assertEqual(tuple(observed), self.EXPECTED)
        for operation, shape in observed.items():
            with self.subTest(operation=operation):
                self.assertEqual(shape, self.EXPECTED_SHAPES[operation])


class RemoteBrokerSocketTests(unittest.TestCase):
    def setUp(self):
        self.sock = ROOT / "tests" / "_test_remote_broker.sock"
        self.original_socket = vm.SOCKET
        vm.SOCKET = self.sock
        self.server = vm_broker.UnixHTTPServer(str(self.sock), vm_broker.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        vm.SOCKET = self.original_socket
        self.sock.unlink(missing_ok=True)

    def test_named_routes_dispatch_over_the_shared_socket(self):
        with mock.patch.object(
            remote,
            "do_status",
            return_value={"ok": True, "remote": {"name": "devbox"}, "reachable": True},
        ):
            status = vm.broker_call("GET", "/remote/devbox/status")
        self.assertTrue(status["reachable"])

        with mock.patch.object(remote, "do_exec", return_value={
            "ok": True, "remote": "devbox", "exit": 0, "stdout": "ok", "stderr": ""
        }) as execute:
            result = vm.broker_call(
                "POST", "/remote/devbox/exec", {"command": "echo ok"}
            )
        self.assertTrue(result["ok"])
        execute.assert_called_once_with("devbox", "echo ok")

    @unittest.skipUnless(shutil.which("docker"), "docker unavailable")
    def test_sandbox_exec_uses_broker_without_ssh_material(self):
        images = subprocess.run(
            ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        image = next(
            (line for line in images.stdout.splitlines() if line.startswith("super-coder-base:")),
            None,
        )
        if not image:
            self.skipTest("no super-coder-base image")
        key_dir = tempfile.TemporaryDirectory()
        self.addCleanup(key_dir.cleanup)
        key = Path(key_dir.name) / "host-only-key"
        key.write_text("host-only")
        key.chmod(0o600)
        entry = {
            "host": "remote.example",
            "user": "tester",
            "port": 22,
            "key_path": str(key),
            "known_hosts_path": str(Path(key_dir.name) / "known_hosts"),
        }
        code = (
            "import pathlib,sys; "
            f"assert not pathlib.Path({str(key)!r}).exists(); "
            f"sys.path[:0]=[{str(ENGINE / 'scripts')!r}]; "
            "import vm,remote; "
            f"vm.SOCKET=pathlib.Path({str(self.sock)!r}); "
            "raise SystemExit(remote.client_main(["
            "'exec','devbox','--json','--','echo','sandbox-ok']))"
        )
        with mock.patch.object(remote, "read_all", return_value={"devbox": entry}), \
             mock.patch.object(
                 remote, "_run", return_value=(0, "sandbox-ok\n", "")
             ):
            completed = subprocess.run(
                [
                    "docker", "run", "--rm", "--user", "0:0", "--network", "none",
                    "-v", f"{ROOT}:{ROOT}:ro", "-w", str(ROOT), image,
                    "python3", "-c", code,
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["result"]["stdout"], "sandbox-ok\n")


if __name__ == "__main__":
    unittest.main()
