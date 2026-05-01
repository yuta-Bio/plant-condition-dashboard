param(
    [string]$ConfigPath = "gateway/configs/receiver.windows.toml"
)

$ErrorActionPreference = "Stop"
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
Set-Location $repoRoot

$logDir = Join-Path $repoRoot "temp\hub_logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$resolvedConfigPath = if ([System.IO.Path]::IsPathRooted($ConfigPath)) {
    $ConfigPath
} else {
    Join-Path $repoRoot $ConfigPath
}

$runReceiverScript = Join-Path $repoRoot "gateway\scripts\run_receiver.ps1"
$timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
$logPath = Join-Path $logDir "receiver_$timestamp.log"

"[$(Get-Date -Format o)] start receiver config=$resolvedConfigPath" | Out-File -FilePath $logPath -Encoding utf8

$env:PYTHONUNBUFFERED = "1"
try {
    & $runReceiverScript -ConfigPath $resolvedConfigPath *>> $logPath
    if ($LASTEXITCODE -ne 0) {
        throw "run_receiver.ps1 exited with code $LASTEXITCODE"
    }
}
catch {
    "[$(Get-Date -Format o)] failed: $_" | Out-File -FilePath $logPath -Append -Encoding utf8
    throw
}
