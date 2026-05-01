$ErrorActionPreference = "Stop"
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

$logDir = Join-Path $repoRoot "temp\task_logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
$logPath = Join-Path $logDir "daily_tagged_capture_$timestamp.log"

$pyCmd = $null
foreach ($candidate in @("3.12", "3.11", "3.10")) {
    try {
        & py "-$candidate" -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)"
        if ($LASTEXITCODE -eq 0) {
            $pyCmd = @("py", "-$candidate")
            break
        }
    }
    catch {
    }
}

if (-not $pyCmd -and (Get-Command python -ErrorAction SilentlyContinue)) {
    & python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)"
    if ($LASTEXITCODE -eq 0) {
        $pyCmd = @("python")
    }
}

if (-not $pyCmd) {
    throw "Python 3.10+ not found. Please install Python 3.10 or newer."
}

"[$(Get-Date -Format o)] start daily tagged plant capture" | Out-File -FilePath $logPath -Encoding utf8
"[$(Get-Date -Format o)] python command: $($pyCmd -join ' ')" | Out-File -FilePath $logPath -Append -Encoding utf8

$env:PYTHONUNBUFFERED = "1"
$env:PYTHONIOENCODING = "utf-8"

try {
    if ($pyCmd.Length -eq 2) {
        & $pyCmd[0] $pyCmd[1] -u raspberrypi\daily_tagged_plant_capture.py --output-dir plants 2>&1 | Out-File -FilePath $logPath -Append -Encoding utf8
    } else {
        & $pyCmd[0] -u raspberrypi\daily_tagged_plant_capture.py --output-dir plants 2>&1 | Out-File -FilePath $logPath -Append -Encoding utf8
    }
    if ($LASTEXITCODE -ne 0) {
        throw "daily_tagged_plant_capture.py exited with code $LASTEXITCODE"
    }
    "[$(Get-Date -Format o)] completed successfully" | Out-File -FilePath $logPath -Append -Encoding utf8
}
catch {
    $details = ($_ | Out-String).Trim()
    if (-not $details) {
        $details = $_.Exception.Message
    }
    "[$(Get-Date -Format o)] failed: $details" | Out-File -FilePath $logPath -Append -Encoding utf8
    throw
}
