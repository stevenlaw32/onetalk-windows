$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
$spec = Join-Path $root "packaging\native_probe.spec"

Push-Location $root
try {
    & $python -m PyInstaller --noconfirm --clean $spec
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $env:ONETALK_TEST_RESULTS = Join-Path $root "test-results\frozen"
    & (Join-Path $root "dist\OneTalkNativeProbe.exe")
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
