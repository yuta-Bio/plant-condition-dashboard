param(
    [switch]$SkipReceiver
)

$ErrorActionPreference = "Stop"

$repoRoot = $PSScriptRoot
Set-Location $repoRoot

$logDir = Join-Path $repoRoot "temp\hub_logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$powershellExe = Join-Path $env:WINDIR "System32\WindowsPowerShell\v1.0\powershell.exe"
$receiverScript = Join-Path $repoRoot "gateway\scripts\run_receiver_windows.ps1"
$dashboardScript = Join-Path $repoRoot "raspberrypi\run_dashboard_windows.ps1"
$syncScript = Join-Path $repoRoot "raspberrypi\sync_raspi_csv_to_windows.ps1"
$receiverConfig = Join-Path $repoRoot "gateway\configs\receiver.windows.toml"
$dashboardConfig = Join-Path $repoRoot "raspberrypi\dashboard.windows.toml"

try {
    & $powershellExe `
        -NoProfile `
        -ExecutionPolicy Bypass `
        -File $syncScript
}
catch {
    Write-Warning "Failed to sync Raspberry Pi CSV before startup: $_"
}

$receiver = $null
if (-not $SkipReceiver) {
    $receiver = Start-Process `
        -FilePath $powershellExe `
        -ArgumentList @(
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-File", $receiverScript,
            "-ConfigPath", $receiverConfig
        ) `
        -WindowStyle Hidden `
        -PassThru
}

$dashboard = Start-Process `
    -FilePath $powershellExe `
    -ArgumentList @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", $dashboardScript,
        "-ConfigPath", $dashboardConfig
    ) `
    -WindowStyle Hidden `
    -PassThru

if ($receiver) {
    Write-Output "Started receiver launcher PID: $($receiver.Id)"
} else {
    Write-Output "Receiver launcher skipped."
}
Write-Output "Started dashboard launcher PID: $($dashboard.Id)"
Write-Output "Logs: $logDir"
