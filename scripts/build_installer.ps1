$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Compiler = Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$AppExe = Join-Path $ProjectRoot "dist\OneTalk\OneTalk.exe"
$WebView2Installer = Join-Path $ProjectRoot "packaging\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"

if (-not (Test-Path -LiteralPath $Compiler)) {
    throw "Inno Setup compiler not found: $Compiler"
}
if (-not (Test-Path -LiteralPath $AppExe)) {
    throw "Build OneTalk.exe first: $AppExe"
}
if (-not (Test-Path -LiteralPath $WebView2Installer)) {
    throw "Microsoft WebView2 offline installer is missing: $WebView2Installer"
}
if ((Get-Item -LiteralPath $WebView2Installer).Length -lt 100MB) {
    throw "WebView2 payload is not the x64 standalone offline installer"
}
if ((Get-AuthenticodeSignature -LiteralPath $WebView2Installer).Status -ne "Valid") {
    throw "Microsoft WebView2 offline installer signature is invalid"
}

& $Python (Join-Path $PSScriptRoot "verify_frozen_modules.py") --exe $AppExe
if ($LASTEXITCODE -ne 0) {
    throw "Frozen module policy failed with exit code $LASTEXITCODE"
}

& $Compiler (Join-Path $ProjectRoot "packaging\onetalk.iss")
if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup failed with exit code $LASTEXITCODE"
}

$Installer = Join-Path $ProjectRoot "dist\installer\OneTalk-Windows-Setup-1.0.0.exe"
if (-not (Test-Path -LiteralPath $Installer)) {
    throw "Expected installer was not produced: $Installer"
}

Get-FileHash -Algorithm SHA256 -LiteralPath $Installer
