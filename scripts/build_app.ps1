$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot

if ($env:ONETALK_ALLOW_DIRTY_BUILD -ne "1") {
    $Dirty = git -C $ProjectRoot status --porcelain
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to inspect Git worktree"
    }
    if ($Dirty) {
        throw "Refusing release build from a dirty worktree. Commit verified changes first."
    }
}
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

& $Python (Join-Path $PSScriptRoot "scan_release.py") `
    --report (Join-Path $ProjectRoot "test-results\release-security-build-pre.json")
if ($LASTEXITCODE -ne 0) {
    throw "Pre-build release security scan failed with exit code $LASTEXITCODE"
}

& $Python -m PyInstaller --noconfirm --clean (Join-Path $ProjectRoot "packaging\onetalk.spec")
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$Exe = Join-Path $ProjectRoot "dist\OneTalk\OneTalk.exe"
if (-not (Test-Path -LiteralPath $Exe)) {
    throw "Expected executable was not produced: $Exe"
}

& $Python (Join-Path $PSScriptRoot "verify_frozen_modules.py") --exe $Exe
if ($LASTEXITCODE -ne 0) {
    throw "Frozen module policy failed with exit code $LASTEXITCODE"
}

& $Python (Join-Path $PSScriptRoot "scan_release.py") `
    --report (Join-Path $ProjectRoot "test-results\release-security-build-post.json")
if ($LASTEXITCODE -ne 0) {
    throw "Post-build release security scan failed with exit code $LASTEXITCODE"
}

Get-FileHash -Algorithm SHA256 -LiteralPath $Exe
