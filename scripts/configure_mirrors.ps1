[CmdletBinding()]
param(
    [string]$Python = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
    [string]$PyPiIndex = "https://mirrors.aliyun.com/pypi/simple/",
    [string]$NpmRegistry = "https://registry.npmmirror.com",
    [ValidateRange(1, 600)]
    [int]$TimeoutSeconds = 120,
    [ValidateRange(0, 20)]
    [int]$Retries = 5
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $Python)) {
    throw "Python 3.12 x64 not found at $Python"
}

& $Python -m pip config --user set global.index-url $PyPiIndex
if ($LASTEXITCODE -ne 0) { throw "Failed to configure the pip index" }

& $Python -m pip config --user set global.timeout $TimeoutSeconds
if ($LASTEXITCODE -ne 0) { throw "Failed to configure the pip timeout" }

& $Python -m pip config --user set global.retries $Retries
if ($LASTEXITCODE -ne 0) { throw "Failed to configure pip retries" }

# HTTPS mirrors have valid certificates. Do not retain an old trusted-host
# override because it weakens certificate verification.
& $Python -m pip config --user unset global.trusted-host 2>$null
if ($LASTEXITCODE -notin @(0, 1)) {
    throw "Failed to remove the obsolete pip trusted-host override"
}

$npm = Get-Command npm -ErrorAction SilentlyContinue
if ($npm) {
    & $npm.Source config set registry $NpmRegistry --location=user
    if ($LASTEXITCODE -ne 0) { throw "Failed to configure the npm registry" }
    Write-Host "npm registry: $(& $npm.Source config get registry)"
} else {
    Write-Host "npm is not installed; npm mirror configuration was skipped."
}

Write-Host "pip index: $(& $Python -m pip config get global.index-url)"
Write-Host "pip timeout: $(& $Python -m pip config get global.timeout)s"
Write-Host "pip retries: $(& $Python -m pip config get global.retries)"
Write-Host "Mirror configuration is ready."
