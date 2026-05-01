param(
    [string]$RemoteHost = $(if ($env:PLANT_DASHBOARD_REMOTE_HOST) { $env:PLANT_DASHBOARD_REMOTE_HOST } else { "pi@plant-pi.local" }),
    [string]$SshKeyPath = $(if ($env:PLANT_DASHBOARD_SSH_KEY) { $env:PLANT_DASHBOARD_SSH_KEY } else { "$HOME\.ssh\id_ed25519" }),
    [string]$RemoteCsvPath = "/var/lib/plant_node/moisture_log.csv",
    [string]$DestinationPath = "gateway\data\moisture_log.raspi.csv"
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

$resolvedDestinationPath = if ([System.IO.Path]::IsPathRooted($DestinationPath)) {
    $DestinationPath
} else {
    Join-Path $repoRoot $DestinationPath
}

$destinationDir = Split-Path -Parent $resolvedDestinationPath
if (-not [string]::IsNullOrWhiteSpace($destinationDir)) {
    New-Item -ItemType Directory -Force -Path $destinationDir | Out-Null
}

$tempPath = "$resolvedDestinationPath.part"
if (Test-Path -LiteralPath $tempPath) {
    Remove-Item -LiteralPath $tempPath -Force
}

try {
    & scp `
        -i $SshKeyPath `
        -o IdentitiesOnly=yes `
        "${RemoteHost}:${RemoteCsvPath}" `
        $tempPath

    if ($LASTEXITCODE -ne 0) {
        throw "scp failed with exit code $LASTEXITCODE"
    }

    Move-Item -LiteralPath $tempPath -Destination $resolvedDestinationPath -Force
    $fileInfo = Get-Item -LiteralPath $resolvedDestinationPath
    Write-Output "Copied Raspberry Pi CSV to $resolvedDestinationPath ($($fileInfo.Length) bytes, updated $($fileInfo.LastWriteTime.ToString('o')))"
}
finally {
    if (Test-Path -LiteralPath $tempPath) {
        Remove-Item -LiteralPath $tempPath -Force
    }
}
