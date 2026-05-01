# Windows Hub

This repository can run the BLE receiver and dashboard on this Windows PC.

## Files

- `gateway/configs/receiver.windows.toml`
  - Windows-specific BLE receiver config for this plant node.
- `gateway/scripts/run_receiver_windows.ps1`
  - Foreground receiver wrapper that writes a timestamped log file.
- `raspberrypi/dashboard.windows.toml`
  - Windows-specific dashboard config that serves local images and reads moisture data from the Raspberry Pi dashboard API.
- `start_windows_plant_hub.ps1`
  - Launches the receiver and dashboard in the background.
- `stop_windows_plant_hub.ps1`
  - Stops the receiver and dashboard processes started from this repo.
- `register_windows_plant_hub.ps1`
  - Registers a Windows auto-start entry for the dashboard hub at startup/logon, with Startup-folder fallback when startup-task privilege is unavailable.

## Manual Start

```powershell
cd C:\plant-condition-dashboard
powershell -ExecutionPolicy Bypass -File .\start_windows_plant_hub.ps1
```

Logs are written under `temp\hub_logs`.

## Manual Stop

```powershell
cd C:\plant-condition-dashboard
powershell -ExecutionPolicy Bypass -File .\stop_windows_plant_hub.ps1
```

## Auto Start At Logon

```powershell
cd C:\plant-condition-dashboard
powershell -ExecutionPolicy Bypass -File .\register_windows_plant_hub.ps1
```

The script first tries to create a Scheduled Task named `PlantNodeWindowsHub`.
If Windows denies startup-task registration for the current privilege level, it falls back to `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\PlantNodeWindowsHub.vbs`.
Both paths run `start_windows_plant_hub.ps1 -SkipReceiver`, so after a Windows reboot the dashboard endpoint comes back on PCs without a BLE adapter.

## Dashboard

After startup, open:

- `http://localhost:8080/`
- `http://<this-pc-ip>:8080/`

The Windows dashboard keeps serving local tracked-plant images from this repo, but moisture status/trend is fetched from Raspberry Pi `http://plant-pi.local:8080/api/latest`.

The Windows dashboard also exposes:

- `POST /api/trigger-daily-tagged-capture`
  - intended for Raspberry Pi `plant_camera_capture.service`
  - starts the on-demand Windows task `PlantNodeDailyTaggedCapture`
  - default allowlist is `127.0.0.1`, `::1`, and `plant-pi.local`

## iPhone Upload Flow

- Open the dashboard on the iPhone.
- In the `全体画像` panel, use `iPhone写真をアップロード`.
- The uploaded photo is saved as the overview image for that day under `plants\overview`.
- The PC then detects AprilTags in the same image and updates per-plant crops under `plants\<plant-id>`.
- If `C:\Web_image\sam3` and `C:\Web_image\models\sam3\sam3.pt` are available and the `sam3` Python package is installed, the crop uses `AprilTag + SAM3`.
- Otherwise, the dashboard falls back to an `AprilTag heuristic` crop around each detected tag.

