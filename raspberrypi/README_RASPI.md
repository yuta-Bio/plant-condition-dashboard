# Raspberry Pi Receiver

This directory contains the continuous BLE advertisement receiver for Raspberry Pi Zero 2 W.

## 1. Install dependencies

```bash
cd /opt/plant-condition-dashboard/raspberrypi
python3 -m venv .venv
source .venv/bin/activate
pip install -U pip
pip install -r requirements.txt
```

## 2. Manual run (continuous every minute)

```bash
cd /opt/plant-condition-dashboard
raspberrypi/.venv/bin/python raspberrypi/receiver.py \
  --continuous \
  --loop-seconds 60 \
  --device-name PNFAST1 \
  --device-name PNFAST2 \
  --csv /var/lib/plant_node/moisture_log.csv
```

## 3. systemd setup (recommended)

```bash
sudo cp raspberrypi/plant_node.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl disable --now plant_node.timer || true
sudo systemctl enable --now plant_node.service
```

## 4. Check status

```bash
systemctl status plant_node.service
journalctl -u plant_node.service -n 100 --no-pager
tail -n 20 /var/lib/plant_node/moisture_log.csv
```

## 5. Web dashboard (same-network access)

The dashboard reads latest values from `/var/lib/plant_node/moisture_log.csv`
and displays one card per plant.
Each card shows:
- portrait-oriented plant image
- latest moisture value/status
- moisture trend line chart (all successful points)

The same CSV also stores:
- `temperature_c_x100`
- `humidity_rh_x100`

These extra columns are logged by `receiver.py` but are not shown on the dashboard.

Plant config file:
- `/opt/plant-condition-dashboard/raspberrypi/dashboard.toml`
- example plant image path: `/opt/plant-condition-dashboard/raspberrypi/assets/IMG_3251.jpg`
- optional moisture calibration per plant:
  - moisture_raw_min (wet side raw)
  - moisture_raw_max (dry side raw)
  - dashboard shows % as (max - raw) / (max - min) * 100 (clamped 0-100)
- if `csv_path` does not exist, dashboard falls back to:
- `/opt/plant-condition-dashboard/gateway/data/moisture_log.csv`
- `/opt/plant-condition-dashboard/data/moisture_log.csv`
- if multiple CSV candidates exist, dashboard automatically uses the most recently updated file

Manual run:

```bash
cd /opt/plant-condition-dashboard
raspberrypi/.venv/bin/python raspberrypi/dashboard.py --config raspberrypi/dashboard.toml
```

systemd run (recommended):

```bash
sudo cp raspberrypi/plant_dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now plant_dashboard.service
```

Access from another device on the same LAN:

```bash
hostname -I
```

Open `http://<raspi_ip>:8080` from your phone/PC on the same network.
If your firewall is enabled, allow TCP 8080.

## 6. Camera module test

First, verify the camera is detected by Raspberry Pi OS:

```bash
rpicam-hello --list-cameras
```

Headless smoke test:

```bash
mkdir -p ~/camera_test
rpicam-hello -n -t 3000
rpicam-jpeg -n -o ~/camera_test/test.jpg
ls -lh ~/camera_test/test.jpg
```

Python capture test with Picamera2:

```bash
sudo apt update
sudo apt install -y python3-picamera2
python3 raspberrypi/camera_capture.py \
  --output ~/camera_test/test_py.jpg \
  --print-metadata
```

Notes:
- `vcgencmd get_camera` may still show `supported=0 detected=0` on current libcamera-based systems, so prefer `rpicam-hello --list-cameras`.
- If `Picamera2` says the device is busy, another `rpicam-*` or Python capture process is still holding the camera.

## 7. Periodic camera capture + dashboard image

The dashboard can show:
- portrait plant image from `plant_image_path`
- latest camera still image from `capture_image_path`

Current latest camera image path:
- `/var/lib/plant_node/camera/plant_01_latest.jpg`
- capture history archive: `/var/lib/plant_node/camera/history`

If the latest camera image does not exist yet, dashboard falls back to:
- `capture_fallback_image_path`

Manual capture:

```bash
cd /opt/plant-condition-dashboard
sudo install -d -o "$(id -un)" -g "$(id -gn)" /var/lib/plant_node/camera
python3 raspberrypi/camera_capture.py \
  --output /var/lib/plant_node/camera/plant_01_latest.jpg \
  --metadata-output /var/lib/plant_node/camera/plant_01_latest.json \
  --archive-dir /var/lib/plant_node/camera/history \
  --hflip \
  --vflip \
  --print-metadata
```

systemd timer setup:

```bash
sudo cp raspberrypi/plant_camera_capture.service /etc/systemd/system/
sudo cp raspberrypi/plant_camera_capture.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now plant_camera_capture.timer
sudo systemctl restart plant_dashboard.service
```

Check status:

```bash
systemctl status plant_camera_capture.timer
journalctl -u plant_camera_capture.service -n 50 --no-pager
ls -lh /var/lib/plant_node/camera/
ls -lh /var/lib/plant_node/camera/history/
```

Current schedule:
- captures one still image per day at `09:00` local time
- after the `09:00` still capture, Raspberry Pi posts to the Windows dashboard endpoint at `http://desktop.local:8080/api/trigger-daily-tagged-capture`
- the desktop then starts the SAM3 + AprilTag + autofocus crop pipeline on demand
- `plant_camera_capture.timer` starts automatically when Raspberry Pi boots
- because `Persistent=true` is enabled, if the Pi was off at `09:00`, one missed daily capture runs soon after boot
- dashboard capture section includes a slider with older images on the left and newer images on the right

Temporary live positioning mode:

```bash
sudo cp raspberrypi/plant_camera_positioning.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start plant_camera_positioning.service
sudo systemctl restart plant_dashboard.service
```

Notes:
- live positioning mode keeps the camera open and updates the latest still image about every `2` seconds
- if you also want faster dashboard refresh while positioning, temporarily set `refresh_seconds = 2` in `dashboard.toml` and restart `plant_dashboard.service`
- when finished, stop it with `sudo systemctl stop plant_camera_positioning.service`

## 8. Windows-side SAM 3 plant center detection

For autofocus window experiments, a single-image helper script is available:
- `raspberrypi/sam3_find_plant_centers.py`
- `raspberrypi/capture_detected_plants.py`

Default local paths expected by the script:
- SAM 3 repo: `C:\Web_image\sam3`
- checkpoint: `C:\Web_image\models\sam3\sam3.pt`

One-time Windows setup example:

```powershell
py -3.12 -m pip install -e "C:\Web_image\sam3[notebooks]"
```

Example run:

```powershell
cd F:\plant-condition-dashboard
py -3.12 raspberrypi\sam3_find_plant_centers.py `
  --image raspberrypi\assets\IMG_3251.jpg `
  --prompt plant `
  --top-k 3 `
  --json-output temp\sam3_plant_centers.json `
  --annotated-output temp\sam3_plant_centers.jpg `
  --mask-overlay-output temp\sam3_plant_centers_masks.jpg
```

Output:
- JSON with `bbox_xyxy`, `center_xy`, `score`, and `mask_area_px`
- optional annotated image with box and center markers
- optional semantic mask overlay image with one tinted region per detection

Notes:
- `center_xy` defaults to the mask centroid; use `--center-mode box` to switch to bbox center
- current implementation is for single-image detection only; AF window conversion is a later step
- on this PC, the first successful test ran on CUDA and returned multiple `plant` detections from `IMG_3251.jpg`

Capture one AF-focused image per detected plant and save bbox crops locally:

```powershell
cd F:\plant-condition-dashboard
py -3.12 raspberrypi\capture_detected_plants.py `
  --detections-json temp\raspi_plant_01_latest_sam3_top12.json `
  --output-dir plants
```

This helper:
- runs Raspberry Pi `camera_capture.py` once per detection with `--af-mode auto`
- prefers `body_point_xy` from `sam3_find_plant_centers.py` when available
- otherwise falls back to `texture_point_xy`, then `center_xy`
- uses a small AF window centered on that focus point
- after autofocus, runs a local manual lens sweep around the autofocus result and keeps the sharpest capture near the focus point
- saves the full captured image under `plants\full`
- saves crop images under `plants`
- saves per-capture metadata under `plants\metadata`
- writes a summary manifest to `plants\manifest.json`

Camera capture autofocus options:
- `camera_capture.py` now accepts `--af-mode`, `--lens-position`, `--af-window`, `--af-wait-seconds`, and `--af-settle-seconds`
- current Raspberry Pi camera orientation rule is to capture with both `--hflip` and `--vflip`
- `--af-window` uses output pixel coordinates as `x,y,width,height`

QR focus sweep helper:

```powershell
cd F:\plant-condition-dashboard
py -3.12 -m pip install zxing-cpp
py -3.12 raspberrypi\qr_focus_sweep.py `
  --output-dir temp\qr_focus_sweep `
  --af-window 2580,2140,420,300
```

This helper:
- optionally runs one autofocus probe on the specified QR window
- builds a 9-point manual focus sweep around the autofocus lens position
- captures all 9 frames on Raspberry Pi
- decodes each frame locally with `zxing-cpp`
- saves `best.jpg`, `best_annotated.jpg`, and `results.json` under the output directory

AprilTag to potted-plant mask matching:

```powershell
cd F:\plant-condition-dashboard
py -3.12 raspberrypi\match_apriltag_potted_plants.py `
  --image temp\apriltag_all.jpg `
  --apriltag-image temp\apriltag_sweep\sweep_01.jpg `
  --apriltag-image temp\apriltag_sweep\sweep_02.jpg `
  --json-output temp\apriltag_matches.json `
  --combined-output temp\apriltag_matches.jpg `
  --mask-overlay-output temp\apriltag_matches_masks.jpg
```

This helper:
- runs SAM3 with prompt `potted plant` on one reference image
- optionally unions AprilTag detections across multiple aligned images, keeping the largest-area detection per tag ID
- matches each AprilTag to the potted-plant mask with the largest overlap against the tag bbox
- saves a combined overlay and a JSON mapping result

Daily PC-driven plant crop pipeline:

```powershell
cd F:\plant-condition-dashboard
py -3.12 raspberrypi\daily_tagged_plant_capture.py `
  --capture-full-now `
  --output-dir plants
```

This daily pipeline:
- captures or reuses the Raspberry Pi full image
- captures a 9-point full-scene manual focus sweep for AprilTag detection
- runs local SAM3 `potted plant` matching on Windows
- autofocuses each matched plant on Raspberry Pi and keeps the sharpest crop
- saves crops under `plants\<plant-id>\latest.jpg`
- archives per-day crops under `plants\<plant-id>\history\YYYY-MM-DD.jpg`
- mirrors the same structure to `/opt/plant-condition-dashboard/plants` on Raspberry Pi
- writes `plants\manifest.json` for dashboard tracked-plant cards

Dashboard tracked plants:
- `dashboard.toml` can point `[tracked_plants].manifest_path` at `/opt/plant-condition-dashboard/plants/manifest.json`
- tracked plant cards use `latest.jpg` and `history/*.jpg` from the mirrored plants directory
- if a tracked plant has no moisture sensor mapping, dashboard shows demo moisture values from `manifest.json`

Windows Task Scheduler registration:

```powershell
cd F:\plant-condition-dashboard
powershell -NoProfile -ExecutionPolicy Bypass -File raspberrypi\register_windows_daily_tagged_capture.ps1
```

This registers:
- task name: `PlantNodeDailyTaggedCapture`
- mode: on-demand only
- runner script: `raspberrypi\run_daily_tagged_capture.ps1`
- start source: Raspberry Pi `plant_camera_capture.service` posts to the Windows dashboard endpoint
- log output: `temp\task_logs\daily_tagged_capture_*.log`
- transient `ssh/scp` failures such as `Connection timed out during banner exchange` are retried automatically
- task logs are written with UTF-8 and Python runs in unbuffered mode so traceback details stay readable

## Notes
- `receiver.py` retries once on scan/connect/read failure (max 2 attempts).
- Current receiver can watch multiple targets such as `PNFAST1` and `PNFAST2` in one process and decodes moisture / temperature / humidity from manufacturer-specific advertisement data.
- `receiver.py` uses one continuous `BleakScanner` session and polls discovered devices every `0.5 s`.
- `--device-name` is repeatable and also accepts comma-separated values, so additional individuals can be added without duplicating the service.
- `plant_node.service` currently runs with `--loop-seconds 1`, so the next scan cycle starts immediately after the previous one finishes.
- If `org.bluez.Error.InProgress` / adapter / D-Bus infrastructure errors repeat for 5 consecutive cycles, `receiver.py` exits intentionally so `systemd` can restart the service and reinitialize Bluetooth.
- Timeout budget is capped to `25 seconds`; the current XIAO advertising window is `10 seconds`.
- In continuous mode, one scan/read cycle runs every `--loop-seconds` (default: 60s).
- CSV always records either `OK` or `ERROR`, and existing files are auto-upgraded to the current header when new columns are introduced.
- `dashboard.windows.toml` can point `[data.remote_dashboard].url` at the Raspberry Pi `/api/latest` endpoint so the Windows dashboard shows Pi moisture history even if this PC has no BLE adapter.

