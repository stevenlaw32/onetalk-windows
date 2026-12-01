param(
    [string]$Installer,
    [string]$InstallDir,
    [string]$Python,
    [string]$ReportPath,
    [string]$DesktopShortcut,
    [string]$StartMenuShortcut,
    [string]$UninstallKey,
    [string]$FaultInjection,
    [string]$HarnessTestRoot,
    [switch]$HarnessSimulateSuccess
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Results = Join-Path $ProjectRoot "test-results"
$RunId = "{0}-{1}" -f (Get-Date -Format "yyyyMMdd-HHmmss"), ([Guid]::NewGuid().ToString("N").Substring(0, 8))

if (-not $Installer) {
    $Installer = Join-Path $ProjectRoot "dist\installer\OneTalk-Windows-Setup-1.0.0.exe"
}
if (-not $InstallDir) {
    $InstallDir = Join-Path $env:LOCALAPPDATA "Programs\OneTalk"
}
if (-not $Python) {
    $Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
}
if (-not $ReportPath) {
    $ReportPath = Join-Path $Results "installer-acceptance-$RunId.json"
}
if (-not $DesktopShortcut) {
    $DesktopShortcut = Join-Path ([Environment]::GetFolderPath("DesktopDirectory")) "OneTalk.lnk"
}
if (-not $StartMenuShortcut) {
    $StartMenuShortcut = Join-Path ([Environment]::GetFolderPath("Programs")) "OneTalk\OneTalk.lnk"
}
if (-not $UninstallKey) {
    $UninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{72A573D0-12AE-4E92-A7B6-9E49498A0BE7}_is1"
}

$Installer = [IO.Path]::GetFullPath($Installer)
$InstallDir = [IO.Path]::GetFullPath($InstallDir)
$Python = [IO.Path]::GetFullPath($Python)
$ReportPath = [IO.Path]::GetFullPath($ReportPath)
$DesktopShortcut = [IO.Path]::GetFullPath($DesktopShortcut)
$StartMenuShortcut = [IO.Path]::GetFullPath($StartMenuShortcut)
$InstalledExe = Join-Path $InstallDir "OneTalk.exe"
$DesktopBackup = "$DesktopShortcut.onetalk-acceptance-backup"
$StartMenuBackup = "$StartMenuShortcut.onetalk-acceptance-backup"
$StartedAt = Get-Date
$InstallerHash = $null
$InstalledExeHash = $null
$AcceptanceReport = $null
$Uninstaller = $null
$CoverProcess = $null
$InstallAttempted = $false
$PrimaryFailure = $null
$SuccessChecks = $null
$FlowPassed = $false
$CleanupErrors = [Collections.Generic.List[object]]::new()
$FaultPoints = @(
    $FaultInjection -split "," |
        ForEach-Object { $_.Trim() } |
        Where-Object { $_ }
)

if ($FaultPoints.Count -gt 0 -or $HarnessSimulateSuccess) {
    if ($env:ONETALK_ACCEPTANCE_ALLOW_FAULT_INJECTION -ne "1") {
        throw "Acceptance fault injection is not enabled"
    }
    if (-not $HarnessTestRoot) {
        throw "HarnessTestRoot is required for fault injection"
    }
    $HarnessTestRoot = [IO.Path]::GetFullPath($HarnessTestRoot).TrimEnd([char[]]"\/")
    $TestPrefix = "$HarnessTestRoot$([IO.Path]::DirectorySeparatorChar)"
    foreach ($Candidate in @($Installer, $InstallDir, $ReportPath, $DesktopShortcut, $StartMenuShortcut)) {
        $ResolvedCandidate = [IO.Path]::GetFullPath($Candidate)
        if ($ResolvedCandidate -ne $HarnessTestRoot -and -not $ResolvedCandidate.StartsWith($TestPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Fault-injection path is outside HarnessTestRoot: $ResolvedCandidate"
        }
    }
    if (-not $UninstallKey.StartsWith("HKCU:\Software\OneTalkAcceptanceTests\", [StringComparison]::OrdinalIgnoreCase)) {
        throw "Fault-injection uninstall key is outside the test registry namespace"
    }
    $Results = Join-Path $HarnessTestRoot "results"
}

$AcceptanceHome = Join-Path $Results "installer-user-data-$RunId"
$PreserveMarker = Join-Path $AcceptanceHome "uninstall-must-preserve.txt"

$InstallDirExistedBefore = Test-Path -LiteralPath $InstallDir
$UninstallKeyExistedBefore = Test-Path -LiteralPath $UninstallKey
$DesktopState = [ordered]@{
    path = $DesktopShortcut
    backup = $DesktopBackup
    captured = $false
    original_present = $false
    original_sha256 = $null
    backup_created = $false
    product_owned = $false
    final_present = $null
    final_sha256 = $null
    state_restored = $null
}
$StartMenuState = [ordered]@{
    path = $StartMenuShortcut
    backup = $StartMenuBackup
    captured = $false
    original_present = $false
    original_sha256 = $null
    backup_created = $false
    product_owned = $false
    final_present = $null
    final_sha256 = $null
    state_restored = $null
}

function Invoke-HarnessFault {
    param([Parameter(Mandatory = $true)][string]$Point)
    if ($FaultPoints -contains $Point) {
        if ($env:ONETALK_ACCEPTANCE_ALLOW_FAULT_INJECTION -ne "1") {
            throw "Acceptance fault injection is not enabled"
        }
        throw "Injected acceptance failure at $Point"
    }
}

function Add-CleanupError {
    param(
        [Parameter(Mandatory = $true)][string]$Step,
        [Parameter(Mandatory = $true)][string]$Resource,
        [Parameter(Mandatory = $true)]$ErrorRecord
    )
    $CleanupErrors.Add([ordered]@{
        step = $Step
        resource = $Resource
        type = $ErrorRecord.Exception.GetType().Name
        message = $ErrorRecord.Exception.Message
    }) | Out-Null
}

function Invoke-CleanupStep {
    param(
        [Parameter(Mandatory = $true)][string]$Step,
        [Parameter(Mandatory = $true)][string]$Resource,
        [Parameter(Mandatory = $true)][scriptblock]$Action
    )
    try {
        & $Action
    }
    catch {
        Add-CleanupError -Step $Step -Resource $Resource -ErrorRecord $_
    }
}

function Invoke-CheckedProcess {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$ArgumentList
    )
    $Process = Start-Process -FilePath $FilePath -ArgumentList $ArgumentList -Wait -PassThru -WindowStyle Hidden
    if ($Process.ExitCode -ne 0) {
        throw "$FilePath exited with code $($Process.ExitCode)"
    }
}

function Wait-Until {
    param(
        [Parameter(Mandatory = $true)][scriptblock]$Condition,
        [Parameter(Mandatory = $true)][string]$FailureMessage,
        [int]$TimeoutSeconds = 30
    )
    $Deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $Deadline) {
        if (& $Condition) {
            return
        }
        Start-Sleep -Milliseconds 200
    }
    throw $FailureMessage
}

function Get-ShortcutTarget {
    param([Parameter(Mandatory = $true)][string]$Shortcut)
    $Shell = New-Object -ComObject WScript.Shell
    try {
        return $Shell.CreateShortcut($Shortcut).TargetPath
    }
    finally {
        [Runtime.InteropServices.Marshal]::FinalReleaseComObject($Shell) | Out-Null
    }
}

function Assert-ShortcutTarget {
    param(
        [Parameter(Mandatory = $true)][string]$Shortcut,
        [Parameter(Mandatory = $true)][string]$ExpectedTarget
    )
    if (-not (Test-Path -LiteralPath $Shortcut)) {
        throw "Shortcut was not created: $Shortcut"
    }
    $Target = Get-ShortcutTarget -Shortcut $Shortcut
    if ([IO.Path]::GetFullPath($Target) -ne [IO.Path]::GetFullPath($ExpectedTarget)) {
        throw "Shortcut target mismatch: $Shortcut -> $Target"
    }
}

function Get-OwnedUninstaller {
    param([Parameter(Mandatory = $true)]$UninstallEntry)
    if (-not $UninstallEntry.InstallLocation) {
        throw "Uninstall entry has no InstallLocation ownership marker"
    }
    $RegisteredDir = [IO.Path]::GetFullPath($UninstallEntry.InstallLocation).TrimEnd([char[]]"\/")
    $ExpectedDir = $InstallDir.TrimEnd([char[]]"\/")
    if ($RegisteredDir -ne $ExpectedDir) {
        throw "Uninstall entry belongs to a different install directory"
    }
    if (-not $UninstallEntry.UninstallString) {
        throw "Uninstall entry has no UninstallString"
    }
    $Candidate = [IO.Path]::GetFullPath($UninstallEntry.UninstallString.Trim('"'))
    $InstallPrefix = "$ExpectedDir$([IO.Path]::DirectorySeparatorChar)"
    if (-not $Candidate.StartsWith($InstallPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Uninstaller is outside the acceptance install directory"
    }
    return $Candidate
}

function Restore-ShortcutState {
    param(
        [Parameter(Mandatory = $true)]$State,
        [Parameter(Mandatory = $true)][string]$Resource,
        [Parameter(Mandatory = $true)][string]$RestoreFaultPoint
    )
    if (-not $State.captured) {
        return
    }

    if (Test-Path -LiteralPath $State.path) {
        $OwnedByProduct = [bool]$State.product_owned
        if (-not $OwnedByProduct -and $InstallAttempted) {
            try {
                $Target = Get-ShortcutTarget -Shortcut $State.path
                $OwnedByProduct = (
                    [IO.Path]::GetFullPath($Target) -eq [IO.Path]::GetFullPath($InstalledExe)
                )
            }
            catch {
                Add-CleanupError -Step "inspect_product_shortcut" -Resource $Resource -ErrorRecord $_
            }
        }
        if ($OwnedByProduct) {
            Invoke-CleanupStep -Step "remove_product_shortcut" -Resource $Resource -Action {
                Remove-Item -LiteralPath $State.path -Force
            }
        }
        elseif ($State.backup_created) {
            try {
                throw "Shortcut ownership conflict at $($State.path)"
            }
            catch {
                Add-CleanupError -Step "remove_product_shortcut" -Resource $Resource -ErrorRecord $_
            }
        }
    }

    if ($State.backup_created -and (Test-Path -LiteralPath $State.backup)) {
        Invoke-CleanupStep -Step "restore_original_shortcut" -Resource $Resource -Action {
            Invoke-HarnessFault -Point $RestoreFaultPoint
            if (Test-Path -LiteralPath $State.path) {
                throw "Cannot restore original shortcut because target path is occupied"
            }
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $State.path) | Out-Null
            Move-Item -LiteralPath $State.backup -Destination $State.path
        }
    }
}

function Update-ShortcutFinalState {
    param([Parameter(Mandatory = $true)]$State)
    if (-not $State.captured) {
        $State.state_restored = $null
        return
    }
    $State.final_present = Test-Path -LiteralPath $State.path
    if ($State.final_present) {
        try {
            $State.final_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $State.path).Hash
        }
        catch {
            $State.final_sha256 = $null
            Add-CleanupError -Step "verify_shortcut_hash" -Resource $State.path -ErrorRecord $_
        }
    }
    $BackupAbsent = -not (Test-Path -LiteralPath $State.backup)
    if ($State.original_present) {
        $State.state_restored = (
            $State.final_present -and
            $State.final_sha256 -eq $State.original_sha256 -and
            $BackupAbsent
        )
    }
    else {
        $State.state_restored = ((-not $State.final_present) -and $BackupAbsent)
    }
}

function Write-AcceptanceReport {
    param([Parameter(Mandatory = $true)]$Report)
    $Json = $Report | ConvertTo-Json -Depth 8
    try {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ReportPath) | Out-Null
        $Json | Set-Content -LiteralPath $ReportPath -Encoding UTF8
        return $ReportPath
    }
    catch {
        $Fallback = Join-Path $env:TEMP "onetalk-installer-acceptance-$RunId.json"
        $Json | Set-Content -LiteralPath $Fallback -Encoding UTF8
        return $Fallback
    }
}

function Select-DesktopAcceptanceReportPath {
    param(
        [Parameter(Mandatory = $true)][string]$RequestedPath,
        [object[]]$DesktopOutput
    )
    $SelectedPath = $RequestedPath
    foreach ($OutputLine in @($DesktopOutput)) {
        if ($OutputLine -is [string]) {
            try {
                if (Test-Path -LiteralPath $OutputLine -PathType Leaf) {
                    $SelectedPath = [IO.Path]::GetFullPath($OutputLine)
                }
            }
            catch {
                # Non-path application output is not a report candidate.
            }
        }
    }
    return $SelectedPath
}

try {
    New-Item -ItemType Directory -Force -Path $Results, (Split-Path -Parent $ReportPath) | Out-Null
    $InstallRoot = [IO.Path]::GetPathRoot($InstallDir).TrimEnd([char[]]"\/")
    if ($InstallDir.TrimEnd([char[]]"\/") -eq $InstallRoot) {
        throw "Acceptance install directory cannot be a filesystem root"
    }
    if (-not (Test-Path -LiteralPath $Installer)) {
        throw "Installer not found: $Installer"
    }
    if (-not (Test-Path -LiteralPath $Python)) {
        throw "Project Python not found: $Python"
    }
    if ($UninstallKeyExistedBefore) {
        throw "OneTalk is already registered as installed; refusing to replace it during acceptance"
    }
    if ($InstallDirExistedBefore) {
        throw "Acceptance install directory already exists: $InstallDir"
    }
    if (Test-Path -LiteralPath $DesktopBackup) {
        throw "Stale desktop shortcut backup exists: $DesktopBackup"
    }
    if (Test-Path -LiteralPath $StartMenuBackup) {
        throw "Stale start menu shortcut backup exists: $StartMenuBackup"
    }

    $DesktopState.original_present = Test-Path -LiteralPath $DesktopShortcut
    if ($DesktopState.original_present) {
        $DesktopState.original_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $DesktopShortcut).Hash
    }
    $DesktopState.captured = $true
    $StartMenuState.original_present = Test-Path -LiteralPath $StartMenuShortcut
    if ($StartMenuState.original_present) {
        $StartMenuState.original_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $StartMenuShortcut).Hash
    }
    $StartMenuState.captured = $true

    if ($DesktopState.original_present) {
        Move-Item -LiteralPath $DesktopShortcut -Destination $DesktopBackup
        $DesktopState.backup_created = $true
    }
    Invoke-HarnessFault -Point "after_desktop_backup"
    if ($StartMenuState.original_present) {
        Move-Item -LiteralPath $StartMenuShortcut -Destination $StartMenuBackup
        $StartMenuState.backup_created = $true
    }
    Invoke-HarnessFault -Point "after_shortcut_backups"

    if ($HarnessSimulateSuccess) {
        $SimulatedDesktopReport = Join-Path $Results "simulated-desktop-fallback-$RunId.json"
        [ordered]@{ status = "passed"; harness_simulation = $true } |
            ConvertTo-Json |
            Set-Content -LiteralPath $SimulatedDesktopReport -Encoding UTF8
        $AcceptanceReport = Select-DesktopAcceptanceReportPath `
            -RequestedPath (Join-Path $Results "missing-requested-desktop-report-$RunId.json") `
            -DesktopOutput @("non-path output", $SimulatedDesktopReport)
        $SuccessChecks = [ordered]@{
            harness_simulation = $true
            desktop_fallback_path_adopted = ($AcceptanceReport -eq $SimulatedDesktopReport)
            shortcut_restore = $true
            final_report = $true
        }
        $FlowPassed = $true
    }
    else {
    New-Item -ItemType Directory -Force -Path $AcceptanceHome | Out-Null
    Set-Content -LiteralPath $PreserveMarker -Value "preserve" -Encoding ASCII
    $InstallerHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Installer).Hash

    $InstallArguments = @(
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/SP-",
        "/CURRENTUSER",
        "/DIR=`"$InstallDir`"",
        "/TASKS=desktopicon"
    )
    if ($FaultPoints -contains "after_partial_install") {
        $InstallAttempted = $true
        New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
        Set-Content -LiteralPath (Join-Path $InstallDir "partial-install.marker") -Value "owned" -Encoding ASCII
        Invoke-HarnessFault -Point "after_partial_install"
    }
    if ($FaultPoints -contains "after_foreign_uninstall_key") {
        $InstallAttempted = $true
        $ForeignDir = Join-Path $HarnessTestRoot "foreign-install"
        $ForeignMarker = Join-Path $HarnessTestRoot "foreign-uninstaller-executed.marker"
        $ForeignUninstaller = Join-Path $ForeignDir "foreign-uninstaller.cmd"
        New-Item -ItemType Directory -Force -Path $ForeignDir | Out-Null
        @(
            "@echo off",
            "echo executed>`"$ForeignMarker`""
        ) | Set-Content -LiteralPath $ForeignUninstaller -Encoding ASCII
        New-Item -ItemType Directory -Force -Path $UninstallKey | Out-Null
        New-ItemProperty -LiteralPath $UninstallKey -Name "InstallLocation" -Value $ForeignDir -PropertyType String | Out-Null
        New-ItemProperty -LiteralPath $UninstallKey -Name "UninstallString" -Value $ForeignUninstaller -PropertyType String | Out-Null
        Invoke-HarnessFault -Point "after_foreign_uninstall_key"
    }
    $InstallAttempted = $true
    Invoke-CheckedProcess -FilePath $Installer -ArgumentList $InstallArguments

    if (-not (Test-Path -LiteralPath $InstalledExe)) {
        throw "Installed executable is missing: $InstalledExe"
    }
    $InstalledExeHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $InstalledExe).Hash
    Assert-ShortcutTarget -Shortcut $StartMenuShortcut -ExpectedTarget $InstalledExe
    $StartMenuState.product_owned = $true
    Assert-ShortcutTarget -Shortcut $DesktopShortcut -ExpectedTarget $InstalledExe
    $DesktopState.product_owned = $true

    if (-not (Test-Path -LiteralPath $UninstallKey)) {
        throw "Uninstall registry entry was not created: $UninstallKey"
    }
    $UninstallEntry = Get-ItemProperty -LiteralPath $UninstallKey
    $RegisteredInstallDir = [IO.Path]::GetFullPath($UninstallEntry.InstallLocation).TrimEnd([char[]]"\/")
    if ($RegisteredInstallDir -ne $InstallDir.TrimEnd([char[]]"\/")) {
        throw "Uninstall registry InstallLocation mismatch: $($UninstallEntry.InstallLocation)"
    }
    $CandidateUninstaller = Get-OwnedUninstaller -UninstallEntry $UninstallEntry
    if (-not (Test-Path -LiteralPath $CandidateUninstaller)) {
        throw "Uninstaller is missing: $CandidateUninstaller"
    }
    $Uninstaller = $CandidateUninstaller

    $AcceptanceReport = Join-Path $Results "installed-desktop-acceptance-$RunId.json"
    $DesktopOutput = @(
        & $Python (Join-Path $PSScriptRoot "accept_desktop_frozen.py") --exe $InstalledExe --home $AcceptanceHome --report-path $AcceptanceReport
    )
    $DesktopExitCode = $LASTEXITCODE
    $AcceptanceReport = Select-DesktopAcceptanceReportPath `
        -RequestedPath $AcceptanceReport `
        -DesktopOutput $DesktopOutput
    if ($DesktopExitCode -ne 0) {
        throw "Installed desktop acceptance failed with exit code $DesktopExitCode"
    }
    if (-not (Test-Path -LiteralPath $AcceptanceReport)) {
        throw "Desktop acceptance report was not produced: $AcceptanceReport"
    }

    $UpgradeMarker = Join-Path $InstallDir "upgrade-preserve.marker"
    Set-Content -LiteralPath $UpgradeMarker -Value "upgrade" -Encoding ASCII
    $PreviousAcceptanceHome = $env:ONETALK_HOME
    try {
        $env:ONETALK_HOME = $AcceptanceHome
        $CoverProcess = Start-Process -FilePath $InstalledExe -PassThru -WindowStyle Hidden
    }
    finally {
        if ($null -eq $PreviousAcceptanceHome) {
            Remove-Item Env:ONETALK_HOME -ErrorAction SilentlyContinue
        }
        else {
            $env:ONETALK_HOME = $PreviousAcceptanceHome
        }
    }
    Wait-Until -Condition {
        $CoverProcess.Refresh()
        -not $CoverProcess.HasExited
    } -FailureMessage "Installed OneTalk did not remain running before cover install"
    Invoke-CheckedProcess -FilePath $Installer -ArgumentList $InstallArguments
    if (-not $CoverProcess.WaitForExit(15000)) {
        throw "Cover install did not request a controlled OneTalk shutdown"
    }
    if (-not (Test-Path -LiteralPath $UpgradeMarker)) {
        throw "Cover install removed an unrelated existing file"
    }
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $InstalledExe).Hash -ne $InstalledExeHash) {
        throw "Installed executable hash changed during same-version cover install"
    }

    Invoke-CheckedProcess -FilePath $Uninstaller -ArgumentList @(
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART"
    )
    Wait-Until -Condition {
        (-not (Test-Path -LiteralPath $InstallDir)) -and
        (-not (Test-Path -LiteralPath $UninstallKey))
    } -FailureMessage "Uninstall did not finish within 30 seconds"
    if (Test-Path -LiteralPath $StartMenuShortcut) {
        throw "Start menu shortcut remained after uninstall"
    }
    if (Test-Path -LiteralPath $DesktopShortcut) {
        throw "Desktop shortcut remained after uninstall"
    }
    if (-not (Test-Path -LiteralPath $PreserveMarker)) {
        throw "Uninstall removed OneTalk user data"
    }

    $SuccessChecks = [ordered]@{
        silent_install = $true
        installed_exe_present = $true
        start_menu_shortcut = $true
        desktop_shortcut = $true
        uninstall_registry = $true
        installed_lifecycle = $true
        cover_install = $true
        silent_uninstall = $true
        install_dir_removed = $true
        shortcuts_removed = $true
        uninstall_registry_removed = $true
        user_data_preserved = $true
    }
    $FlowPassed = $true
    }
}
catch {
    $PrimaryFailure = [ordered]@{
        type = $_.Exception.GetType().Name
        message = $_.Exception.Message
    }
}
finally {
    if ($CoverProcess -and (-not $CoverProcess.HasExited)) {
        Invoke-CleanupStep -Step "stop_cover_process" -Resource "installation" -Action {
            Stop-Process -Id $CoverProcess.Id -Force
            $CoverProcess.WaitForExit(5000)
        }
    }
    if ($InstallAttempted -and (-not $Uninstaller) -and (Test-Path -LiteralPath $UninstallKey)) {
        Invoke-CleanupStep -Step "discover_uninstaller" -Resource "installation" -Action {
            Invoke-HarnessFault -Point "cleanup.uninstall_lookup"
            $Entry = Get-ItemProperty -LiteralPath $UninstallKey
            $script:Uninstaller = Get-OwnedUninstaller -UninstallEntry $Entry
        }
    }
    if ($InstallAttempted -and $Uninstaller -and (Test-Path -LiteralPath $Uninstaller)) {
        Invoke-CleanupStep -Step "uninstall" -Resource "installation" -Action {
            Invoke-HarnessFault -Point "cleanup.uninstall"
            Invoke-CheckedProcess -FilePath $Uninstaller -ArgumentList @(
                "/VERYSILENT",
                "/SUPPRESSMSGBOXES",
                "/NORESTART"
            )
        }
        Invoke-CleanupStep -Step "wait_for_uninstall" -Resource "installation" -Action {
            Wait-Until -Condition {
                (-not (Test-Path -LiteralPath $InstallDir)) -and
                (-not (Test-Path -LiteralPath $UninstallKey))
            } -FailureMessage "Cleanup uninstall did not finish within 30 seconds"
        }
    }

    if ($InstallAttempted -and (-not $InstallDirExistedBefore) -and (Test-Path -LiteralPath $InstallDir)) {
        Invoke-CleanupStep -Step "remove_owned_install_dir" -Resource "installation" -Action {
            Remove-Item -LiteralPath $InstallDir -Recurse -Force
        }
    }
    if ($InstallAttempted -and (-not $UninstallKeyExistedBefore) -and (Test-Path -LiteralPath $UninstallKey)) {
        $OwnedUninstallKey = $false
        Invoke-CleanupStep -Step "verify_owned_uninstall_key" -Resource "installation" -Action {
            $Entry = Get-ItemProperty -LiteralPath $UninstallKey
            if (-not $Entry.InstallLocation) {
                throw "Created uninstall key has no InstallLocation ownership marker"
            }
            $RegisteredDir = [IO.Path]::GetFullPath($Entry.InstallLocation).TrimEnd([char[]]"\/")
            if ($RegisteredDir -ne $InstallDir.TrimEnd([char[]]"\/")) {
                throw "Created uninstall key belongs to a different install directory"
            }
            $script:OwnedUninstallKey = $true
        }
        if ($OwnedUninstallKey) {
            Invoke-CleanupStep -Step "remove_owned_uninstall_key" -Resource "installation" -Action {
                Remove-Item -LiteralPath $UninstallKey -Recurse -Force
            }
        }
    }

    Restore-ShortcutState -State $DesktopState -Resource "desktop_shortcut" -RestoreFaultPoint "cleanup.desktop_restore"
    Restore-ShortcutState -State $StartMenuState -Resource "start_menu_shortcut" -RestoreFaultPoint "cleanup.start_menu_restore"
    Update-ShortcutFinalState -State $DesktopState
    Update-ShortcutFinalState -State $StartMenuState
}

$InstallDirStateRestored = ((Test-Path -LiteralPath $InstallDir) -eq $InstallDirExistedBefore)
$UninstallRegistryStateRestored = ((Test-Path -LiteralPath $UninstallKey) -eq $UninstallKeyExistedBefore)
$ShortcutStateRestored = (
    $DesktopState.state_restored -ne $false -and
    $StartMenuState.state_restored -ne $false
)
$CleanupOk = (
    $CleanupErrors.Count -eq 0 -and
    $InstallDirStateRestored -and
    $UninstallRegistryStateRestored -and
    $ShortcutStateRestored
)

$DesktopAcceptanceStatus = $null
if ($AcceptanceReport -and (Test-Path -LiteralPath $AcceptanceReport)) {
    try {
        $DesktopAcceptanceStatus = (
            Get-Content -Raw -Encoding UTF8 -LiteralPath $AcceptanceReport |
                ConvertFrom-Json
        ).status
    }
    catch {
        $DesktopAcceptanceStatus = "unreadable"
    }
}

$Cleanup = [ordered]@{
    ok = $CleanupOk
    errors = @($CleanupErrors.ToArray())
    onetalk_processes = @(Get-Process OneTalk -ErrorAction SilentlyContinue).Count
    install_dir_state_restored = $InstallDirStateRestored
    uninstall_registry_state_restored = $UninstallRegistryStateRestored
    shortcut_state_restored = $ShortcutStateRestored
}
$ShortcutReport = [ordered]@{
    desktop = $DesktopState
    start_menu = $StartMenuState
    state_restored = $ShortcutStateRestored
}

if ($FlowPassed -and $CleanupOk -and (-not $PrimaryFailure)) {
    $FinalReport = [ordered]@{
        status = "passed"
        harness_simulation = [bool]$HarnessSimulateSuccess
        started_at = $StartedAt.ToString("o")
        duration_seconds = [math]::Round(((Get-Date) - $StartedAt).TotalSeconds, 3)
        installer = $Installer
        installer_sha256 = $InstallerHash
        install_dir = $InstallDir
        install_dir_is_default = ($InstallDir -eq [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA "Programs\OneTalk")))
        uninstall_key = $UninstallKey
        installed_exe_sha256 = $InstalledExeHash
        desktop_acceptance_report = $AcceptanceReport
        desktop_acceptance_status = $DesktopAcceptanceStatus
        checks = $SuccessChecks
        cleanup = $Cleanup
        shortcuts = $ShortcutReport
    }
    $WrittenReportPath = Write-AcceptanceReport -Report $FinalReport
    Write-Output $WrittenReportPath
    exit 0
}

if (-not $PrimaryFailure) {
    $PrimaryFailure = [ordered]@{
        type = "CleanupFailure"
        message = "Acceptance cleanup did not restore the original state"
    }
}
$FinalReport = [ordered]@{
    status = "failed"
    harness_simulation = [bool]$HarnessSimulateSuccess
    primary_failure = $PrimaryFailure
    started_at = $StartedAt.ToString("o")
    duration_seconds = [math]::Round(((Get-Date) - $StartedAt).TotalSeconds, 3)
    installer = $Installer
    installer_sha256 = $InstallerHash
    install_dir = $InstallDir
    install_dir_is_default = ($InstallDir -eq [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA "Programs\OneTalk")))
    uninstall_key = $UninstallKey
    installed_exe_sha256 = $InstalledExeHash
    desktop_acceptance_report = $AcceptanceReport
    desktop_acceptance_status = $DesktopAcceptanceStatus
    checks = $SuccessChecks
    cleanup = $Cleanup
    shortcuts = $ShortcutReport
}
$WrittenReportPath = Write-AcceptanceReport -Report $FinalReport
Write-Output $WrittenReportPath
Write-Error -Message $PrimaryFailure.message -ErrorAction Continue
exit 1
