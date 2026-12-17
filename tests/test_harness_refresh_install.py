"""Host harness refresh uses disposable vendor processes, never real installers."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".super-coder" / "scripts"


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
