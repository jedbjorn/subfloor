# winbox guest scripts

Two PowerShell scripts that turn a bring-your-own-licence Windows 10/11 guest
into a Subfloor test VM. Both are Windows PowerShell 5.1 compatible, use no
external modules, and are idempotent. Neither carries key material, host names,
tokens or anything fork-specific — one copy serves every fork.

## `bootstrap.ps1`

Run once by the operator in an **elevated** PowerShell inside the guest, before
`./sc vm adopt`. One line, printed by `adopt` and by the runbook:

```powershell
powershell -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol='Tls12'; irm https://raw.githubusercontent.com/jedbjorn/subfloor/<ref>/.super-coder/assets/winbox/bootstrap.ps1 | iex"
```

`<ref>` is the engine's pinned commit (`.sc-state/engine.ref` when present,
else `main`); `adopt --bootstrap-url` overrides it. The explicit `Tls12` is
required: Windows PowerShell 5.1 still negotiates SSL3/TLS1.0 by default and
`raw.githubusercontent.com` refuses that. A guest with no internet can have the
file copied in by any means; the script does not care how it arrived.

What it does, each step reported as `[done]`, `[skipped]` or `[failed]`:

1. Refuses unless elevated; refuses Windows older than 10 1809 (build 17763,
   the first build shipping the OpenSSH server capability). Reports edition,
   release and build.
2. `Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0` when not
   already installed; an install that reports `RestartNeeded` stops here with
   `[failed] openssh-capability` and asks for a reboot, because nothing after it
   can succeed. Then `sshd` to Automatic and running; firewall rule
   `OpenSSH-Server-In-TCP` present and enabled (created as TCP 22 inbound allow
   when missing). A fresh install has no `sshd_config` until sshd's first start
   writes one, so the step waits up to 60s for it and otherwise seeds it from
   `%SystemRoot%\System32\OpenSSH\sshd_config_default`.
3. Makes `PubkeyAuthentication yes` and `PasswordAuthentication yes` explicit in
   `C:\ProgramData\ssh\sshd_config`, rewriting the file (UTF-8, no BOM) and
   restarting `sshd` only when something actually changed. A directive that is
   not already present is inserted BEFORE the first `Match` line, because the
   stock file ends with `Match Group administrators` and an appended directive
   would govern only that group. The default shell stays `cmd.exe`.
4. `Set-ExecutionPolicy -Scope LocalMachine Bypass -Force`; creates
   `C:\SubfloorTest`.
5. Optional AutoLogon (`-AutoLogon` when run as a file, or `SUBFLOOR_AUTOLOGON=1`
   on the `irm | iex` path): prompts once with `Read-Host -AsSecureString` and
   writes the Winlogon `AutoAdminLogon`, `DefaultUserName`, `DefaultDomainName`
   and `DefaultPassword` values so a reset to an offline snapshot boots into a
   desktop session for GUI driving. Throwaway guests only; the password stays
   inside the guest and never crosses to the host.
6. Prints the account, every non-loopback IPv4 address with its interface, and
   the next host command:
   `./sc vm adopt --domain <libvirt-domain> --ssh-user <account> --ssh-host <ip>`.
   The address offered is the one on the interface carrying the IPv4 default
   route, falling back to the first non-APIPA address.

Exit code is 0 when no step failed, 1 otherwise. Three gates exit before the
full report: not elevated, a Windows older than 10 1809, and an OpenSSH
capability install that needs a reboot (which prints the steps taken so far and
changes nothing else). Every other run prints the report.

## `provision.ps1`

Run by the host over SSH as the adopting admin, non-interactively:

```
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\SubfloorTest\provision.ps1
```

It reads `winbox.json` from its **own directory** (`$PSScriptRoot`), prints
human progress lines, and emits exactly one JSON object as the last line of
stdout. Steps:

1. `workspace` — execution policy Bypass and the workspace directory.
2. `winget` — presence check; an account that has never signed in
   interactively has App Installer provisioned but no execution alias, so the
   package (and the `Microsoft.Winget.Source` index) is re-registered for this
   user and `winget` is resolved again. When it is still absent and nothing
   declared needs it (no `winget_manifest`; dos-win-mcp ships its own
   installer), the step is satisfied and nothing is installed. When it is
   still absent and a `winget_manifest` IS declared, the step installs winget
   itself for the adopting user from Microsoft's `microsoft/winget-cli`
   GitHub release: it downloads
   `https://github.com/microsoft/winget-cli/releases/latest/download/DesktopAppInstaller_Dependencies.zip`
   (VCLibs, VCLibs UWPDesktop and the Windows App Runtime, one folder per
   architecture) and
   `https://github.com/microsoft/winget-cli/releases/latest/download/Microsoft.DesktopAppInstaller_8wekyb3d8bbwe.msixbundle`
   into `<workspace>\winget-install`, runs `Add-AppxPackage -Path <bundle>
   -DependencyPath <this architecture's packages>` (a dependency already
   installed at a newer version is skipped), deletes the download directory,
   and resolves `winget` again. No Store and no PowerShell Gallery. The step
   fails only when that install fails, and the detail names the part that
   failed (`create`, `download <url>`, `extract`, `Add-AppxPackage`). Either
   way winget arrived, the source index registration above runs and the
   detail reads `present <version>`, prefixed `installed winget;` when this
   run installed it.
3. `winget-import` — `winget import --import-file <manifest>
   --accept-package-agreements --accept-source-agreements
   --disable-interactivity` when `winget_manifest` is set. Exit code
   `-1978335131` ("no applicable upgrade") is treated as success; the English
   "already installed" text is only a fallback for an older winget.
4. `dos-win-mcp` — when `mcp` is true: downloads the latest release's
   `dos-win-mcp-setup.exe`
   (`https://github.com/jedbjorn/dos-win-mcp/releases/latest/download/dos-win-mcp-setup.exe`)
   into the workspace and runs it as the current user with
   `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /MODE=quiet /PORT=<mcp_port>`,
   waiting for it to exit. It runs on every adoption and upgrades in place,
   over a running service too (the installer stops and restarts it). It
   installs to `%LOCALAPPDATA%\Programs\dos-win-mcp`. Exit code 0 is
   ok; 7 (files in use, nothing changed) and 9 (installed, but a service step
   failed) fail the step and say so, as does any other code. Then a listener
   confirmation on `127.0.0.1:<mcp_port>` retried for about 60s. No listener is
   reported as `WARNING: installed but no listener yet` and does NOT fail the
   step: the service starts at sign-in, so a guest with no desktop session has
   it installed and not started (`dos-win-mcp service start` over
   `./sc vm exec` starts it). Loopback only; the broker tunnel is the route in.
   Python and uv are no longer installed; a fork that needs them lists them in
   its winget manifest.
5. `check: <command>` — one step per `checks` entry, run through `cmd /c` with
   stdout and stderr captured; non-zero exit fails that step. No entries emits
   one `checks` step reporting "no checks declared". A check must NOT contain a
   double quote: cmd re-parses the line and the quotes reach the program as
   literal characters. Put anything that needs quoting in a `.cmd` file.

Every tool the engine itself runs (`winget`) is
invoked NATIVELY with an argument array, never through `cmd.exe`, for exactly
that reason — a quoted manifest path handed to cmd arrives with its quotes
intact and the file is never found. `cmd.exe` survives only for the fork's own
free-form `checks`, which are meant to be interpreted.

Exit code is 0 when every step is ok, 1 otherwise. The JSON report is emitted
even when something throws: an escaped terminating error becomes a failed step
named `script`.

## What the host ships to the guest

`adopt` copies these into the guest workspace (default `C:\SubfloorTest\`) over
`scp` before running the provisioner:

| Guest path | Source |
|---|---|
| `C:\SubfloorTest\provision.ps1` | `.super-coder/assets/winbox/provision.ps1` |
| `C:\SubfloorTest\winbox.json` | resolved from the fork's `.subfloor/winbox.json` |
| `C:\SubfloorTest\<winget_manifest>` | the manifest named by `winbox.json`, resolved from the fork repo |

`bootstrap.ps1` is not shipped by `adopt`; the operator fetches it in the guest
from the public repository, or copies it in by hand.

## `winbox.json`

Fork-tracked at `.subfloor/winbox.json`, every key optional. The host resolves
defaults, validates the shape, and ships a **resolved** copy with every key
present, so the guest never reads fork files:

```json
{
  "winget_manifest": "winget-manifest.json",
  "checks": ["dotnet --version", "git --version"],
  "mcp": true,
  "mcp_port": 8765,
  "workspace": "C:\\SubfloorTest"
}
```

| Key | Type | Default | Meaning |
|---|---|---|---|
| `winget_manifest` | string or null | `winget-manifest.json` when it exists at the repo root, else null | filename of the manifest, shipped next to `provision.ps1` |
| `checks` | list of strings | `[]` | commands run through `cmd /c`; also drive the engine's toolchain check |
| `mcp` | bool | `true` | install dos-win-mcp |
| `mcp_port` | int | `8765` | loopback port for the dos-win-mcp listener (a saved `vm` block's `8000`, the retired Windows-MCP default, is read as `8765`) |
| `workspace` | string | `C:\SubfloorTest` | guest working directory |

In the resolved copy the guest receives, `winget_manifest` is a bare filename
(resolved against `$PSScriptRoot`) or `null`; `checks` is always a list;
`mcp`, `mcp_port` and `workspace` are always present.

## Report contract

`provision.ps1` emits, as the final stdout line:

```json
{"steps":[{"name":"workspace","ok":true,"detail":"..."}],"ok":true}
```

`steps` is always a JSON array (each step is serialized separately, because
Windows PowerShell 5.1 `ConvertTo-Json` collapses a one-element array).
`ok` is the conjunction of every step's `ok`. `detail` carries the captured
command output, truncated to about 2000 characters. Nothing is printed after
this line; the host reads the LAST line of stdout that parses as a JSON object,
so a trailing blank line or a stray tool message costs nothing, and a run that
produced no such line is a `winbox_report_missing` failure rather than a silent
pass.
