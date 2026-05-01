<p align="center">
  <img src="raspberrypi/assets/dashboard_logo.png" alt="Plant Condition Dashboard logo" width="160">
</p>

# Plant Condition Dashboard

Plant Condition Dashboard is a plant monitoring stack for measuring soil moisture, capturing plant images on a schedule, and checking plant status from a browser.

![Dashboard screenshot](docs/Dashbord.png)

## Overview

This project monitors plant condition from small, battery-powered XIAO nRF52840 sensor nodes. The Raspberry Pi side receives BLE moisture advertisements, stores measurements as CSV, captures periodic plant images, and serves a web dashboard. Optional Windows helper scripts can run the dashboard hub locally and trigger a PC-side AprilTag/SAM3 pipeline that cuts individual plant crops from full-scene images and records them as tracked plant history.

The public repository intentionally excludes private runtime data such as real CSV logs, plant photos, local IP addresses, SSH keys, task logs, and generated crop history.

## Sensor module

The reference sensor node uses a XIAO nRF52840 with a soil-moisture probe and optional DHT20 temperature/humidity sensor. The firmware advertises compact BLE payloads, so the Raspberry Pi can collect measurements without maintaining a persistent connection.

<p align="center">
  <img src="docs/sensor_module_photo.jpg" alt="Assembled plant sensor module" width="360">
</p>

<p align="center">
  <img src="docs/water_sensor_module.svg" alt="Water sensor module wiring diagram">
</p>

### Electronic parts

| Category | Part | Purpose | Notes |
|---|---|---|---|
| Microcontroller | Seeed Studio XIAO nRF52840 | Measures soil moisture and sends BLE data | Powered only during the measurement/transmission window, then shut off |
| Soil moisture sensor | Capacitive soil moisture sensor V1.2 | Reads soil moisture as an analog value | Connect AOUT to XIAO A0 |
| Solar panel | Small 0.5 V-class solar panel × 2 | Harvests energy from sunlight | Two panels are connected in series and fed into the BQ25570 module |
| Energy harvesting module | BQ25570 module | LiPo charging and power management from solar input | MPPT energy-harvesting IC module |
| Battery | 3.7 V / 150 mAh LiPo battery | Backup power for night or low-light periods | Used as the storage battery for the BQ25570 |
| 3.3 V regulator | MCP1703AT-3302E/CB | Regulates LiPo voltage to 3.3 V | Supplies 3.3 V to the XIAO, TPL5110, and soil moisture sensor |
| Power timer | Adafruit TPL5110 Low Power Timer Breakout | Periodically switches XIAO power on and off | Used to physically cut power because always-sleeping current was too high |
| Resistor | External timing resistor | Sets the TPL5110 wake interval | The prototype uses an external resistor for roughly a 1-hour cycle |
| Capacitor | 680 µF | Stabilizes TPL5110 VDD | Added to address power instability around the TPL5110; it improved stability |
| Capacitor | 1 µF | Stabilizes LDO input | Connected between MCP1703 VIN and GND |
| Capacitor | 1 µF | Stabilizes LDO output | Connected between MCP1703 VOUT and GND |
| Capacitor | 0.1 µF | Reduces power noise near the microcontroller | Placed near XIAO 3.3 V and GND |
| Perfboard | Small universal perfboard | Mounts and wires the modules | Used to consolidate power rails on the board |
| Wire | Solid wire or thin jumper wire | Connects modules | Used for power, ground, and signal wiring |
| Connectors | Pin headers, QI/XH-style connectors, etc. | Detachable sensor and power wiring | Choose according to the sensor and battery terminals |

### Power control

The sensor node does not rely on keeping the XIAO nRF52840 in deep sleep continuously. Instead, the TPL5110 timer periodically turns the XIAO power rail on and off.

After boot, the XIAO measures soil moisture and broadcasts the data over BLE. When transmission is complete, the XIAO drives the TPL5110 `DONE` pin, and the TPL5110 cuts power to the XIAO. After the configured interval, the TPL5110 powers the circuit again and the same cycle repeats.

This design reduces standby current and makes long-running operation more practical with small solar panels and a small LiPo battery.

## Features

- BLE moisture logging from XIAO nRF52840 sensor nodes.
- Optional DHT20 temperature and humidity fields in the Raspberry Pi receiver CSV.
- Raspberry Pi dashboard with latest status, CSV-backed trend history, plant images, and camera capture history.
- Picamera2 still capture helpers for scheduled daily images.
- AprilTag and QR label generation utilities for stable plant IDs.
- Optional tracked-plant crop workflow using AprilTag matching and SAM3.
- Optional Windows hub scripts for local dashboard hosting, CSV sync, and on-demand daily crop tasks.
- Public-safe templates for plant metadata and machine-local settings.

## System architecture

<p align="center">
  <img src="docs/system_architecture.svg" alt="Plant Condition Dashboard system architecture">
</p>

Core flow:

1. XIAO wakes on a schedule, samples moisture, and advertises a compact BLE payload.
2. Raspberry Pi scans for configured device names such as `PNFAST1`, decodes payloads, and appends rows to CSV.
3. The dashboard reads the latest CSV rows and plant metadata to render condition cards in a browser.

Image flow:

1. The Raspberry Pi camera timer captures still images into `/var/lib/plant_node/camera`.
2. The dashboard can display the latest camera image and image history.

Optional crop flow:

1. QR or AprilTag labels provide stable plant IDs.
2. A Windows/SAM3 workflow can be triggered to create per-plant crops and update `plants/manifest.json`.
3. The dashboard uses those runtime plant files when they exist.

## Requirements

Software:

- Python `3.10+` for the receiver, dashboard, camera helpers, and gateway package.
- Raspberry Pi OS with Bluetooth enabled.
- `raspberrypi/requirements.txt`: `bleak`, `numpy`, `Pillow`, and `tomli` for Python `<3.11`.
- PlatformIO for firmware build/upload.
- Optional: `raspberrypi/requirements-vision.txt` for QR/AprilTag generation, AprilTag detection, and focus-sweep helpers.
- Optional SAM3 workflow: Python `3.12+`, PyTorch `2.7+`, CUDA-compatible GPU with CUDA `12.6+`, the upstream `facebookresearch/sam3` package, and SAM3 checkpoint access.
- Optional Windows environment: PowerShell 5+ and Python `3.10+`.

Hardware:

- Seeed Studio XIAO nRF52840 or compatible nRF52840 board.
- Soil moisture sensor wired to the firmware's expected analog input.
- Optional DHT20 temperature/humidity sensor.
- Raspberry Pi with BLE support. Raspberry Pi Zero 2 W is the reference target.
- Optional Raspberry Pi camera module for image capture.
- Optional Windows PC for the dashboard hub and heavier image-processing workflow.

## Installation

Clone the repository to the Raspberry Pi target path used by the systemd units:

```bash
sudo mkdir -p /opt/plant-condition-dashboard /var/lib/plant_node
sudo useradd --system --create-home --shell /usr/sbin/nologin plant || true
sudo chown -R plant:plant /opt/plant-condition-dashboard /var/lib/plant_node
cd /opt/plant-condition-dashboard
```

Install Raspberry Pi Python dependencies:

```bash
cd /opt/plant-condition-dashboard/raspberrypi
python3 -m venv .venv
. .venv/bin/activate
pip install -U pip
pip install -r requirements.txt
```

Create local plant metadata:

```bash
cd /opt/plant-condition-dashboard
cp plants/plant_metadata.example.json plants/plant_metadata.json
```

Install services:

```bash
sudo cp raspberrypi/plant_node.service /etc/systemd/system/
sudo cp raspberrypi/plant_dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now plant_node.service plant_dashboard.service
```

Build firmware from a development PC with PlatformIO:

```powershell
pio run -e xiao_tx
pio run -e xiao_tx -t upload
```

Install optional QR/AprilTag helper dependencies when you need tag generation, AprilTag detection, or focus-sweep decoding:

```bash
pip install -r raspberrypi/requirements-vision.txt
```

Install SAM3 in a separate Python `3.12+` environment following the upstream SAM3 instructions. This project expects a local SAM3 checkout and checkpoint path, for example:

```powershell
py -3.12 -m venv .venv-sam3
.\.venv-sam3\Scripts\Activate.ps1
python -m pip install -U pip
python -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cu128
git clone https://github.com/facebookresearch/sam3.git C:\Web_image\sam3
python -m pip install -e "C:\Web_image\sam3[notebooks]"
```

## Usage

Run the Raspberry Pi receiver manually:

```bash
cd /opt/plant-condition-dashboard
raspberrypi/.venv/bin/python raspberrypi/receiver.py \
  --continuous \
  --loop-seconds 60 \
  --device-name PNFAST1 \
  --csv /var/lib/plant_node/moisture_log.csv
```

Run the dashboard manually:

```bash
cd /opt/plant-condition-dashboard
raspberrypi/.venv/bin/python raspberrypi/dashboard.py --config raspberrypi/dashboard.toml
```

Open the dashboard:

```text
http://<raspberry-pi-host>:8080/
```

Start the optional Windows hub:

```powershell
$env:PLANT_DASHBOARD_REMOTE_HOST = "pi@plant-pi.local"
$env:PLANT_DASHBOARD_SSH_KEY = "$HOME\.ssh\id_ed25519"
$env:PLANT_DASHBOARD_TRIGGER_URL = "http://desktop.local:8080/api/trigger-daily-tagged-capture"
powershell -ExecutionPolicy Bypass -File .\start_windows_plant_hub.ps1
```

Run gateway package tests:

```powershell
cd gateway
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .[dev]
pytest tests
```

## Configuration

The project uses TOML, JSON, command-line flags, and environment variables instead of a single YAML config file.

Main configuration files:

- `raspberrypi/dashboard.toml`: Raspberry Pi dashboard server, CSV paths, tracked plant manifest path, and default plant card settings.
- `raspberrypi/dashboard.windows.toml`: optional Windows dashboard hub settings, remote Raspberry Pi API URL, upload directory, trigger allowlist, and SAM3 paths.
- `gateway/configs/receiver.example.toml`: standalone BLE gateway example for device name, service UUID, timing, retry budget, and CSV output.
- `plants/plant_metadata.example.json`: public template for plant display names and BLE device-name mappings.
- `.env.example`: optional environment-variable template for SSH host, SSH key path, trigger URL, and SAM3 paths.

Typical local setup:

```bash
cp plants/plant_metadata.example.json plants/plant_metadata.json
```

```powershell
Copy-Item .env.example .env
```

Never commit your real `.env`, private SSH key paths, plant photos, generated `plants/manifest.json`, or measurement CSV logs.

## Directory structure

```text
.
|-- README.md
|-- README.ja.md
|-- firmware/
|   |-- include/
|   |-- lib/
|   |-- src/
|   `-- test/
|-- gateway/
|   |-- configs/
|   |-- scripts/
|   |-- src/ble_receiver/
|   `-- tests/
|-- raspberrypi/
|   |-- assets/
|   |-- dashboard.py
|   |-- receiver.py
|   |-- camera_capture.py
|   |-- requirements.txt
|   |-- requirements-vision.txt
|   `-- *.service / *.timer
|-- docs/
|   |-- Dashbord.png
|   |-- protocol.md
|   |-- sensor_module_photo.jpg
|   |-- water_sensor_module.svg
|   |-- windows_hub.md
|   |-- qr_tags/
|   `-- apriltag_tags/
`-- plants/
    |-- .gitkeep
    `-- plant_metadata.example.json
```

## Notes

- The optional SAM3 workflow depends on a local SAM3 checkout and checkpoint that are not included in this repository. It should be treated as a separate Python `3.12+` / PyTorch / CUDA environment, not as part of the base Raspberry Pi requirements.
- The AprilTag/SAM3 crop pipeline is useful but not required for basic BLE moisture logging.

## License

MIT License. See [LICENSE](LICENSE).
