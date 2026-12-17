"""macOS runs Subfloor on the host runtime only (decision #492, spec #286).

These run on Linux with the platform set to Darwin. They prove runtime
selection, the two sandbox refusals and the refusal of an install an earlier
engine left in the removed Docker sandbox. They do not prove launchd
behavior; that is the live Mac check.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))

import install as install_mod
import migrate as migrate_mod
import rollback as rollback_mod
import runtime as runtime_mod
import update as update_mod

INSTANCE_ID = "a" * 32


class Stop(Exception):
    """Sentinel: the install reached the step the test is about."""


def on_darwin():
    return mock.patch.object(runtime_mod.sys, "platform", "darwin")


class DarwinInstanceFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "engine" / "instance.json"
        self.config.parent.mkdir()
        self.state_home = self.root / "state"
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state_home)})
        env.start()
        self.addCleanup(env.stop)

    def write_config(self, **values) -> None:
        self.config.write_text(json.dumps({"instance_id": INSTANCE_ID, **values}))


class DarwinRuntimeSelectionTest(DarwinInstanceFixture):
    def test_darwin_reads_host_whatever_the_config_says(self) -> None:
        with on_darwin():
            self.assertEqual(runtime_mod.read_mode(self.config), "host")
            for payload in ({}, {"runtime": "sandbox"}, {"runtime": "host"}):
                self.config.write_text(json.dumps(payload))
                self.assertEqual(runtime_mod.read_mode(self.config), "host")
            self.config.write_text("{not json")
            self.assertEqual(runtime_mod.read_mode(self.config), "host")
        # Linux keeps sandbox as the default.
        self.config.write_text("{}")
        self.assertEqual(runtime_mod.read_mode(self.config), "sandbox")

    def run_runtime(self, *argv: str) -> tuple[int | str | None, str]:
        out = io.StringIO()
        code: int | str | None
        with (
            on_darwin(),
            mock.patch.object(runtime_mod, "INSTANCE", self.config),
            mock.patch.object(runtime_mod, "write_mode",
                              side_effect=AssertionError("runtime selection was written")),
            contextlib.redirect_stdout(out),
        ):
            try:
                code = runtime_mod.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_runtime_sandbox_is_refused_before_any_write(self) -> None:
        self.write_config(runtime="host")
        before = self.config.read_bytes()
        for argv in (("sandbox",), ("set", "sandbox")):
            with self.subTest(argv=argv):
                code, out = self.run_runtime(*argv)
                assert isinstance(code, str)
                self.assertIn("the Docker sandbox is not available on macOS", code)
                self.assertIn("host runtime", code)
                self.assertIn("install Subfloor inside a Linux VM", code)
                self.assertEqual(out, "")
        self.assertEqual(self.config.read_bytes(), before)

    def test_runtime_host_succeeds_and_changes_nothing(self) -> None:
        self.write_config(runtime="host")
        before = self.config.read_bytes()
        code, out = self.run_runtime("host")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "runtime: already host")
        self.assertEqual(self.config.read_bytes(), before)

    def test_runtime_shows_host_and_no_switch_line(self) -> None:
        self.write_config(runtime="host")
        code, out = self.run_runtime()
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("runtime: host\n"), out)
        self.assertNotIn("switch", out)
        self.assertEqual(self.run_runtime("get"), (0, "host\n"))

    def test_the_removed_mac_verbs_are_unknown_runtimes(self) -> None:
        for verb in ("backup", "restore"):
            with self.subTest(verb=verb):
                code, _out = self.run_runtime(verb, "0" * 32)
                self.assertIn("unsupported runtime", str(code))


@mock.patch.dict(os.environ, SC_SANDBOX="")
class DarwinInstallTest(unittest.TestCase):
    def guards(self, **overrides):
        self.seams = seams = {
            "is_source_repo": mock.Mock(return_value=False),
            "already_installed": mock.Mock(return_value=False),
            "validate_gitignore": mock.Mock(),
            "install_provenance": mock.Mock(return_value=(None, None)),
            "check_darwin_host": mock.Mock(),
            "report_host_runtime": mock.Mock(),
            "report_host_runtime_selected": mock.Mock(side_effect=Stop),
            "report_docker": mock.Mock(side_effect=AssertionError("docker was probed")),
            "roll_harness_epoch": mock.Mock(side_effect=AssertionError("epoch rolled")),
        }
        seams.update(overrides)
        return mock.patch.multiple(install_mod, **seams)

    def test_install_selects_host_on_darwin_without_a_flag(self) -> None:
        record = mock.Mock(side_effect=Stop)
        with (
            mock.patch.object(install_mod.platform, "system", return_value="Darwin"),
            self.guards(report_host_runtime_selected=mock.Mock()),
            mock.patch("sc_wrapper.check_install"),
            mock.patch.object(install_mod.instance_state, "resolve",
                              return_value=mock.Mock(instance_id=INSTANCE_ID)),
            # The install phases between the guards and the instance.json write.
            mock.patch.multiple(
                install_mod,
                ensure_harnesses=mock.Mock(),
                detect_harness=mock.Mock(return_value="claude"),
                report_host_logins=mock.Mock(),
                report_logins=mock.Mock(side_effect=AssertionError("sandbox logins")),
                ensure_gitignore=mock.Mock(return_value=False),
                untrack_engine=mock.Mock(return_value=False),
                create_shared_scaffolds=mock.Mock(),
                STRIP=[],
                run_critical_phase=mock.Mock(),
                starting_team_exists=mock.Mock(return_value=True),
                record_installation=record,
            ),
            mock.patch.object(install_mod.callable_floor, "require_callable_floor"),
            mock.patch.object(install_mod.engine_manifest, "write_manifest", return_value=0),
            mock.patch("engine_identity.engine_internal_env", return_value={}),
            mock.patch.object(install_mod.shell_alias, "install", return_value=[]),
            mock.patch("sc_wrapper.register_install", return_value="wrapper"),
            mock.patch.object(install_mod.ports_mod, "resolve", return_value={"port": 8800}),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(Stop),
        ):
            install_mod.main(["--username", "operator"])
        self.seams["report_host_runtime_selected"].assert_called_once_with()
        changes, instance_id = record.call_args.args
        self.assertEqual(changes[install_mod.RUNTIME_KEY], "host")
        self.assertEqual(instance_id, INSTANCE_ID)

    def test_install_keeps_sandbox_as_the_linux_default(self) -> None:
        with (
            mock.patch.object(install_mod.platform, "system", return_value="Linux"),
            self.guards(report_docker=mock.Mock(side_effect=Stop),
                        report_host_runtime_selected=mock.Mock(
                            side_effect=AssertionError("host selected on Linux"))),
            mock.patch("sc_wrapper.check_install"),
            mock.patch.object(install_mod.instance_state, "resolve",
                              return_value=mock.Mock(instance_id=INSTANCE_ID)),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(Stop),
        ):
            install_mod.main(["--username", "operator"])

    def test_install_runtime_sandbox_is_refused_before_any_write(self) -> None:
        for argv in (["--runtime", "sandbox"], ["--runtime=sandbox", "--force"],
                     ["--runtime", "sandbox", "--check-install-runtime"]):
            with self.subTest(argv=argv):
                resolve = mock.Mock(side_effect=AssertionError("identity written"))
                with (
                    mock.patch.object(install_mod.platform, "system", return_value="Darwin"),
                    self.guards(),
                    mock.patch.object(install_mod.instance_state, "resolve", resolve),
                    self.assertRaises(SystemExit) as refused,
                ):
                    install_mod.main(argv)
                message = str(refused.exception.code)
                self.assertTrue(message.startswith("install: the Docker sandbox is not available on macOS"))
                self.assertIn("install Subfloor inside a Linux VM", message)
                self.seams["report_host_runtime"].assert_not_called()
                self.seams["check_darwin_host"].assert_not_called()
                resolve.assert_not_called()


class DarwinUpdateSkipsDockerTest(unittest.TestCase):
    """A leftover docker CLI with no daemon must not stop a Mac update."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bindir = Path(self.tmp.name)
        self.calls = bindir / "docker-calls"
        docker = bindir / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            f"echo \"$@\" >> {str(self.calls)!r}\n"
            "echo 'Cannot connect to the Docker daemon. Is the docker daemon running?' >&2\n"
            "exit 1\n"
        )
        docker.chmod(0o755)
        env = mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ.get('PATH', '')}"})
        env.start()
        self.addCleanup(env.stop)

    def test_the_failing_docker_would_stop_a_linux_update(self) -> None:
        with self.assertRaisesRegex(SystemExit, "could not inspect Docker runtime"):
            update_mod.stop_docker_review_server()
        self.assertTrue(self.calls.exists())

    def test_darwin_update_never_touches_a_sandbox_container(self) -> None:
        # The container stop keeps its own Darwin branch; the epoch step
        # answers from the host runtime every Mac selects. Neither asks Docker.
        with (
            on_darwin(),
            mock.patch.object(update_mod.install_mod, "roll_harness_epoch", return_value="1"),
        ):
            self.assertIsNone(update_mod.stop_docker_review_server())
            self.assertIsNone(update_mod.expire_sandbox_harnesses())
        self.assertFalse(self.calls.exists())


class LeftoverSandboxStateTest(DarwinInstanceFixture):
    def leftover(self) -> bool:
        with on_darwin():
            return runtime_mod.darwin_sandbox_leftover(self.config)

    def test_saved_sandbox_runtime_is_refused(self) -> None:
        self.write_config(runtime="sandbox")
        self.assertTrue(self.leftover())

    def test_a_host_install_keeps_working(self) -> None:
        self.assertFalse(self.leftover())  # no config yet
        self.write_config(runtime="host")
        self.assertFalse(self.leftover())
        self.write_config()  # no runtime key
        self.assertFalse(self.leftover())
        self.config.write_text("{not json")
        self.assertFalse(self.leftover())

    def test_linux_never_reads_the_mac_markers(self) -> None:
        self.write_config(runtime="sandbox")
        self.assertFalse(runtime_mod.darwin_sandbox_leftover(self.config))

    def assert_refused(self, code: object, command: str) -> None:
        message = str(code)
        self.assertTrue(message.startswith(f"{command}: this install last ran in the Docker sandbox"),
                        message)
        self.assertIn("is not carried over", message)
        self.assertIn("./sc remove", message)

    def test_lifecycle_verbs_refuse_once_before_touching_state(self) -> None:
        """Snapshot is intentionally not refused: it only reads and backs up
        the host DB path, so it has no sandbox state to act on."""
        self.write_config(runtime="sandbox", installed_at="2026-12-01")
        before = self.config.read_bytes()
        untouched = AssertionError("state was touched")
        cases = {
            "runtime": lambda: runtime_mod.main(["get"]),
            "update": lambda: update_mod.main(["--no-fetch"]),
            "rollback": lambda: rollback_mod.main([]),
            "migrate": lambda: migrate_mod.cli_main(["/nowhere/shell_db.db"]),
        }
        with (
            on_darwin(),
            mock.patch.object(runtime_mod, "INSTANCE", self.config),
            mock.patch.object(update_mod.state_relocation, "require_bound_sandbox_state",
                              side_effect=untouched),
            mock.patch.object(update_mod, "_main", side_effect=untouched),
            mock.patch.object(rollback_mod.instance_state, "active_database_path",
                              side_effect=untouched),
            mock.patch.object(migrate_mod.instance_state, "active_database_path",
                              side_effect=untouched),
        ):
            for command, call in cases.items():
                with self.subTest(command=command):
                    with self.assertRaises(SystemExit) as refused:
                        call()
                    self.assert_refused(refused.exception.code, command)
        self.assertEqual(self.config.read_bytes(), before)

    def test_host_install_passes_the_check_once_into_maintenance(self) -> None:
        self.write_config(runtime="host", installed_at="2026-12-01")
        cases = {
            "update": (lambda: update_mod.main(["--no-fetch"]),
                       update_mod.state_relocation, "require_bound_sandbox_state"),
            "rollback": (lambda: rollback_mod.main([]),
                         rollback_mod.instance_state, "active_database_path"),
            "migrate": (lambda: migrate_mod.cli_main(["/nowhere/shell_db.db"]),
                        migrate_mod.instance_state, "active_database_path"),
        }
        for command, (call, owner, seam) in cases.items():
            with (
                self.subTest(command=command),
                on_darwin(),
                mock.patch.object(runtime_mod, "INSTANCE", self.config),
                mock.patch.object(runtime_mod, "darwin_sandbox_leftover",
                                  wraps=runtime_mod.darwin_sandbox_leftover) as check,
                mock.patch.object(owner, seam, side_effect=Stop) as reached,
            ):
                with self.assertRaises(Stop):
                    call()
                check.assert_called_once()
                reached.assert_called_once()

    @mock.patch.dict(os.environ, SC_SANDBOX="")
    def test_reinstall_is_refused_before_identity_or_writes(self) -> None:
        self.write_config(runtime="sandbox", installed_at="2026-12-01")
        resolve = mock.Mock(side_effect=AssertionError("identity written"))
        with (
            on_darwin(),
            mock.patch.object(install_mod.platform, "system", return_value="Darwin"),
            mock.patch.object(install_mod.ports_mod, "CONFIG", self.config),
            mock.patch.multiple(
                install_mod,
                is_source_repo=mock.Mock(return_value=False),
                already_installed=mock.Mock(return_value=True),
                report_host_runtime=mock.Mock(),
            ),
            mock.patch("sc_wrapper.check_install", side_effect=AssertionError("wrapper checked")),
            mock.patch.object(install_mod.instance_state, "resolve", resolve),
            self.assertRaises(SystemExit) as refused,
        ):
            install_mod.main(["--force", "--username", "operator"])
        self.assert_refused(refused.exception.code, "install")
        resolve.assert_not_called()


if __name__ == "__main__":
    unittest.main()
