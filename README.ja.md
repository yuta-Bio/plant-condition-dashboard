<p align="center">
  <img src="raspberrypi/assets/dashboard_logo.png" alt="Plant Condition Dashboard logo" width="160">
</p>

# Plant Condition Dashboard

Plant Condition Dashboard は、土壌水分の測定、植物画像の定期撮影、ブラウザでの状態確認をまとめて行う植物コンディション監視スタックです。

![Dashboard screenshot](docs/Dashbord.png)

## Overview

このプロジェクトは、XIAO nRF52840 ベースの小型・低消費電力センサーノードから植物の状態を監視します。Raspberry Pi 側では BLE の水分データを受信して CSV に保存し、定期的な植物画像を撮影し、Web ダッシュボードを提供します。必要に応じて Windows 側の補助スクリプトを使い、ローカルダッシュボード hub や AprilTag/SAM3 ベースの tracked plant crop pipeline を起動し、全体画像から個々の植物を切り出して記録できます。

公開用リポジトリでは、実際の CSV ログ、植物写真、LAN IP、SSH 鍵パス、タスクログ、生成された crop 履歴などの private runtime data を除外しています。

## Sensor module

参照 sensor node は、XIAO nRF52840、soil-moisture probe、任意の DHT20 temperature/humidity sensor で構成します。firmware は compact な BLE payload を advertisement するため、Raspberry Pi 側は persistent connection を維持せずに測定値を収集できます。

<p align="center">
  <img src="docs/sensor_module_photo.jpg" alt="Assembled plant sensor module" width="360">
</p>

<p align="center">
  <img src="docs/water_sensor_module.svg" alt="Water sensor module wiring diagram">
</p>

### 使用した電子部品一覧

| 分類 | 部品名 | 用途 | 備考 |
|---|---|---|---|
| マイコン | Seeed Studio XIAO nRF52840 | 土壌水分値の取得、BLE 送信 | 一定時間だけ起動し、測定・送信後に電源を切る構成で使用 |
| 土壌水分センサー | 静電容量式土壌水分センサー V1.2 | 鉢内の土壌水分をアナログ値として取得 | AOUT を XIAO の A0 へ接続 |
| ソーラーパネル | 小型ソーラーパネル 0.5 V 級 × 2 枚 | 太陽光から発電 | 2 枚を直列接続して BQ25570 へ入力 |
| 環境発電モジュール | BQ25570 搭載モジュール | ソーラーパネル入力から LiPo 充電・電源管理 | MPPT 付きのエナジーハーベスト IC モジュール |
| バッテリー | LiPo バッテリー 3.7 V / 150 mAh | 夜間・低照度時のバックアップ電源 | BQ25570 の蓄電先として使用 |
| 3.3 V レギュレーター | MCP1703AT-3302E/CB | LiPo 電圧を 3.3 V に安定化 | XIAO、TPL5110、土壌水分センサーへ 3.3 V を供給 |
| 電源タイマー | Adafruit TPL5110 Low Power Timer Breakout | XIAO の電源を間欠的に ON/OFF | 常時スリープでは消費電流が大きかったため、電源を物理的に切る目的で使用 |
| 抵抗 | 外付けタイミング抵抗 | TPL5110 の起動間隔設定 | 今回の実機では約 1 時間周期にするため、外付け抵抗を使用 |
| コンデンサ | 680 µF | TPL5110 の VDD 安定化 | TPL5110 周辺の電源不安定対策として追加。安定動作に効果があった |
| コンデンサ | 1 µF | LDO 入力側の安定化 | MCP1703 の VIN-GND 間に接続 |
| コンデンサ | 1 µF | LDO 出力側の安定化 | MCP1703 の VOUT-GND 間に接続 |
| コンデンサ | 0.1 µF | マイコン近傍の電源ノイズ対策 | XIAO の 3.3 V-GND 近くに配置 |
| ユニバーサル基板 | 小型ユニバーサル基板 | 各部品の固定・配線 | 電源ラインを基板上でまとめるために使用 |
| 配線材 | 単線または細めのジャンパ線 | 各モジュール間の接続 | 電源・GND・信号線の配線に使用 |
| コネクタ類 | ピンヘッダ、QI/XH 系コネクタなど | センサーや電源線の脱着 | 使用するセンサーやバッテリー端子に合わせて選択 |

### 電源制御の構成

本システムでは、XIAO nRF52840 を常時スリープさせるのではなく、TPL5110 タイマーを使って電源自体を間欠的に ON/OFF しています。

XIAO nRF52840 は、起動後に土壌水分を測定し、BLE でデータを送信します。送信後、XIAO 側から TPL5110 の DONE ピンへ信号を送り、TPL5110 が XIAO への電源供給を停止します。一定時間後、TPL5110 が再び電源を ON にし、同じ処理を繰り返します。

この構成により、マイコンの待機時消費電力を抑え、ソーラーパネルと小型 LiPo バッテリーでも長時間動作しやすくしています。

## Features

- XIAO nRF52840 センサーノードからの BLE 水分ログ記録。
- Raspberry Pi receiver CSV への DHT20 温度・湿度フィールド記録。
- 最新値、CSV ベースの推移、植物画像、撮影履歴を表示する Raspberry Pi ダッシュボード。
- Picamera2 による定期 still capture。
- 安定した plant ID 用の QR / AprilTag ラベル生成。
- AprilTag matching と SAM3 を使った任意の tracked-plant crop workflow。
- Windows 上でのローカル dashboard hosting、CSV sync、on-demand daily crop task。
- 公開しやすい plant metadata と machine-local settings のテンプレート。

## System architecture

<p align="center">
  <img src="docs/system_architecture.svg" alt="Plant Condition Dashboard system architecture">
</p>

基本フロー:

1. XIAO がスケジュールに従って起床し、水分値を測定して BLE payload として advertisement します。
2. Raspberry Pi が `PNFAST1` などの設定済み device name を scan し、payload を decode して CSV に追記します。
3. ダッシュボードが最新 CSV row と plant metadata を読み込み、ブラウザに condition card を表示します。

画像フロー:

1. Raspberry Pi camera timer が `/var/lib/plant_node/camera` に still image を保存します。
2. ダッシュボードは最新 camera image と image history を表示できます。

任意の crop フロー:

1. QR / AprilTag labels が stable plant ID を提供します。
2. Windows/SAM3 workflow を trigger すると、植物ごとの crop と `plants/manifest.json` が生成・更新されます。
3. ダッシュボードは runtime plant files が存在する場合、それらを使って tracked plant cards を表示します。

## Requirements

Software:

- receiver、dashboard、camera helpers、gateway package は Python `3.10+`。
- Bluetooth が有効な Raspberry Pi OS。
- `raspberrypi/requirements.txt`: `bleak`, `numpy`, `Pillow`, Python `<3.11` 用の `tomli`。
- firmware build / upload 用の PlatformIO。
- 任意: QR / AprilTag 生成、AprilTag detection、focus-sweep decoding 用の `raspberrypi/requirements-vision.txt`。
- 任意の SAM3 workflow: Python `3.12+`、PyTorch `2.7+`、CUDA `12.6+` 対応 GPU、upstream `facebookresearch/sam3` package、SAM3 checkpoint access。
- 任意の Windows 環境: PowerShell 5+ と Python `3.10+`。

Hardware:

- Seeed Studio XIAO nRF52840、または互換 nRF52840 board。
- firmware が想定する analog input に接続した soil moisture sensor。
- 任意の DHT20 temperature/humidity sensor。
- BLE 対応 Raspberry Pi。Raspberry Pi Zero 2 W が参照 target です。
- 任意の Raspberry Pi camera module。
- 任意の Windows PC。dashboard hub や重い image-processing workflow に使います。

## Installation

systemd unit が想定する Raspberry Pi 側の配置に repository を置きます。

```bash
sudo mkdir -p /opt/plant-condition-dashboard /var/lib/plant_node
sudo useradd --system --create-home --shell /usr/sbin/nologin plant || true
sudo chown -R plant:plant /opt/plant-condition-dashboard /var/lib/plant_node
cd /opt/plant-condition-dashboard
```

Raspberry Pi 用 Python dependencies を install します。

```bash
cd /opt/plant-condition-dashboard/raspberrypi
python3 -m venv .venv
. .venv/bin/activate
pip install -U pip
pip install -r requirements.txt
```

local plant metadata を作成します。

```bash
cd /opt/plant-condition-dashboard
cp plants/plant_metadata.example.json plants/plant_metadata.json
```

service を install します。

```bash
sudo cp raspberrypi/plant_node.service /etc/systemd/system/
sudo cp raspberrypi/plant_dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now plant_node.service plant_dashboard.service
```

開発 PC から PlatformIO で firmware を build / upload します。

```powershell
pio run -e xiao_tx
pio run -e xiao_tx -t upload
```

QR / AprilTag helper、AprilTag detection、focus-sweep decoding が必要な場合は任意 dependency を install します。

```bash
pip install -r raspberrypi/requirements-vision.txt
```

SAM3 は upstream SAM3 の手順に従い、別の Python `3.12+` environment に install してください。この project 側では local SAM3 checkout と checkpoint path を参照します。

```powershell
py -3.12 -m venv .venv-sam3
.\.venv-sam3\Scripts\Activate.ps1
python -m pip install -U pip
python -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cu128
git clone https://github.com/facebookresearch/sam3.git C:\Web_image\sam3
python -m pip install -e "C:\Web_image\sam3[notebooks]"
```

## Usage

Raspberry Pi receiver を手動実行します。

```bash
cd /opt/plant-condition-dashboard
raspberrypi/.venv/bin/python raspberrypi/receiver.py \
  --continuous \
  --loop-seconds 60 \
  --device-name PNFAST1 \
  --csv /var/lib/plant_node/moisture_log.csv
```

dashboard を手動実行します。

```bash
cd /opt/plant-condition-dashboard
raspberrypi/.venv/bin/python raspberrypi/dashboard.py --config raspberrypi/dashboard.toml
```

ブラウザで開きます。

```text
http://<raspberry-pi-host>:8080/
```

任意の Windows hub を起動します。

```powershell
$env:PLANT_DASHBOARD_REMOTE_HOST = "pi@plant-pi.local"
$env:PLANT_DASHBOARD_SSH_KEY = "$HOME\.ssh\id_ed25519"
$env:PLANT_DASHBOARD_TRIGGER_URL = "http://desktop.local:8080/api/trigger-daily-tagged-capture"
powershell -ExecutionPolicy Bypass -File .\start_windows_plant_hub.ps1
```

gateway package tests を実行します。

```powershell
cd gateway
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .[dev]
pytest tests
```

## Configuration

このプロジェクトは単一の YAML config ではなく、TOML、JSON、command-line flags、environment variables を使います。

主な設定ファイル:

- `raspberrypi/dashboard.toml`: Raspberry Pi dashboard server、CSV path、tracked plant manifest path、default plant card settings。
- `raspberrypi/dashboard.windows.toml`: 任意の Windows dashboard hub settings、remote Raspberry Pi API URL、upload directory、trigger allowlist、SAM3 paths。
- `gateway/configs/receiver.example.toml`: standalone BLE gateway 用の device name、service UUID、timing、retry budget、CSV output。
- `plants/plant_metadata.example.json`: plant display name と BLE device-name mapping の公開用 template。
- `.env.example`: SSH host、SSH key path、trigger URL、SAM3 paths などの environment-variable template。

典型的な local setup:

```bash
cp plants/plant_metadata.example.json plants/plant_metadata.json
```

```powershell
Copy-Item .env.example .env
```

実際の `.env`、private SSH key path、植物写真、生成済み `plants/manifest.json`、測定 CSV logs は commit しないでください。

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

- 任意の SAM3 workflow は、この repository に含まれない local SAM3 checkout と checkpoint に依存します。base Raspberry Pi requirements ではなく、Python `3.12+` / PyTorch / CUDA の別 environment として扱ってください。
- AprilTag/SAM3 crop pipeline は便利ですが、基本的な BLE moisture logging には必須ではありません。

## License

MIT License。詳細は [LICENSE](LICENSE) を参照してください。
