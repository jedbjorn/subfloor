"""The Darwin state preflight checks locks and WAL on disposable bind files."""
from __future__ import annotations

import csv
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"))
import _darwin_shared_state_probe as preflight


class StateMountTest(unittest.TestCase):
    def test_shared_state_contract_without_creating_the_instance_namespace(self) -> None:
        with tempfile.TemporaryDirectory(prefix="state,probe-") as tmp:
            state = Path(tmp) / "new-state"
            real_run = subprocess.run

            def run_instead_of_docker(argv, **kwargs):
                _, source, _ = next(csv.reader([argv[argv.index("--mount") + 1]]))
                scratch = Path(source.removeprefix("source="))
                self.assertEqual(scratch.parent, state.parent)
                self.assertEqual(argv[argv.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")
                self.assertEqual(argv[argv.index("--network") + 1], "none")
                return real_run([sys.executable, *argv[-3:]], cwd=scratch, **kwargs)

            with (
                patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}),
                patch.object(preflight.subprocess, "run", side_effect=run_instead_of_docker) as docker,
            ):
                preflight.check_state_mount(Path(tmp) / "instance.json", rootless=False)
            self.assertEqual([call.args[0][-1] for call in docker.call_args_list], ["held", "released"])
            self.assertEqual(list(state.parent.iterdir()), [])

    def test_failed_contention_names_the_mount_and_removes_the_scratch_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "instance.json"
            config.write_text('{"instance_id": "0123456789abcdef0123456789abcdef"}')
            config.chmod(0o600)
            instance = Path(tmp) / "subfloor" / "instances" / "0123456789abcdef0123456789abcdef"
            instance.mkdir(parents=True)
            failed = subprocess.CompletedProcess(
                ["docker", "run"], 1, "", "flock was acquired while macOS held it\n",
            )
            with (
                patch.dict(os.environ, {"XDG_STATE_HOME": tmp}),
                patch.object(preflight.subprocess, "run", return_value=failed) as docker,
                self.assertRaises(preflight.StateMountError) as failure,
            ):
                preflight.check_state_mount(config, rootless=True)
            message = str(failure.exception)
            self.assertIn(str(instance), message)
            self.assertIn("flock was acquired while macOS held it", message)
            self.assertIn("./sc install --runtime host", message)
            self.assertEqual(docker.call_count, 1)
            argv = docker.call_args.args[0]
            self.assertEqual(argv[argv.index("--user") + 1], "0:0")
            self.assertEqual(list(instance.iterdir()), [])
