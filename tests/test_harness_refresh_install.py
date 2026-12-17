"""Host harness refresh uses disposable vendor processes, never real installers."""
from __future__ import annotations

import os
import io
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


def test_noninteractive_refresh_twice_continues_after_timed_out_child():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        hung = root / "hung.py"
        hung.write_text(
            "import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "open(sys.argv[1], 'w').write(str(child.pid))\n"
            "print('vendor waiting', flush=True)\n"
            "child.wait()\n"
        )
        good = root / "good.py"
        good.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[1]).touch()\n")
        runner = root / "runner.py"
        runner.write_text(
            "import install, os, sys\n"
            "from pathlib import Path\n"
            "from unittest import mock\n"
            "root = Path(sys.argv[1])\n"
            "install.HARNESS_INSTALL_TIMEOUT = .3\n"
            "install.HARNESS_INSTALL_CLEANUP_TIMEOUT = 1\n"
            "install.HARNESS_INSTALL = {\n"
            " 'first': f'{sys.executable} {root / \"good.py\"} {root / \"first\"}',\n"
            " 'hung': f'{sys.executable} {root / \"hung.py\"} {root / \"child.pid\"}',\n"
            " 'last': f'{sys.executable} {root / \"good.py\"} {root / \"last\"}',\n"
            "}\n"
            "with mock.patch.object(install.shutil, 'which', return_value='/usr/bin/curl'), "
            "mock.patch.object(install, '_harness_installed', side_effect=lambda n: (root / n).exists()), "
            "mock.patch.object(install.global_pointer, 'reconcile'):\n"
            " result = install.update_harnesses()\n"
            "print('RESULT', result, flush=True)\n"
            "sys.exit(any(v == 'failed' for v in result.values()))\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SCRIPTS)
        env["PATH"] = "/usr/bin:/bin"  # no user shell rc or native harness bins
        for _ in range(2):
            with (root / "ops.log").open("w") as log:
                result = subprocess.run(
                    [sys.executable, str(runner), str(root)], cwd=root, env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    timeout=8,
                )
            output = (root / "ops.log").read_text()
            assert result.returncode == 1, output
            assert "installer timed out" in output
            assert "'first': 'installed'" in output or "'first': 'updated'" in output
            assert "'hung': 'failed'" in output
            assert "'last': 'installed'" in output or "'last': 'updated'" in output
            assert (root / "last").exists()
            pid = int((root / "child.pid").read_text())
            # The process group must be gone; a reparented zombie may briefly
            # remain in /proc until the fixture's init reaps it.
            try:
                state = (Path("/proc") / str(pid) / "stat").read_text().split()[2]
            except FileNotFoundError:
                state = "gone"
            assert state in ("gone", "Z")
