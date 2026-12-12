# Subfloor winbox provisioning — fork-agnostic guest provisioner driven by the
# resolved winbox.json the host ships next to this file.
#
# The host copies bootstrap.ps1 (optional), provision.ps1, winbox.json and the
# declared winget manifest into C:\SubfloorTest\ and runs, over SSH:
#
#   powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\SubfloorTest\provision.ps1
#
# Human progress goes to stdout as it happens; the LAST line on stdout is exactly
# one JSON object:
#
#   {"steps":[{"name":"...","ok":true,"detail":"..."}],"ok":true}
#
# The report is emitted even when a step throws: everything between reading the
# config and the last check runs inside one try/catch, and an escaped error
# becomes a failed step named `script`. A host that got no report line cannot
# tell "the guest is broken" from "the script died", so it always gets one.
#
# Exit code is 0 when every step is ok, 1 otherwise.
# Windows PowerShell 5.1 compatible. No external modules. Idempotent.

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Continue'
# Defined up front: under StrictMode, reading $LASTEXITCODE before any native
# command has run is an error.
$global:LASTEXITCODE = 0

$script:Steps = @()
# Directories a tool was installed into that the registry PATH does not name
# (the per-user WindowsApps alias dir is the standing example). Re-applied
# after every refresh.
$script:PathExtras = @()
$DetailLimit = 2000

# winget's "no applicable upgrade / already installed" result. The exit code is
# invariant; the English sentence it prints is not, so the code is the primary
# signal and the text only a fallback for an older winget.
$WingetNoApplicableUpgrade = -1978335131

function Get-Truncated {
    param([string]$Text)
    if ($null -eq $Text) { return '' }
    $flat = $Text.Trim()
    if ($flat.Length -gt $DetailLimit) {
        $flat = $flat.Substring(0, $DetailLimit) + ' ...[truncated]'
    }
    return $flat
}

function Add-StepResult {
    param(
        [string]$Name,
        [bool]$Ok,
        [string]$Detail
    )
    $clean = Get-Truncated -Text $Detail
    $script:Steps += ,([ordered]@{ name = $Name; ok = $Ok; detail = $clean })
    $marker = 'FAIL'
    if ($Ok) { $marker = ' ok ' }
    Write-Host ("[$marker] $Name - $clean")
}

function Invoke-Native {
    # Run one executable DIRECTLY with an argument ARRAY, capturing stdout and
    # stderr together. Never through cmd.exe: cmd re-parses the line it is
    # handed, so an argument carrying a quoted path (winget import
    # --import-file "C:\dir\manifest.json") reaches the program with the quote
    # characters still in it and the file is never found. Passing an array to
    # the call operator hands each argument over intact - no quoting, no
    # re-parsing, no escaping rules to get wrong.
    param(
        [string]$Exe,
        [string[]]$Arguments = @()
    )
    # An absent executable is a RESULT here, not an exception: `& 'python'`
    # with no python installed throws CommandNotFoundException, whereas the
    # cmd.exe route this replaced simply returned 9009. Callers branch on the
    # exit code, so keep that shape.
    # Prefer a real file over the Store's app-execution-alias stubs: the stubs
    # under %LOCALAPPDATA%\Microsoft\WindowsApps are zero-byte reparse points
    # (python.exe there opens the Store and exits 9009).
    $resolved = $null
    foreach ($candidate in @(Get-Command -Name $Exe -All -ErrorAction SilentlyContinue)) {
        $source = [string]$candidate.Source
        if ($source -and (Test-Path -LiteralPath $source)) {
            $item = Get-Item -LiteralPath $source -ErrorAction SilentlyContinue
            if ($item -and $item.Length -eq 0) { continue }
        }
        $resolved = $candidate
        break
    }
    if ($null -eq $resolved) {
        $resolved = Get-Command -Name $Exe -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if ($null -eq $resolved) {
        return @{ Output = "'$Exe' is not recognized as a command"; ExitCode = 9009 }
    }
    $target = $Exe
    if ($resolved.Source) { $target = [string]$resolved.Source }
    $global:LASTEXITCODE = 0
    $output = & $target @Arguments 2>&1 | Out-String
    $code = $LASTEXITCODE
    if ($null -eq $code) { $code = 0 }
    return @{ Output = $output; ExitCode = [int]$code }
}

function Invoke-Shell {
    # A free-form command line through cmd.exe, for the fork's declared
    # `checks` ONLY. Those are operator-written command lines meant to be
    # interpreted (`dotnet --version`, `where git & git --version`), which is
    # exactly what cmd is for. They must not contain a double quote: the line
    # is re-parsed by cmd and quoting survives no better here than anywhere
    # else. Write a .cmd file and name that instead.
    param([string]$CommandLine)
    $global:LASTEXITCODE = 0
    $output = & cmd.exe /c $CommandLine 2>&1 | Out-String
    $code = $LASTEXITCODE
    if ($null -eq $code) { $code = 0 }
    return @{ Output = $output; ExitCode = [int]$code }
}

function Add-PathExtra {
    # Remember a directory that must stay on PATH across later refreshes.
    param([string]$Directory)
    if (-not $Directory) { return }
    $known = @($script:PathExtras | Where-Object { $_ -eq $Directory })
    if ($known.Count -eq 0) { $script:PathExtras += $Directory }
    Update-PathFromRegistry
}

function Update-PathFromRegistry {
    # winget-installed tools land on PATH in the registry, not in this already
    # running process. Refresh from Machine + User so later steps see them -
    # and re-prepend every remembered extra, because a refresh built purely
    # from the registry would otherwise drop a directory that is not in it
    # (the WindowsApps alias dir being the one that bites).
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    # Extras go AFTER the registry PATH. The per-user WindowsApps directory is
    # one of them and it holds the Store's zero-byte python.exe alias stub;
    # prepended, that stub shadowed a freshly installed Python 3.13 (observed
    # on halo: winget reported success, the recheck ran the stub).
    $parts = @()
    foreach ($chunk in @($machine, $user)) {
        if ($chunk) { $parts += $chunk.Split(';') }
    }
    foreach ($extra in $script:PathExtras) { $parts += $extra }
    $seen = @{}
    $clean = @()
    foreach ($part in $parts) {
        $trimmed = $part.Trim()
        if (-not $trimmed) { continue }
        if ($seen.ContainsKey($trimmed.ToLower())) { continue }
        $seen[$trimmed.ToLower()] = $true
        $clean += $trimmed
    }
    $env:Path = ($clean -join ';')
}

function Test-CommandPresent {
    param([string]$Name)
    $found = Get-Command -Name $Name -ErrorAction SilentlyContinue
    return ($null -ne $found)
}

function Wait-WingetAlias {
    # The winget.exe execution alias appears in the per-user WindowsApps dir a
    # moment after App Installer is registered; put the dir on PATH and wait
    # for the alias for up to 30 seconds.
    $aliasDir = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
    Add-PathExtra -Directory $aliasDir
    for ($attempt = 1; $attempt -le 6; $attempt++) {
        if (Test-Path -LiteralPath (Join-Path $aliasDir 'winget.exe')) { break }
        Start-Sleep -Seconds 5
    }
}

function Install-Winget {
    # Install App Installer (winget) for the current user from Microsoft's own
    # winget-cli GitHub release: the msixbundle plus the dependency packages
    # Microsoft publishes beside it (DesktopAppInstaller_Dependencies.zip:
    # VCLibs, VCLibs UWPDesktop and the Windows App Runtime, one folder per
    # architecture). No Store, no PowerShell Gallery. Returns
    # @{ Ok; Detail } and never throws.
    param([string]$Directory)
    $release = 'https://github.com/microsoft/winget-cli/releases/latest/download'
    $bundleName = 'Microsoft.DesktopAppInstaller_8wekyb3d8bbwe.msixbundle'
    $depsName = 'DesktopAppInstaller_Dependencies.zip'
    $arch = $env:PROCESSOR_ARCHITEW6432
    if (-not $arch) { $arch = $env:PROCESSOR_ARCHITECTURE }
    switch ([string]$arch) {
        'AMD64' { $archDir = 'x64' }
        'ARM64' { $archDir = 'arm64' }
        'x86' { $archDir = 'x86' }
        default { return @{ Ok = $false; Detail = "unsupported processor architecture '$arch'" } }
    }
    if (-not $Directory) { return @{ Ok = $false; Detail = 'no download directory (workspace is empty)' } }
    $stage = "create $Directory"
    try {
        if (-not (Test-Path -LiteralPath $Directory)) {
            New-Item -ItemType Directory -Path $Directory -Force -ErrorAction Stop | Out-Null
        }
        $bundlePath = Join-Path $Directory $bundleName
        $depsZip = Join-Path $Directory $depsName
        $depsDir = Join-Path $Directory 'deps'
        # Windows PowerShell 5.1 may still default to TLS 1.0; GitHub needs 1.2.
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $savedProgress = $ProgressPreference
        $ProgressPreference = 'SilentlyContinue'
        try {
            foreach ($name in @($depsName, $bundleName)) {
                $stage = "download $release/$name"
                Write-Host "downloading $release/$name ..."
                Invoke-WebRequest -Uri "$release/$name" -OutFile (Join-Path $Directory $name) -UseBasicParsing -ErrorAction Stop
            }
            $stage = "extract $depsName"
            if (Test-Path -LiteralPath $depsDir) { Remove-Item -LiteralPath $depsDir -Recurse -Force -ErrorAction Stop }
            Expand-Archive -LiteralPath $depsZip -DestinationPath $depsDir -Force -ErrorAction Stop
            $depFiles = @(Get-ChildItem -LiteralPath (Join-Path $depsDir $archDir) -File -ErrorAction Stop |
                Where-Object { $_.Extension -eq '.appx' -or $_.Extension -eq '.msix' } |
                ForEach-Object { $_.FullName })
            if ($depFiles.Count -eq 0) {
                return @{ Ok = $false; Detail = "extract ${depsName}: no $archDir dependency packages in it" }
            }
            # A dependency already installed at a newer version is satisfied
            # and skipped; only a missing or older one is installed.
            $stage = 'Add-AppxPackage ' + $bundleName
            Write-Host "installing $bundleName with $($depFiles.Count) dependency package(s) ..."
            Add-AppxPackage -Path $bundlePath -DependencyPath $depFiles -ForceApplicationShutdown -ErrorAction Stop
        } finally {
            $ProgressPreference = $savedProgress
        }
        $pkg = Get-AppxPackage -Name 'Microsoft.DesktopAppInstaller' -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $pkg) {
            return @{ Ok = $false; Detail = 'Add-AppxPackage returned but Microsoft.DesktopAppInstaller is not registered for ' + $env:USERNAME }
        }
        Remove-Item -LiteralPath $Directory -Recurse -Force -ErrorAction SilentlyContinue
        $depNames = ($depFiles | ForEach-Object { Split-Path -Leaf $_ }) -join ', '
        return @{ Ok = $true; Detail = ('installed App Installer ' + $pkg.Version + ' from ' + $release + '/' + $bundleName + ' with ' + $depNames) }
    } catch {
        return @{ Ok = $false; Detail = ($stage + ': ' + $_.Exception.Message) }
    }
}

Write-Host 'Subfloor winbox provisioning'

try {

# --- Configuration ----------------------------------------------------------
# The host resolves and validates .subfloor/winbox.json and ships the resolved
# copy here, so every key is present. Defaults below only cover a hand-linked
# guest where the file is missing or unreadable.

$configPath = Join-Path $PSScriptRoot 'winbox.json'
$config = $null
$configDetail = ''
if (Test-Path -LiteralPath $configPath) {
    try {
        $config = Get-Content -LiteralPath $configPath -Raw -ErrorAction Stop | ConvertFrom-Json
        $configDetail = "read $configPath"
    } catch {
        $config = $null
        $configDetail = "unreadable $configPath : $($_.Exception.Message)"
    }
} else {
    $configDetail = "no winbox.json next to provision.ps1; using defaults"
}

function Get-ConfigValue {
    param(
        [string]$Name,
        $Default
    )
    if ($null -eq $config) { return $Default }
    $names = @($config.PSObject.Properties.Name)
    if ($names -notcontains $Name) { return $Default }
    $value = $config.$Name
    if ($null -eq $value) { return $Default }
    return $value
}

$wingetManifest = Get-ConfigValue -Name 'winget_manifest' -Default $null
$checks = @(Get-ConfigValue -Name 'checks' -Default @())
$mcp = [bool](Get-ConfigValue -Name 'mcp' -Default $true)
$mcpPort = [int](Get-ConfigValue -Name 'mcp_port' -Default 8765)
$workspace = [string](Get-ConfigValue -Name 'workspace' -Default 'C:\SubfloorTest')

Write-Host "config: $configDetail"

# --- Step 1: execution policy and workspace ---------------------------------

try {
    $notes = @()
    $policy = [string](Get-ExecutionPolicy -Scope LocalMachine -ErrorAction Stop)
    if ($policy -eq 'Bypass') {
        $notes += 'execution policy already Bypass'
    } else {
        Set-ExecutionPolicy -Scope LocalMachine Bypass -Force -ErrorAction Stop
        $notes += "execution policy $policy -> Bypass"
    }
    if (Test-Path -LiteralPath $workspace) {
        $notes += "$workspace exists"
    } else {
        New-Item -ItemType Directory -Path $workspace -Force -ErrorAction Stop | Out-Null
        $notes += "$workspace created"
    }
    Add-StepResult -Name 'workspace' -Ok $true -Detail ($notes -join '; ')
} catch {
    Add-StepResult -Name 'workspace' -Ok $false -Detail $_.Exception.Message
}

# --- Step 2: winget presence ------------------------------------------------

Update-PathFromRegistry
$wingetNotes = @()
$wingetPresent = Test-CommandPresent -Name 'winget'
if (-not $wingetPresent) {
    # App Installer is a per-user Store package. An account that has never
    # signed in interactively (observed on halo: a freshly created local admin
    # adopted over SSH) has the package provisioned on the machine but no
    # winget.exe execution alias yet, so 'winget' is not recognised even though
    # the package is installed. Re-registering the package for this user
    # creates the alias without the Store or an MSIX download.
    $pkg = Get-AppxPackage -Name 'Microsoft.DesktopAppInstaller' -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $pkg) {
        $pkg = Get-AppxPackage -AllUsers -Name 'Microsoft.DesktopAppInstaller' -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if ($pkg -and $pkg.InstallLocation) {
        $manifest = Join-Path $pkg.InstallLocation 'AppxManifest.xml'
        try {
            Add-AppxPackage -DisableDevelopmentMode -Register $manifest -ErrorAction Stop
            $wingetNotes += ('re-registered App Installer ' + $pkg.Version + ' for ' + $env:USERNAME)
        } catch {
            $wingetNotes += ('App Installer re-register failed: ' + $_.Exception.Message)
        }
        Wait-WingetAlias
        # Resolve again AFTER the registration and the PATH change: the whole
        # point of the block above is that `winget` was not resolvable before.
        $wingetPresent = Test-CommandPresent -Name 'winget'
    } else {
        $wingetNotes += 'App Installer package not present on this machine'
    }
}
$wingetInstalled = $false
$wingetInstallError = $null
if (-not $wingetPresent -and $wingetManifest) {
    # A declared manifest needs winget, so adoption installs it rather than
    # stopping for a person to do it (decision #491). The step fails only
    # when this install fails, and says which part failed.
    Write-Host 'winget not found and winget_manifest is declared; installing App Installer ...'
    # String-only combine: Join-Path resolves the drive and would throw outside
    # Install-Winget for a workspace on a missing drive.
    $install = Install-Winget -Directory ([IO.Path]::Combine($workspace, 'winget-install'))
    if ($install.Ok) {
        $wingetNotes += $install.Detail
        Wait-WingetAlias
        $wingetPresent = Test-CommandPresent -Name 'winget'
        if ($wingetPresent) {
            $wingetInstalled = $true
        } else {
            $wingetInstallError = $install.Detail + ', but winget still does not resolve'
        }
    } else {
        $wingetInstallError = $install.Detail
    }
}
# One path for "winget is present now", whether it was there already, came
# back with the re-registration, or was just installed.
if ($wingetPresent) {
    # Same per-user gap for the source index: Microsoft.Winget.Source is
    # provisioned machine-wide but a first-time account has no registration,
    # and winget then fails every search with 0x8a15000f ('Data required by
    # the source is missing'). Register the machine copy for this user.
    $srcPkg = Get-AppxPackage -Name 'Microsoft.Winget.Source' -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $srcPkg) {
        $srcAll = Get-AppxPackage -AllUsers -Name 'Microsoft.Winget.Source' -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($srcAll -and $srcAll.InstallLocation) {
            try {
                Add-AppxPackage -DisableDevelopmentMode -Register (Join-Path $srcAll.InstallLocation 'AppxManifest.xml') -ErrorAction Stop
                $wingetNotes += ('registered winget source index ' + $srcAll.Version + ' for ' + $env:USERNAME)
            } catch {
                $wingetNotes += ('winget source index register failed: ' + $_.Exception.Message)
            }
        }
    }
    $wingetVersion = Invoke-Native -Exe 'winget' -Arguments @('--version')
    $detail = 'present ' + (Get-Truncated -Text $wingetVersion.Output)
    if ($wingetInstalled) { $detail = 'installed winget; ' + $detail }
    if ($wingetNotes.Count -gt 0) { $detail = $detail + '; ' + ($wingetNotes -join '; ') }
    Add-StepResult -Name 'winget' -Ok $true -Detail $detail
} elseif (-not $wingetManifest) {
    # Nothing declared in winbox.json needs winget (dos-win-mcp ships its own
    # installer), so its absence is not a failure - reporting one would fail
    # an adoption that has everything the fork actually asked for.
    $detail = 'not present; nothing declared needs it (no winget_manifest)'
    if ($wingetNotes.Count -gt 0) { $detail = $detail + ' (' + ($wingetNotes -join '; ') + ')' }
    Add-StepResult -Name 'winget' -Ok $true -Detail $detail
} else {
    $detail = 'winget not found and installing it failed: ' + $wingetInstallError
    if ($wingetNotes.Count -gt 0) { $detail = $detail + ' (' + ($wingetNotes -join '; ') + ')' }
    Add-StepResult -Name 'winget' -Ok $false -Detail $detail
}

# --- Step 3: winget manifest import -----------------------------------------

if (-not $wingetManifest) {
    Add-StepResult -Name 'winget-import' -Ok $true -Detail 'no winget_manifest declared; skipped'
} elseif (-not $wingetPresent) {
    Add-StepResult -Name 'winget-import' -Ok $true -Detail 'skipped: winget is not available'
} else {
    $manifestPath = Join-Path $PSScriptRoot ([string]$wingetManifest)
    if (-not (Test-Path -LiteralPath $manifestPath)) {
        Add-StepResult -Name 'winget-import' -Ok $false -Detail "manifest not found at $manifestPath"
    } else {
        Write-Host "importing winget manifest $manifestPath ..."
        $import = Invoke-Native -Exe 'winget' -Arguments @(
            'import', '--import-file', $manifestPath,
            '--accept-package-agreements', '--accept-source-agreements',
            '--disable-interactivity'
        )
        # winget exits non-zero when every package is already installed; that is
        # the idempotent case, not a failure. The EXIT CODE is the signal - the
        # sentence winget prints is localized.
        $text = [string]$import.Output
        $alreadyInstalled = (
            $import.ExitCode -eq $WingetNoApplicableUpgrade -or
            $text -match 'already installed'
        )
        if ($import.ExitCode -eq 0 -or $alreadyInstalled) {
            Add-StepResult -Name 'winget-import' -Ok $true -Detail ("exit $($import.ExitCode): " + $text)
        } else {
            Add-StepResult -Name 'winget-import' -Ok $false -Detail ("exit $($import.ExitCode): " + $text)
        }
    }
}

# --- Step 4: dos-win-mcp ----------------------------------------------------
# The GUI server the managed `windows-mcp` harness entry reaches through the
# tunnel. Always the latest release: the installer upgrades in place, so it
# runs on every adoption with no skip logic. It installs per user under
# %LOCALAPPDATA%\Programs\dos-win-mcp and registers a service that serves
# Streamable HTTP at /mcp on 127.0.0.1:<mcp_port>.

if (-not $mcp) {
    Add-StepResult -Name 'dos-win-mcp' -Ok $true -Detail 'mcp disabled in winbox.json; skipped'
} else {
    $mcpOk = $true
    $mcpNotes = @()
    $listenerMissing = $false
    $setupUrl = 'https://github.com/jedbjorn/dos-win-mcp/releases/latest/download/dos-win-mcp-setup.exe'
    $setupPath = Join-Path $workspace 'dos-win-mcp-setup.exe'

    Write-Host "downloading $setupUrl ..."
    try {
        # Windows PowerShell 5.1 may still default to TLS 1.0; GitHub needs 1.2.
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $savedProgress = $ProgressPreference
        $ProgressPreference = 'SilentlyContinue'
        try {
            Invoke-WebRequest -Uri $setupUrl -OutFile $setupPath -UseBasicParsing -ErrorAction Stop
        } finally {
            $ProgressPreference = $savedProgress
        }
        $mcpNotes += "downloaded $setupPath"
    } catch {
        $mcpOk = $false
        $mcpNotes += ('download failed: ' + $_.Exception.Message)
    }

    if ($mcpOk) {
        # No `service stop` first: checked on a Windows 10 seat, the
        # installer upgrades over the running service itself (exit 0) and
        # restarts it.
        Write-Host "running dos-win-mcp-setup.exe /PORT=$mcpPort ..."
        $setupArgs = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/MODE=quiet', "/PORT=$mcpPort")
        $setupCode = $null
        try {
            # WaitForExit on the installer itself, never Start-Process -Wait:
            # under 5.1 -Wait also waits for every descendant, and the service
            # the installer starts never exits. Reading Handle first keeps
            # ExitCode available once the process has gone.
            $proc = Start-Process -FilePath $setupPath -ArgumentList $setupArgs -PassThru -ErrorAction Stop
            $null = $proc.Handle
            if ($proc.WaitForExit(600000)) {
                $setupCode = [int]$proc.ExitCode
            } else {
                $mcpOk = $false
                $mcpNotes += 'installer still running after 10 minutes'
            }
        } catch {
            $mcpOk = $false
            $mcpNotes += ('installer did not run: ' + $_.Exception.Message)
        }
        if ($null -ne $setupCode) {
            switch ($setupCode) {
                0 { $mcpNotes += 'installer exit 0' }
                7 {
                    $mcpOk = $false
                    $mcpNotes += 'installer exit 7: files in use, nothing changed'
                }
                9 {
                    $mcpOk = $false
                    $mcpNotes += 'installer exit 9: installed, but a service step failed'
                }
                default {
                    $mcpOk = $false
                    $mcpNotes += "installer exit $setupCode"
                }
            }
        }
    }

    # Confirm the listener; retry for about a minute.
    if ($mcpOk) {
        $listening = $false
        $deadline = (Get-Date).AddSeconds(60)
        while (-not $listening -and (Get-Date) -lt $deadline) {
            try {
                $conn = @(Get-NetTCPConnection -State Listen -LocalPort $mcpPort -ErrorAction SilentlyContinue |
                    Where-Object { $_.LocalAddress -eq '127.0.0.1' })
                if ($conn.Count -gt 0) { $listening = $true; break }
            } catch {
                $listening = $false
            }
            Start-Sleep -Seconds 5
        }
        if ($listening) {
            $mcpNotes += "listener on 127.0.0.1:$mcpPort"
        } else {
            # NOT a failure. The service starts at sign-in, so on a guest with
            # no interactive desktop session it is installed and correct and
            # has simply not started. Adoption continues and the host reports
            # this as a warning; the recovery is `dos-win-mcp service start`
            # over `./sc vm exec`, or a console login.
            $listenerMissing = $true
            $mcpNotes += 'WARNING: installed but no listener yet; a desktop login session may be required'
        }
    }

    Add-StepResult -Name 'dos-win-mcp' -Ok $mcpOk -Detail ($mcpNotes -join '; ')
    if ($listenerMissing) { Write-Host 'dos-win-mcp: no listener yet (see the warning above)' }
}

# --- Step 5: declared checks ------------------------------------------------

Update-PathFromRegistry
if ($checks.Count -eq 0) {
    Add-StepResult -Name 'checks' -Ok $true -Detail 'no checks declared'
} else {
    foreach ($check in $checks) {
        $line = [string]$check
        if (-not $line) { continue }
        Write-Host "check: $line"
        $result = Invoke-Shell -CommandLine $line
        $detail = "exit $($result.ExitCode): " + [string]$result.Output
        Add-StepResult -Name ("check: " + $line) -Ok ($result.ExitCode -eq 0) -Detail $detail
    }
}

} catch {
    # Anything that escaped a step's own handling: the host still gets a report,
    # and the failure is named rather than inferred from a missing line.
    Add-StepResult -Name 'script' -Ok $false -Detail ('unhandled error: ' + $_.Exception.Message)
}

# --- Report -----------------------------------------------------------------
# Exactly one JSON line, last on stdout. Each step is serialized on its own so a
# single-step run still emits a JSON array under Windows PowerShell 5.1.

$allOk = $true
foreach ($step in $script:Steps) {
    if (-not $step.ok) { $allOk = $false }
}

$encoded = @()
foreach ($step in $script:Steps) {
    $encoded += ($step | ConvertTo-Json -Compress -Depth 4)
}
$okLiteral = 'false'
if ($allOk) { $okLiteral = 'true' }
$report = '{"steps":[' + ($encoded -join ',') + '],"ok":' + $okLiteral + '}'

Write-Host ''
Write-Output $report

if ($allOk) { exit 0 }
exit 1
