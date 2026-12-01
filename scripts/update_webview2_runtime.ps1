$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Target = Join-Path $ProjectRoot "packaging\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"
$Download = "$Target.download"
$Uri = "https://go.microsoft.com/fwlink/?linkid=2124701"

try {
    & curl.exe -L --fail --retry 3 --retry-delay 2 --connect-timeout 30 $Uri -o $Download
    if ($LASTEXITCODE -ne 0) {
        throw "WebView2 download failed with exit code $LASTEXITCODE"
    }
    if ((Get-Item -LiteralPath $Download).Length -lt 100MB) {
        throw "Downloaded file is not the x64 standalone offline installer"
    }
    if ((Get-AuthenticodeSignature -LiteralPath $Download).Status -ne "Valid") {
        throw "Downloaded WebView2 installer does not have a valid Microsoft signature"
    }
    Move-Item -LiteralPath $Download -Destination $Target -Force
    Get-FileHash -Algorithm SHA256 -LiteralPath $Target
}
finally {
    if (Test-Path -LiteralPath $Download) {
        Remove-Item -LiteralPath $Download -Force
    }
}
