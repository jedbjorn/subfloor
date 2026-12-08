#!/usr/bin/env python3
"""Smoke tests for the tailnet broker (api/ts_broker.py + scripts/ts.py).

Stdlib `unittest`, no pytest — matching the engine's no-dependency style and the
sibling tests (test_vm_broker.py). The broker drives a real tailnet via the
tailscale CLI, which no CI box has; so we mock at the subprocess seam
(`ts._run` / `subprocess.run`) and exercise the parts that DO run everywhere: the
verb dispatch + scoping, the JSON shapes the `tailscale` skill depends on, and
the real unix-socket HTTP transport end to end (a live broker on a temp socket,
driven by the same `ts.broker_call` client the in-sandbox server proxies through).

Run:
    python3 tests/test_ts_broker.py
"""
from __future__ import annotations

import errno
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))

import ts  # noqa: E402
import ts_broker  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seat_seam_guard  # noqa: E402

# Every test in this module: no real ssh/scp/virsh/tailscale/dispatcher child
# process and no call on a real broker socket. See tests/seat_seam_guard.py.
seat_seam_guard.install(globals())

SAVED = {
    "ssh_user": "tester",
    "allowed_hosts": ["build-box", "deploy-target"],
    "tailscale_bin": "tailscale",
}

READONLY_SAVED = dict(SAVED, readonly_hosts=["production"])

NONCE_IN_WRAPPER = re.compile(r"sc-ts-exit:([0-9a-f]{32}):")


def remote_shell(status=0, stdout="", stderr="", transport=None, trailer=True):
    """A fake `tailscale ssh` for `subprocess.run`.

    It behaves like a remote login shell that ran the wrapped command: the
    command printed `stdout`/`stderr` and exited `status`, so the status
    trailer for this call's nonce follows on stdout. `transport` is the
    return code of `tailscale ssh` itself (the same as `status` unless
    given); `trailer=False` is a session that never printed one.
    """
    def run(argv, **_keywords):
        found = NONCE_IN_WRAPPER.search(argv[-1])
        out = stdout
        if trailer and found:
            out += f"sc-ts-exit:{found.group(1)}:{status}\n"
        return mock.Mock(returncode=status if transport is None else transport,
                         stdout=out, stderr=stderr)
    return run


def reached(result=None):
    """What `ts._remote` returns for a probe that worked."""
    return result or ts.RemoteResult(0, "ok\n", "", 0)

# A minimal `tailscale status --json` payload.
STATUS_JSON = json.dumps({
    "BackendState": "Running",
    "Self": {"HostName": "cachy", "DNSName": "cachy.tail0.ts.net.",
             "TailscaleIPs": ["100.64.0.1"]},
    "Peer": {
        "k1": {"HostName": "build-box", "DNSName": "build-box.tail0.ts.net.",
               "TailscaleIPs": ["100.64.0.2"], "Online": True},
        "k2": {"HostName": "deploy-target", "DNSName": "deploy-target.tail0.ts.net.",
               "TailscaleIPs": ["100.64.0.3"], "Online": False},
    },
})


class VerbDispatchTests(unittest.TestCase):
    """The verbs operate on the SAVED block + a named host and shape results."""

    def test_exec_returns_exit_stdout_stderr_and_targets_tailscale_ssh(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch("subprocess.run",
                        side_effect=remote_shell(stdout="hello\n")) as run:
            r = ts.do_exec("build-box", "echo hello")
        self.assertEqual(r, {"ok": True, "exit": 0, "stdout": "hello\n", "stderr": ""})
        argv = run.call_args[0][0]
        self.assertEqual(argv[:2], ["tailscale", "ssh"])
        self.assertIn("tester@build-box", argv)

    def test_exec_denies_a_host_outside_allowed_hosts(self):
        # Fail-closed scoping: a host not in allowed_hosts is rejected pre-ssh.
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch("subprocess.run") as run:
            r = ts.do_exec("rogue-host", "whoami")
        self.assertFalse(r["ok"])
        self.assertIn("not in allowed_hosts", r["stderr"])
        run.assert_not_called()

    def test_exec_with_no_allowed_hosts_denies_everything(self):
        with mock.patch.object(ts, "read", return_value={"ssh_user": "tester"}), \
             mock.patch("subprocess.run") as run:
            r = ts.do_exec("build-box", "whoami")
        self.assertFalse(r["ok"])
        self.assertIn("no allowed_hosts", r["stderr"])
        run.assert_not_called()

    def test_every_readonly_command_table_entry_passes(self):
        with mock.patch.object(ts, "read", return_value=READONLY_SAVED), \
             mock.patch("subprocess.run",
                        side_effect=remote_shell(stdout="ok\n")) as run:
            for prefix in ts.READONLY_COMMANDS:
                with self.subTest(prefix=prefix):
                    command = " ".join((*prefix, "target"))
                    r = ts.do_exec("production", command)
                    self.assertTrue(r["ok"], r)
        self.assertEqual(run.call_count, len(ts.READONLY_COMMANDS))

    def test_each_forbidden_character_is_structurally_refused(self):
        with mock.patch.object(ts, "read", return_value=READONLY_SAVED), \
             mock.patch("subprocess.run") as run:
            for character in ts.READONLY_FORBIDDEN_CHARACTERS:
                with self.subTest(character=character):
                    r = ts.do_exec("production", f"uptime {character} whoami")
                    self.assertEqual(r["error"], "readonly_refused")
                    self.assertEqual(
                        r["token"], ts.READONLY_TOKEN_DISPLAY.get(character, character)
                    )
        run.assert_not_called()

    def test_each_forbidden_character_remains_unrestricted_on_allowed_host(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts.secrets, "token_hex", return_value="ab" * 16), \
             mock.patch("subprocess.run", side_effect=remote_shell()) as run:
            for character in ts.READONLY_FORBIDDEN_CHARACTERS:
                with self.subTest(character=character):
                    command = f"uptime {character} whoami"
                    r = ts.do_exec("build-box", command)
                    self.assertTrue(r["ok"])
                    self.assertEqual(
                        run.call_args[0][0][-1],
                        ts._with_status_trailer(command, "ab" * 16))
        self.assertEqual(run.call_count, len(ts.READONLY_FORBIDDEN_CHARACTERS))

    def test_sudo_and_off_table_verb_are_structurally_refused(self):
        with mock.patch.object(ts, "read", return_value=READONLY_SAVED), \
             mock.patch("subprocess.run") as run:
            for command, token in (("sudo uptime", "sudo"), ("reboot", "reboot")):
                with self.subTest(command=command):
                    r = ts.do_exec("production", command)
                    self.assertEqual(r["error"], "readonly_refused")
                    self.assertEqual(r["token"], token)
        run.assert_not_called()

    def test_readonly_subcommand_restrictions_are_enforced(self):
        cases = (
            ("systemctl restart app", "restart"),
            ("journalctl --vacuum-time=1d", "--vacuum-time=1d"),
            ("journalctl --rotate", "--rotate"),
            ("pm2 restart app", "restart"),
            ("pm2 logs app", "logs"),
            ("docker stats", "stats"),
            ("docker restart app", "restart"),
        )
        with mock.patch.object(ts, "read", return_value=READONLY_SAVED), \
             mock.patch("subprocess.run") as run:
            for command, token in cases:
                with self.subTest(command=command):
                    r = ts.do_exec("production", command)
                    self.assertEqual(r["error"], "readonly_refused")
                    self.assertEqual(r["token"], token)
        run.assert_not_called()

    def test_allowed_hosts_only_entry_remains_unrestricted(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch("subprocess.run", side_effect=remote_shell()) as run:
            r = ts.do_exec("build-box", "sudo reboot; now")
        self.assertTrue(r["ok"])
        run.assert_called_once()

    def test_readonly_host_is_implicitly_allowed(self):
        cfg = {"readonly_hosts": ["production"]}
        with mock.patch.object(ts, "read", return_value=cfg), \
             mock.patch("subprocess.run", side_effect=remote_shell()):
            r = ts.do_exec("production", "uptime")
        self.assertTrue(r["ok"])

    def test_exec_empty_command_is_a_clean_error(self):
        with mock.patch.object(ts, "read", return_value=SAVED):
            r = ts.do_exec("build-box", "   ")
        self.assertFalse(r["ok"])
        self.assertIn("empty command", r["stderr"])

    def test_status_summarizes_self_and_peers(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)):
            r = ts.do_status()
        self.assertTrue(r["ok"])
        self.assertEqual(r["backend"], "Running")
        self.assertEqual(r["self"]["host"], "cachy")
        self.assertEqual(r["self"]["dns"], "cachy.tail0.ts.net")  # trailing dot stripped
        hosts = sorted(p["host"] for p in r["peers"])
        self.assertEqual(hosts, ["build-box", "deploy-target"])

    def test_configured_cli_reflects_a_linked_tailnet(self):
        # `./sc ts-broker-up` calls `ts.py configured` to self-skip when unlinked.
        with mock.patch.object(ts, "read", return_value=SAVED):
            self.assertEqual(ts.main(["configured"]), 0)
        with mock.patch.object(ts, "read", return_value=None):
            self.assertEqual(ts.main(["configured"]), 1)


class CheckTests(unittest.TestCase):
    """validate() runs one live check against a CANDIDATE block."""

    def test_auth_passes_when_backend_running(self):
        with mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)):
            r = ts.validate("auth", SAVED)
        self.assertTrue(r["ok"])
        self.assertEqual(r["check"], "auth")

    def test_auth_fails_when_not_logged_in(self):
        stopped = json.dumps({"BackendState": "NeedsLogin", "Self": {}, "Peer": {}})
        with mock.patch.object(ts, "_run", return_value=(True, stopped)):
            r = ts.validate("auth", SAVED)
        self.assertFalse(r["ok"])
        self.assertIn("tailscale up", r["output"])

    def test_peer_flags_a_missing_allowed_host(self):
        cfg = dict(SAVED, allowed_hosts=["build-box", "ghost"])
        with mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)):
            r = ts.validate("peer", cfg)
        self.assertFalse(r["ok"])
        self.assertIn("ghost", r["output"])

    def test_peer_and_ssh_checks_include_implicitly_allowed_readonly_hosts(self):
        cfg = {"readonly_hosts": ["build-box"], "ssh_user": "tester"}
        with mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)):
            peer = ts.validate("peer", cfg)
        self.assertTrue(peer["ok"])
        with mock.patch("subprocess.run", side_effect=remote_shell(stdout="ok\n")) as run:
            ssh = ts.validate("ssh", cfg)
        self.assertTrue(ssh["ok"])
        self.assertIn("tester@build-box", run.call_args[0][0])

    def test_unknown_check_is_none(self):
        self.assertIsNone(ts.validate("nope", SAVED))

    def test_per_host_user_overrides_the_block_default(self):
        cfg = dict(SAVED, ssh_users={"deploy-target": "jedi"})
        self.assertEqual(
            ts._ssh_argv(cfg, "build-box", "id")[2], "tester@build-box")
        self.assertEqual(
            ts._ssh_argv(cfg, "deploy-target", "id")[2], "jedi@deploy-target")
        # A block written before ssh_users existed behaves exactly as before.
        self.assertEqual(
            ts._ssh_argv(SAVED, "deploy-target", "id")[2], "tester@deploy-target")

    def test_exec_uses_the_per_host_user(self):
        cfg = dict(SAVED, ssh_users={"deploy-target": "jedi"})
        with mock.patch.object(ts, "read", return_value=cfg), \
             mock.patch.object(ts.subprocess, "run",
                               side_effect=remote_shell()) as run:
            ts.do_exec("deploy-target", "uptime")
        self.assertIn("jedi@deploy-target", run.call_args[0][0])

    def test_scoped_ssh_check_probes_every_named_host_as_its_own_user(self):
        cfg = dict(SAVED, ssh_users={"deploy-target": "jedi"})
        with mock.patch("subprocess.run", side_effect=remote_shell(stdout="ok\n")) as run:
            result = ts.validate("ssh", cfg, ["build-box", "deploy-target"])
        self.assertTrue(result["ok"])
        self.assertEqual(
            [call.args[0][2] for call in run.call_args_list],
            ["tester@build-box", "jedi@deploy-target"],
        )

    def test_scoped_ssh_check_names_the_host_that_failed(self):
        def fake(cfg, host, command, timeout):
            if host == "build-box":
                return reached()
            return ts.RemoteResult(None, "", "denied", 255)
        with mock.patch.object(ts, "_remote", side_effect=fake):
            result = ts.validate("ssh", SAVED, ["build-box", "deploy-target"])
        self.assertFalse(result["ok"])
        self.assertIn("deploy-target", result["output"])
        self.assertNotIn("'build-box'", result["output"])


class ExitStatusTests(unittest.TestCase):
    """Flag #780: `exit` is the command's own status, carried by a trailer the
    remote side prints, never the return code of `tailscale ssh`. A macOS
    node returns 0 for every command, so that code proves nothing."""

    def exec(self, transport, command="uptime", host="build-box", cfg=SAVED):
        with mock.patch.object(ts, "read", return_value=cfg), \
             mock.patch("subprocess.run", side_effect=transport) as run:
            result = ts.do_exec(host, command)
        return result, run

    def test_status_zero_is_success(self):
        result, _ = self.exec(remote_shell(0, "up 3 days\n"))
        self.assertEqual(
            result, {"ok": True, "exit": 0, "stdout": "up 3 days\n", "stderr": ""})

    def test_non_zero_status_is_a_failure_with_that_status(self):
        result, _ = self.exec(remote_shell(37, "out\n", "err\n"))
        self.assertEqual(
            result, {"ok": False, "exit": 37, "stdout": "out\n", "stderr": "err\n"})

    def test_the_trailer_wins_when_the_transport_returns_zero(self):
        # The Mac case: login(1) swallowed the status, `tailscale ssh` says 0.
        result, _ = self.exec(remote_shell(37, "out\n", transport=0))
        self.assertEqual(
            result, {"ok": False, "exit": 37, "stdout": "out\n", "stderr": ""})

    def test_the_trailer_wins_when_the_transport_returns_non_zero(self):
        result, _ = self.exec(remote_shell(0, "done\n", transport=255))
        self.assertEqual(
            result, {"ok": True, "exit": 0, "stdout": "done\n", "stderr": ""})

    def test_a_missing_trailer_is_never_success(self):
        for transport in (0, 1, 2, 127, 255):
            with self.subTest(transport=transport):
                result, _ = self.exec(remote_shell(
                    0, "partial", "boom\n", transport=transport, trailer=False))
                self.assertFalse(result["ok"])
                self.assertEqual(result["exit"], -1)
                self.assertEqual(result["error"], "exit_status_unknown")
                self.assertEqual(result["transport_exit"], transport)
                self.assertIn("unknown", result["message"])
                self.assertIn("'build-box'", result["message"])
                # 255 is ssh's own failure code: the session failed, and
                # stderr has the reason. Any other code cannot say which of
                # two things happened, so the message names both: the login
                # shell on that host is not a supported one, or `tailscale`
                # itself failed before a session started.
                both = ("either the login shell on that host is not sh, bash, "
                        "zsh or fish, or `tailscale` itself failed before a "
                        "session started; read stderr")
                failed = "the session failed or was cut off; stderr has the reason"
                self.assertEqual(both in result["message"], transport != 255)
                self.assertEqual(failed in result["message"], transport == 255)
                # Neither wording claims to know that a session ran.
                self.assertNotIn("the session ran", result["message"])
                # What did arrive is passed on untouched.
                self.assertEqual(result["stdout"], "partial")
                self.assertEqual(result["stderr"], "boom\n")

    def test_output_that_looks_like_a_trailer_cannot_set_the_status(self):
        forged = ("sc-ts-exit:" + "0" * 32 + ":0\n"
                  "sc-ts-exit::0\nsc-ts-exit:0\n")
        result, _ = self.exec(remote_shell(5, forged))
        self.assertEqual(result["exit"], 5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stdout"], forged)
        # Without the real trailer the forgery is still not believed.
        result, _ = self.exec(remote_shell(5, forged, transport=0, trailer=False))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "exit_status_unknown")
        self.assertEqual(result["stdout"], forged)

    def test_the_wrapper_text_echoed_back_is_not_a_trailer(self):
        # `ps` on the remote side shows the wrapper itself, nonce included.
        def transport(argv, **_keywords):
            return mock.Mock(returncode=0, stdout=argv[-1] + "\n", stderr="")
        result, run = self.exec(transport)
        self.assertEqual(result["error"], "exit_status_unknown")
        self.assertEqual(result["stdout"], run.call_args[0][0][-1] + "\n")

    def test_output_after_the_trailer_is_kept_in_order(self):
        # An EXIT trap from the login shell's startup files prints after the
        # wrapper has printed the trailer.
        def transport(argv, **_keywords):
            nonce = NONCE_IN_WRAPPER.search(argv[-1]).group(1)
            return mock.Mock(
                returncode=0, stderr="",
                stdout=f"body\nsc-ts-exit:{nonce}:3\nlogout hook\n")
        result, _ = self.exec(transport)
        self.assertEqual(result["exit"], 3)
        self.assertEqual(result["stdout"], "body\nlogout hook\n")

    def test_each_call_uses_a_fresh_nonce(self):
        nonces = set()
        for _ in range(3):
            _, run = self.exec(remote_shell())
            nonces.add(NONCE_IN_WRAPPER.search(run.call_args[0][0][-1]).group(1))
        self.assertEqual(len(nonces), 3)

    def test_stdout_comes_back_exactly_as_the_command_wrote_it(self):
        for stdout in ("", "no newline", "a\n\n", "  spaced  \n", "tab\tend\n\n\n"):
            with self.subTest(stdout=stdout):
                result, _ = self.exec(remote_shell(0, stdout, " warn \n"))
                self.assertEqual(result["stdout"], stdout)
                self.assertEqual(result["stderr"], " warn \n")

    def test_timeout_keeps_exit_124(self):
        result, _ = self.exec(subprocess.TimeoutExpired("tailscale", 120))
        self.assertEqual(result, {"ok": False, "exit": 124, "stdout": "",
                                  "stderr": "timed out (>120s)"})

    def test_missing_binary_keeps_exit_127(self):
        result, _ = self.exec(FileNotFoundError(2, "No such file", "tailscale"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["exit"], 127)
        self.assertIn("command not found: tailscale", result["stderr"])

    def test_a_command_too_long_to_send_is_a_normal_failure(self):
        too_long = OSError(errno.E2BIG, "Argument list too long")
        result, _ = self.exec(too_long)
        self.assertEqual(result["exit"], -1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "command_too_long")
        self.assertIn("too long", result["stderr"])
        self.assertEqual(result["stdout"], "")

    def test_the_real_argument_limit_is_reported_not_raised(self):
        # `true` stands in for tailscale; the kernel refuses the argv itself.
        cfg = dict(SAVED, tailscale_bin="true")
        with mock.patch.object(ts, "read", return_value=cfg):
            result = ts.do_exec("build-box", "echo " + "x" * 3_000_000)
        self.assertEqual(result["error"], "command_too_long")
        self.assertEqual(result["exit"], -1)

    def test_a_transport_that_cannot_start_is_a_normal_failure(self):
        result, _ = self.exec(PermissionError(errno.EACCES, "Permission denied"))
        self.assertEqual(result, {
            "ok": False, "exit": -1, "stdout": "",
            "stderr": "exec: could not run tailscale: Permission denied"})
        with mock.patch("subprocess.run",
                        side_effect=OSError(errno.E2BIG, "Argument list too long")):
            probe = ts.validate("ssh", SAVED, ["build-box"])
        self.assertFalse(probe["ok"])
        self.assertIn("too long", probe["output"])

    def test_readonly_refusal_judges_the_callers_command_not_the_wrapper(self):
        # The wrapper is full of characters a read-only host refuses; the
        # table must be applied to what the caller asked for.
        wrapper = ts._with_status_trailer("uptime", "ab" * 16)
        self.assertIsNotNone(ts.readonly_refusal(wrapper))
        result, run = self.exec(
            remote_shell(0, "up\n"), "uptime", "production", READONLY_SAVED)
        self.assertEqual(
            result, {"ok": True, "exit": 0, "stdout": "up\n", "stderr": ""})
        run.assert_called_once()
        result, run = self.exec(
            remote_shell(), "uptime; reboot", "production", READONLY_SAVED)
        self.assertEqual(result["error"], "readonly_refused")
        self.assertEqual(result["token"], ";")
        run.assert_not_called()

    def test_an_undeclared_host_is_still_refused_before_any_transport(self):
        result, run = self.exec(remote_shell(), "uptime", "rogue-host")
        self.assertFalse(result["ok"])
        self.assertIn("not in allowed_hosts", result["stderr"])
        run.assert_not_called()

    def test_the_link_probe_needs_the_remote_status_too(self):
        cases = (
            (remote_shell(0, "ok\n", transport=0), True),
            # A Mac whose command failed still returns 0 from the transport.
            (remote_shell(1, "", "zsh: bad profile\n", transport=0), False),
            # No trailer: exec could not read a status there either.
            (remote_shell(0, "ok\n", transport=0, trailer=False), False),
        )
        for transport, passes in cases:
            with self.subTest(passes=passes), \
                 mock.patch("subprocess.run", side_effect=transport):
                result = ts.validate("ssh", SAVED, ["build-box"])
                self.assertEqual(result["ok"], passes, result)
        # No status came back and the transport did not return 255: the
        # login shell or `tailscale` itself, not an access problem.
        self.assertEqual(result["error"], "exit_status_unknown")
        self.assertIn("login shell", result["output"])
        self.assertIn("`tailscale` itself failed", result["output"])
        self.assertNotIn("SSH ACLs", result["output"])

    def test_a_result_without_a_status_names_both_causes_unless_it_is_255(self):
        # 0 is what a Mac returns for every session. Off a Mac the transport
        # passes the login shell's own status through, so a shell that
        # cannot run the wrapper ends with 1 or 2 - and `tailscale` itself
        # also exits non-zero when it fails before any session (tailscaled
        # not running, no ssh client). The code cannot tell those apart, so
        # exec and the link check say both, in the same words, and point at
        # stderr. Only 255, ssh's own failure code, means the session failed.
        both = ("either the login shell on that host is not sh, bash, zsh or "
                "fish, or `tailscale` itself failed before a session started; "
                "read stderr")
        for transport in (0, 1, 2, 127):
            no_status = remote_shell(0, "", "Unknown operator.\n",
                                     transport=transport, trailer=False)
            with self.subTest(transport=transport), \
                 mock.patch("subprocess.run", side_effect=no_status):
                executed, _ = self.exec(no_status)
                self.assertIn(both, executed["message"])
                result = ts.validate("ssh", SAVED, ["build-box"])
                self.assertFalse(result["ok"])
                self.assertEqual(result.get("error"), "exit_status_unknown")
                self.assertIn(both, result["output"])
                self.assertNotIn("connected", result["output"])
                self.assertNotIn("SSH ACLs", result["output"])
                with mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)):
                    report = ts.verify_link(SAVED, ["build-box"])
                ssh = {item["check"]: item for item in report["checks"]}["ssh"]
                self.assertEqual(ssh["error"], "exit_status_unknown")
                for text in ("`tailscale` itself failed before a session",
                             "login shell", "sh, bash, zsh or fish"):
                    self.assertIn(text, ssh["next"])
                self.assertNotIn("tailnet policy", ssh["next"])
        failed = remote_shell(0, "", "denied\n", transport=255, trailer=False)
        with mock.patch("subprocess.run", side_effect=failed):
            executed, _ = self.exec(failed)
            self.assertIn("the session failed or was cut off; stderr has the "
                          "reason", executed["message"])
            self.assertNotIn("login shell", executed["message"])
            result = ts.validate("ssh", SAVED, ["build-box"])
            self.assertNotIn("error", result)
            self.assertIn("SSH ACLs", result["output"])
            self.assertNotIn("login shell", result["output"])
            with mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)):
                report = ts.verify_link(SAVED, ["build-box"])
            ssh = {item["check"]: item for item in report["checks"]}["ssh"]
            self.assertNotIn("error", ssh)
            self.assertIn("tailnet policy", ssh["next"])
            self.assertNotIn("login shell", ssh["next"])

    def test_the_ssh_check_always_returns_three_values(self):
        # (passed, output, error code): `validate` unpacks all three, and the
        # annotation says so. With no host declared it used to return two.
        nothing = ts._check_ssh({})
        self.assertEqual(len(nothing), 3)
        self.assertEqual(nothing[0], False)
        self.assertIsNone(nothing[2])
        self.assertIn("nothing to probe", nothing[1])
        self.assertEqual(
            ts.validate("ssh", {}),
            {"ok": False, "output": nothing[1], "check": "ssh"})
        with mock.patch.object(ts, "_remote", return_value=reached()):
            self.assertEqual(len(ts._check_ssh(SAVED)), 3)
        refused = remote_shell(0, "", "denied\n", transport=255, trailer=False)
        with mock.patch("subprocess.run", side_effect=refused):
            self.assertEqual(len(ts._check_ssh(SAVED, ["build-box"])), 3)

    def test_a_refused_session_is_still_an_access_problem_for_the_link_probe(self):
        refused = remote_shell(0, "", "tailscale: access denied\n",
                               transport=255, trailer=False)
        with mock.patch("subprocess.run", side_effect=refused):
            result = ts.validate("ssh", SAVED, ["build-box"])
        self.assertFalse(result["ok"])
        self.assertNotIn("error", result)
        self.assertIn("SSH ACLs", result["output"])
        self.assertIn("access denied", result["output"])

    def test_the_link_report_names_the_login_shell_within_its_output_limit(self):
        # verify_link keeps 400 characters of a check's output; the cause and
        # the supported shells must survive that, with their own next step.
        banner = remote_shell(0, "Welcome to tcsh\n" * 60, transport=0,
                              trailer=False)
        with mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)), \
             mock.patch("subprocess.run", side_effect=banner):
            report = ts.verify_link(SAVED, ["build-box"])
        self.assertFalse(report["passed"])
        ssh = {item["check"]: item for item in report["checks"]}["ssh"]
        self.assertEqual(ssh["error"], "exit_status_unknown")
        self.assertLessEqual(len(ssh["output"]), 400)
        for text in ("login shell", "sh, bash, zsh or fish",
                     "`tailscale` itself failed before a session"):
            self.assertIn(text, ssh["output"])
            self.assertIn(text, ssh["next"])
        self.assertNotIn("tailnet policy", ssh["next"])
        # An access failure keeps the access advice.
        refused = remote_shell(0, "", "denied\n", transport=255, trailer=False)
        with mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)), \
             mock.patch("subprocess.run", side_effect=refused):
            report = ts.verify_link(SAVED, ["build-box"])
        ssh = {item["check"]: item for item in report["checks"]}["ssh"]
        self.assertNotIn("error", ssh)
        self.assertIn("tailnet policy", ssh["next"])

    def test_the_link_probe_reports_timeout_and_missing_binary(self):
        for error, text in (
            (subprocess.TimeoutExpired("tailscale", 20), "timed out (>20s)"),
            (FileNotFoundError(2, "No such file", "tailscale"),
             "command not found: tailscale"),
        ):
            with self.subTest(text=text), \
                 mock.patch("subprocess.run", side_effect=error):
                result = ts.validate("ssh", SAVED, ["build-box"])
                self.assertFalse(result["ok"])
                self.assertIn(text, result["output"])


class OptionShapedCommandTests(unittest.TestCase):
    """Flag #806: the ssh client that `tailscale ssh` runs keeps reading
    options after the destination, so a command that begins with a dash was
    taken as an option of the HOST's ssh client. No element after `ssh` may
    begin with a dash, whatever the caller sends."""

    COMMANDS = ("-V", "-oProxyCommand=x", "-F/tmp/x", "--", "-", " -V",
                "\t-oProxyCommand=x", "\n-V", "-- -V", "-V; true")

    def assert_no_option(self, argv):
        self.assertEqual(argv[:3], ["tailscale", "ssh", "tester@build-box"])
        self.assertEqual(len(argv), 4)
        for element in argv[2:]:
            self.assertNotEqual(element.lstrip()[:1], "-", argv)

    def test_exec_never_puts_the_command_at_the_start_of_an_argv_element(self):
        for command in self.COMMANDS:
            with self.subTest(command=command), \
                 mock.patch.object(ts, "read", return_value=SAVED), \
                 mock.patch.object(ts.secrets, "token_hex", return_value="ab" * 16), \
                 mock.patch("subprocess.run", side_effect=remote_shell(127)) as run:
                result = ts.do_exec("build-box", command)
                run.assert_called_once()
                argv = run.call_args[0][0]
                self.assert_no_option(argv)
                # The command still goes to the remote side, unchanged.
                self.assertEqual(
                    argv[3], ts._with_status_trailer(command, "ab" * 16))
                self.assertEqual(result["exit"], 127)

    def test_the_wrapper_starts_with_fixed_text_for_any_command(self):
        for command in (*self.COMMANDS, "", "'", "\\", "\x00"):
            with self.subTest(command=command):
                wrapped = ts._with_status_trailer(command, "ab" * 16)
                self.assertTrue(wrapped.startswith('test -z "$FISH_VERSION" && eval '))

    def test_the_argv_builder_refuses_a_remote_string_that_begins_with_a_dash(self):
        # The rule is held where the argv is built, for a caller that does
        # not go through the wrapper.
        for remote in self.COMMANDS:
            with self.subTest(remote=remote):
                with self.assertRaises(ts.ArgvRefused):
                    ts._ssh_argv(SAVED, "build-box", remote)
        self.assert_no_option(ts._ssh_argv(SAVED, "build-box", "echo -V"))

    def test_the_argv_builder_refuses_an_option_shaped_host_or_user(self):
        for cfg, host in (
            ({"allowed_hosts": ["-oFoo"]}, "-oFoo"),
            ({"allowed_hosts": ["h"], "ssh_user": "-oFoo"}, "h"),
            ({"allowed_hosts": ["h"], "ssh_users": {"h": "-oProxyCommand=x"}}, "h"),
        ):
            with self.subTest(cfg=cfg):
                with self.assertRaises(ts.ArgvRefused):
                    ts._ssh_argv(cfg, host, "echo ok")

    def test_the_link_probe_gets_the_same_refusal(self):
        cfg = {"allowed_hosts": ["h"], "ssh_users": {"h": "-oProxyCommand=x"}}
        with mock.patch("subprocess.run") as run:
            result = ts.validate("ssh", cfg, ["h"])
        self.assertFalse(result["ok"])
        self.assertIn("not a valid name", result["output"])
        run.assert_not_called()

    def test_a_refusal_from_the_argv_builder_is_a_normal_exec_failure(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "_with_status_trailer", return_value="-V"), \
             mock.patch("subprocess.run") as run:
            result = ts.do_exec("build-box", "uptime")
        self.assertEqual(result["exit"], -1)
        self.assertFalse(result["ok"])
        self.assertIn("ssh option", result["stderr"])
        run.assert_not_called()


class WrapperInRealShellTests(unittest.TestCase):
    """The wrapped command, run by each login shell the hosts use. The fake
    transport hands the string to a local shell exactly as the remote side
    does (`<shell> -c <string>`) and then returns 0 whatever happened, the
    way a macOS node does."""

    SHELLS = ("sh", "bash", "zsh", "fish", "dash")
    SAME = object()
    # (command, exit status). None: a syntax error, some non-zero status.
    # stdout is compared with what the same shell prints for the bare command.
    CASES = (
        ("true", 0),
        ("false", 1),
        ("exit 37", 37),
        ('sh -c "exit 37"', 37),
        ("echo out; echo err 1>&2; exit 3", 3),
        ("printf 'no newline'", 0),
        # Quotes and backslashes; fish and sh read 'a\\b' differently, and
        # each must read it as it does for the bare command.
        ("printf '%s\\n' \"it's\" 'a\\\\b' c\\\\d 'two  spaces'", 0),
        ("printf 'line one\\n'\nprintf 'line two\\n'\nexit 4", 4),
        ("exec sh -c 'exit 9'", 9),
        ("sh -c 'kill -9 $$'", 137),
        ("printf 'sc-ts-exit:" + "0" * 32 + ":0\\n'; exit 5", 5),
        ("printf '%s' unterminated '", None),
        ("# only a comment", 0),
        ("cat", 0),
    )
    # Shell options, traps and pipeline status the command sets itself, in
    # POSIX syntax. SAME: whatever this shell does with the bare command,
    # status included (dash has no ERR trap, an old sh no pipefail). fish
    # reads none of this as sh does, so every case is SAME there.
    OPTION_CASES = (
        ("set -e; false; echo reached", 1),
        ("set -e; cd /nonexistent-directory; echo reached", SAME),
        ("f() { false; }; set -e; f; echo reached", 1),
        ("set -euo pipefail; false | true; echo reached", SAME),
        ("set -o pipefail; false | true; echo \"$?\"", SAME),
        ("false | true; echo \"$?\"", 0),
        ("trap 'echo trapped' ERR; false; echo after", SAME),
        ("trap 'echo bye' EXIT; exit 3", 3),
        ("echo \"$?\"", 0),
        ("return 3", SAME),
    )

    @staticmethod
    def bare(shell, command):
        return subprocess.run([shell, "-c", command], capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=30)

    def run_in(self, shell, command):
        real_run = subprocess.run

        def transport(argv, **_keywords):
            done = real_run([shell, "-c", argv[-1]], capture_output=True,
                            text=True, stdin=subprocess.DEVNULL, timeout=30)
            return mock.Mock(returncode=0, stdout=done.stdout, stderr=done.stderr)
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch("subprocess.run", side_effect=transport):
            return ts.do_exec("build-box", command)

    def test_every_case_in_every_available_shell(self):
        available = [name for name in self.SHELLS if shutil.which(name)]
        self.assertIn("sh", available)
        for shell in available:
            for command, status in (*self.CASES, *self.OPTION_CASES):
                if shell == "fish" and (command, status) in self.OPTION_CASES:
                    status = self.SAME
                with self.subTest(shell=shell, command=command):
                    result = self.run_in(shell, command)
                    bare = self.bare(shell, command)
                    self.assertNotIn("error", result, result)
                    if status is self.SAME:
                        status = bare.returncode
                    if status is None:
                        self.assertNotEqual(result["exit"], 0)
                    else:
                        self.assertEqual(result["exit"], status, result)
                    self.assertEqual(result["ok"], status == 0)
                    self.assertEqual(result["stdout"], bare.stdout)

    def test_errexit_stops_the_command_where_it_stopped_bare(self):
        # The wrapper once ran the command inside `a && eval ... || b`, where
        # a shell ignores `set -e`: a failing build ran on into its tests and
        # the last command's status was reported.
        for shell in ("sh", "bash", "zsh", "dash"):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                result = self.run_in(shell, "set -e; false; echo reached")
                self.assertEqual(
                    (result["ok"], result["exit"], result["stdout"]),
                    (False, 1, ""))

    def test_the_command_sees_the_shell_state_the_bare_command_saw(self):
        # sh/bash/zsh run the command in a subshell of the same shell: status,
        # positional parameters, shell name and nesting depth are unchanged.
        probe = 'echo "$? $# $0 ${SHLVL:-unset}"'
        for shell in ("sh", "bash", "zsh", "dash"):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                self.assertEqual(self.run_in(shell, probe)["stdout"],
                                 self.bare(shell, probe).stdout)

    def test_fish_runs_the_command_in_a_child_with_the_same_login_state(self):
        if not shutil.which("fish"):
            self.skipTest("fish is not installed")
        probe = "status is-login; echo $status"
        for flags in (["-c"], ["-l", "-c"]):
            with self.subTest(flags=flags):
                bare = subprocess.run(
                    ["fish", *flags, probe], capture_output=True, text=True,
                    stdin=subprocess.DEVNULL, timeout=30)
                wrapped = subprocess.run(
                    ["fish", *flags, ts._with_status_trailer(probe, "ab" * 16)],
                    capture_output=True, text=True,
                    stdin=subprocess.DEVNULL, timeout=30)
                status, stdout = ts._split_status_trailer(wrapped.stdout, "ab" * 16)
                self.assertEqual(status, 0)
                self.assertEqual(stdout, bare.stdout)

    def test_a_shell_that_cannot_run_the_wrapper_is_status_unknown(self):
        # Stands in for csh, nushell and the like: it prints an error and no
        # trailer. `false -c <wrapper>` ignores its arguments and exits 1.
        result = self.run_in("false", "true")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "exit_status_unknown")

    def test_shell_word_round_trips_through_every_available_shell(self):
        text = "a 'b' \"c\" \\ \\\\ \\' $HOME `x` ;|&<>(){}[]*?!~#\n\ttail\\"
        for shell in self.SHELLS:
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                done = subprocess.run(
                    [shell, "-c", "printf %s " + ts._shell_word(text)],
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(done.stdout, text)


class SocketTransportTests(unittest.TestCase):
    """A live broker on a temp socket, driven by the real broker_call client —
    proves the unix-socket HTTP transport the container relies on actually works."""

    def setUp(self):
        self.sock = Path(__file__).resolve().parent / "_test_ts_broker.sock"
        self._orig_socket = ts.SOCKET
        ts.SOCKET = self.sock  # both server (ts_broker path) + client read this
        self.srv = ts_broker.UnixHTTPServer(str(self.sock), ts_broker.Handler)
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        ts.SOCKET = self._orig_socket
        self.sock.unlink(missing_ok=True)

    def test_health(self):
        r = ts.broker_call("GET", "/health")
        self.assertEqual(r, {"ok": True, "service": "ts-broker"})

    def test_unknown_route_is_404_shaped(self):
        r = ts.broker_call("GET", "/nope")
        self.assertFalse(r["ok"])

    def test_validate_runs_against_the_saved_policy(self):
        # The in-sandbox server proxies validate through exactly this path.
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)) as run:
            r = ts.broker_call("POST", "/validate/auth", {})
        self.assertTrue(r["ok"])
        self.assertEqual(r["check"], "auth")
        self.assertEqual(run.call_args[0][0][0], "tailscale")

    def test_validate_refuses_a_candidate_block_and_runs_nothing(self):
        # Flag #789: the candidate's tailscale_bin was executed on the host.
        candidate = dict(SAVED, tailscale_bin="/checkout/payload")
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "_run") as run:
            r = ts.broker_call("POST", "/validate/daemon", {"ts": candidate})
        self.assertEqual(r["error"], "policy_host_only")
        run.assert_not_called()

    def test_validate_without_a_policy_runs_nothing(self):
        with mock.patch.object(ts, "read", return_value=None), \
             mock.patch.object(ts.broker_policy, "checkout_block", return_value=None), \
             mock.patch.object(ts, "_run") as run:
            r = ts.broker_call("POST", "/validate/daemon", {})
        self.assertFalse(r["ok"])
        self.assertIn("./sc ts init", r["output"])
        run.assert_not_called()

    def test_verbs_without_a_policy_run_nothing_and_name_the_adopt_step(self):
        # A pre-#479 instance.json block is not policy until the operator
        # confirms it, however the sandbox has edited it.
        with mock.patch.object(ts, "read", return_value=None), \
             mock.patch.object(ts.broker_policy, "checkout_block", return_value=SAVED), \
             mock.patch("subprocess.run") as run, \
             mock.patch.object(ts, "_run") as status_run:
            exec_reply = ts.broker_call(
                "POST", "/exec", {"host": "build-box", "command": "id"})
            status_reply = ts.broker_call("GET", "/status")
        run.assert_not_called()
        status_run.assert_not_called()
        self.assertIn("./sc broker-policy adopt ts", exec_reply["stderr"])
        self.assertIn("./sc broker-policy adopt ts", status_reply["output"])

    def test_exec_round_trips_over_the_socket(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch("subprocess.run",
                        side_effect=remote_shell(2, "out", "err")):
            r = ts.broker_call("POST", "/exec",
                               {"host": "build-box", "command": "exit 2"})
        self.assertEqual(r["exit"], 2)
        self.assertEqual(r["stdout"], "out")
        self.assertEqual(r["stderr"], "err")

    def test_readonly_refusal_round_trips_over_the_socket(self):
        with mock.patch.object(ts, "read", return_value=READONLY_SAVED), \
             mock.patch("subprocess.run") as run:
            r = ts.broker_call(
                "POST", "/exec", {"host": "production", "command": "uptime\nreboot"}
            )
        self.assertEqual(r["error"], "readonly_refused")
        self.assertEqual(r["token"], r"\n")
        run.assert_not_called()

    def test_status_round_trips_over_the_socket(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)):
            r = ts.broker_call("GET", "/status")
        self.assertTrue(r["ok"])
        self.assertEqual(r["backend"], "Running")

    def test_put_is_refused_and_writes_nothing(self):
        # Flag #789: a sandbox caller set the policy (and the binary) here.
        with mock.patch.object(ts, "write") as write:
            r = ts.broker_call("PUT", "/ts", {"ts": dict(SAVED)})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "policy_host_only")
        self.assertIn("./sc ts init", r["message"])
        write.assert_not_called()
        self.assertTrue(ts.broker_call("GET", "/health")["ok"])

    def test_a_fault_in_a_get_route_is_still_json(self):
        with mock.patch.object(ts, "do_status", side_effect=RuntimeError("boom")):
            r = ts.broker_call("GET", "/status")
        self.assertFalse(r["ok"])
        self.assertIn("boom", r["error"])

    def test_validate_passes_the_host_scope_through(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch("subprocess.run", side_effect=remote_shell(stdout="ok\n")) as run:
            r = ts.broker_call(
                "POST", "/validate/ssh", {"hosts": ["deploy-target"]},
            )
        self.assertTrue(r["ok"])
        self.assertEqual(run.call_count, 1)
        self.assertIn("tester@deploy-target", run.call_args[0][0])

    def test_broker_call_raises_when_nothing_listens(self):
        ts.SOCKET = self.sock.with_name("_absent.sock")
        with self.assertRaises(ConnectionError):
            ts.broker_call("GET", "/health")


class ClientTests(unittest.TestCase):
    def setUp(self):
        # No client test may start a real broker or run the real tailscale
        # CLI: both seams fail loudly unless a test replaces them.
        for name in ("_dispatch_broker_up", "_run", "_remote"):
            patcher = mock.patch.object(
                ts, name, side_effect=AssertionError(f"unexpected real {name}")
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(ts.os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        ts.os.environ.pop("SC_SANDBOX", None)

    def _run(self, argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = ts.client_main(argv)
        return code, json.loads(output.getvalue())

    def _passing(self):
        """Every validator passes, recording (check, hosts) per call."""
        calls = []

        def fake(check, cfg, hosts=None):
            calls.append((check, list(hosts or [])))
            return {"ok": True, "output": "fine", "check": check}

        return calls, mock.patch.object(ts, "validate", side_effect=fake)

    def test_a_sandboxed_client_never_claims_a_tailnet_is_linked(self):
        # The sandbox cannot read the host policy, so a dead socket is either
        # case; the reply must not assert one.
        ts.os.environ["SC_SANDBOX"] = "1"
        with mock.patch.object(ts.broker_policy, "STORE", None), \
             mock.patch.object(ts, "broker_call", side_effect=ConnectionError("down")):
            code, result = self._run(["status"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "broker_unreachable")
        self.assertIn("either no tailnet policy is set", result["message"])
        self.assertNotIn("a tailnet is linked", result["message"])

    def test_status_calls_the_broker(self):
        response = {"ok": True, "backend": "Running", "self": {}, "peers": []}
        with mock.patch.object(ts, "broker_call", return_value=response) as call:
            code, result = self._run(["status"])
        self.assertEqual(code, 0)
        self.assertEqual(result, response)
        call.assert_called_once_with("GET", "/status")

    def test_exec_calls_the_broker_with_command_after_separator(self):
        response = {"ok": True, "exit": 0, "stdout": "up", "stderr": ""}
        with mock.patch.object(ts, "broker_call", return_value=response) as call:
            code, result = self._run(["exec", "production", "--", "uptime"])
        self.assertEqual(code, 0)
        self.assertEqual(result, response)
        call.assert_called_once_with(
            "POST", "/exec", {"host": "production", "command": "uptime"}
        )

    # -- status: nothing linked vs broker down ------------------------------

    def test_status_with_nothing_linked_says_so_instead_of_broker_down(self):
        with mock.patch.object(ts, "read", return_value=None), \
             mock.patch.object(ts, "broker_call", side_effect=ConnectionError("x")):
            code, result = self._run(["status"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "ts_not_linked")
        self.assertIn("./sc ts init", result["message"])
        self.assertNotIn("ts-broker-up", result["message"])

    def test_status_with_a_linked_tailnet_and_no_broker_names_the_start(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "broker_call", side_effect=ConnectionError("x")):
            code, result = self._run(["exec", "build-box", "--", "uptime"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "broker_unreachable")
        self.assertEqual(result["operation"], "exec")
        self.assertEqual(result["start_command"], "./sc ts-broker-up")

    # -- init ---------------------------------------------------------------

    def test_init_preserves_unspecified_values_and_reports_broker_health(self):
        current = {"ssh_user": "ops", "allowed_hosts": ["build-box"]}
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write") as write, \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}):
            code, result = self._run([
                "init", "--readonly-host", "production",
                "--tailscale-bin", "/bin/ts", "--no-verify",
            ])
        expected = {
            "ssh_user": "ops",
            "allowed_hosts": ["build-box"],
            "readonly_hosts": ["production"],
            "tailscale_bin": "/bin/ts",
        }
        self.assertEqual(code, 0)
        write.assert_called_once_with(expected)
        self.assertEqual(result["ts"], expected)
        self.assertFalse(result["verified"])
        self.assertTrue(result["broker"]["ready"])
        self.assertEqual(result["broker"]["start_command"], "./sc ts-broker-up")

    def test_no_verify_init_reports_how_to_start_a_down_broker(self):
        # The save-only form: nothing is tested and nothing is started.
        with mock.patch.object(ts, "read", return_value=None), \
             mock.patch.object(ts, "write"), \
             mock.patch.object(ts, "broker_call", side_effect=ConnectionError("down")):
            code, result = self._run(["init", "--no-verify"])
        self.assertEqual(code, 0)
        self.assertFalse(result["broker"]["ready"])
        self.assertEqual(result["broker"]["start_command"], "./sc ts-broker-up")

    def test_init_writes_the_host_store_and_leaves_instance_json_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "instance.json"
            store = Path(directory) / "broker-policy.json"
            vm_block = {"domain": "dev-vm", "snapshot": "clean"}
            initial = {"port": 8837, "dev_port": 4173, "vm": vm_block,
                       "ts": {"allowed_hosts": ["stale"]}}
            config.write_text(json.dumps(initial) + "\n")
            store.write_text(json.dumps({"pm2": {"processes": ["app"]}}))
            with mock.patch.object(ts.ports, "CONFIG", config), \
                 mock.patch.object(ts.broker_policy, "STORE", store), \
                 mock.patch.object(ts, "broker_call", side_effect=ConnectionError("down")):
                code, result = self._run([
                    "init", "--ssh-user", "ops", "--readonly-host", "production",
                    "--no-verify",
                ])
            written = json.loads(config.read_text())
            policy = json.loads(store.read_text())
        self.assertEqual(code, 0)
        self.assertEqual(written, initial)
        self.assertEqual(policy["ts"], result["ts"])
        self.assertEqual(policy["pm2"], {"processes": ["app"]})
        self.assertEqual(result["ts"]["readonly_hosts"], ["production"])

    def test_init_adds_to_the_saved_hosts_instead_of_replacing_them(self):
        # Issue #1598: `init --ssh-user jedi --allowed-host mac-test` dropped
        # every host already declared.
        current = {"ssh_user": "jed", "allowed_hosts": ["dev"],
                   "readonly_hosts": ["blade"], "tailscale_bin": "tailscale"}
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write") as write, \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}):
            code, result = self._run(
                ["init", "--allowed-host", "jedi@mac-test", "--no-verify"])
        self.assertEqual(code, 0)
        block = write.call_args[0][0]
        self.assertEqual(block["allowed_hosts"], ["dev", "mac-test"])
        self.assertEqual(block["readonly_hosts"], ["blade"])
        self.assertEqual(block["ssh_user"], "jed")
        self.assertEqual(block["ssh_users"], {"mac-test": "jedi"})
        self.assertEqual(result["hosts"]["added"], ["mac-test"])
        self.assertEqual(result["hosts"]["kept"], ["dev", "blade"])
        self.assertEqual(result["hosts"]["removed"], [])

    def test_replace_hosts_keeps_the_wholesale_form_and_reports_the_drop(self):
        current = {"ssh_user": "jed", "allowed_hosts": ["dev", "old"],
                   "readonly_hosts": ["blade"], "ssh_users": {"old": "x"}}
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write") as write, \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}):
            code, result = self._run([
                "init", "--allowed-host", "dev", "--replace-hosts", "--no-verify"])
        self.assertEqual(code, 0)
        block = write.call_args[0][0]
        self.assertEqual(block["allowed_hosts"], ["dev"])
        self.assertEqual(block["readonly_hosts"], ["blade"])  # not named: kept
        self.assertNotIn("ssh_users", block)  # pruned with its host
        self.assertEqual(result["hosts"]["removed"], ["old"])

    def test_init_refuses_to_name_a_readonly_host_as_allowed(self):
        current = {"ssh_user": "jed", "allowed_hosts": ["seat"],
                   "readonly_hosts": ["prod"]}
        for argv in (
            ["init", "--allowed-host", "root@prod"],
            ["init", "--allowed-host", "prod", "--replace-hosts"],
            ["init", "--allowed-host", "new", "--allowed-host", "root@prod",
             "--ssh-user", "other", "--no-verify"],
            ["add-host", "root@prod"],
        ):
            with self.subTest(argv=argv), \
                 mock.patch.object(ts, "read", return_value=current), \
                 mock.patch.object(ts, "write") as write:
                code, result = self._run(argv)
                self.assertEqual(code, 1)
                self.assertEqual(result["error"], "host_is_readonly")
                self.assertEqual(result["host"], "prod")
                self.assertIn("nothing was saved", result["message"])
                # A refused change changes NOTHING: no list, no per-host
                # user, no ssh_user, no other host named beside it.
                write.assert_not_called()

    def test_naming_an_allowed_host_readonly_tightens_it(self):
        current = {"ssh_user": "jed", "allowed_hosts": ["dev", "blade"]}
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write") as write, \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}):
            self._run(["init", "--readonly-host", "blade", "--no-verify"])
        block = write.call_args[0][0]
        self.assertEqual(block["allowed_hosts"], ["dev"])
        self.assertEqual(block["readonly_hosts"], ["blade"])

    # -- add-host / remove-host ---------------------------------------------

    def test_add_host_keeps_every_other_host_and_verifies_only_the_new_one(self):
        current = {"ssh_user": "jed", "allowed_hosts": ["dev"],
                   "readonly_hosts": ["blade"], "tailscale_bin": "tailscale"}
        calls, passing = self._passing()
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write") as write, \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}), \
             passing:
            code, result = self._run(["add-host", "jedi@mac-test"])
        self.assertEqual(code, 0)
        block = write.call_args[0][0]
        self.assertEqual(block["allowed_hosts"], ["dev", "mac-test"])
        self.assertEqual(block["readonly_hosts"], ["blade"])
        self.assertEqual(block["ssh_users"], {"mac-test": "jedi"})
        self.assertTrue(result["verified"])
        self.assertEqual(
            calls,
            [(check, ["mac-test"]) for check in ts.CHECKS],
        )

    def test_add_host_readonly_declares_the_diagnostic_tier(self):
        _, passing = self._passing()
        with mock.patch.object(ts, "read", return_value={"ssh_user": "jed"}), \
             mock.patch.object(ts, "write") as write, \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}), \
             passing:
            code, _ = self._run(["add-host", "blade", "--readonly"])
        self.assertEqual(code, 0)
        self.assertEqual(write.call_args[0][0]["readonly_hosts"], ["blade"])
        self.assertEqual(write.call_args[0][0]["allowed_hosts"], [])

    def test_add_host_refuses_to_loosen_a_readonly_host(self):
        current = {"ssh_user": "jed", "readonly_hosts": ["blade"]}
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write") as write:
            code, result = self._run(["add-host", "blade"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "host_is_readonly")
        write.assert_not_called()

    def test_remove_host_drops_one_host_and_its_user(self):
        current = {"ssh_user": "jed", "allowed_hosts": ["dev", "mac-test"],
                   "readonly_hosts": ["blade"], "ssh_users": {"mac-test": "jedi"}}
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write") as write, \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}):
            code, result = self._run(["remove-host", "mac-test"])
        self.assertEqual(code, 0)
        block = write.call_args[0][0]
        self.assertEqual(block["allowed_hosts"], ["dev"])
        self.assertEqual(block["readonly_hosts"], ["blade"])
        self.assertNotIn("ssh_users", block)
        self.assertEqual(result["hosts"]["removed"], ["mac-test"])

    def test_remove_host_of_an_undeclared_host_changes_nothing(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "write") as write:
            code, result = self._run(["remove-host", "ghost"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "host_not_declared")
        write.assert_not_called()

    def test_a_malformed_host_is_refused_before_any_write(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "write") as write:
            code, result = self._run(["add-host", "jedi@"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "host_invalid")
        write.assert_not_called()

    # -- link-time verification ---------------------------------------------

    def test_init_starts_a_down_broker_and_verifies_the_link(self):
        health = iter([ConnectionError("down"), {"ok": True}])

        def broker(method, path, body=None, timeout=130):
            value = next(health)
            if isinstance(value, Exception):
                raise value
            return value

        calls, passing = self._passing()
        with mock.patch.object(ts, "read", return_value=None), \
             mock.patch.object(ts, "write"), \
             mock.patch.object(ts, "broker_call", side_effect=broker), \
             mock.patch.object(
                 ts, "_dispatch_broker_up", return_value=(True, "up")) as up, \
             passing:
            code, result = self._run(
                ["init", "--ssh-user", "ops", "--allowed-host", "build-box"])
        self.assertEqual(code, 0)
        up.assert_called_once_with()
        self.assertTrue(result["broker"]["ready"])
        self.assertTrue(result["broker"]["started"])
        self.assertTrue(result["verified"])
        self.assertEqual([c for c, _ in calls], list(ts.CHECKS))

    def test_a_failed_check_is_reported_per_check_with_the_next_command(self):
        def fake(check, cfg, hosts=None):
            return {"ok": check != "auth", "output": "NeedsLogin", "check": check}

        with mock.patch.object(ts, "read", return_value=None), \
             mock.patch.object(ts, "write") as write, \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}), \
             mock.patch.object(ts, "validate", side_effect=fake):
            code, result = self._run(
                ["init", "--ssh-user", "ops", "--allowed-host", "build-box"])
        self.assertEqual(code, 1)
        write.assert_called_once()  # saved, and the result says so
        self.assertEqual(result["error"], "ts_verify_failed")
        self.assertTrue(result["saved"])
        self.assertIn("IS saved", result["message"])
        by_name = {item["check"]: item for item in result["verify"]["checks"]}
        self.assertTrue(by_name["daemon"]["ok"])
        self.assertFalse(by_name["auth"]["ok"])
        self.assertIn("tailscale up", by_name["auth"]["next"])
        # One cause, reported once: the dependents are skipped, not re-failed.
        self.assertTrue(by_name["peer"]["skipped"])
        self.assertTrue(by_name["ssh"]["skipped"])

    def test_init_naming_no_host_checks_the_broker_only_and_says_so(self):
        # `ts init --ssh-user X` used to probe every declared host, machines
        # in real use included, 20s each; one sleeping host failed it.
        current = {"ssh_user": "old", "allowed_hosts": ["seat"],
                   "readonly_hosts": ["prod", "asleep"]}
        calls, passing = self._passing()
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write"), \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}) as broker, \
             passing:
            code, result = self._run(["init", "--ssh-user", "ops"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])  # nothing on the tailnet was probed
        broker.assert_called_once_with("GET", "/health", timeout=5)
        self.assertTrue(result["broker"]["ready"])
        self.assertEqual(result["verify"]["checks"], [])
        self.assertIn("only the broker was checked", result["verify"]["note"])
        self.assertIn("add-host", result["verify"]["note"])

    def test_init_verifies_only_the_hosts_it_names(self):
        current = {"ssh_user": "ops", "allowed_hosts": ["seat"],
                   "readonly_hosts": ["prod"]}
        calls, passing = self._passing()
        with mock.patch.object(ts, "read", return_value=current), \
             mock.patch.object(ts, "write"), \
             mock.patch.object(ts, "broker_call", return_value={"ok": True}), \
             passing:
            code, _ = self._run(["init", "--allowed-host", "seat2"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [(check, ["seat2"]) for check in ts.CHECKS])

    def test_when_the_broker_cannot_be_started_the_exact_command_is_given(self):
        _, passing = self._passing()
        with mock.patch.object(ts, "read", return_value=None), \
             mock.patch.object(ts, "write"), \
             mock.patch.object(ts, "broker_call", side_effect=ConnectionError("x")), \
             mock.patch.object(
                 ts, "_dispatch_broker_up", return_value=(False, "run/ not writable")), \
             passing:
            code, result = self._run(
                ["init", "--ssh-user", "ops", "--allowed-host", "build-box"])
        self.assertEqual(code, 0)  # the link itself verified
        self.assertFalse(result["broker"]["ready"])
        self.assertEqual(result["broker"]["start_command"], "./sc ts-broker-up")
        self.assertIn("not writable", result["broker"]["detail"])

    def test_a_sandboxed_caller_cannot_save_the_policy(self):
        # The store lives outside every sandbox mount; the real store_path
        # refuses before anything is read or written.
        ts.os.environ["SC_SANDBOX"] = "1"
        with mock.patch.object(ts.broker_policy, "STORE", None), \
             mock.patch.object(ts.broker_policy, "write") as write, \
             mock.patch.object(ts, "broker_call") as broker:
            code, result = self._run(
                ["init", "--ssh-user", "ops", "--allowed-host", "build-box"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "policy_unavailable")
        self.assertIn("host-private", result["message"])
        write.assert_not_called()
        broker.assert_not_called()

    def test_a_failed_save_is_never_reported_as_saved(self):
        with mock.patch.object(ts, "read", return_value=None), \
             mock.patch.object(ts, "write", side_effect=PermissionError("denied")):
            code, result = self._run(["init", "--ssh-user", "ops"])
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "ts_write_failed")
        self.assertNotIn("ts", result)


class _StatefulClient(unittest.TestCase):
    """Runs client verbs against an in-memory block through the REAL
    `ts.write` (so its validation and tier normalization are exercised); only
    the policy-store write underneath is replaced."""

    def setUp(self):
        self.block: dict | None = None

        def update(service, block):
            self.assertEqual(service, "ts")
            self.block = json.loads(json.dumps(block)) if block else None
            return block or None

        for target, name, kwargs in (
            (ts, "read", {"side_effect": lambda: (
                json.loads(json.dumps(self.block)) if self.block else None)}),
            (ts.broker_policy, "write", {"side_effect": update}),
            (ts, "broker_call", {"return_value": {"ok": True}}),
            (ts, "validate", {"side_effect": lambda check, cfg, hosts=None: {
                "ok": True, "output": "fine", "check": check}}),
        ):
            patcher = mock.patch.object(target, name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(ts.os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        ts.os.environ.pop("SC_SANDBOX", None)

    def run_client(self, *argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = ts.client_main(list(argv))
        return code, json.loads(output.getvalue())

    def assert_tiers_disjoint(self, context=""):
        block = self.block or {}
        both = set(block.get("allowed_hosts") or []) & set(
            block.get("readonly_hosts") or [])
        self.assertEqual(both, set(), f"host in both tiers after {context}: {block}")


class TierInvariantTests(_StatefulClient):
    """A read-only host never reaches the exec tier, and no host is ever
    saved in both tiers, across any sequence of commands."""

    def test_the_reviewed_two_step_sequence_cannot_loosen_a_readonly_host(self):
        self.block = {"ssh_user": "ops", "allowed_hosts": ["seat"],
                      "readonly_hosts": ["prod"], "tailscale_bin": "tailscale"}
        before = json.loads(json.dumps(self.block))

        code, result = self.run_client("init", "--allowed-host", "root@prod")
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "host_is_readonly")
        self.assertEqual(self.block, before)  # incl. no ssh_users[prod]=root

        code, result = self.run_client(
            "init", "--replace-hosts", "--readonly-host", "other")
        self.assertEqual(code, 0)
        self.assertEqual(self.block["allowed_hosts"], ["seat"])
        self.assertEqual(self.block["readonly_hosts"], ["other"])
        self.assertEqual(result["hosts"]["removed"], ["prod"])
        self.assertNotIn("ssh_users", self.block)
        # prod is no longer declared at all, so exec is refused outright.
        with mock.patch("subprocess.run") as run:
            refused = ts.do_exec("prod", "rm -rf /srv")
        self.assertFalse(refused["ok"])
        run.assert_not_called()

    def test_a_saved_block_with_a_host_in_both_tiers_is_read_as_readonly(self):
        # What the pre-fix code could write (or a hand edit). Replacing the
        # read-only list must DROP the host, not leave it allowed.
        self.block = {"ssh_user": "ops", "allowed_hosts": ["seat", "prod"],
                      "readonly_hosts": ["prod"], "ssh_users": {"prod": "root"}}
        code, result = self.run_client(
            "init", "--replace-hosts", "--readonly-host", "other", "--no-verify")
        self.assertEqual(code, 0)
        self.assertEqual(self.block["allowed_hosts"], ["seat"])
        self.assertEqual(self.block["readonly_hosts"], ["other"])
        self.assertEqual(result["hosts"]["removed"], ["prod"])
        self.assertNotIn("ssh_users", self.block)

    def test_any_write_of_a_both_tier_block_saves_it_readonly_only(self):
        for argv in (
            ("init", "--ssh-user", "x", "--no-verify"),
            ("add-host", "new", "--no-verify"),
            ("remove-host", "seat"),
        ):
            with self.subTest(argv=argv):
                self.block = {"ssh_user": "ops", "allowed_hosts": ["seat", "prod"],
                              "readonly_hosts": ["prod"]}
                code, _ = self.run_client(*argv)
                self.assertEqual(code, 0)
                self.assert_tiers_disjoint(str(argv))
                self.assertIn("prod", self.block["readonly_hosts"])

    def test_no_sequence_of_commands_leaves_a_host_in_both_tiers(self):
        steps = (
            ("init", "--ssh-user", "ops", "--allowed-host", "a",
             "--readonly-host", "p"),
            ("init", "--allowed-host", "p"),                    # refused
            ("add-host", "p"),                                  # refused
            ("add-host", "u@b"),
            ("init", "--readonly-host", "a"),                   # tightens a
            ("init", "--allowed-host", "a"),                    # refused
            ("init", "--allowed-host", "c", "--readonly-host", "c"),
            ("add-host", "b", "--readonly"),                    # tightens b
            ("init", "--replace-hosts", "--allowed-host", "d",
             "--readonly-host", "d"),
            ("init", "--replace-hosts", "--allowed-host", "p"),  # refused or new
            ("init", "--replace-hosts", "--readonly-host", "q"),
            ("remove-host", "q"),
            ("add-host", "q"),               # two deliberate commands: allowed
            ("init", "--replace-hosts", "--allowed-host", "e",
             "--readonly-host", "q"),
            ("remove-host", "nope"),                            # refused
        )
        readonly_ever = set()
        for step in steps:
            before = json.loads(json.dumps(self.block)) if self.block else None
            was_readonly = set((before or {}).get("readonly_hosts") or [])
            code, result = self.run_client(*step, *(
                ["--no-verify"] if step[0] != "remove-host" else []))
            self.assert_tiers_disjoint(str(step))
            if code != 0:
                self.assertEqual(self.block, before, f"refused {step} wrote")
            # A host that was read-only before this command is never allowed
            # after it: loosening takes remove-host, then a second command.
            self.assertEqual(
                was_readonly & set((self.block or {}).get("allowed_hosts") or []),
                set(), f"{step} loosened a read-only host")
            readonly_ever |= was_readonly
        self.assertTrue(readonly_ever)

    def test_put_ts_cannot_save_a_host_in_both_tiers(self):
        saved = ts.write({"ssh_user": "ops", "allowed_hosts": ["seat", "prod"],
                          "readonly_hosts": ["prod"]})
        self.assertEqual(saved["allowed_hosts"], ["seat"])
        self.assert_tiers_disjoint("write")


class NameValidationTests(_StatefulClient):
    """Host and user names become one `tailscale ssh` argv element; nothing
    option-shaped may be saved or run."""

    BAD_ARGUMENTS = (
        "-oProxyCommand=x@h",   # user would be `-oProxyCommand=x`
        "-h",
        "u@-oFoo",
        "--help",
        "u@",
        "@h",
        "u@h h",
        "a b",
        "h;id",
        "u$(id)@h",
        "h/../x",
        "",
    )

    def test_parse_host_rejects_option_shaped_and_unsafe_names(self):
        for value in self.BAD_ARGUMENTS:
            with self.subTest(value=value), self.assertRaises(ValueError):
                ts._parse_host(value)

    def test_parse_host_accepts_real_tailnet_names(self):
        for value, expected in (
            ("build-box", ("build-box", "")),
            ("jedi@mac-test", ("mac-test", "jedi")),
            ("box.tail0.ts.net", ("box.tail0.ts.net", "")),
            ("svc_user@100.64.0.2", ("100.64.0.2", "svc_user")),
            ("first.last@h1", ("h1", "first.last")),
        ):
            with self.subTest(value=value):
                self.assertEqual(ts._parse_host(value), expected)

    def test_the_client_refuses_bad_names_before_any_write(self):
        self.block = dict(SAVED)
        before = dict(SAVED)
        for argv in (
            ["init", "--allowed-host=-oProxyCommand=x@h"],
            ["init", "--readonly-host=u@-oFoo"],
            ["init", "--ssh-user=-oProxyCommand=x"],
            ["init", "--allowed-host", "ok-host", "--readonly-host=-h"],
            ["add-host", "u@-oFoo"],
        ):
            with self.subTest(argv=argv):
                code, result = self.run_client(*argv)
                self.assertEqual(code, 1)
                self.assertEqual(result["error"], "host_invalid")
                self.assertEqual(self.block, before)

    def test_write_refuses_a_block_with_a_bad_name_wherever_it_comes_from(self):
        for block in (
            {"allowed_hosts": ["-h"]},
            {"readonly_hosts": ["ok", "u@-oFoo"]},
            {"allowed_hosts": ["h"], "ssh_user": "-oProxyCommand=x"},
            {"allowed_hosts": ["h"], "ssh_users": {"h": "-oProxyCommand=x"}},
            {"allowed_hosts": ["h"], "ssh_users": {"-h": "u"}},
            {"allowed_hosts": ["h"], "ssh_users": ["h"]},
            {"allowed_hosts": "h"},
        ):
            with self.subTest(block=block):
                self.block = None
                with self.assertRaises(ts.BlockInvalid):
                    ts.write(block)
                self.assertIsNone(self.block)

    def test_exec_never_builds_an_option_shaped_target_from_a_hand_edit(self):
        # instance.json can be edited by hand, bypassing every write check.
        self.block = {"allowed_hosts": ["h"], "ssh_users": {"h": "-oProxyCommand=x"}}
        with mock.patch("subprocess.run") as run:
            result = ts.do_exec("h", "uptime")
        self.assertFalse(result["ok"])
        self.assertIn("not a valid name", result["stderr"])
        run.assert_not_called()
        self.block = {"allowed_hosts": ["-oFoo"]}
        with mock.patch("subprocess.run") as run:
            self.assertFalse(ts.do_exec("-oFoo", "uptime")["ok"])
        run.assert_not_called()

    def test_a_hand_edited_bad_entry_can_still_be_removed(self):
        self.block = {"ssh_user": "ops", "allowed_hosts": ["good", "-bad"]}
        code, _ = self.run_client("add-host", "new", "--no-verify")
        self.assertEqual(code, 1)  # the block is refused as a whole, loudly
        code, _ = self.run_client("remove-host", "--", "-bad")
        self.assertEqual(code, 0)
        self.assertEqual(self.block["allowed_hosts"], ["good"])


class PutValidationTests(unittest.TestCase):
    """`PUT /ts` let a sandbox caller set the policy, binary included (#789)."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.sock = Path(self._dir.name) / "ts.sock"
        patcher = mock.patch.object(ts, "SOCKET", self.sock)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ts.broker_policy, "write")
        self.write = patcher.start()
        self.addCleanup(patcher.stop)
        self.srv = ts_broker.UnixHTTPServer(str(self.sock), ts_broker.Handler)
        thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def test_put_refuses_every_block_and_saves_nothing(self):
        for block in (
            {"allowed_hosts": ["h"], "ssh_users": {"h": "-oProxyCommand=x"}},
            {"ssh_user": "ops", "allowed_hosts": ["seat"]},
            {"allowed_hosts": ["seat"], "tailscale_bin": "/checkout/payload"},
            None,
        ):
            with self.subTest(block=block):
                reply = ts.broker_call("PUT", "/ts", {"ts": block})
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["error"], "policy_host_only")
        self.write.assert_not_called()
        self.assertTrue(ts.broker_call("GET", "/health")["ok"])


class ApiRouteTests(unittest.TestCase):
    """The review server's `/api/ts` and `/api/pm2` routes cannot set broker
    policy or run a check on a candidate block (#789). Before, `PUT` wrote it
    and `validate` executed the candidate's binary on a no-docker host."""

    @classmethod
    def setUpClass(cls):
        import server  # heavy import; only this class needs it
        from http.server import ThreadingHTTPServer

        cls.server = server
        cls.tmp = tempfile.TemporaryDirectory()
        cls._saved_db = server.DB_PATH
        server.DB_PATH = Path(cls.tmp.name) / "shell_db.db"
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.server.DB_PATH = cls._saved_db
        cls.tmp.cleanup()

    def setUp(self):
        patcher = mock.patch.object(ts.broker_policy, "write")
        self.write = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(ts.os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        ts.os.environ.pop("SC_SANDBOX", None)

    def call(self, method, path, body):
        import urllib.error
        import urllib.request

        request = urllib.request.Request(
            self.base + path, method=method, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def test_put_is_refused_for_ts_and_pm2_and_nothing_is_saved(self):
        for path, body in (("/api/ts", {"ts": dict(SAVED)}),
                           ("/api/pm2", {"pm2": {"processes": ["app"]}})):
            with self.subTest(path=path):
                status, reply = self.call("PUT", path, body)
                self.assertEqual(status, 403)
                self.assertEqual(reply["error"], "policy_host_only")
        self.write.assert_not_called()

    def test_a_candidate_block_is_never_validated(self):
        candidate = dict(SAVED, tailscale_bin="/checkout/payload")
        with mock.patch.object(ts, "_run") as run:
            status, reply = self.call(
                "POST", "/api/ts/validate/daemon", {"ts": candidate})
        self.assertEqual(status, 403)
        self.assertEqual(reply["error"], "policy_host_only")
        run.assert_not_called()

    def test_validate_runs_the_saved_policy_on_a_host_runtime(self):
        with mock.patch.object(ts, "read", return_value=SAVED), \
             mock.patch.object(ts, "_run", return_value=(True, STATUS_JSON)) as run:
            status, reply = self.call("POST", "/api/ts/validate/auth", {})
        self.assertEqual(status, 200)
        self.assertTrue(reply["ok"])
        self.assertEqual(run.call_args[0][0][0], "tailscale")


if __name__ == "__main__":
    unittest.main(verbosity=2)
