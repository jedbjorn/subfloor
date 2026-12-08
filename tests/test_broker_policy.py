#!/usr/bin/env python3
"""Host-private broker policy (scripts/broker_policy.py; decision #479, flag #789).

The store is the real one: a file in the engine-ops private directory, pointed
at a temporary directory in code (`engine_ops.PRIVATE_DIR`). No broker, binary
or network is touched; the services' own validators run for real.

Run:
    python3 tests/test_broker_policy.py
"""
from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))

import broker_policy  # noqa: E402
import engine_ops  # noqa: E402

TS = {"ssh_user": "ops", "allowed_hosts": ["seat"], "readonly_hosts": ["prod"]}
PM2 = {"processes": ["app"], "health_url": "http://127.0.0.1:8000/health"}


class _Store(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.private = Path(self._dir.name) / "engine-ops"
        self.checkout: dict = {"port": 8837}
        for target, name, value in (
            (engine_ops, "PRIVATE_DIR", self.private),
            (broker_policy, "STORE", None),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, name, kwargs in (
            (engine_ops, "in_sandbox", {"return_value": False}),
            (broker_policy.ports, "resolve",
             {"side_effect": lambda persist=True: json.loads(json.dumps(self.checkout))}),
        ):
            patcher = mock.patch.object(target, name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, *argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = broker_policy.main(list(argv))
        text = output.getvalue()
        return code, json.loads(text) if text else None

    @property
    def store(self) -> Path:
        return self.private / broker_policy.FILE_NAME

    def saved(self) -> dict:
        return json.loads(self.store.read_text()) if self.store.exists() else {}


class StoreTests(_Store):
    def test_round_trip_keeps_other_services_and_is_owner_only(self):
        broker_policy.write("ts", TS)
        broker_policy.write("pm2", PM2)
        broker_policy.write("ts", None)
        self.assertIsNone(broker_policy.read("ts"))
        self.assertEqual(broker_policy.read("pm2"), PM2)
        self.assertEqual(stat.S_IMODE(self.private.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o600)

    def test_the_sandbox_can_neither_read_nor_write(self):
        broker_policy.write("pm2", PM2)
        with mock.patch.object(engine_ops, "in_sandbox", return_value=True):
            with self.assertRaises(broker_policy.PolicyUnavailable):
                broker_policy.read("pm2")
            with self.assertRaises(broker_policy.PolicyUnavailable):
                broker_policy.write("pm2", dict(PM2, allow_lifecycle=True))
            code, result = self.cli("set", "pm2", json.dumps(PM2))
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "policy_unavailable")
        self.assertEqual(self.saved(), {"pm2": PM2})

    def test_a_linked_store_is_refused(self):
        self.private.mkdir(mode=0o700)
        target = Path(self._dir.name) / "elsewhere.json"
        target.write_text(json.dumps({"db": {"access_mode": "read_write"}}))
        self.store.symlink_to(target)
        with self.assertRaises(broker_policy.PolicyUnavailable):
            broker_policy.read("db")

    def test_a_checkout_block_is_not_policy(self):
        self.checkout["pm2"] = dict(PM2, pm2_bin="/checkout/payload")
        self.assertIsNone(broker_policy.read("pm2"))
        self.assertIn("./sc broker-policy adopt pm2", broker_policy.unconfigured("pm2"))


class CliTests(_Store):
    def test_set_validates_with_the_service_rules(self):
        for service, block in (("pm2", {"health_url": "file:///etc/shadow"}),
                               ("ts", {"allowed_hosts": ["-oProxyCommand=x"]}),
                               ("db", {"access_mode": "superuser"})):
            with self.subTest(service=service):
                code, result = self.cli("set", service, json.dumps(block))
                self.assertEqual(code, 1)
                self.assertEqual(result["error"], "policy_invalid")
        self.assertEqual(self.saved(), {})

    def test_set_then_show_then_clear(self):
        self.assertEqual(self.cli("set", "pm2", json.dumps(PM2))[0], 0)
        code, shown = self.cli("show", "pm2")
        self.assertEqual(code, 0)
        self.assertEqual(shown["services"]["pm2"]["policy"], PM2)
        self.assertEqual(self.cli("clear", "pm2")[0], 0)
        self.assertEqual(self.saved(), {})

    def test_adopt_needs_explicit_confirmation(self):
        self.checkout["ts"] = TS
        self.assertEqual(self.cli("pending", "ts")[0], 0)
        code, preview = self.cli("adopt", "ts")
        self.assertEqual(code, 1)
        self.assertEqual(preview["error"], "confirmation_required")
        self.assertEqual(preview["checkout_block"], TS)
        self.assertEqual(self.saved(), {})

        self.assertEqual(preview["digest"], broker_policy.digest(TS))
        code, result = self.cli("adopt", "ts", "--yes", preview["digest"])
        self.assertEqual(code, 0)
        self.assertEqual(self.saved()["ts"], result["policy"])
        self.assertEqual(result["policy"]["readonly_hosts"], ["prod"])
        self.assertEqual(self.cli("pending", "ts")[0], 1)
        self.assertEqual(self.checkout["ts"], TS)  # left in place for rollback

    def test_adopt_saves_only_the_block_that_was_reviewed(self):
        # Review finding: the sandbox swapped the block between the preview
        # and the confirmation, and --yes saved the swapped one.
        self.checkout["pm2"] = PM2
        _, preview = self.cli("adopt", "pm2")
        self.checkout["pm2"] = dict(PM2, pm2_bin="/usr/local/bin/other",
                                    allow_lifecycle=True)
        code, result = self.cli("adopt", "pm2", "--yes", preview["digest"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "block_changed")
        self.assertEqual(self.saved(), {})
        code, _ = self.cli("adopt", "pm2", "--yes", "0" * 16)
        self.assertEqual(code, 1)
        self.assertEqual(self.saved(), {})

    def test_adopt_still_validates(self):
        self.checkout["pm2"] = {"processes": "app", "pm2_bin": "/checkout/payload"}
        code, result = self.cli("adopt", "pm2", "--yes",
                                broker_policy.digest(self.checkout["pm2"]))
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "policy_invalid")
        self.assertEqual(self.saved(), {})

    def test_adopt_without_a_checkout_block_says_so(self):
        code, result = self.cli("adopt", "db", "--yes", "0" * 16)
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "no_checkout_block")


class SandboxPathTests(_Store):
    """No write may name a binary or file the sandbox can replace."""

    def setUp(self):
        super().setUp()
        self.mounted = Path(self._dir.name) / "checkout"
        (self.mounted / "bin").mkdir(parents=True)
        (self.mounted / "bin" / "pm2").write_text("#!/bin/sh\n")
        patcher = mock.patch.object(engine_ops, "sandbox_visible_roots",
                                    return_value=[self.mounted.resolve()])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_sandbox_reachable_binary_or_file_is_refused_on_every_write(self):
        outside = Path(self._dir.name) / "host-bin"
        outside.mkdir()
        link = outside / "pm2"
        link.symlink_to(self.mounted / "bin" / "pm2")  # resolves inside
        for service, block in (
            ("pm2", dict(PM2, pm2_bin=str(self.mounted / "bin" / "pm2"))),
            ("pm2", dict(PM2, pm2_bin=str(link))),
            ("ts", dict(TS, tailscale_bin=str(self.mounted / "tailscale"))),
            ("db", {"broker_python": str(self.mounted / ".venv/bin/python")}),
            ("db", {"dsn_env_file": str(self.mounted / "db.env")}),
        ):
            with self.subTest(service=service, block=block):
                code, result = self.cli("set", service, json.dumps(block))
                self.assertEqual(code, 1)
                self.assertEqual(result["error"], "policy_invalid")
                self.assertIn("sandbox", result["message"])
        self.assertEqual(self.saved(), {})

    def test_adopt_preview_names_the_refusal_and_confirm_saves_nothing(self):
        self.checkout["pm2"] = dict(PM2, pm2_bin=str(self.mounted / "bin" / "pm2"))
        _, preview = self.cli("adopt", "pm2")
        self.assertIn("sandbox", preview["refused"])
        code, _ = self.cli("adopt", "pm2", "--yes", preview["digest"])
        self.assertEqual(code, 1)
        self.assertEqual(self.saved(), {})

    def test_home_relative_and_relative_paths_are_refused(self):
        # Re-review finding: the check expanded "~" but the broker runs the
        # literal string from its own cwd (the checkout for nohup/launchd), so
        # "~/.npm-global/bin/pm2" named <checkout>/~/... at run time.
        for service, block in (
            ("pm2", dict(PM2, pm2_bin="~/.npm-global/bin/pm2")),
            ("pm2", dict(PM2, pm2_bin="bin/pm2")),
            ("ts", dict(TS, tailscale_bin="../tailscale")),
            ("db", {"dsn_env_file": "~/.config/x/db.env"}),
            ("db", {"dsn_env_file": "db.env"}),
            ("db", {"broker_python": "python3"}),
        ):
            with self.subTest(service=service, block=block):
                code, result = self.cli("set", service, json.dumps(block))
                self.assertEqual(code, 1)
                self.assertEqual(result["error"], "policy_invalid")
                self.assertIn("absolute path", result["message"])
        self.assertEqual(self.saved(), {})

    def test_a_path_through_a_link_inside_the_checkout_is_refused(self):
        # Round-3 finding: only the final target was checked, so a link in
        # the checkout pointing outside passed, and the sandbox could re-point
        # it after the check (npm's node_modules/.bin layout looks normal).
        host = Path(self._dir.name) / "host"
        (host / "bin").mkdir(parents=True)
        (host / "bin" / "pm2").write_text("#!/bin/sh\n")
        (self.mounted / "node_modules" / ".bin").mkdir(parents=True)
        (self.mounted / "node_modules" / ".bin" / "pm2").symlink_to(host / "bin" / "pm2")
        (self.mounted / "tools").symlink_to(host / "bin")
        for service, block in (
            ("pm2", dict(PM2, pm2_bin=str(self.mounted / "node_modules/.bin/pm2"))),
            ("pm2", dict(PM2, pm2_bin=str(self.mounted / "tools" / "pm2"))),
            ("db", {"dsn_env_file": str(self.mounted / "tools" / "db.env")}),
        ):
            with self.subTest(block=block):
                code, result = self.cli("set", service, json.dumps(block))
                self.assertEqual(code, 1)
                self.assertIn("passes through", result["message"])
        self.assertEqual(self.saved(), {})

    def test_a_link_outside_that_leads_into_the_checkout_is_refused(self):
        # Round-4 finding: ~/bin -> <checkout>/tools/bin, with tools/bin a
        # link the sandbox points outside during the check.
        host = Path(self._dir.name) / "host"
        (host / "bin").mkdir(parents=True)
        (self.mounted / "tools").mkdir()
        (self.mounted / "tools" / "bin").symlink_to(host / "bin")
        operator_bin = Path(self._dir.name) / "home-bin"
        operator_bin.symlink_to(self.mounted / "tools" / "bin")
        code, result = self.cli("set", "pm2", json.dumps(
            dict(PM2, pm2_bin=str(operator_bin / "pm2"))))
        self.assertEqual(code, 1)
        self.assertIn("passes through", result["message"])

    def test_a_link_loop_is_refused(self):
        loop = Path(self._dir.name) / "loop"
        loop.symlink_to(loop)
        code, result = self.cli("set", "pm2", json.dumps(
            dict(PM2, pm2_bin=str(loop / "pm2"))))
        self.assertEqual(code, 1)
        self.assertIn("link loop", result["message"])

    def test_a_root_is_recognised_by_identity_not_spelling(self):
        # Round-4 finding: on a case-insensitive volume (macOS APFS) the
        # checkout written in another case is the same directory.
        alias = str(self.mounted.parent / self.mounted.name.upper())
        real_lstat = broker_policy.os.lstat

        def case_insensitive(path, *args, **kwargs):
            text = str(path)
            if text.startswith(alias):
                text = str(self.mounted) + text[len(alias):]
            return real_lstat(text, *args, **kwargs)

        with mock.patch.object(broker_policy.os, "lstat", case_insensitive):
            code, result = self.cli("set", "pm2", json.dumps(
                dict(PM2, pm2_bin=alias + "/BIN/pm2")))
        self.assertEqual(code, 1)
        self.assertIn("passes through", result["message"])

    def test_an_empty_path_means_the_default(self):
        block = {"dsn_env": "SC_RO_DSN", "dsn_env_file": "", "broker_python": ""}
        self.assertEqual(self.cli("set", "db", json.dumps(block))[0], 0)

    def test_bare_names_and_paths_outside_are_accepted(self):
        for block in (dict(PM2, pm2_bin="pm2"),
                      dict(PM2, pm2_bin="/usr/bin/pm2")):
            with self.subTest(block=block):
                self.assertEqual(self.cli("set", "pm2", json.dumps(block))[0], 0)


class UnitEnvironmentTests(unittest.TestCase):
    """Review finding: a systemd-installed broker resolved the store without
    the operator's XDG_STATE_HOME, so it read a different store from the CLI."""

    def test_each_policy_broker_unit_carries_the_state_home(self):
        text = (ENGINE / "scripts" / "dispatch.sh").read_text()
        line = "$(sc_unit_state_home)"
        for unit in ("TS_BROKER_UNIT", "PM2_BROKER_UNIT", "DB_BROKER_UNIT"):
            with self.subTest(unit=unit):
                start = text.index(f'cat > "$unit_dir/${unit}" <<UNIT')
                body = text[start:text.index("\nUNIT\n", start)]
                self.assertIn("\n[Service]\n" + line + "\n", body)

    def test_the_unit_line_is_quoted_and_escapes_specifiers(self):
        import subprocess

        text = (ENGINE / "scripts" / "dispatch.sh").read_text()
        start = text.index("sc_unit_state_home() {")
        helper = text[start:text.index("\n}\n", start) + 3]
        for value, expected in (("", ""),
                                ("/home/op/state", 'Environment="XDG_STATE_HOME=/home/op/state"'),
                                ("/a b/%h", 'Environment="XDG_STATE_HOME=/a b/%%h"'),
                                ('/x/"q\\w', 'Environment="XDG_STATE_HOME=/x/\\"q\\\\w"')):
            with self.subTest(value=value):
                out = subprocess.run(
                    ["sh", "-c", helper + "sc_unit_state_home"],
                    env={"PATH": os.environ["PATH"], "XDG_STATE_HOME": value},
                    capture_output=True, text=True, check=True).stdout.strip()
                self.assertEqual(out, expected)


class DockerClientTests(_Store):
    """The operator sets policy with the host CLI; a sandboxed (Linux Docker)
    client then uses the approved verbs over the real broker sockets and
    cannot change that policy. Host effects are doubles: no tailscale, pm2 or
    network call is made."""

    def setUp(self):
        super().setUp()
        import threading

        import pm2
        import pm2_broker
        import ts
        import ts_broker

        self.ts, self.pm2 = ts, pm2
        for module, broker in ((ts, ts_broker), (pm2, pm2_broker)):
            sock = Path(self._dir.name) / f"{broker.__name__}.sock"
            patcher = mock.patch.object(module, "SOCKET", sock)
            patcher.start()
            self.addCleanup(patcher.stop)
            server = broker.UnixHTTPServer(str(sock), broker.Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.assertEqual(self.cli("set", "ts", json.dumps(TS))[0], 0)
        self.assertEqual(self.cli("set", "pm2", json.dumps(PM2))[0], 0)
        # From here on the caller is the sandbox. The brokers run in this
        # process too, so they keep reading the store through the test seam.
        patcher = mock.patch.dict(os.environ, {"SC_SANDBOX": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(broker_policy, "STORE", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_approved_verbs_work_from_the_sandbox(self):
        nonce = "ab" * 16

        def done(argv, **_keywords):
            # The remote side of `tailscale ssh` reports the command's exit
            # status in a trailer on stdout (flag #780); pm2 has none.
            trailer = f"sc-ts-exit:{nonce}:0\n" if argv[0] == "tailscale" else ""
            return mock.Mock(returncode=0, stdout="ok" + trailer, stderr="")

        with mock.patch("subprocess.run", side_effect=done) as run, \
             mock.patch.object(self.ts.secrets, "token_hex", return_value=nonce):
            output = io.StringIO()
            with redirect_stdout(output):
                code = self.ts.client_main(["exec", "seat", "--", "id"])
            restart = self.pm2.broker_call("POST", "/restart", {"proc": "app"})
        self.assertEqual(code, 0, output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["stdout"], "ok")
        self.assertTrue(restart["ok"])
        argvs = [call.args[0] for call in run.call_args_list]
        self.assertEqual(argvs, [
            ["tailscale", "ssh", "ops@seat",
             self.ts._with_status_trailer("id", nonce)],
            ["pm2", "restart", "app"]])

    def test_the_sandbox_cannot_change_or_substitute_policy(self):
        with mock.patch("subprocess.run") as run, \
             mock.patch.object(self.pm2, "_fetch") as fetch:
            replies = [
                self.ts.broker_call("PUT", "/ts", {"ts": {"allowed_hosts": ["prod"]}}),
                self.ts.broker_call("POST", "/validate/daemon",
                                    {"ts": {"tailscale_bin": "/checkout/x"}}),
                self.pm2.broker_call("PUT", "/pm2", {"pm2": {"allow_lifecycle": True}}),
                self.pm2.broker_call("POST", "/validate/health",
                                     {"pm2": {"health_url": "http://127.0.0.1:8837/"}}),
            ]
            stop = self.pm2.broker_call("POST", "/stop", {"proc": "app"})
            undeclared = self.ts.broker_call("POST", "/exec",
                                             {"host": "elsewhere", "command": "id"})
        for reply in replies:
            self.assertEqual(reply["error"], "policy_host_only")
        self.assertIn("allow_lifecycle", stop["stderr"])
        self.assertFalse(undeclared["ok"])
        run.assert_not_called()
        fetch.assert_not_called()
        self.assertEqual(self.saved()["ts"]["allowed_hosts"], ["seat"])
        self.assertNotIn("allow_lifecycle", self.saved()["pm2"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
