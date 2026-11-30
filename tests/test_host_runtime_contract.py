#!/usr/bin/env python3
"""Host Python selection and optional-TOML regression coverage."""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ENGINE / "api"))
sys.path.insert(0, str(ENGINE / "scripts"))

import map_repo  # noqa: E402
import model_catalog  # noqa: E402
import sandbox_devkit  # noqa: E402
import toml_compat  # noqa: E402


class DispatcherRuntimeProbeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        scripts = self.root / ".super-coder" / "scripts"
        scripts.mkdir(parents=True)
        self.dispatch_source = (ENGINE / "scripts" / "dispatch.sh").read_text()
        (scripts / "install.py").write_text(
            "from pathlib import Path\n"
            "Path(__file__).with_name('install-ran').write_text('yes')\n"
        )
        self.dispatch = scripts / "dispatch.sh"
        self.configure_host("Linux")

    def configure_host(self, kernel: str) -> None:
        # Only this disposable dispatcher copy receives a deterministic host.
        kernel_probe = 'SC_PLATFORM_KERNEL="$(command -p uname -s 2>/dev/null || true)"'
        self.assertIn(kernel_probe, self.dispatch_source)
        self.dispatch.write_text(
            self.dispatch_source.replace(
                kernel_probe, f"SC_PLATFORM_KERNEL={shlex.quote(kernel)}"
            )
        )

    def test_sandbox_readiness_can_allow_slower_mac_startup(self):
        helper = self.dispatch_source.split("sc_wait_until() {\n", 1)[1].split("\n}\n", 1)[0]
        script = "sc_wait_until() {\n" + helper + "\n}\n" + """
sleep() { :; }
probe() {
  probes=$((probes + 1))
  [ "$probes" -ge 35 ]
}
probes=0
sc_wait_until probe && exit 1
[ "$probes" -eq 20 ] || exit 1
probes=0
sc_wait_until probe 120 || exit 1
[ "$probes" -eq 35 ]
"""
        subprocess.run(["sh", "-c", script], check=True)
        self.assertIn("if sc_darwin_sandbox; then sandbox_health_attempts=120; fi", self.dispatch_source)
        self.assertIn('sc_wait_until sc_sandbox_alive "$sandbox_health_attempts"', self.dispatch_source)

    def tracked_launcher_fixture(self) -> tuple[Path, Path, Path]:
        source = self.root / "source"
        caller = self.root / "caller"
        home = self.root / "home"
        scripts = source / ".super-coder" / "scripts"
        scripts.mkdir(parents=True)
        home.mkdir()
        shutil.copy2(ROOT / "sc", source / "sc")
        (scripts / "dispatch.sh").write_text(
            "#!/bin/sh\n"
            f"touch {shlex.quote(str(self.root / 'live-dispatch-ran'))}\n"
            "exit 99\n"
        )
        subprocess.run(
            ["git", "init", "-b", "main", str(source)],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(source),
                "remote",
                "add",
                "origin",
                "https://github.com/jedbjorn/subfloor.git",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(source), "add", "sc", ".super-coder/scripts/dispatch.sh"],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(source),
                "-c",
                "user.name=Host gate test",
                "-c",
                "user.email=host-gate@example.invalid",
                "commit",
                "-m",
                "fixture",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "-C", str(source), "worktree", "add", "-b", "fixture", str(caller)],
            check=True,
            capture_output=True,
            text=True,
        )
        return source, caller, home

    def invoke(
        self,
        python: str,
        *argv: str,
        extra_env: dict[str, str] | None = None,
        clear_env: tuple[str, ...] = (),
        bare: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command = argv if bare else (argv or ("install",))
        environment = {
            **os.environ,
            "SC_CALLER_ROOT": str(self.root),
            "SC_PYTHON": python,
            "NO_COLOR": "1",
        }
        if extra_env:
            environment.update(extra_env)
        for name in clear_env:
            environment.pop(name, None)
        return subprocess.run(
            ["sh", str(self.dispatch), *command],
            cwd=self.root,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

    def wrapper(self, name: str, probe: str, rc: int = 0) -> Path:
        path = self.root / name
        path.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = -c ]; then\n"
            f"  printf '%s\\n' '{probe}'\n"
            f"  exit {rc}\n"
            "fi\n"
            f"exec {sys.executable} \"$@\"\n"
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def versioned_python(self, name: str, version: tuple[int, int, int]) -> Path:
        path = self.root / name
        version_text = ".".join(str(part) for part in version)
        prelude = (
            "import platform,sys; "
            f"sys.version_info={version!r}; "
            f"platform.python_version=lambda: {version_text!r}; "
            "exec(sys.argv[1])"
        )
        path.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = -c ]; then\n"
            f"  exec {shlex.quote(sys.executable)} -c {shlex.quote(prelude)} \"$2\"\n"
            "fi\n"
            f"exec {shlex.quote(sys.executable)} \"$@\"\n"
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def sentinel_python(self) -> Path:
        path = self.root / "python-sentinel"
        path.write_text(
            "#!/bin/sh\n"
            f"touch {self.root / 'python-ran'}\n"
            "exit 99\n"
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def snapshot_tree(self, root: Path) -> list[tuple[str, str, int, str]]:
        snapshot = []
        for path in sorted(root.rglob("*")):
            relative = str(path.relative_to(root))
            mode = path.lstat().st_mode
            if path.is_symlink():
                snapshot.append((relative, "symlink", mode, os.readlink(path)))
            elif path.is_file():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                snapshot.append((relative, "file", mode, digest))
            elif path.is_dir():
                snapshot.append((relative, "directory", mode, ""))
        return snapshot

    def test_every_linux_kernel_reaches_the_dispatch_target(self) -> None:
        fixtures = {
            "ubuntu": "ID=ubuntu\nVERSION_ID=26.10\n",
            "fedora": "ID=fedora\nVERSION_ID=rawhide\n",
            "arch": "ID=arch\n",
            "cachyos": "ID=cachyos\nID_LIKE=arch\n",
            "unknown": "ID=notarch\nID_LIKE=notarch\n",
            "malformed": 'ID="ubuntu\nVERSION_ID=26.04\n',
            "missing": None,
        }
        for name, contents in fixtures.items():
            with self.subTest(name=name):
                release = self.root / name
                if contents is not None:
                    release.write_text(contents)
                self.configure_host("Linux")
                completed = self.invoke(sys.executable, "install")
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(
                    (self.root / ".super-coder/scripts/install-ran").read_text(),
                    "yes",
                )
                (self.root / ".super-coder/scripts/install-ran").unlink()

        for marker in ("WSL_DISTRO_NAME", "WSL_INTEROP"):
            with self.subTest(marker=marker):
                self.configure_host("Linux")
                completed = self.invoke(
                    sys.executable, "install", extra_env={marker: "fixture"}
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                (self.root / ".super-coder/scripts/install-ran").unlink()

    def test_global_help_states_supported_hosts_on_every_host(self) -> None:
        hosts = {"linux": "Linux", "macos": "Darwin", "unsupported": "FreeBSD"}
        support_line = "Host support: Arch Linux (including CachyOS), Ubuntu LTS, and macOS."
        for name, kernel in hosts.items():
            self.configure_host(kernel)
            for command in ((), ("help",), ("-h",), ("--help",)):
                with self.subTest(host=name, command=command or ("bare",)):
                    result = self.invoke(
                        sys.executable, *command, bare=not command
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(support_line, result.stdout)

    def test_darwin_dispatch_prefers_usable_versioned_python_without_an_override(self) -> None:
        self.configure_host("Darwin")
        self.versioned_python("python3.14", (3, 14, 8))
        apple_python = self.versioned_python("python3", (3, 9, 6))
        env = {"PATH": f"{self.root}:{os.environ['PATH']}"}
        discovered = self.invoke(
            sys.executable, "install", extra_env=env, clear_env=("SC_PYTHON",)
        )
        self.assertEqual(discovered.returncode, 0, discovered.stderr)
        self.assertTrue((self.root / ".super-coder/scripts/install-ran").exists())

        explicit = self.invoke(str(apple_python), "install", extra_env=env)
        self.assertEqual(explicit.returncode, 1)
        self.assertIn("reports 3.9.6", explicit.stderr)

    def test_darwin_models_uses_enrolled_context_and_container_only_for_host_probes(self):
        self.configure_host("Darwin")
        scripts = self.dispatch.parent
        (scripts / "runtime.py").write_text("print('sandbox')\n")
        (scripts / "darwin_docker_runtime.py").write_text("print('enrolled instance-id')\n")
        (scripts / "models.py").write_text("import sys\nprint('local', *sys.argv[1:])\n")
        docker = self.root / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            "[ \"$DOCKER_CONTEXT\" = enrolled ] && [ -z \"${DOCKER_HOST+x}\" ] || exit 99\n"
            "case \"$1\" in\n"
            "  info) exit 0 ;;\n"
            "  inspect) [ \"$4\" = sc-instance-id ] && echo true ;;\n"
            "  exec) [ \"$2\" = sc-instance-id ] || exit 99; printf '%s\\n' \"$*\" ;;\n"
            "esac\n"
        )
        docker.chmod(0o700)
        env = {"PATH": f"{self.root}:{os.environ['PATH']}", "DOCKER_CONTEXT": "ambient",
               "DOCKER_HOST": "unix:///legacy.sock", "SC_SANDBOX": "", "SC_API_TOKEN": ""}
        for argv in (("refresh",), ("resolve", "codex", "fixture", "--json")):
            with self.subTest(argv=argv):
                result = self.invoke(sys.executable, "models", *argv, extra_env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.split(),
                                 ["exec", "sc-instance-id", "python3", str(scripts / "models.py"), *argv])
        for argv, token in (("list", ""), ("refresh", "shell-token")):
            result = self.invoke(sys.executable, "models", argv, extra_env={**env, "SC_API_TOKEN": token})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), f"local {argv}")
        (scripts / "darwin_docker_runtime.py").write_text("raise SystemExit('invalid binding')\n")
        refused = self.invoke(sys.executable, "models", "resolve", extra_env=env)
        self.assertEqual(refused.returncode, 3, refused.stderr)
        self.assertIn("invalid binding", refused.stderr)
        (scripts / "runtime.py").write_text("print('host')\n")
        native = self.invoke(sys.executable, "models", "refresh", extra_env=env)
        self.assertEqual(native.returncode, 0, native.stderr)
        self.assertEqual(native.stdout.strip(), "local refresh")

    def test_installer_banner_uses_the_subfloor_command(self) -> None:
        installer = (ENGINE / "scripts" / "install.py").read_text()
        alias = subprocess.run(
            [sys.executable, str(ENGINE / "scripts" / "shell_alias.py"), "--print", "bash"],
            text=True, capture_output=True, check=True,
        ).stdout + subprocess.run(
            [sys.executable, str(ENGINE / "scripts" / "shell_alias.py"), "--print", "fish"],
            text=True, capture_output=True, check=True,
        ).stdout

        self.assertIn("subfloor launch", installer)
        self.assertIn("subfloor enter", installer)
        self.assertNotIn("make dos-", installer)
        self.assertNotIn("make launch", installer)
        self.assertNotIn("make enter", installer)
        self.assertIn("subfloor() {", alias)
        self.assertIn("function subfloor", alias)
        self.assertFalse((ENGINE / "aliases.mk").exists())
        self.assertFalse((ENGINE.parent / "Makefile").exists())

    def test_unsupported_kernel_refuses_before_python_or_target(self) -> None:
        python = self.sentinel_python()
        git = self.root / "git"
        git.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = rev-parse ]; then exit 1; fi\n"
            f"touch {self.root / 'git-mutator-ran'}\n"
            "exit 99\n"
        )
        git.chmod(git.stat().st_mode | stat.S_IXUSR)
        docker = self.root / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            f"touch {self.root / 'docker-ran'}\n"
            "exit 99\n"
        )
        docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
        self.configure_host("FreeBSD")
        before = self.snapshot_tree(self.root)
        sentinels = {
            "PATH": f"{self.root}:{os.environ['PATH']}",
        }
        first = self.invoke(str(python), "install", extra_env=sentinels)
        second = self.invoke(str(python), "install", extra_env=sentinels)
        expected = (
            "✗ subfloor refused: unsupported host.\n"
            "  detected kernel: FreeBSD\n"
            "  subfloor runs on Linux and macOS.\n"
            "  Create a Linux VM, keep the checkout on the guest filesystem, then run ./sc install inside the guest.\n"
            "  The rejected command was not run and no native compatibility path exists.\n"
        )
        self.assertEqual(first.returncode, 1)
        self.assertEqual(first.stderr, expected)
        self.assertEqual(second.stderr, expected)
        self.assertFalse((self.root / "python-ran").exists())
        self.assertFalse((self.root / "docker-ran").exists())
        self.assertFalse((self.root / "git-mutator-ran").exists())
        self.assertFalse((self.root / ".super-coder/scripts/install-ran").exists())
        self.assertEqual(self.snapshot_tree(self.root), before)

    def test_help_stays_readable_but_doctor_and_subfloor_delegate_to_the_gate(self) -> None:
        python = self.sentinel_python()
        self.configure_host("FreeBSD")
        for command in ((), ("help",), ("-h",), ("--help",)):
            with self.subTest(command=command or ("bare",)):
                help_result = self.invoke(
                    str(python), *command, bare=not command
                )
                self.assertEqual(help_result.returncode, 0, help_result.stderr)
                self.assertIn("Subfloor", help_result.stdout)

        doctor = self.invoke(str(python), "doctor")
        self.assertEqual(doctor.returncode, 1)
        self.assertIn("Create a Linux VM", doctor.stderr)
        self.assertFalse((self.root / "python-ran").exists())

        self.configure_host("MINGW64_NT")
        windows = self.invoke(str(python), "install")
        self.assertEqual(windows.returncode, 1)
        self.assertIn("detected kernel: MINGW64_NT", windows.stderr)
        self.assertFalse((self.root / "python-ran").exists())

        # The operator command is a shell function that runs the checkout's
        # ./sc — so it must inherit the same refusal, not bypass it.
        launcher = self.root / "sc"
        launcher.write_text("#!/bin/sh\nexec sh .super-coder/scripts/dispatch.sh \"$@\"\n")
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
        (self.root / ".sc-state").mkdir(exist_ok=True)
        self.configure_host("FreeBSD")
        function = subprocess.run(
            [sys.executable, str(ENGINE / "scripts" / "shell_alias.py"), "--print", "bash"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        subfloor_result = subprocess.run(
            ["bash", "-c", function + "\nsubfloor install"],
            cwd=self.root,
            env={
                **os.environ,
                "SC_PYTHON": str(python),
            },
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(subfloor_result.returncode, 0)
        self.assertIn("no native compatibility path exists", subfloor_result.stderr)
        self.assertFalse((self.root / "python-ran").exists())

    def test_platform_environment_cannot_override_test_host(self) -> None:
        python = self.sentinel_python()
        self.configure_host("FreeBSD")

        completed = self.invoke(
            str(python),
            "install",
            extra_env={
                "SC_PLATFORM_UNAME": "Linux",
                "SC_PLATFORM_OS_RELEASE": "/tmp/ignored-os-release",
            },
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn("detected kernel: FreeBSD", completed.stderr)
        self.assertFalse((self.root / "python-ran").exists())
        self.assertFalse((self.root / ".super-coder/scripts/install-ran").exists())

    def test_tracked_launcher_leaves_operator_override_to_its_selected_body(self) -> None:
        _source, caller, home = self.tracked_launcher_fixture()
        override = self.root / "arbitrary-dispatch.sh"
        override.write_text(
            "#!/bin/sh\n"
            f"touch {shlex.quote(str(self.root / 'override-ran'))}\n"
            "exit 0\n"
        )
        environment = {
            **os.environ,
            "HOME": str(home),
            "SC_DISPATCH": str(override),
        }
        environment.pop("WSL_DISTRO_NAME", None)
        environment.pop("WSL_INTEROP", None)

        completed = subprocess.run(
            [str(caller / "sc"), "install"],
            cwd=caller,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue((self.root / "override-ran").exists())
        self.assertFalse((self.root / "live-dispatch-ran").exists())

    def test_missing_explicit_interpreter_stops_before_target(self) -> None:
        selected = str(self.root / "missing-python")
        completed = self.invoke(selected)
        self.assertEqual(completed.returncode, 1)
        self.assertTrue(completed.stderr.startswith(
            "✗ host Python preflight: the engine's tracked baseline is Python 3.14 "
            "(decision #240); any other interpreter fails later with a worse message.\n"),
            completed.stderr)
        self.assertIn(f"SC_PYTHON '{selected}' is not executable", completed.stderr)
        self.assertIn("export SC_PYTHON=", completed.stderr)
        self.assertFalse((self.root / ".super-coder/scripts/install-ran").exists())

    def test_other_python_minors_stop_before_target(self) -> None:
        for version in ((3, 13, 9), (3, 15, 0)):
            with self.subTest(version=version):
                selected = self.versioned_python(
                    "python" + "".join(str(part) for part in version[:2]), version
                )
                completed = self.invoke(str(selected))
                self.assertEqual(completed.returncode, 1)
                self.assertTrue(completed.stderr.startswith(
                    "✗ host Python preflight: the engine's tracked baseline is "
                    "Python 3.14 (decision #240)"), completed.stderr)
                self.assertIn("Python 3.14.x required", completed.stderr)
                self.assertIn(
                    "reports " + ".".join(map(str, version)), completed.stderr
                )
                self.assertIn(
                    "recovery: install Python 3.14.x with sqlite3",
                    completed.stderr,
                )
                self.assertFalse(
                    (self.root / ".super-coder/scripts/install-ran").exists()
                )

    def test_valid_override_executes_the_reported_exact_interpreter(self) -> None:
        selected = self.root / "python314"
        selected = self.wrapper(
            selected.name,
            f"{selected}|3.14.7|3.53.4",
        )
        completed = self.invoke(str(selected))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            (self.root / ".super-coder/scripts/install-ran").read_text(),
            "yes",
        )

    def test_running_interpreter_passes_the_real_probe(self) -> None:
        completed = self.invoke(sys.executable)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            (self.root / ".super-coder/scripts/install-ran").read_text(),
            "yes",
        )

    def test_only_shell_implemented_help_bypasses_the_probe(self) -> None:
        selected = str(self.root / "missing-python")
        for command in ("deps", "test", "lint", "typecheck"):
            with self.subTest(command=command):
                help_result = self.invoke(selected, command, "-h")
                self.assertEqual(help_result.returncode, 0, help_result.stderr)
                self.assertEqual(
                    help_result.stdout,
                    f"Usage: ./sc {command} [-h|--help]\n",
                )
                self.assertNotIn("host Python preflight", help_result.stderr)
        recovery = "export SC_PYTHON=/absolute/path/to/python3"

        for command in ("rebuild",):
            with self.subTest(command=command):
                completed = self.invoke(selected, command, "-h")
                self.assertEqual(completed.returncode, 1)
                self.assertIn(
                    f"SC_PYTHON '{selected}' is not executable",
                    completed.stderr,
                )
                self.assertIn(
                    recovery,
                    completed.stderr,
                )
                self.assertNotIn("No such file or directory", completed.stderr)
                self.assertFalse((self.root / ".venv").exists())


class OptionalTomlTest(unittest.TestCase):
    def test_kimi_toml_is_skipped_when_parser_is_unavailable(self) -> None:
        with (
            mock.patch.object(toml_compat, "AVAILABLE", False),
            mock.patch.object(model_catalog.shutil, "which", return_value="/bin/kimi"),
        ):
            self.assertEqual(model_catalog._from_kimi_config({}, mock.Mock()), [])

    def test_non_toml_manifests_survive_without_parser(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            requirements = root / "requirements.txt"
            package = root / "package.json"
            pyproject = root / "pyproject.toml"
            cargo = root / "Cargo.toml"
            requirements.write_text("httpx==1.2.3\n")
            package.write_text('{"dependencies":{"express":"4.0.0"}}')
            pyproject.write_text('[project]\ndependencies=["ignored"]\n')
            cargo.write_text('[dependencies]\nserde="1"\n')
            with mock.patch.object(toml_compat, "AVAILABLE", False):
                self.assertEqual(
                    map_repo.deps_requirements(requirements),
                    [("pip", "httpx", "==1.2.3", "runtime", "requirements.txt")],
                )
                self.assertEqual(
                    map_repo.deps_package_json(package),
                    [("npm", "express", "4.0.0", "runtime", "package.json")],
                )
                self.assertEqual(map_repo.deps_pyproject(pyproject), [])
                self.assertEqual(map_repo.deps_cargo(cargo), [])


class Python314SourceContractTest(unittest.TestCase):
    def test_every_maintained_setup_python_selector_is_exact(self) -> None:
        workflow_roots = (ROOT / ".github" / "workflows",)
        selectors: dict[str, list[str]] = {}
        for workflow_root in workflow_roots:
            for path in workflow_root.glob("*.yml"):
                matches = re.findall(
                    r"python-version:\s*['\"]?([^'\"\s]+)",
                    path.read_text(),
                )
                if matches:
                    selectors[str(path.relative_to(ROOT))] = matches

        self.assertEqual(
            selectors,
            {
                ".github/workflows/render-check.yml": ["3.14"],
                ".github/workflows/tests.yml": ["3.14", "3.14", "3.14", "3.14", "3.14"],
                ".github/workflows/trusted-main.yml": ["3.14"],
            },
        )

    def test_host_contract_name_and_runtime_defaults_are_stable(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text()
        dockerfile = (ENGINE / "Dockerfile").read_text()

        self.assertIn("name: Python 3.14 Linux host contract", workflow)
        self.assertNotIn("Python 3.9 Linux host contract", workflow)
        self.assertIn("ARG SC_PARENT_IMAGE=python:3.14-slim", dockerfile)
        self.assertEqual(sandbox_devkit.DEFAULT_PARENT_IMAGE, "python:3.14-slim")

if __name__ == "__main__":
    unittest.main(verbosity=2)
