param(
    [string]$ConfigPath = "raspberrypi/dashboard.windows.toml"
)

$ErrorActionPreference = "Stop"
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

$logDir = Join-Path $repoRoot "temp\hub_logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$resolvedConfigPath = if ([System.IO.Path]::IsPathRooted($ConfigPath)) {
    $ConfigPath
} else {
    Join-Path $repoRoot $ConfigPath
}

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

$dashboardTargets = Get-CimInstance Win32_Process | Where-Object {
    $_.Name -eq "python.exe" -and
    $_.CommandLine -like "*raspberrypi\dashboard.py*" -and
    $_.CommandLine -like "*$repoRoot*"
}

if ($dashboardTargets) {
    $ids = ($dashboardTargets | ForEach-Object { $_.ProcessId }) -join ", "
    Write-Host "Stopping existing dashboard process(es): $ids"
    foreach ($proc in $dashboardTargets) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 300
}

$dashboardWrappers = Get-CimInstance Win32_Process | Where-Object {
    $_.Name -eq "powershell.exe" -and
    $_.ProcessId -ne $PID -and
    $_.CommandLine -like "*raspberrypi\run_dashboard_windows.ps1*" -and
    $_.CommandLine -like "*$repoRoot*"
}

if ($dashboardWrappers) {
    foreach ($proc in $dashboardWrappers) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 300
}

$timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
$logPath = Join-Path $logDir "dashboard_$timestamp.log"

"[$(Get-Date -Format o)] start dashboard config=$resolvedConfigPath" | Out-File -FilePath $logPath -Encoding utf8

$env:PYTHONUNBUFFERED = "1"
$env:PYTHONIOENCODING = "utf-8"
try {
    if ($pyCmd.Length -eq 2) {
        & $pyCmd[0] $pyCmd[1] raspberrypi\dashboard.py --config $resolvedConfigPath *>> $logPath
    } else {
        & $pyCmd[0] raspberrypi\dashboard.py --config $resolvedConfigPath *>> $logPath
    }
    if ($LASTEXITCODE -ne 0) {
        throw "dashboard.py exited with code $LASTEXITCODE"
    }
}
catch {
    "[$(Get-Date -Format o)] failed: $_" | Out-File -FilePath $logPath -Append -Encoding utf8
    throw
}
