# Gateway (Python BLE Receiver)

This directory contains a Python BLE receiver for collecting measurements from the XIAO node.

Current protocol:
- Local Name: `PLANT_NODE_01`
- Service UUID: `12345678-1234-5678-1234-56789abcdef0`
- Characteristic UUID: `12345678-1234-5678-1234-56789abcdef1`
- Payload: `uint16` little-endian (`moisture_raw`)

## Setup

```powershell
cd gateway
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U pip
python -m pip install -e .[dev]
```

## Run

```powershell
cd gateway
python -m ble_receiver.main --config configs/receiver.toml
```

or:

```powershell
cd gateway
.\scripts\run_receiver.ps1
```

The command runs continuously until `Ctrl + C`.
The scanner runs continuously and reacts in real time to target advertisements.
On detection, it does `connect -> read -> CSV append`.
If read fails, it retries once (total 2 attempts) and writes an `ERROR` row to CSV.
Duplicate detections are rate-limited by `logging.event_gap_seconds` in `configs/receiver.toml`.
If no target is detected, heartbeat logs are printed every `logging.heartbeat_seconds`.

## Test

```powershell
cd gateway
$env:PYTHONPATH = "src"
pytest tests
```
