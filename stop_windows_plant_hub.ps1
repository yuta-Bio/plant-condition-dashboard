$ErrorActionPreference = "Stop"

$repoRoot = $PSScriptRoot

$targets = Get-CimInstance Win32_Process | Where-Object {
    (
        $_.Name -eq "python.exe" -and
        $_.CommandLine -like "*$repoRoot*" -and
        (
            $_.CommandLine -like "*-m ble_receiver.main*" -or
            $_.CommandLine -like "*raspberrypi\dashboard.py*"
        )
    ) -or (
        $_.Name -eq "powershell.exe" -and
        $_.CommandLine -like "*$repoRoot*" -and
        (
            $_.CommandLine -like "*gateway\scripts\run_receiver.ps1*" -or
            $_.CommandLine -like "*gateway\scripts\run_receiver_windows.ps1*" -or
            $_.CommandLine -like "*raspberrypi\run_dashboard_windows.ps1*"
        )
    )
}

if (-not $targets) {
    Write-Output "No plant hub processes found."
    exit 0
}

$ids = ($targets | ForEach-Object { $_.ProcessId }) -join ", "
Write-Output "Stopping plant hub process(es): $ids"
foreach ($proc in $targets) {
    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
}
