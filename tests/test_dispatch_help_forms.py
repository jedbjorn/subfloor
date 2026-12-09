#!/usr/bin/env python3
"""`./sc <verb> -h|--help` answers without acting.

`-h`/`--help` is not an action (dispatch.sh, sc_help_form). Several verbs did
not read their arguments, or handed them to a script or daemon that does not
parse help, so their help form ran the verb: `./sc vm-broker-up --help`
started the broker, `./sc snapshot --help` wrote a snapshot and `./sc clean-db
--help` deleted the engine DB.

The dispatcher runs here in a bare checkout whose python and every host tool
it could reach (docker, systemctl, nohup, rm, ...) are stubs that record the
call, so a help form that acts shows up as a recorded call.

Run:
    python3 tests/test_dispatch_help_forms.py
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DISPATCH = ROOT / ".super-coder" / "scripts" / "dispatch.sh"
STUBS = ("docker", "systemctl", "nohup", "rm", "curl", "virsh", "tailscale",
         "pm2", "sqlite3", "launchctl", "ssh", "kill", "pkill")


def reference_help_verbs() -> list[str]:
    match = re.search(r'^SC_REFERENCE_HELP_VERBS="([^"]+)"$',
                      DISPATCH.read_text(), re.MULTILINE)
    assert match, "SC_REFERENCE_HELP_VERBS not found in dispatch.sh"
    return match[1].split()


def main_case_arms() -> dict[str, str]:
    """verb pattern -> arm body of the dispatcher's main `case "$cmd" in`."""
    text = DISPATCH.read_text()
    start = text.index('\ncase "$cmd" in\n  manager)')
    end = text.index("\nesac\n", start)
    arms: dict[str, str] = {}
    current = None
    for line in text[start:end].splitlines()[2:]:
        head = re.match(r"^  ([a-z0-9*|-]+)\)(.*)$", line)
        if head and not line.startswith("   "):
            current = head[1]
            arms[current] = head[2]
        elif current is not None:
            arms[current] += "\n" + line
    return arms


# Arms whose every form only reads or prints: no help gate needed.
READ_ONLY = {
    "doctor", "harness-status", "engine-ref", "token", "render-check",
    "ports", "url", "health", "vm-broker-sock", "ts-broker-sock",
    "pm2-broker-sock", "db-broker-sock",
}


class DispatchHelpFormsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="sc-help-forms-")
        cls.addClassCleanup(cls._tmp.cleanup)
        tmp = Path(cls._tmp.name)
        cls.root = tmp / "fork"
        scripts = cls.root / ".super-coder" / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(ROOT / "sc", cls.root / "sc")
        shutil.copy2(DISPATCH, scripts / "dispatch.sh")
        db = cls.root / ".super-coder" / "shell_db.db"
        db.write_bytes(b"sentinel")
        cls.db = db
        cls.log = tmp / "calls.log"
        fakebin = tmp / "bin"
        fakebin.mkdir()
        for name in (*STUBS, "python3"):
            stub = fakebin / name
            stub.write_text(
                f'#!/bin/sh\necho "{name} $*" >> "{cls.log}"\nexit 97\n')
            stub.chmod(0o755)
        cls.env = {
            **os.environ,
            "PATH": f"{fakebin}:{os.environ['PATH']}",
            "SC_PYTHON": str(fakebin / "python3"),
            "HOME": str(tmp / "home"),
            "NO_COLOR": "1",
        }
        for name in ("SC_API_TOKEN", "SC_API_BASE", "SC_SANDBOX", "SC_DISPATCH"):
            cls.env.pop(name, None)

    def setUp(self) -> None:
        self.log.unlink(missing_ok=True)

    def run_sc(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.root / "sc"), *args], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=60, check=False)

    def test_every_listed_verb_answers_help_without_acting(self) -> None:
        for verb in reference_help_verbs():
            for flag in ("--help", "-h"):
                with self.subTest(verb=verb, flag=flag):
                    done = self.run_sc(verb, flag)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertTrue(
                        done.stdout.startswith(f"usage: ./sc {verb}\n"),
                        done.stdout)
                    self.assertFalse(
                        self.log.exists(),
                        self.log.read_text() if self.log.exists() else "")
                    self.assertEqual(self.db.read_bytes(), b"sentinel")

    def test_help_quotes_the_reference_line(self) -> None:
        done = self.run_sc("vm-broker-up", "--help")
        self.assertIn("  ./sc vm-broker-up        start it in the background",
                      done.stdout)
        # A sibling verb sharing the prefix is not quoted with it.
        self.assertNotIn("./sc vm-broker-down", done.stdout)

    def test_a_verb_that_ignores_its_arguments_is_gated_or_read_only(self) -> None:
        """The class guard: an arm that neither forwards its arguments nor
        answers help itself would run its action for `--help`."""
        gated = set(reference_help_verbs())
        ungated = []
        arms = main_case_arms()
        self.assertIn("vm-broker-up", arms)  # the parse found the table
        for pattern, body in arms.items():
            if pattern in ("help|-h|--help", "*"):  # help itself; unknown verb
                continue
            if any(mark in body for mark in ('"$@"', "sc_help_form", "-h|--help")):
                continue
            verbs = pattern.split("|")
            if all(verb in gated or verb in READ_ONLY for verb in verbs):
                continue
            ungated.append(pattern)
        self.assertEqual(ungated, [], "add these to SC_REFERENCE_HELP_VERBS "
                         "(dispatch.sh) or give them their own help form")


if __name__ == "__main__":
    unittest.main()
