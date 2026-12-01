[CmdletBinding()]
param(
    [string]$Python = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
    [string]$IndexUrl = "https://mirrors.aliyun.com/pypi/simple/",
    [ValidateRange(1, 600)]
    [int]$TimeoutSeconds = 120,
    [ValidateRange(0, 20)]
    [int]$Retries = 5
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$venvPython = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $Python)) {
    throw "Python 3.12 x64 not found at $Python"
}

if (-not (Test-Path -LiteralPath $venvPython)) {
    & $Python -m venv (Join-Path $root ".venv")
}

Write-Host "Using Python package index: $IndexUrl"

$pipNetworkArgs = @(
    "--index-url", $IndexUrl,
    "--timeout", $TimeoutSeconds,
    "--retries", $Retries,
    "--disable-pip-version-check"
)

& $venvPython -m pip install @pipNetworkArgs --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "pip upgrade failed with exit code $LASTEXITCODE"
}

& $venvPython -m pip install @pipNetworkArgs --prefer-binary -r (Join-Path $root "requirements-dev.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Dependency installation failed with exit code $LASTEXITCODE"
}

& $venvPython -m pip check

if ($LASTEXITCODE -ne 0) {
    throw "Environment bootstrap failed with exit code $LASTEXITCODE"
}

Write-Host "OneTalk development environment is ready."
