param(
    [string]$ConfigPath = "configs/receiver.toml"
)

$ErrorActionPreference = "Stop"
$projectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $projectRoot
$projectRootPath = $projectRoot.Path

$venvDir = Join-Path $projectRoot ".venv"
$venvPython = Join-Path $venvDir "Scripts\python.exe"

$pyCmd = $null
foreach ($candidate in @("3.12", "3.11", "3.10")) {
    try {
        & py "-$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)'
        if ($LASTEXITCODE -eq 0) {
            $pyCmd = @("py", "-$candidate")
            break
        }
    } catch {
    }
}

if (-not $pyCmd -and (Get-Command python -ErrorAction SilentlyContinue)) {
    & python -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)'
    if ($LASTEXITCODE -eq 0) {
        $pyCmd = @("python")
    }
}

if (-not $pyCmd) {
    throw "Python 3.10+ not found. Please install Python 3.10 or newer."
}

if (Test-Path $venvPython) {
    try {
        $venvMajorText = & $venvPython -c 'import sys; print(sys.version_info.major)'
        $venvMinorText = & $venvPython -c 'import sys; print(sys.version_info.minor)'
        $venvMajor = [int]$venvMajorText
        $venvMinor = [int]$venvMinorText
        if ($venvMajor -lt 3 -or ($venvMajor -eq 3 -and $venvMinor -lt 10)) {
            Write-Host "Existing venv uses Python $($venvMajor).$($venvMinor). Recreating..."
            Remove-Item -Recurse -Force $venvDir
        }
    } catch {
        Write-Host "Existing venv is broken. Recreating..."
        Remove-Item -Recurse -Force $venvDir
    }
}

if (-not (Test-Path $venvPython)) {
    Write-Host "Creating virtual environment at $venvDir using $($pyCmd -join ' ') ..."
    if ($pyCmd.Length -eq 2) {
        & $pyCmd[0] $pyCmd[1] -m venv $venvDir
    } else {
        & $pyCmd[0] -m venv $venvDir
    }
}

# Avoid Bluetooth adapter contention by keeping only one receiver process.
$existingReceivers = Get-CimInstance Win32_Process | Where-Object {
    $_.Name -eq "python.exe" -and
    $_.CommandLine -like "*-m ble_receiver.main*" -and
    $_.CommandLine -like "*$projectRootPath*"
}
if ($existingReceivers) {
    $ids = ($existingReceivers | ForEach-Object { $_.ProcessId }) -join ", "
    Write-Host "Stopping existing receiver process(es): $ids"
    foreach ($proc in $existingReceivers) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 300
}

Write-Host "Installing/updating gateway dependencies ..."
& $venvPython -m pip install -U pip
& $venvPython -m pip install -e ".[dev]"

$env:PYTHONPATH = "src"
& $venvPython -m ble_receiver.main --config $ConfigPath
