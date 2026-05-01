$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$taskName = "PlantNodeDailyTaggedCapture"
$scriptPath = Join-Path $PSScriptRoot "run_daily_tagged_capture.ps1"
$powershellExe = Join-Path $env:WINDIR "System32\WindowsPowerShell\v1.0\powershell.exe"
$userId = "$env:USERDOMAIN\$env:USERNAME"

$action = New-ScheduledTaskAction `
    -Execute $powershellExe `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`""

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 6)
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited

Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Settings $settings `
    -Principal $principal `
    -Description "Run the daily PC-driven SAM3 + AprilTag + autofocus crop pipeline for the plant condition dashboard on demand." `
    -Force | Out-Null

Write-Output "Registered scheduled task: $taskName"
Write-Output "User: $userId"
Write-Output "Action: $powershellExe -NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`""
Write-Output "Working copy: $repoRoot"
Write-Output "Mode: on-demand only (triggered by Raspberry Pi via dashboard HTTP endpoint)"
