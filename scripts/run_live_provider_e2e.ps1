param(
    [string]$Report = "test-results\live-provider-e2e.json"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$ReportPath = [IO.Path]::GetFullPath((Join-Path $ProjectRoot $Report))
$AudioPath = Join-Path $env:TEMP ("onetalk-live-asr-{0}.wav" -f [Guid]::NewGuid().ToString("N"))

try {
    Add-Type -AssemblyName System.Speech
    $Synth = [System.Speech.Synthesis.SpeechSynthesizer]::new()
    try {
        $Synth.SetOutputToWaveFile($AudioPath)
        $Phrase = [Text.Encoding]::UTF8.GetString(
            [Convert]::FromBase64String(
                "5LuK5aSp5aSp5rCU5b6I5aW977yM5oiR5Lus5q2j5Zyo5rWL6K+V6K+t6Z+z6K+G5Yir44CC"
            )
        )
        $Synth.Speak($Phrase)
    }
    finally {
        $Synth.Dispose()
    }

    & $Python (Join-Path $PSScriptRoot "live_provider_smoke.py") `
        --report $ReportPath `
        --audio-wav $AudioPath `
        --exe (Join-Path $ProjectRoot "dist\OneTalk\OneTalk.exe") `
        --installer (Join-Path $ProjectRoot "dist\installer\OneTalk-Windows-Setup-1.0.0.exe")
    if ($LASTEXITCODE -ne 0) {
        throw "Live provider end-to-end smoke failed with exit code $LASTEXITCODE"
    }
}
finally {
    if (Test-Path -LiteralPath $AudioPath) {
        Remove-Item -LiteralPath $AudioPath -Force
    }
}
