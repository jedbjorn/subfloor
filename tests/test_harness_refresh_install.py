"""Host harness refresh uses disposable vendor processes, never real installers."""
from __future__ import annotations

import io
import json
import os
import pty
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".super-coder" / "scripts"


@pytest.mark.parametrize("version", ["1.19.5", "opencode v2.6.5"])
def test_managed_opencode_requires_the_v1_server(tmp_path, version):
    sys.path.insert(0, str(SCRIPTS))
    import install

    # An installer that exits successfully but leaves v2 cannot serve /provider.
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/sh
cat <<'INSTALLER'
[ "$*" = '--version 1.19.5' ] || exit 91
mkdir -p "$HOME/.opencode/bin"
printf '#!/bin/sh\\necho "%s"\\n' "$STUB_VERSION" > "$HOME/.opencode/bin/opencode"
chmod +x "$HOME/.opencode/bin/opencode"
INSTALLER
""")
    curl.chmod(0o755)
    result = subprocess.run(
        ["bash", "-o", "pipefail", "-c", install.HARNESS_INSTALL["opencode"]],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{tmp_path}:{tmp_path}/.opencode/bin:/usr/bin:/bin",
            "STUB_VERSION": version,
        },
        capture_output=True, text=True, timeout=5, check=False,
    )
    assert (result.returncode == 0) == (version == "1.19.5"), result.stderr


@pytest.mark.parametrize(("with_tty", "installer_rc"), [(False, 0), (True, 0), (True, 23)])
def test_managed_codex_update_skips_prompt_and_preserves_failure(tmp_path, with_tty, installer_rc):
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/sh
[ "$*" = '-fsSL https://chatgpt.com/codex/install.sh' ] || exit 90
[ -z "${CODEX_NON_INTERACTIVE+x}" ] || exit 91
cat <<'INSTALLER'
set -eu
if ( : </dev/tty ) 2>/dev/null; then
    touch installer-has-tty
fi
if [ "${CODEX_NON_INTERACTIVE:-}" != 1 ]; then
    echo 'Start Codex now?' >prompt
    codex
    exit 92
fi
echo 'stub Codex installer reached'
exit "$STUB_INSTALLER_RC"
INSTALLER
""")
    curl.chmod(0o755)
    codex = tmp_path / "codex"
    codex.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 1.2.3; else touch launched; fi\n")
    codex.chmod(0o755)
    runner = """
import fcntl, os, sys, termios
from unittest import mock

import install
import seat_conversion

if os.isatty(0):
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
with mock.patch.dict(install.HARNESS_INSTALL, {'codex': install.HARNESS_INSTALL['codex']}, clear=True), \\
     mock.patch.object(install.global_pointer, 'reconcile'), \\
     mock.patch.object(install, 'report_host_runtime'), \\
     mock.patch.object(seat_conversion, 'ensure', return_value={'tier': 'fixture'}):
    sys.exit(install.main(['--update-harnesses']))
"""
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "PYTHONPATH": str(SCRIPTS),
        "STUB_INSTALLER_RC": str(installer_rc),
    }
    master, terminal = pty.openpty() if with_tty else (None, subprocess.DEVNULL)
    try:
        result = subprocess.run(
            [sys.executable, "-c", runner], cwd=tmp_path, env=env,
            stdin=terminal, capture_output=True, text=True, start_new_session=True,
            timeout=10, check=False,
        )
    finally:
        if with_tty:
            os.close(terminal)
            os.close(master)

    assert (tmp_path / "installer-has-tty").exists() == with_tty
    assert not (tmp_path / "prompt").exists()
    assert not (tmp_path / "launched").exists()
    assert result.returncode == int(installer_rc != 0), result.stdout + result.stderr
    if installer_rc:
        assert f"failed (rc={installer_rc})" in result.stdout
        assert "stub Codex installer reached" in result.stdout
        assert "one or more harness updates failed" in result.stderr
    else:
        assert "✓ codex" in result.stdout


def test_installer_keeps_operation_session_and_cannot_read_parent_stdin():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        vendor = root / "vendor.py"
        vendor.write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path(sys.argv[1]).write_text(json.dumps({"
            "'pid': os.getpid(), 'sid': os.getsid(0), 'pgid': os.getpgrp(), "
            "'stdin': sys.stdin.read()}))\n"
        )
        runner = root / "runner.py"
        runner.write_text(
            "import json, install, os, sys\n"
            "from pathlib import Path\n"
            "root = Path(sys.argv[1])\n"
            "(root / 'parent.json').write_text(json.dumps({"
            "'sid': os.getsid(0), 'pgid': os.getpgrp()}))\n"
            "rc, _, _ = install._run_harness_install('test', "
            "f'{sys.executable} {root / \"vendor.py\"} {root / \"vendor.json\"}', 'updating')\n"
            "sys.exit(rc)\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SCRIPTS)
        result = subprocess.run(
            [sys.executable, str(runner), str(root)], cwd=root, env=env,
            input="X", text=True, capture_output=True, start_new_session=True,
            timeout=5, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        parent = json.loads((root / "parent.json").read_text())
        child = json.loads((root / "vendor.json").read_text())
        assert child["sid"] == parent["sid"]
        assert child["pgid"] != parent["pgid"]
        assert child["pgid"] == child["pid"]
        assert child["stdin"] == ""


def test_ctrl_c_stops_owned_installer_group_and_propagates_interrupt():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        runner = root / "runner.py"
        runner.write_text(
            "import install, sys\n"
            "from pathlib import Path\n"
            "root = Path(sys.argv[1])\n"
            "try:\n"
            " install._run_harness_install('test', "
            "f'echo $$ > {root / \"vendor.pid\"}; sleep 1 & child=$!; "
            "echo $child > {root / \"child.pid\"}; touch {root / \"started\"}; "
            "wait $child; touch {root / \"late\"}', 'updating')\n"
            "except KeyboardInterrupt:\n"
            " (root / 'interrupted').touch()\n"
            " sys.exit(130)\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SCRIPTS)
        parent = subprocess.Popen(
            [sys.executable, str(runner), str(root)], cwd=root, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 4
            while not (root / "started").exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert (root / "started").exists()
            os.killpg(parent.pid, signal.SIGINT)
            output, _ = parent.communicate(timeout=5)
            assert parent.returncode == 130, output
            assert (root / "interrupted").exists()
            for pid_file in ("vendor.pid", "child.pid"):
                pid = int((root / pid_file).read_text())
                try:
                    state = (Path("/proc") / str(pid) / "stat").read_text().split()[2]
                except FileNotFoundError:
                    state = "gone"
                assert state in ("gone", "Z"), pid_file
            time.sleep(1.2)
            assert not (root / "late").exists()
        finally:
            if parent.poll() is None:
                os.killpg(parent.pid, signal.SIGKILL)
                parent.wait(timeout=5)


def test_unchanged_observable_version_is_reported_as_unchanged():
    sys.path.insert(0, str(SCRIPTS))
    import install

    output = io.StringIO()
    with mock.patch.dict(install.HARNESS_INSTALL, {"test": "true"}, clear=True), \
            mock.patch.object(install.shutil, "which", return_value="/usr/bin/curl"), \
            mock.patch.object(install, "_harness_installed", return_value=True), \
            mock.patch.object(install, "_observable_harness_version", return_value="1.2.3"), \
            mock.patch.object(install, "_run_harness_install", return_value=(0, "", 0)), \
            mock.patch.object(install.global_pointer, "reconcile"), \
            redirect_stdout(output):
        assert install.update_harnesses() == {"test": "updated"}
    assert "version unchanged (1.2.3)" in output.getvalue()
    assert "✓ test" in output.getvalue()


def test_nonexecutable_expected_binary_is_not_installed():
    sys.path.insert(0, str(SCRIPTS))
    import install

    with tempfile.TemporaryDirectory() as tmp:
        candidate = Path(tmp) / "test"
        candidate.write_text("not executable")
        with mock.patch.dict(install.HARNESS_BIN, {"test": candidate}, clear=True), \
                mock.patch.object(install.shutil, "which", return_value=None):
            assert not install._harness_installed("test")
            candidate.chmod(0o755)
            assert install._harness_installed("test")

        candidate.chmod(0o644)
        with mock.patch.dict(install.HARNESS_INSTALL, {"test": "true"}, clear=True), \
                mock.patch.dict(install.HARNESS_BIN, {"test": candidate}, clear=True), \
                mock.patch.object(install.shutil, "which", side_effect=lambda n: "/usr/bin/curl" if n == "curl" else None), \
                mock.patch.object(install, "_run_harness_install", return_value=(0, "", 0)), \
                mock.patch.object(install.global_pointer, "reconcile"):
            assert install.update_harnesses() == {"test": "failed"}


def test_spawn_failure_and_malformed_version_are_per_vendor_failures():
    sys.path.insert(0, str(SCRIPTS))
    import harness_versions
    import install

    output = io.StringIO()
    real_popen = subprocess.Popen

    def spawn(*args, **kwargs):
        if args[0][-1] == "bad command":
            raise OSError("spawn failed")
        return real_popen(*args, **kwargs)

    with mock.patch.dict(install.HARNESS_INSTALL, {"bad": "bad command", "next": "true"}, clear=True), \
            mock.patch.object(install.shutil, "which", return_value="/usr/bin/curl"), \
            mock.patch.object(install, "_harness_installed", return_value=True), \
            mock.patch.object(install.subprocess, "Popen", side_effect=spawn), \
            mock.patch.object(harness_versions, "probe", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte")), \
            mock.patch.object(install.global_pointer, "reconcile"), \
            redirect_stdout(output):
        assert install.update_harnesses() == {"bad": "failed", "next": "updated"}
    assert "installer could not start" in output.getvalue()
    assert "✓ next" in output.getvalue()


def test_noninteractive_refresh_twice_continues_after_timed_out_child():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        hung = root / "hung.py"
        hung.write_text(
            "import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "open(sys.argv[1], 'w').write(str(child.pid))\n"
            "sys.stdout.buffer.write(b'\\xe2')\n"
            "sys.stdout.buffer.flush()\n"
            "child.wait()\n"
        )
        good = root / "good.py"
        good.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[1]).touch()\n")
        runner = root / "runner.py"
        runner.write_text(
            "import install, seat_conversion, sys\n"
            "from pathlib import Path\n"
            "from unittest import mock\n"
            "root = Path(sys.argv[1])\n"
            "install.HARNESS_INSTALL_TIMEOUT = .3\n"
            "install.HARNESS_INSTALL_CLEANUP_TIMEOUT = 1\n"
            "install.HARNESS_INSTALL = {\n"
            " 'first': f'{sys.executable} {root / \"good.py\"} {root / \"first\"}',\n"
            " 'hung': f'{sys.executable} {root / \"hung.py\"} {root / \"child.pid\"}',\n"
            " 'malformed': \"printf '\\\\377'; exit 1\",\n"
            " 'last': f'{sys.executable} {root / \"good.py\"} {root / \"last\"}',\n"
            "}\n"
            "with mock.patch.object(install.shutil, 'which', return_value='/usr/bin/curl'), "
            "mock.patch.object(install, '_harness_installed', side_effect=lambda n: (root / n).exists()), "
            "mock.patch.object(install.global_pointer, 'reconcile'), "
            "mock.patch.object(install, 'report_host_runtime'), "
            "mock.patch.object(seat_conversion, 'ensure', return_value={'tier': 'fixture'}):\n"
            " sys.exit(install.main(['--update-harnesses']))\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SCRIPTS)
        env["PATH"] = "/usr/bin:/bin"  # no user shell rc or native harness bins
        for _ in range(2):
            with (root / "ops.log").open("w") as log:
                result = subprocess.run(
                    [sys.executable, str(runner), str(root)], cwd=root, env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    timeout=8, check=False,
                )
            output = (root / "ops.log").read_text()
            assert result.returncode == 1, output
            assert "installer timed out" in output
            assert "✓ first" in output
            assert "✗ hung" in output
            assert "✗ malformed" in output
            assert "�" in output.split("✗ hung", 1)[1].split("✗ malformed", 1)[0]
            assert "�" in output.split("✗ malformed", 1)[1]
            assert "✓ last" in output
            assert "one or more harness updates failed" in output
            assert (root / "last").exists()
            pid = int((root / "child.pid").read_text())
            # The process group must be gone; a reparented zombie may briefly
            # remain in /proc until the fixture's init reaps it.
            try:
                state = (Path("/proc") / str(pid) / "stat").read_text().split()[2]
            except FileNotFoundError:
                state = "gone"
            assert state in ("gone", "Z")


def test_real_probe_and_conversion_disarm_after_malformed_claude_version():
    """The post-install conversion runs for both aggregate CLI outcomes."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        home = root / "home"
        bin_dir = root / "bin"
        home.mkdir()
        bin_dir.mkdir()
        for name in ("claude", "opencode", "codex", "vibe", "kimi"):
            binary = bin_dir / name
            version = {"claude": "printf '\\377'", "opencode": "echo 1.19.5"}.get(name, "echo 1.2.3")
            binary.write_text(f"#!/bin/sh\nif [ \"$1\" = --version ]; then {version}; exit 0; fi\nexit 0\n")
            binary.chmod(0o755)
        curl = bin_dir / "curl"
        curl.write_text(
            "#!/bin/sh\n"
            "case \"$*\" in *opencode.ai*) [ \"$FAIL_VENDOR\" != opencode ] || exit 7;; esac\n"
            "printf 'exit 0\\n'\n"
        )
        curl.chmod(0o755)
        runner = root / "runner.py"
        runner.write_text(
            "import harness_versions, install, seat_conversion, sys\n"
            "from pathlib import Path\n"
            "from unittest import mock\n"
            "seat_conversion.EVIDENCE_DIR = Path(sys.argv[1]) / 'evidence'\n"
            "assert harness_versions.probe('claude') is None\n"
            "with mock.patch.object(install.global_pointer, 'reconcile'):\n"
            " sys.exit(install.main(['--update-harnesses']))\n"
        )
        env = os.environ.copy()
        env.update(HOME=str(home), PATH=f"{bin_dir}:/usr/bin:/bin", PYTHONPATH=str(SCRIPTS))
        for fail_vendor, expected_rc in (("", 0), ("opencode", 1)):
            env["FAIL_VENDOR"] = fail_vendor
            with (root / "operation.log").open("w") as log:
                result = subprocess.run(
                    [sys.executable, str(runner), str(root)], cwd=root, env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    check=False, timeout=15,
                )
            output = (root / "operation.log").read_text()
            assert result.returncode == expected_rc, output
            assert "Traceback" not in output
            assert "Claude GUI conversion: disarmed" in output
            assert "version unavailable" in output
            assert output.count("  ✓ ") == 5 - bool(fail_vendor), output
            if fail_vendor:
                assert "✗ opencode" in output
                assert "one or more harness updates failed" in output
            else:
                assert "one or more harness updates failed" not in output
        evidence = [json.loads(path.read_text()) for path in (root / "evidence").glob("*.json")]
        assert any(item.get("tier") == "disarmed" and item.get("version") is None
                   and item.get("error") == "Cannot observe Claude version"
                   for item in evidence)
