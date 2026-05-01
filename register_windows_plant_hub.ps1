$ErrorActionPreference = "Stop"

$repoRoot = $PSScriptRoot
$taskName = "PlantNodeWindowsHub"
$scriptPath = Join-Path $repoRoot "start_windows_plant_hub.ps1"
$powershellExe = Join-Path $env:WINDIR "System32\WindowsPowerShell\v1.0\powershell.exe"
$userId = "$env:USERDOMAIN\$env:USERNAME"
$startupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
$startupScriptPath = Join-Path $startupDir "PlantNodeWindowsHub.vbs"
$actionArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`" -SkipReceiver"

$action = New-ScheduledTaskAction `
    -Execute $powershellExe `
    -Argument $actionArgs

$triggers = @(
    New-ScheduledTaskTrigger -AtStartup
    New-ScheduledTaskTrigger -AtLogOn -User $userId
)
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero)
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType S4U -RunLevel Limited

Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
Remove-Item -LiteralPath $startupScriptPath -Force -ErrorAction SilentlyContinue

try {
    Register-ScheduledTask `
        -TaskName $taskName `
        -Action $action `
        -Trigger $triggers `
        -Settings $settings `
        -Principal $principal `
        -Description "Start the plant condition dashboard hub in the background at Windows startup/logon." `
        -Force | Out-Null

    Write-Output "Registered scheduled task: $taskName"
    Write-Output "Autostart method: scheduled_task"
    Write-Output "User: $userId"
    Write-Output "Action: $powershellExe $actionArgs"
}
catch {
    $message = $_.Exception.Message
    if ($message -notmatch "Access is denied|0x80070005") {
        throw
    }

    New-Item -ItemType Directory -Force -Path $startupDir | Out-Null
    $vbsLines = @(
        'Set shell = CreateObject("WScript.Shell")',
        "command = Chr(34) & `"$powershellExe`" & Chr(34) & `" -NoProfile -ExecutionPolicy Bypass -File `" & Chr(34) & `"$scriptPath`" & Chr(34) & `" -SkipReceiver`"",
        'shell.Run command, 0, False'
    )
    Set-Content -Path $startupScriptPath -Value $vbsLines -Encoding ASCII

    Write-Warning "Scheduled task registration failed with insufficient privilege. Falling back to Startup folder autostart."
    Write-Output "Registered Startup script: $startupScriptPath"
    Write-Output "Autostart method: startup_folder"
    Write-Output "Action: $powershellExe $actionArgs"
}
