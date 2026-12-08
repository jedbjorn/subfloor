"""Native Codex and Claude executable and sign-in discovery."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import install

_NATIVE_AUTH_COMMANDS = {
    "codex": ("login", "status"),
    "claude": ("auth", "status", "--json"),
}


def command(name: str) -> str | None:
    """Prefer the caller's PATH, then the native installer's path on Darwin."""
    if shutil.which(name):
        return name
    if sys.platform == "darwin" and not os.environ.get("SC_SANDBOX"):
        if name in _NATIVE_AUTH_COMMANDS:
            candidate = install.HARNESS_BIN[name]
            if shutil.which(candidate):
                return str(candidate)
    return None


def login_check(name: str, executable: str, *, timeout: float = 5) -> tuple[bool | None, bool]:
    """Ask the harness to check its own credentials, including the Keychain.

    Returns the login verdict and whether the command ran out of time. Only
    those two facts leave this function. Raw output may contain account
    identifiers and is never written to the terminal, logs or the catalogue.
    A `None` verdict means there was none: the command was missing, timed
    out, or answered in a form this function does not recognise.
    """
    try:
        result = subprocess.run(
            [executable, *_NATIVE_AUTH_COMMANDS[name]], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return None, True
    except OSError:
        return None, False
    if name == "claude":
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            return None, False
        if isinstance(payload, dict):
            logged_in = payload.get("loggedIn")
            if type(logged_in) is bool and result.returncode == int(not logged_in):
                return logged_in, False
        return None, False
    if result.returncode == 0:
        return True, False
    lines = result.stdout.splitlines() + result.stderr.splitlines()
    if result.returncode == 1 and any(line.strip().lower() == "not logged in" for line in lines):
        return False, False
    return None, False


def login_status(name: str, executable: str) -> bool | None:
    """The login verdict alone, for callers that do not report a timeout."""
    return login_check(name, executable)[0]


def native_login_notice(name: str, binary: str) -> str | None:
    """Diagnose sign-in from the same native account session as the launcher."""
    if (sys.platform != "darwin" or os.environ.get("SC_SANDBOX")
            or name not in _NATIVE_AUTH_COMMANDS):
        return None
    executable = command(binary)
    if executable is None:
        raise ValueError(f"'{binary}' unavailable; run ./sc ensure-harness")
    if login_status(name, executable) is False:
        login = "codex login" if name == "codex" else "claude auth login"
        return f"{name} reports signed out in this account session. Run `{login}`."
    return None
