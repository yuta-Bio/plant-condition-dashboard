from __future__ import annotations

import csv
import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable
from urllib.request import urlopen

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib import font_manager
import pandas as pd
import seaborn as sns


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = ROOT / "temp" / "seaborn_moisture_graph_experiment" / "plant-001_24points"
DEFAULT_API_URL = os.environ.get("PLANT_DASHBOARD_API_URL", "http://plant-pi.local:8080/api/latest")
DEFAULT_PI_HOST = os.environ.get("PLANT_DASHBOARD_REMOTE_HOST", "pi@plant-pi.local")
DEFAULT_PI_SSH_KEY = Path(os.environ.get("PLANT_DASHBOARD_SSH_KEY", "~/.ssh/id_ed25519")).expanduser()
DEFAULT_PI_CSV_PATH = "/var/lib/plant_node/moisture_log.csv"
JAPANESE_FONT_CANDIDATES = (
    Path("C:/Windows/Fonts/NotoSansJP-VF.ttf"),
    Path("C:/Windows/Fonts/YuGothM.ttc"),
    Path("C:/Windows/Fonts/meiryo.ttc"),
)


BACKGROUND_COLOR = "#f4fbfb"
LINE_COLOR = "#0f766e"
AXIS_COLOR = "#000000"
OUTPUT_STEM = "lab_mint_day_24h"


def fetch_latest_payload(api_url: str) -> dict:
    with urlopen(api_url, timeout=10) as response:
        return json.load(response)


def find_plant(payload: dict, plant_id: str) -> dict:
    for plant in payload.get("plants", []):
        if plant.get("id") == plant_id:
            return plant
    raise ValueError(f"Plant not found: {plant_id}")


def moisture_percent_from_raw(raw_value: int, raw_min: int | None, raw_max: int | None) -> float | None:
    if raw_min is None or raw_max is None or raw_max <= raw_min:
        return None
    percent = ((raw_max - raw_value) / float(raw_max - raw_min)) * 100.0
    return max(0.0, min(100.0, round(percent, 1)))


def fetch_csv_rows_from_pi() -> list[dict[str, str]]:
    command = [
        "ssh",
        "-i",
        str(DEFAULT_PI_SSH_KEY),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        DEFAULT_PI_HOST,
        f"cat {DEFAULT_PI_CSV_PATH}",
    ]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", check=True)
    return list(csv.DictReader(completed.stdout.splitlines()))


def resolve_csv_device_keys(csv_rows: list[dict[str, str]], latest_payload: dict, fallback_device_name: str) -> set[str]:
    latest_timestamp = str(latest_payload.get("timestamp") or "").strip()
    latest_moisture_raw = str(latest_payload.get("moisture_raw") or "").strip()
    keys = {fallback_device_name}
    for row in csv_rows:
        if (row.get("timestamp") or "").strip() != latest_timestamp:
            continue
        if (row.get("moisture_raw") or "").strip() != latest_moisture_raw:
            continue
        device_name = (row.get("device_name") or "").strip()
        mac_address = (row.get("mac_address") or "").strip()
        if device_name:
            keys.add(device_name)
        if mac_address:
            keys.add(mac_address)
        break
    return {key for key in keys if key}


def build_dataframe(
    csv_rows: Iterable[dict[str, str]],
    device_keys: set[str],
    raw_min: int | None,
    raw_max: int | None,
) -> pd.DataFrame:
    parsed_rows = []
    for row in csv_rows:
        timestamp_text = (row.get("timestamp_utc") or row.get("timestamp") or "").strip()
        row_device_name = (row.get("device_name") or "").strip()
        row_mac_address = (row.get("mac_address") or "").strip()
        moisture_raw_text = (row.get("moisture_raw") or "").strip()
        status = (row.get("status") or "").strip().upper()
        if (
            status != "OK"
            or not moisture_raw_text
            or not timestamp_text
            or (row_device_name not in device_keys and row_mac_address not in device_keys)
        ):
            continue
        timestamp = datetime.fromisoformat(timestamp_text).astimezone()
        water_amount = moisture_percent_from_raw(int(moisture_raw_text), raw_min, raw_max)
        if water_amount is None:
            continue
        parsed_rows.append(
            {
                "timestamp": timestamp,
                "water_amount": water_amount,
            }
        )
    frame = pd.DataFrame(parsed_rows)
    if frame.empty:
        raise ValueError("No moisture log points available for the matched device")
    frame = frame.sort_values("timestamp").reset_index(drop=True)
    latest_timestamp = frame["timestamp"].max()
    window_start = latest_timestamp - timedelta(hours=24)
    frame = frame[frame["timestamp"] >= window_start].reset_index(drop=True)
    frame["timestamp_local"] = pd.to_datetime(frame["timestamp"])
    frame["time_label"] = frame["timestamp_local"].dt.strftime("%m/%d %H:%M")
    frame["point_index"] = range(1, len(frame) + 1)
    return frame


def build_dataframe_from_api(points: Iterable[dict]) -> pd.DataFrame:
    rows = []
    for point in points:
        timestamp = datetime.fromisoformat(point["t"]).astimezone()
        rows.append(
            {
                "timestamp": timestamp,
                "water_amount": float(point["y"]),
            }
        )
    frame = pd.DataFrame(rows)
    if frame.empty:
        raise ValueError("No trend points available")
    frame["timestamp_local"] = frame["timestamp"].dt.tz_convert("Asia/Tokyo")
    frame["time_label"] = frame["timestamp_local"].dt.strftime("%m/%d %H:%M")
    frame["point_index"] = range(1, len(frame) + 1)
    return frame


def write_svg_font_fallback(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    text = text.replace("Arial", "Noto Sans JP")
    path.write_text(text, encoding="utf-8")


def configure_fonts() -> None:
    font_name = "sans-serif"
    for candidate in JAPANESE_FONT_CANDIDATES:
        if not candidate.exists():
            continue
        font_manager.fontManager.addfont(str(candidate))
        font_name = font_manager.FontProperties(fname=str(candidate)).get_name()
        break
    plt.rcParams["svg.fonttype"] = "none"
    plt.rcParams["font.family"] = "sans-serif"
    plt.rcParams["font.sans-serif"] = [font_name, "Yu Gothic", "Meiryo", "Arial", "sans-serif"]


def build_xlabel(window_start: datetime, window_end: datetime) -> str:
    start_label = window_start.strftime("%m/%d")
    end_label = window_end.strftime("%m/%d")
    if start_label == end_label:
        return start_label
    return f"{start_label} - {end_label}"


def build_xticks(window_start: datetime, window_end: datetime) -> pd.DatetimeIndex:
    rounded_end = window_end.replace(minute=0, second=0, microsecond=0)
    rounded_start = window_start.replace(minute=0, second=0, microsecond=0)
    return pd.date_range(rounded_start, rounded_end, freq="2h")


def render_graph(frame: pd.DataFrame, output_dir: Path, plant_label: str) -> None:
    configure_fonts()
    sns.set_theme(style="ticks", context="notebook")

    fig, ax = plt.subplots(figsize=(9.5, 4.8), dpi=180)
    fig.patch.set_facecolor(BACKGROUND_COLOR)
    ax.set_facecolor(BACKGROUND_COLOR)

    y_values = frame["water_amount"]
    window_end = frame["timestamp_local"].max().to_pydatetime()
    window_start = window_end - timedelta(hours=24)
    x_ticks = build_xticks(window_start, window_end)

    sns.lineplot(
        data=frame,
        x="timestamp_local",
        y="water_amount",
        ax=ax,
        color=LINE_COLOR,
        linewidth=2.6,
        errorbar=None,
    )

    ax.set_title("")
    ax.set_xlabel(build_xlabel(window_start, window_end), fontsize=12)
    ax.set_ylabel("Water Amount (%)", fontsize=12)
    ax.grid(False)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(AXIS_COLOR)
    ax.spines["bottom"].set_color(AXIS_COLOR)
    ax.spines["left"].set_linewidth(1.2)
    ax.spines["bottom"].set_linewidth(1.2)
    ax.minorticks_off()
    ax.tick_params(
        axis="both",
        which="major",
        labelsize=10,
        direction="out",
        length=6,
        width=1.2,
        colors=AXIS_COLOR,
    )
    ax.xaxis.set_major_locator(mdates.HourLocator(interval=2, tz=frame.iloc[0]["timestamp_local"].tz))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H", tz=frame.iloc[0]["timestamp_local"].tz))
    ax.set_xticks(x_ticks)
    ax.set_xticklabels([tick.strftime("%H") for tick in x_ticks])
    ax.set_xlim(window_start, window_end)
    ax.set_ylim(0, 100)
    ax.set_yticks([0, 50, 100])
    ax.set_yticklabels(["0", "50", "100%"])

    fig.tight_layout()
    png_path = output_dir / f"{OUTPUT_STEM}.png"
    svg_path = output_dir / f"{OUTPUT_STEM}.svg"
    fig.savefig(png_path, bbox_inches="tight")
    fig.savefig(svg_path, bbox_inches="tight")
    plt.close(fig)
    write_svg_font_fallback(svg_path)

def main() -> None:
    payload = fetch_latest_payload(DEFAULT_API_URL)
    plant = find_plant(payload, "plant-001")
    calibration = plant.get("calibration") or {}
    device_name = str((plant.get("latest") or {}).get("device_name") or "")
    try:
        csv_rows = fetch_csv_rows_from_pi()
        device_keys = resolve_csv_device_keys(csv_rows, plant.get("latest") or {}, device_name)
        frame = build_dataframe(
            csv_rows,
            device_keys=device_keys,
            raw_min=calibration.get("moisture_raw_min"),
            raw_max=calibration.get("moisture_raw_max"),
        )
        source_text = "Pi moisture_log.csv latest-anchored 24h window"
    except Exception:
        frame = build_dataframe_from_api(plant.get("trend") or [])
        source_text = "dashboard API fallback trend"

    output_dir = DEFAULT_OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    stale_names = (
        "clean_white.png",
        "clean_white.svg",
        "paper_green.png",
        "paper_green.svg",
        "lab_mint.png",
        "lab_mint.svg",
        "comparison_panel.png",
        "source.json",
        "water_amount_24points.csv",
    )
    for stale_name in stale_names:
        stale_path = output_dir / stale_name
        if stale_path.exists():
            stale_path.unlink()

    render_graph(frame, output_dir, str(plant.get("id") or "plant-001"))

    readme = "\n".join(
        [
            "Seaborn moisture graph experiment",
            "",
            f"plant: {plant.get('id')} / {plant.get('name')}",
            f"device: {(plant.get('latest') or {}).get('device_name')}",
            f"source: {source_text}",
            "style: lab mint / no shade / no title / no markers / 24h past-to-present / outward black ticks",
            f"generated_at: {datetime.now().astimezone().isoformat()}",
        ]
    )
    (output_dir / "README.txt").write_text(readme, encoding="utf-8")


if __name__ == "__main__":
    main()
