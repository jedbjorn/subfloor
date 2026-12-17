"""Host-runtime sign-in reporting asks each harness, never a saved file.

On a host runtime the harness runs in the account session that runs `sc`. A
credential file left by an earlier sign-in proves nothing about that session
(on macOS the sign-in can sit in a Keychain an SSH session cannot open), so
`doctor` and the host install step take the verdict from the harness's own
status command and say unknown when there is none.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))

import install as install_mod

ACCOUNT = "private-account@example.test"
SIGNED_IN_SCRIPTS = {
    "claude": f"""printf '%s' '{{"loggedIn":true,"email":"{ACCOUNT}"}}'\nexit 0\n""",
    "codex": f"echo 'Logged in using ChatGPT ({ACCOUNT})' >&2\nexit 0\n",
}
SIGNED_OUT_SCRIPTS = {
    "claude": """printf '%s' '{"loggedIn":false}'\nexit 1\n""",
    "codex": "echo 'Not logged in' >&2\nexit 1\n",
}
STATUS_ARGV = {"claude": "auth status --json", "codex": "login status"}
STATUS_COMMANDS = {"claude": "claude auth status", "codex": "codex login status"}


@pytest.fixture
def host(tmp_path, monkeypatch):
    """An account with saved credential files and an empty harness PATH."""
    home = tmp_path / "home"
    bindir = tmp_path / "bin"
    (home / ".codex").mkdir(parents=True)
    (home / ".local" / "share" / "opencode").mkdir(parents=True)
    bindir.mkdir()
    # Every file the sandbox heuristic reads says "logged in".
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": ACCOUNT}}))
    (home / ".codex" / "auth.json").write_text(json.dumps({"tokens": "saved"}))
    (home / ".local" / "share" / "opencode" / "auth.json").write_text(json.dumps({"p": "saved"}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SC_SANDBOX", raising=False)
    monkeypatch.setenv("PATH", str(bindir))
    for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(install_mod, "HARNESS_BIN", {
        name: home / "absent" / name for name in install_mod.HARNESS_BIN
    })
    monkeypatch.setattr(install_mod.platform, "system", lambda: "Linux")
    return bindir


def harness(bindir: Path, name: str, body: str) -> Path:
    """A harness executable that answers only its sign-in status command."""
    script = bindir / name
    script.write_text(
        "#!/bin/sh\n"
        f'[ "$*" = "{STATUS_ARGV.get(name, "auth list")}" ] || {{ echo "unexpected: $*" >&2; exit 64; }}\n'
        f"{body}"
    )
    script.chmod(0o755)
    return script


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_signed_in_comes_from_the_status_command_without_the_account(host, name, capsys):
    harness(host, name, SIGNED_IN_SCRIPTS[name])

    assert install_mod.report_host_logins()[name] == install_mod.SIGNED_IN

    out = capsys.readouterr().out
    assert f"  {name:9} ✓ signed in for this account session" in out
    assert ACCOUNT not in out


LOGIN_COMMANDS = {"claude": "claude auth login", "codex": "codex login"}


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_signed_out_is_reported_even_when_a_saved_credential_file_exists(host, name, capsys):
    harness(host, name, SIGNED_OUT_SCRIPTS[name])

    assert install_mod.harness_login_status()[name] is True  # the file heuristic
    assert install_mod.report_host_logins()[name] == install_mod.SIGNED_OUT

    out = capsys.readouterr().out
    assert (f"  {name:9} ⚠ signed out in this account session — "
            f"run `{LOGIN_COMMANDS[name]}` here\n") in out
    assert "✓" not in out
    assert "Keychain" not in out


def test_a_missing_harness_is_not_installed_rather_than_signed_in(host, capsys):
    assert install_mod.report_host_logins() == {
        "claude": install_mod.NOT_INSTALLED,
        "opencode": install_mod.NOT_INSTALLED,
        "codex": install_mod.NOT_INSTALLED,
    }

    out = capsys.readouterr().out
    assert out.count("– not installed — run ./sc ensure-harness") == 3
    assert "✓" not in out


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_a_harness_without_the_status_command_is_unknown_and_blames_no_timeout(
    host, name, capsys,
):
    harness(host, name, "echo \"error: unknown command 'status'\" >&2\nexit 2\n")

    assert install_mod.report_host_logins()[name] == install_mod.SIGN_IN_UNKNOWN

    out = capsys.readouterr().out
    assert f"  {name:9} ? sign-in unknown — `{STATUS_COMMANDS[name]}` gave no verdict;\n" in out
    assert "within" not in out
    assert "✓" not in out


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_a_status_command_that_vanishes_before_it_runs_is_unknown(host, name, capsys):
    gone = str(host / "gone" / name)
    with mock.patch.object(install_mod, "_harness_executable", return_value=gone):
        assert install_mod.report_host_logins()[name] == install_mod.SIGN_IN_UNKNOWN

    out = capsys.readouterr().out
    assert f"  {name:9} ? sign-in unknown — `{STATUS_COMMANDS[name]}` gave no verdict;\n" in out
    assert "within" not in out
    assert "signed in" not in out


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_a_status_command_that_times_out_is_unknown_and_names_the_limit(
    host, name, capsys, monkeypatch,
):
    harness(host, name, "exec /bin/sleep 30\n")
    monkeypatch.setattr(install_mod, "HOST_LOGIN_TIMEOUT", 0.2)

    assert install_mod.report_host_logins()[name] == install_mod.SIGN_IN_TIMED_OUT

    out = capsys.readouterr().out
    assert (f"  {name:9} ? sign-in unknown — `{STATUS_COMMANDS[name]}` "
            "did not answer within 0.2s;\n") in out
    assert "gave no verdict" not in out
    assert "✓" not in out


def test_opencode_is_reported_as_its_credential_file_not_as_a_sign_in(host, capsys):
    harness(host, "opencode", "exit 0\n")

    assert install_mod.report_host_logins()["opencode"] == install_mod.CREDENTIAL_FILE

    out = capsys.readouterr().out
    assert ("  opencode  ✓ credential file present — "
            "~/.local/share/opencode/auth.json, the store\n") in out
    assert "not a verified sign-in" in out
    assert "signed in" not in out
    assert "logged in" not in out


@pytest.mark.parametrize("content", [None, "{}"])
def test_opencode_without_a_credential_file_says_so(host, content, capsys):
    harness(host, "opencode", "exit 0\n")
    auth = host.parent / "home" / ".local" / "share" / "opencode" / "auth.json"
    auth.unlink()
    if content is not None:
        auth.write_text(content)

    assert install_mod.report_host_logins()["opencode"] == install_mod.NO_CREDENTIAL_FILE

    out = capsys.readouterr().out
    assert ("  opencode  ⚠ no credential file — "
            "~/.local/share/opencode/auth.json, the store\n") in out
    assert "Run `opencode auth login` here." in out
    assert "✓" not in out


def test_the_installer_bin_directory_is_used_when_path_has_no_harness(host, capsys, monkeypatch):
    installed = harness(host, "claude", SIGNED_IN_SCRIPTS["claude"])
    target = host.parent / "home" / ".local" / "bin" / "claude"
    target.parent.mkdir(parents=True)
    installed.rename(target)
    monkeypatch.setattr(install_mod, "HARNESS_BIN", {**install_mod.HARNESS_BIN, "claude": target})

    assert install_mod.report_host_logins()["claude"] == install_mod.SIGNED_IN


KEYCHAIN_ADVICE = (
    "  claude    ⚠ signed out in this account session\n"
    "            A desktop sign-in stored in the macOS Keychain is usable only\n"
    "            from the desktop login session, not from this SSH session.\n"
    "            Run the turn from the desktop login session where Claude is\n"
    "            signed in, or sign in from the session that will run the turn.\n"
)


@pytest.mark.parametrize(("system", "ssh", "expected"), [
    ("Darwin", True, True),
    ("Darwin", False, False),
    ("Linux", True, False),
])
def test_keychain_advice_replaces_the_login_remedy_for_claude_over_ssh_on_macos(
    host, system, ssh, expected, capsys, monkeypatch,
):
    for name in ("claude", "codex"):
        harness(host, name, SIGNED_OUT_SCRIPTS[name])
    monkeypatch.setattr(install_mod.platform, "system", lambda: system)
    if ssh:
        monkeypatch.setenv("SSH_CONNECTION", "192.0.2.1 50000 192.0.2.2 22")

    install_mod.report_host_logins()

    out = capsys.readouterr().out
    plain = "  claude    ⚠ signed out in this account session — run `claude auth login` here\n"
    assert (KEYCHAIN_ADVICE in out) is expected
    assert (plain in out) is not expected
    assert out.count("Keychain") == (1 if expected else 0)
    # Codex has no Keychain sentence, so it keeps the plain remedy everywhere.
    assert "  codex     ⚠ signed out in this account session — run `codex login` here\n" in out


def test_host_doctor_reports_the_session_sign_in_not_the_saved_file(host, capsys):
    harness(host, "claude", SIGNED_OUT_SCRIPTS["claude"])
    harness(host, "codex", SIGNED_IN_SCRIPTS["codex"])

    with mock.patch.object(install_mod, "_host_runtime_selected", return_value=True), \
            mock.patch.object(install_mod, "report_host_runtime"):
        assert install_mod.main(["--check-docker"]) == 0

    out = capsys.readouterr().out
    assert "  claude    ⚠ signed out in this account session" in out
    assert "  codex     ✓ signed in for this account session" in out
    assert "logged in" not in out
    assert ACCOUNT not in out


def test_sandbox_doctor_keeps_the_mounted_credential_file_report(host, capsys):
    harness(host, "claude", SIGNED_OUT_SCRIPTS["claude"])

    with mock.patch.object(install_mod, "_host_runtime_selected", return_value=False), \
            mock.patch.object(install_mod, "report_host_runtime"), \
            mock.patch.object(install_mod, "report_docker"), \
            mock.patch.object(install_mod, "report_host_logins") as host_report:
        assert install_mod.main(["--check-docker"]) == 0

    host_report.assert_not_called()
    out = capsys.readouterr().out
    assert "  claude    ✓ logged in" in out
    assert "  codex     ✓ logged in" in out


class StopAfterSignInStep(Exception):
    """Raised by the step that follows 3.1 so the installer goes no further."""


def run_install_to_the_sign_in_step(tmp_path, argv):
    """Drive the installer's `main` from its guards through step 3.1."""
    import sc_wrapper

    with mock.patch.object(install_mod, "REPO_ROOT", tmp_path), \
            mock.patch.object(install_mod, "is_source_repo", return_value=False), \
            mock.patch.object(install_mod, "already_installed", return_value=False), \
            mock.patch.object(sc_wrapper, "check_install"), \
            mock.patch.object(install_mod, "validate_gitignore"), \
            mock.patch.object(install_mod, "install_provenance", return_value=(None, None)), \
            mock.patch.object(install_mod.instance_state, "resolve",
                              return_value=mock.Mock(instance_id="fixture-instance")), \
            mock.patch.object(install_mod, "report_host_runtime"), \
            mock.patch.object(install_mod, "report_docker"), \
            mock.patch.object(install_mod.global_pointer, "reconcile"), \
            mock.patch.object(install_mod, "ensure_gitignore", side_effect=StopAfterSignInStep), \
            mock.patch.object(install_mod, "report_logins") as saved_files, \
            mock.patch.object(install_mod, "report_host_logins") as session, \
            pytest.raises(StopAfterSignInStep):
        install_mod.main([*argv, "--skip-harness-install"])
    return saved_files, session


def test_host_install_step_reports_the_session_sign_in_not_the_saved_file(host, tmp_path, capsys):
    saved_files, session = run_install_to_the_sign_in_step(tmp_path, ["--runtime", "host"])

    session.assert_called_once_with()
    saved_files.assert_not_called()
    assert "Harness sign-in (this account session" in capsys.readouterr().out


def test_sandbox_install_step_keeps_the_mounted_credential_file_report(host, tmp_path, capsys):
    saved_files, session = run_install_to_the_sign_in_step(tmp_path, [])

    saved_files.assert_called_once_with()
    session.assert_not_called()
    assert "the sandbox mounts these creds in" in capsys.readouterr().out
