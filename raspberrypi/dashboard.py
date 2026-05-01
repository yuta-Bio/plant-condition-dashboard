#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import mimetypes
import os
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import unquote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib

from raspberrypi.local_dashboard_upload_pipeline import (
    UploadPipelineOptions,
    precise_matching_available,
    process_uploaded_image,
    write_json,
)


JST = ZoneInfo("Asia/Tokyo")
REMOTE_DASHBOARD_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
REMOTE_DASHBOARD_CACHE_LOCK = Lock()


@dataclass(frozen=True, slots=True)
class PlantConfig:
    id: str
    name: str
    plant_image_path: str
    capture_image_path: str
    capture_history_dir: str
    capture_fallback_image_path: str
    match_device_names: tuple[str, ...]
    moisture_raw_min: int | None
    moisture_raw_max: int | None
    demo_device_name: str
    demo_moisture_percent: float | None


@dataclass(frozen=True, slots=True)
class DashboardConfig:
    host: str
    port: int
    csv_path: Path
    csv_fallback_paths: tuple[Path, ...]
    remote_dashboard_url: str | None
    remote_dashboard_timeout_seconds: float
    remote_dashboard_cache_seconds: float
    plants: tuple[PlantConfig, ...]
    refresh_seconds: int
    title: str
    tracked_plants_manifest_path: Path | None
    tracked_plants_metadata_path: Path | None
    upload_enabled: bool
    upload_root_dir: Path | None
    upload_max_bytes: int
    upload_sam3_root: Path | None
    upload_sam3_checkpoint: Path | None
    daily_capture_trigger_enabled: bool
    daily_capture_trigger_task_name: str | None
    daily_capture_trigger_allowed_remote_addrs: tuple[str, ...]


def parse_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Plant moisture dashboard server")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("raspberrypi/dashboard.toml"),
        help="Path to dashboard TOML config",
    )
    return parser.parse_args()


def load_config(path: Path) -> DashboardConfig:
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    server = raw.get("server", {})
    data = raw.get("data", {})
    ui = raw.get("ui", {})
    uploads = raw.get("uploads", {})
    daily_capture_trigger = raw.get("daily_capture_trigger", {})
    plants_raw = raw.get("plants", [])

    fallback_paths_raw = data.get("csv_fallback_paths", [])
    fallback_paths: list[Path] = []
    for item in fallback_paths_raw:
        text = str(item).strip()
        if text:
            fallback_paths.append(Path(text))

    remote_dashboard_url: str | None = None
    remote_dashboard_timeout_seconds = 2.0
    remote_dashboard_cache_seconds = 30.0
    if isinstance(data, dict):
        remote_dashboard = data.get("remote_dashboard", {})
        if isinstance(remote_dashboard, dict):
            remote_dashboard_url_text = str(remote_dashboard.get("url", "")).strip()
            if remote_dashboard_url_text:
                remote_dashboard_url = remote_dashboard_url_text
            try:
                remote_dashboard_timeout_seconds = max(
                    0.2,
                    float(remote_dashboard.get("timeout_seconds", 2.0)),
                )
            except (TypeError, ValueError):
                remote_dashboard_timeout_seconds = 2.0
            try:
                remote_dashboard_cache_seconds = max(
                    1.0,
                    float(remote_dashboard.get("cache_seconds", 30.0)),
                )
            except (TypeError, ValueError):
                remote_dashboard_cache_seconds = 30.0

    plants: list[PlantConfig] = []
    for index, item in enumerate(plants_raw):
        if not isinstance(item, dict):
            continue
        plant_id = str(item.get("id", f"plant_{index+1:02d}")).strip()
        name = str(item.get("name", plant_id)).strip()
        legacy_image_path = str(item.get("image_path", "")).strip()
        legacy_fallback_image_path = str(item.get("fallback_image_path", "")).strip()
        plant_image_path = str(
            item.get("plant_image_path", legacy_fallback_image_path or legacy_image_path)
        ).strip()
        capture_image_path = str(item.get("capture_image_path", legacy_image_path)).strip()
        capture_history_dir = str(
            item.get("capture_history_dir", str(Path(capture_image_path).parent / "history"))
        ).strip()
        capture_fallback_image_path = str(
            item.get("capture_fallback_image_path", legacy_fallback_image_path or plant_image_path)
        ).strip()
        matches = item.get("match_device_names", [])
        if isinstance(matches, str):
            match_names = (matches.strip(),)
        else:
            match_names = tuple(str(v).strip() for v in matches if str(v).strip())
        raw_min = parse_optional_int(item.get("moisture_raw_min"))
        raw_max = parse_optional_int(item.get("moisture_raw_max"))
        demo_moisture_percent = item.get("demo_moisture_percent")
        try:
            demo_moisture_percent = (
                None if demo_moisture_percent in (None, "") else float(demo_moisture_percent)
            )
        except (TypeError, ValueError):
            demo_moisture_percent = None
        demo_device_name = str(item.get("demo_device_name", f"DEMO-{plant_id.upper()}")).strip()
        if raw_min is not None and raw_max is not None and raw_max < raw_min:
            raw_min, raw_max = raw_max, raw_min

        plants.append(
            PlantConfig(
                id=plant_id,
                name=name,
                plant_image_path=plant_image_path,
                capture_image_path=capture_image_path,
                capture_history_dir=capture_history_dir,
                capture_fallback_image_path=capture_fallback_image_path,
                match_device_names=match_names,
                moisture_raw_min=raw_min,
                moisture_raw_max=raw_max,
                demo_device_name=demo_device_name,
                demo_moisture_percent=demo_moisture_percent,
            )
        )

    if not plants:
        raise ValueError("At least one [[plants]] entry is required")

    tracked_plants_manifest_path: Path | None = None
    tracked_plants_metadata_path: Path | None = None
    tracked = raw.get("tracked_plants", {})
    if isinstance(tracked, dict):
        manifest_text = str(tracked.get("manifest_path", "")).strip()
        if manifest_text:
            tracked_plants_manifest_path = Path(manifest_text)
        metadata_text = str(tracked.get("metadata_path", "")).strip()
        if metadata_text:
            tracked_plants_metadata_path = Path(metadata_text)

    upload_root_dir: Path | None = None
    upload_root_text = str(uploads.get("root_dir", "")).strip() if isinstance(uploads, dict) else ""
    if upload_root_text:
        upload_root_dir = Path(upload_root_text)

    upload_sam3_root: Path | None = None
    upload_sam3_root_text = str(uploads.get("sam3_root", "")).strip() if isinstance(uploads, dict) else ""
    if upload_sam3_root_text:
        upload_sam3_root = Path(upload_sam3_root_text)

    upload_sam3_checkpoint: Path | None = None
    upload_sam3_checkpoint_text = str(uploads.get("sam3_checkpoint", "")).strip() if isinstance(uploads, dict) else ""
    if upload_sam3_checkpoint_text:
        upload_sam3_checkpoint = Path(upload_sam3_checkpoint_text)

    daily_capture_trigger_task_name = "PlantNodeDailyTaggedCapture"
    daily_capture_trigger_allowed_remote_addrs: tuple[str, ...] = ()
    daily_capture_trigger_enabled = False
    if isinstance(daily_capture_trigger, dict):
        daily_capture_trigger_enabled = bool(daily_capture_trigger.get("enabled", False))
        task_name_text = str(daily_capture_trigger.get("task_name", "")).strip()
        if task_name_text:
            daily_capture_trigger_task_name = task_name_text
        allowed_addrs = daily_capture_trigger.get("allowed_remote_addrs", [])
        if isinstance(allowed_addrs, str):
            daily_capture_trigger_allowed_remote_addrs = (
                allowed_addrs.strip(),
            ) if allowed_addrs.strip() else ()
        else:
            daily_capture_trigger_allowed_remote_addrs = tuple(
                str(value).strip() for value in allowed_addrs if str(value).strip()
            )

    return DashboardConfig(
        host=str(server.get("host", "0.0.0.0")),
        port=int(server.get("port", 8080)),
        csv_path=Path(str(data.get("csv_path", "/var/lib/plant_node/moisture_log.csv"))),
        csv_fallback_paths=tuple(fallback_paths),
        remote_dashboard_url=remote_dashboard_url,
        remote_dashboard_timeout_seconds=remote_dashboard_timeout_seconds,
        remote_dashboard_cache_seconds=remote_dashboard_cache_seconds,
        plants=tuple(plants),
        refresh_seconds=max(1, int(ui.get("refresh_seconds", 15))),
        title=str(ui.get("title", "Plant Moisture Dashboard")),
        tracked_plants_manifest_path=tracked_plants_manifest_path,
        tracked_plants_metadata_path=tracked_plants_metadata_path,
        upload_enabled=bool(uploads.get("enabled", False)) if isinstance(uploads, dict) else False,
        upload_root_dir=upload_root_dir,
        upload_max_bytes=max(
            1_000_000,
            int(float(uploads.get("max_upload_mb", 30))) * 1024 * 1024,
        )
        if isinstance(uploads, dict)
        else 30 * 1024 * 1024,
        upload_sam3_root=upload_sam3_root,
        upload_sam3_checkpoint=upload_sam3_checkpoint,
        daily_capture_trigger_enabled=daily_capture_trigger_enabled,
        daily_capture_trigger_task_name=daily_capture_trigger_task_name,
        daily_capture_trigger_allowed_remote_addrs=daily_capture_trigger_allowed_remote_addrs,
    )


def parse_iso8601(value: str) -> datetime | None:
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return None


def isoformat_jst(value: str | datetime | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        parsed = parse_iso8601(value)
        if parsed is None:
            return value
        dt = parsed
    else:
        dt = value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(JST).isoformat()


def parse_row_int(row: dict[str, str] | None, key: str) -> int | None:
    if row is None:
        return None
    text = (row.get(key) or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def moisture_percent_from_raw(raw_value: int, raw_min: int | None, raw_max: int | None) -> float | None:
    if raw_min is None or raw_max is None or raw_max <= raw_min:
        return None
    percent = ((raw_max - raw_value) / float(raw_max - raw_min)) * 100.0
    percent = max(0.0, min(100.0, percent))
    return round(percent, 1)


def row_timestamp_text(row: dict[str, str] | None) -> str:
    if row is None:
        return ""
    return (row.get("timestamp_utc") or row.get("timestamp") or "").strip()


def row_timestamp_text_jst(row: dict[str, str] | None) -> str:
    return isoformat_jst(row_timestamp_text(row))


def row_timestamp_key(row: dict[str, str] | None) -> tuple[int, float, str]:
    timestamp_text = row_timestamp_text(row)
    parsed = parse_iso8601(timestamp_text)
    if parsed is None:
        return (0, 0.0, timestamp_text)
    return (1, parsed.timestamp(), timestamp_text)


def read_latest_rows(csv_path: Path) -> dict[str, dict[str, str]]:
    latest: dict[str, dict[str, str]] = {}
    if not csv_path.exists():
        return latest

    with csv_path.open("r", newline="", encoding="utf-8") as fp:
        reader = csv.DictReader(fp)
        for row in reader:
            device = (row.get("device_name") or "").strip()
            if not device:
                continue

            previous = latest.get(device)
            if previous is None or row_timestamp_key(row) >= row_timestamp_key(previous):
                latest[device] = row

    return latest


def read_history_rows(
    csv_path: Path,
    limit_per_device: int | None = None,
) -> dict[str, list[dict[str, str]]]:
    history: dict[str, list[dict[str, str]]] = {}
    if not csv_path.exists():
        return history

    with csv_path.open("r", newline="", encoding="utf-8") as fp:
        reader = csv.DictReader(fp)
        for row in reader:
            device = (row.get("device_name") or "").strip()
            if not device:
                continue
            status = (row.get("status") or "").strip().upper()
            moisture_raw = (row.get("moisture_raw") or "").strip()
            humidity_raw = (row.get("humidity_rh_x100") or "").strip()
            temperature_raw = (row.get("temperature_c_x100") or "").strip()
            if status != "OK" or not any((moisture_raw, humidity_raw, temperature_raw)):
                continue

            rows = history.setdefault(device, [])
            rows.append(row)
            if limit_per_device is not None and limit_per_device > 0 and len(rows) > limit_per_device:
                del rows[0 : len(rows) - limit_per_device]

    return history


def resolve_csv_path(cfg: DashboardConfig) -> Path:
    existing: list[Path] = []
    for path in (cfg.csv_path, *cfg.csv_fallback_paths):
        if path.exists() and path.is_file():
            existing.append(path)
    if existing:
        return max(existing, key=lambda p: p.stat().st_mtime)
    return cfg.csv_path


def fetch_remote_dashboard_payload(cfg: DashboardConfig) -> dict[str, Any] | None:
    url = (cfg.remote_dashboard_url or "").strip()
    if not url:
        return None
    cached_payload: dict[str, Any] | None = None
    with REMOTE_DASHBOARD_CACHE_LOCK:
        cached = REMOTE_DASHBOARD_CACHE.get(url)
    if cached is not None:
        cached_at, cached_payload = cached
        if time.monotonic() - cached_at <= cfg.remote_dashboard_cache_seconds:
            return cached_payload
    request = Request(url, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=cfg.remote_dashboard_timeout_seconds) as response:
            payload = json.load(response)
    except Exception:
        return cached_payload
    if not isinstance(payload, dict):
        return cached_payload
    with REMOTE_DASHBOARD_CACHE_LOCK:
        REMOTE_DASHBOARD_CACHE[url] = (time.monotonic(), payload)
    return payload


def remote_dashboard_payload_by_id(payload: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        return {}

    by_id: dict[str, dict[str, Any]] = {}
    overview = payload.get("overview")
    if isinstance(overview, dict):
        overview_id = str(overview.get("id", "")).strip()
        if overview_id:
            by_id[overview_id] = overview

    for item in payload.get("plants", []):
        if not isinstance(item, dict):
            continue
        plant_id = str(item.get("id", "")).strip()
        if not plant_id:
            continue
        by_id[plant_id] = item

    return by_id


def merge_remote_dashboard_entry(
    local_payload: dict[str, Any],
    remote_entry: dict[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(remote_entry, dict):
        return local_payload

    merged = dict(local_payload)
    latest = remote_entry.get("latest")
    if isinstance(latest, dict):
        merged["latest"] = latest
    latest_ok = remote_entry.get("latest_ok")
    if isinstance(latest_ok, dict):
        merged["latest_ok"] = latest_ok
    trend = remote_entry.get("trend")
    if isinstance(trend, (list, dict)):
        merged["trend"] = trend
    trend_unit = str(remote_entry.get("trend_unit", "")).strip()
    if trend_unit:
        merged["trend_unit"] = trend_unit
    return merged


def dashboard_data_source_label(
    cfg: DashboardConfig,
    active_csv_path: Path,
    remote_payload: dict[str, Any] | None,
) -> str:
    url = (cfg.remote_dashboard_url or "").strip()
    if not url or not isinstance(remote_payload, dict):
        return str(active_csv_path)
    remote_csv_path = str(remote_payload.get("csv_path", "")).strip()
    if remote_csv_path:
        return f"{url} ({remote_csv_path})"
    return url


def resolve_image_path(path_text: str) -> Path:
    raw = Path(path_text)
    candidates: list[Path] = []
    if raw.is_absolute():
        candidates.append(raw)
    else:
        script_dir = Path(__file__).resolve().parent
        candidates.extend(
            [
                Path.cwd() / raw,
                script_dir / raw,
                script_dir.parent / raw,
            ]
        )

    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate

    return raw


def resolve_directory_path(path_text: str) -> Path:
    raw = Path(path_text)
    if raw.is_absolute():
        return raw

    script_dir = Path(__file__).resolve().parent
    candidates = [
        Path.cwd() / raw,
        script_dir / raw,
        script_dir.parent / raw,
    ]
    for candidate in candidates:
        if candidate.exists() and candidate.is_dir():
            return candidate
    return candidates[0]


def resolve_upload_root(cfg: DashboardConfig) -> Path:
    if cfg.upload_root_dir is not None:
        return resolve_directory_path(str(cfg.upload_root_dir))
    if cfg.tracked_plants_manifest_path is not None:
        return resolve_directory_path(str(Path(cfg.tracked_plants_manifest_path).parent))
    return resolve_directory_path("plants")


def upload_status_path(cfg: DashboardConfig) -> Path:
    return resolve_upload_root(cfg) / "upload_status.json"


def read_upload_status(cfg: DashboardConfig) -> dict[str, Any]:
    if not cfg.upload_enabled:
        return {}
    return read_json_object(upload_status_path(cfg))


def write_upload_status(cfg: DashboardConfig, status_payload: dict[str, Any]) -> None:
    if not cfg.upload_enabled:
        return
    write_json(upload_status_path(cfg), status_payload)


def build_upload_options(cfg: DashboardConfig) -> UploadPipelineOptions:
    overview_plant = cfg.plants[0] if cfg.plants else None
    return UploadPipelineOptions(
        plants_root=resolve_upload_root(cfg),
        fallback_image_path=(
            overview_plant.capture_fallback_image_path
            if overview_plant is not None
            else ""
        ),
        sensor_plant_name=overview_plant.name if overview_plant is not None else "",
        sensor_match_device_names=(
            overview_plant.match_device_names if overview_plant is not None else ()
        ),
        sam3_root=cfg.upload_sam3_root,
        sam3_checkpoint=cfg.upload_sam3_checkpoint,
    )


def load_plant_metadata(metadata_path: Path | None) -> dict[str, dict[str, Any]]:
    if metadata_path is None:
        return {}
    resolved_metadata = resolve_image_path(str(metadata_path))
    if not resolved_metadata.exists() or not resolved_metadata.is_file():
        return {}
    try:
        raw = json.loads(resolved_metadata.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in raw.get("plants", []):
        if not isinstance(item, dict):
            continue
        plant_id = str(item.get("id", "")).strip()
        if plant_id:
            result[plant_id] = item
    return result


def overlay_plant_metadata(item: dict[str, Any], metadata_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    plant_id = str(item.get("id", "")).strip()
    metadata = metadata_by_id.get(plant_id)
    if not metadata:
        return item
    merged = dict(item)
    for key in ("name", "match_device_names", "demo_device_name", "demo_moisture_percent"):
        if key in metadata:
            value = metadata[key]
            if value not in (None, ""):
                merged[key] = value
    return merged


def load_tracked_plants(manifest_path: Path | None, metadata_path: Path | None) -> tuple[PlantConfig, ...]:
    if manifest_path is None:
        return ()
    resolved_manifest = resolve_image_path(str(manifest_path))
    if not resolved_manifest.exists() or not resolved_manifest.is_file():
        return ()
    try:
        raw = json.loads(resolved_manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    if not isinstance(raw, dict):
        return ()
    plants_root = resolved_manifest.parent
    metadata_by_id = load_plant_metadata(metadata_path)
    tracked_plants: list[PlantConfig] = []

    def resolve_manifest_path(path_text: str, default_path: Path) -> str:
        text = path_text.strip()
        if not text:
            return str(default_path)
        raw = Path(text)
        if raw.is_absolute():
            return str(raw)
        return str((plants_root / raw).resolve())

    for item in raw.get("plants", []):
        if not isinstance(item, dict):
            continue
        item = overlay_plant_metadata(item, metadata_by_id)
        plant_id = str(item.get("id", "")).strip()
        if not plant_id:
            continue
        match_names = item.get("match_device_names", [])
        if isinstance(match_names, str):
            match_device_names = (match_names.strip(),) if match_names.strip() else ()
        else:
            match_device_names = tuple(str(value).strip() for value in match_names if str(value).strip())
        demo_moisture_percent = item.get("demo_moisture_percent")
        try:
            demo_moisture_percent = (
                None if demo_moisture_percent in (None, "") else float(demo_moisture_percent)
            )
        except (TypeError, ValueError):
            demo_moisture_percent = None
        fallback_image = str(item.get("capture_fallback_image_path", "")).strip()
        plant_dir = plants_root / plant_id
        plant_image_path = str(item.get("plant_image_path", "")).strip()
        capture_image_path = str(item.get("capture_image_path", "")).strip()
        capture_history_dir = str(item.get("capture_history_dir", "")).strip()
        tracked_plants.append(
            PlantConfig(
                id=plant_id,
                name=str(item.get("name") or plant_id).strip(),
                plant_image_path=resolve_manifest_path(plant_image_path, plant_dir / "latest.jpg"),
                capture_image_path=resolve_manifest_path(capture_image_path, plant_dir / "latest.jpg"),
                capture_history_dir=resolve_manifest_path(capture_history_dir, plant_dir / "history"),
                capture_fallback_image_path=fallback_image,
                match_device_names=match_device_names,
                moisture_raw_min=None,
                moisture_raw_max=None,
                demo_device_name=str(item.get("demo_device_name") or f"DEMO-{plant_id.upper()}").strip(),
                demo_moisture_percent=demo_moisture_percent,
            )
        )
    return tuple(tracked_plants)


def tracked_dashboard_plants(cfg: DashboardConfig) -> tuple[PlantConfig, ...]:
    tracked = list(load_tracked_plants(cfg.tracked_plants_manifest_path, cfg.tracked_plants_metadata_path))
    if not tracked or not cfg.plants:
        return tuple(tracked)

    sensor_source = cfg.plants[0]
    for index, plant in enumerate(tracked):
        if not plant.match_device_names:
            continue
        tracked[index] = replace(
            plant,
            moisture_raw_min=sensor_source.moisture_raw_min,
            moisture_raw_max=sensor_source.moisture_raw_max,
        )

    prioritized = sorted(
        enumerate(tracked),
        key=lambda item: (0 if item[1].match_device_names else 1, item[0]),
    )
    return tuple(plant for _, plant in prioritized)


def all_dashboard_plants(cfg: DashboardConfig) -> tuple[PlantConfig, ...]:
    return (*cfg.plants, *tracked_dashboard_plants(cfg))


def resolve_preferred_image_path(primary_path_text: str, fallback_path_text: str = "") -> tuple[Path, bool]:
    primary = resolve_image_path(primary_path_text)
    if primary.exists() and primary.is_file():
        return (primary, False)

    fallback_text = fallback_path_text.strip()
    if fallback_text:
        fallback = resolve_image_path(fallback_text)
        if fallback.exists() and fallback.is_file():
            return (fallback, True)

    return (primary, False)


def path_timestamp_iso(path: Path) -> str:
    if not path.exists() or not path.is_file():
        return ""
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).astimezone(JST).isoformat()


def read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists() or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def normalize_remote_addr(remote_addr: str) -> str:
    text = remote_addr.strip()
    if text.startswith("::ffff:"):
        return text.removeprefix("::ffff:")
    return text


def daily_capture_trigger_allowed(cfg: DashboardConfig, remote_addr: str) -> bool:
    if not cfg.daily_capture_trigger_enabled:
        return False
    allowed = {normalize_remote_addr(value) for value in cfg.daily_capture_trigger_allowed_remote_addrs if value}
    if not allowed:
        return True
    return normalize_remote_addr(remote_addr) in allowed


def powershell_executable() -> str:
    if os.name == "nt":
        return str(Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return "powershell"


def trigger_daily_capture_task(cfg: DashboardConfig) -> dict[str, Any]:
    task_name = (cfg.daily_capture_trigger_task_name or "").strip()
    if not task_name:
        raise RuntimeError("Daily capture task name is not configured.")

    env = os.environ.copy()
    env["PLANT_NODE_DAILY_CAPTURE_TASK"] = task_name
    script = r"""
$taskName = $env:PLANT_NODE_DAILY_CAPTURE_TASK
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
if ([string]$task.State -eq 'Disabled') {
    throw "Scheduled task is disabled: $taskName"
}
$alreadyRunning = ([string]$task.State -eq 'Running')
if (-not $alreadyRunning) {
    Start-ScheduledTask -TaskName $taskName -ErrorAction Stop
}
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
$info = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction Stop
[pscustomobject]@{
    task_name = $taskName
    already_running = $alreadyRunning
    state = [string]$task.State
    last_run_time = if ($info.LastRunTime -gt [datetime]::MinValue) { $info.LastRunTime.ToString('o') } else { '' }
    last_task_result = [int]$info.LastTaskResult
    next_run_time = if ($info.NextRunTime -gt [datetime]::MinValue) { $info.NextRunTime.ToString('o') } else { '' }
} | ConvertTo-Json -Compress
""".strip()
    completed = subprocess.run(
        [powershell_executable(), "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
    )
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or completed.stdout or "failed to trigger scheduled task").strip())
    try:
        payload = json.loads(completed.stdout.strip())
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"failed to parse scheduled task response: {completed.stdout.strip()}") from exc
    return payload if isinstance(payload, dict) else {}


def build_demo_trend(plant_id: str, base_percent: float, end_timestamp: str, points: int = 14) -> dict[str, list[dict[str, Any]]]:
    seed = sum(ord(char) for char in plant_id)
    end_dt = parse_iso8601(end_timestamp) or datetime.now(JST)
    values: list[dict[str, Any]] = []
    for index in range(points):
        offset = points - index - 1
        timestamp = (end_dt - timedelta(days=offset)).astimezone(JST).isoformat()
        wave = ((seed + index * 7) % 9) - 4
        value = max(0.0, min(100.0, base_percent + wave * 1.2))
        values.append({"t": timestamp, "y": round(value, 1)})
    return {
        "moisture": values,
        "humidity": [],
        "temperature": [],
    }


def build_capture_history(plant: PlantConfig) -> list[dict[str, str]]:
    history_dir = resolve_directory_path(plant.capture_history_dir)
    entries: list[dict[str, str]] = []
    if history_dir.exists() and history_dir.is_dir():
        for image_path in sorted(history_dir.glob("*.jpg")):
            metadata = read_json_object(image_path.with_suffix(".json"))
            entries.append(
                {
                    "label": image_path.stem,
                    "timestamp": isoformat_jst(
                        str(
                            metadata.get("captured_at_local")
                            or metadata.get("captured_at_utc")
                            or path_timestamp_iso(image_path)
                        )
                    ),
                    "url": f"/images/{plant.id}/history/{image_path.name}",
                }
            )
    return entries


def resolve_capture_history_file(plant: PlantConfig, filename: str) -> Path | None:
    safe_name = Path(filename).name
    if safe_name != filename:
        return None
    history_dir = resolve_directory_path(plant.capture_history_dir)
    return history_dir / safe_name


def latest_error_requires_attention(row: dict[str, str] | None) -> bool:
    if row is None:
        return False
    if (row.get("status") or "").strip().upper() != "ERROR":
        return False
    if not (row.get("error_message") or "").strip():
        return False
    return bool((row.get("mac_address") or "").strip() or (row.get("rssi") or "").strip())


def latest_error_display_message(row: dict[str, str] | None) -> str:
    if not latest_error_requires_attention(row):
        return ""
    return (row.get("error_message") or "").strip()


def build_plant_payload(cfg: DashboardConfig) -> dict[str, Any]:
    active_csv_path = resolve_csv_path(cfg)
    remote_dashboard_payload = fetch_remote_dashboard_payload(cfg)
    remote_payload_by_id = remote_dashboard_payload_by_id(remote_dashboard_payload)
    latest_by_device = read_latest_rows(active_csv_path)
    latest_by_device_lc = {k.lower(): v for k, v in latest_by_device.items()}
    history_by_device = read_history_rows(active_csv_path)
    history_by_device_lc = {k.lower(): v for k, v in history_by_device.items()}
    plants_payload: list[dict[str, Any]] = []
    overview_payload: dict[str, Any] | None = None

    overview_plant = cfg.plants[0] if cfg.plants else None
    display_plants = tracked_dashboard_plants(cfg)
    claimed_match_names = {
        name.lower()
        for plant in display_plants
        for name in plant.match_device_names
        if name
    }
    all_plants: list[tuple[PlantConfig, bool]] = []
    if overview_plant is not None:
        all_plants.append((overview_plant, True))
    all_plants.extend((plant, False) for plant in display_plants)

    for plant, is_overview in all_plants:
        plant_image_path = resolve_image_path(plant.plant_image_path)
        capture_image_path, using_capture_fallback_image = resolve_preferred_image_path(
            plant.capture_image_path,
            plant.capture_fallback_image_path,
        )
        capture_history = build_capture_history(plant)
        calibration_enabled = (
            plant.moisture_raw_min is not None
            and plant.moisture_raw_max is not None
            and plant.moisture_raw_max > plant.moisture_raw_min
        )
        matched_row: dict[str, str] | None = None
        matched_device = ""
        matched_rows: list[dict[str, str]] = []
        trend_rows: list[dict[str, str]] = []
        seen_match_names: set[str] = set()
        match_names = plant.match_device_names
        if is_overview and claimed_match_names:
            match_names = tuple(
                name for name in match_names if name.lower() not in claimed_match_names
            )

        for name in match_names:
            lookup_name = name.lower()
            if lookup_name in seen_match_names:
                continue
            seen_match_names.add(lookup_name)

            row = latest_by_device_lc.get(lookup_name)
            if row is not None:
                matched_rows.append(row)
            trend_rows.extend(history_by_device_lc.get(lookup_name, []))

        if matched_rows:
            matched_row = max(matched_rows, key=row_timestamp_key)
            matched_device = (matched_row.get("device_name") or "").strip()
        display_device_name = (
            match_names[0]
            if matched_row is not None and match_names
            else matched_device
        )

        trend_rows.sort(key=row_timestamp_key)

        trend_points: dict[str, list[dict[str, Any]]] = {
            "moisture": [],
            "humidity": [],
            "temperature": [],
        }
        latest_ok_row: dict[str, str] | None = None
        latest_moisture_raw = parse_row_int(matched_row, "moisture_raw")
        latest_ok_moisture_raw: int | None = None
        for row in trend_rows:
            moisture_raw = (row.get("moisture_raw") or "").strip()
            status = (row.get("status") or "").strip().upper()
            if not moisture_raw or status != "OK":
                continue
            try:
                moisture_value = int(moisture_raw)
            except ValueError:
                continue
            timestamp_value = row_timestamp_text(row)
            if calibration_enabled:
                moisture_percent = moisture_percent_from_raw(
                    moisture_value,
                    plant.moisture_raw_min,
                    plant.moisture_raw_max,
                )
                if moisture_percent is None:
                    continue
                trend_points["moisture"].append(
                    {"t": isoformat_jst(timestamp_value), "y": moisture_percent}
                )
            else:
                trend_points["moisture"].append(
                    {"t": isoformat_jst(timestamp_value), "y": moisture_value}
                )
            humidity_value = parse_row_int(row, "humidity_rh_x100")
            if humidity_value is not None:
                trend_points["humidity"].append(
                    {"t": isoformat_jst(timestamp_value), "y": round(humidity_value / 100.0, 1)}
                )
            temperature_value = parse_row_int(row, "temperature_c_x100")
            if temperature_value is not None:
                trend_points["temperature"].append(
                    {"t": isoformat_jst(timestamp_value), "y": round(temperature_value / 100.0, 1)}
                )
            latest_ok_row = row
            latest_ok_moisture_raw = moisture_value
        latest_moisture_percent = (
            moisture_percent_from_raw(
                latest_moisture_raw,
                plant.moisture_raw_min,
                plant.moisture_raw_max,
            )
            if latest_moisture_raw is not None
            else None
        )
        latest_ok_moisture_percent = (
            moisture_percent_from_raw(
                latest_ok_moisture_raw,
                plant.moisture_raw_min,
                plant.moisture_raw_max,
            )
            if latest_ok_moisture_raw is not None
            else None
        )
        trend_unit = "percent" if calibration_enabled else "raw"
        if matched_row is None and plant.demo_moisture_percent is not None:
            demo_timestamp = path_timestamp_iso(capture_image_path) or datetime.now(JST).isoformat()
            demo_percent = round(float(plant.demo_moisture_percent), 1)
            trend_points = build_demo_trend(plant.id, demo_percent, demo_timestamp)
            trend_unit = "percent"
            matched_row = {
                "device_name": plant.demo_device_name,
                "timestamp_utc": demo_timestamp,
                "status": "DEMO",
                "error_message": "",
            }
            latest_ok_row = {"timestamp_utc": demo_timestamp}
            latest_moisture_raw = None
            latest_ok_moisture_raw = None
            latest_moisture_percent = demo_percent
            latest_ok_moisture_percent = demo_percent
            matched_device = plant.demo_device_name
            display_device_name = plant.demo_device_name
        latest_capture_entry = {
            "label": "latest",
            "timestamp": path_timestamp_iso(capture_image_path),
            "url": f"/images/{plant.id}/capture",
        }
        capture_history.append(latest_capture_entry)

        payload = {
            "id": plant.id,
            "name": plant.name,
            "plant_image_url": f"/images/{plant.id}/plant",
            "capture_image_url": f"/images/{plant.id}/capture",
            "plant_image_updated_at": path_timestamp_iso(plant_image_path),
            "capture_image_updated_at": path_timestamp_iso(capture_image_path),
            "using_capture_fallback_image": using_capture_fallback_image,
            "capture_history": capture_history,
            "trend_unit": trend_unit,
            "calibration": {
                "moisture_raw_min": plant.moisture_raw_min,
                "moisture_raw_max": plant.moisture_raw_max,
            },
            "latest": {
                "device_name": display_device_name,
                "timestamp": row_timestamp_text_jst(matched_row),
                "moisture_raw": (matched_row or {}).get("moisture_raw", ""),
                "moisture_percent": (
                    "" if latest_moisture_percent is None else latest_moisture_percent
                ),
                "rssi": (matched_row or {}).get("rssi", ""),
                "status": (matched_row or {}).get("status", "NO_DATA"),
                "error_message": (matched_row or {}).get("error_message", ""),
                "display_error_message": latest_error_display_message(matched_row),
                "show_error": latest_error_requires_attention(matched_row),
            },
            "latest_ok": {
                "timestamp": row_timestamp_text_jst(latest_ok_row),
                "moisture_raw": (latest_ok_row or {}).get("moisture_raw", ""),
                "moisture_percent": (
                    "" if latest_ok_moisture_percent is None else latest_ok_moisture_percent
                ),
            },
            "trend": trend_points,
        }
        payload = merge_remote_dashboard_entry(payload, remote_payload_by_id.get(plant.id))
        if is_overview:
            overview_payload = payload
        else:
            plants_payload.append(payload)

    upload_options = build_upload_options(cfg) if cfg.upload_enabled else None

    return {
        "title": cfg.title,
        "refresh_seconds": cfg.refresh_seconds,
        "csv_path": dashboard_data_source_label(cfg, active_csv_path, remote_dashboard_payload),
        "overview": overview_payload,
        "plants": plants_payload,
        "upload": {
            "enabled": cfg.upload_enabled,
            "max_upload_bytes": cfg.upload_max_bytes,
            "precise_matching_available": (
                precise_matching_available(upload_options) if upload_options is not None else False
            ),
            "last_result": read_upload_status(cfg),
        },
    }


def render_html(title: str) -> str:
    return f"""<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style>
    :root {{
      --bg: #f3fbff;
      --bg-accent: #ddf4fb;
      --card: rgba(255, 255, 255, 0.94);
      --ink: #183b3f;
      --muted: #5f7f86;
      --line: #d6ebee;
      --aqua: #6bc9da;
      --aqua-strong: #2ea7c3;
      --green: #56b687;
      --green-strong: #289168;
      --ok: #289168;
      --warn: #b78226;
      --err: #b42318;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background:
        radial-gradient(circle at top right, rgba(107, 201, 218, 0.18), transparent 34%),
        radial-gradient(circle at left 20%, rgba(86, 182, 135, 0.14), transparent 30%),
        linear-gradient(180deg, #fbfeff 0%, var(--bg) 62%, #eef9fb 100%);
      color: var(--ink);
      font-family: "Segoe UI", "BIZ UDPGothic", "Meiryo UI", "Hiragino Sans", sans-serif;
    }}
    .wrap {{ max-width: 980px; margin: 0 auto; padding: 22px 24px 32px; }}
    h1 {{
      margin: 0;
      font-family: "Segoe UI", "BIZ UDPGothic", "Meiryo UI", "Hiragino Sans", sans-serif;
      font-size: clamp(1.72rem, 3.2vw, 2.18rem);
      font-weight: 800;
      line-height: 1.12;
      letter-spacing: 0;
    }}
    .grid {{ display: flex; flex-direction: column; gap: 16px; margin-top: 18px; }}
    .card {{
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 20px;
      overflow: hidden;
      backdrop-filter: blur(10px);
      box-shadow: 0 18px 40px rgba(43, 126, 143, 0.12);
      cursor: pointer;
    }}
    .card.active {{
      border-color: rgba(46, 167, 195, 0.65);
      box-shadow: 0 20px 44px rgba(43, 126, 143, 0.16);
    }}
    .card-inner {{
      display: grid;
      grid-template-columns: 168px 1fr;
      align-items: start;
      gap: 14px;
      padding: 14px;
    }}
    .photo {{
      width: 100%;
      aspect-ratio: 3 / 4;
      align-self: center;
      object-fit: contain;
      object-position: center center;
      display: block;
      background: linear-gradient(180deg, #edf9fb 0%, #dff1ec 100%);
      border-radius: 16px;
      border: 1px solid rgba(107, 201, 218, 0.28);
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.7);
    }}
    .body {{
      display: flex;
      flex-direction: column;
      gap: 8px;
      min-height: 316px;
      padding: 2px 2px 2px 0;
    }}
    .card-head {{
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 2px;
    }}
    .name {{
      margin: 0;
      font-size: 1.08rem;
      line-height: 1.3;
      min-width: 0;
    }}
    .name-error {{ color: var(--err); }}
    .updated {{
      color: var(--muted);
      font-size: 0.78rem;
      margin-top: 0;
      flex: 0 0 auto;
      white-space: nowrap;
    }}
    .summary-row {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
    }}
    .metric {{
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      min-width: 0;
      padding: 10px 9px;
      background: linear-gradient(180deg, #ffffff 0%, #f2fbfd 100%);
      border: 1px solid rgba(107, 201, 218, 0.22);
      border-radius: 14px;
      box-shadow: 0 10px 24px rgba(46, 167, 195, 0.08);
    }}
    .metric-icon {{
      width: 26px;
      height: 26px;
      flex: 0 0 26px;
      color: var(--green-strong);
    }}
    .metric-body {{
      min-width: 0;
    }}
    .metric-value {{
      font-size: 1.1rem;
      font-weight: 700;
      line-height: 1.15;
      font-variant-numeric: tabular-nums;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }}
    .state-note {{
      margin-top: -1px;
      color: var(--err);
      font-size: 0.75rem;
      line-height: 1.35;
    }}
    .chart-wrap {{
      margin-top: auto;
      padding-top: 10px;
      border-top: 1px solid rgba(107, 201, 218, 0.22);
      flex: 1 1 auto;
      min-height: 250px;
    }}
    .chart {{
      width: 100%;
      height: 100%;
      min-height: 250px;
      background: linear-gradient(180deg, #fcffff 0%, #eff9fb 100%);
      border-radius: 16px;
      border: 1px solid rgba(107, 201, 218, 0.25);
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.75);
      display: block;
    }}
    .plotly-chart {{
      overflow: hidden;
    }}
    .chart-stack {{
      position: relative;
      width: 100%;
      height: 100%;
      min-height: 250px;
    }}
    .trend-toggle-row {{
      position: absolute;
      top: 8px;
      left: 236px;
      right: auto;
      z-index: 3;
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
      justify-content: flex-start;
      max-width: calc(100% - 248px);
    }}
    .trend-toggle-button {{
      border: 1px solid rgba(46, 167, 195, 0.26);
      background: rgba(255, 255, 255, 0.9);
      color: #355f65;
      border-radius: 999px;
      padding: 4px 10px;
      font-size: 0.72rem;
      font-weight: 700;
      line-height: 1.2;
      cursor: pointer;
      transition: background-color 120ms ease, color 120ms ease, border-color 120ms ease;
    }}
    .trend-toggle-button.is-active {{
      color: #ffffff;
      border-color: transparent;
      box-shadow: 0 8px 18px rgba(43, 126, 143, 0.14);
    }}
    .trend-toggle-button[data-series="moisture"].is-active {{
      background: #0f766e;
    }}
    .trend-toggle-button[data-series="humidity"].is-active {{
      background: #38bdf8;
    }}
    .trend-toggle-button[data-series="temperature"].is-active {{
      background: #f97316;
    }}
    .trend-toggle-button:not(.is-active) {{
      background: rgba(255, 255, 255, 0.68);
      color: #6b7d80;
    }}
    .trend-axis-label {{
      position: absolute;
      left: 8px;
      top: 86px;
      height: 48px;
      z-index: 3;
      display: flex;
      align-items: center;
      justify-content: center;
      color: #355f65;
      font-size: 0.72rem;
      font-weight: 800;
      line-height: 1;
      letter-spacing: 0;
      writing-mode: vertical-rl;
      pointer-events: none;
    }}
    .trend-axis-label[data-axis="moisture"] {{
      color: #0f766e;
    }}
    .trend-axis-label[data-axis="humidity"] {{
      color: #0284c7;
    }}
    .trend-axis-label[data-axis="temperature"] {{
      color: #ea580c;
    }}
    .trend-axis-switcher {{
      position: absolute;
      left: 0;
      top: 18px;
      bottom: 52px;
      width: 56px;
      z-index: 2;
      cursor: pointer;
      background: linear-gradient(90deg, rgba(221, 244, 251, 0.16), rgba(221, 244, 251, 0));
    }}
    .trend-axis-switcher:hover {{
      background: linear-gradient(90deg, rgba(221, 244, 251, 0.26), rgba(221, 244, 251, 0));
    }}
    .chart-shell {{
      position: relative;
      width: 100%;
      height: 100%;
      min-height: 132px;
    }}
    .chart-label {{
      position: absolute;
      color: #000000;
      font-size: 12px;
      line-height: 1;
      pointer-events: none;
    }}
    .chart-label-y {{
      left: 9px;
      top: 50%;
      transform: translateY(-50%) rotate(-90deg);
      transform-origin: left center;
    }}
    .chart-label-top {{
      left: 28px;
      top: 7px;
    }}
    .chart-label-bottom {{
      left: 34px;
      bottom: 20px;
    }}
    .chart-label-start {{
      left: 34px;
      bottom: 5px;
    }}
    .chart-label-end {{
      right: 14px;
      bottom: 5px;
    }}
    .chart-empty {{
      color: var(--muted);
      font-size: 0.85rem;
      margin-top: 6px;
    }}
    .history-panel {{
      margin-top: 0;
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 20px;
      overflow: hidden;
      backdrop-filter: blur(10px);
      box-shadow: 0 18px 40px rgba(43, 126, 143, 0.12);
      padding: 16px;
    }}
    .capture-head {{
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 8px;
      margin-bottom: 10px;
    }}
    .capture-title {{
      font-size: 0.88rem;
      font-weight: 700;
      color: var(--ink);
      letter-spacing: 0.03em;
    }}
    .capture-meta {{
      color: var(--muted);
      font-size: 0.76rem;
      white-space: nowrap;
    }}
    .capture-meta-row {{
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .capture-back {{
      width: 32px;
      height: 32px;
      border: 1px solid rgba(107, 201, 218, 0.28);
      border-radius: 10px;
      background: linear-gradient(180deg, #ffffff 0%, #eef8fb 100%);
      color: var(--aqua-strong);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      box-shadow: 0 8px 18px rgba(46, 167, 195, 0.08);
    }}
    .capture-back:hover {{
      border-color: rgba(46, 167, 195, 0.5);
      color: var(--green-strong);
    }}
    .capture-back svg {{
      width: 18px;
      height: 18px;
    }}
    .capture-photo {{
        width: auto;
        height: auto;
        max-width: 100%;
        max-height: 420px;
        object-fit: contain;
        object-position: center center;
        display: block;
        margin: 0 auto;
        background: linear-gradient(180deg, #edf9fb 0%, #dff1ec 100%);
        border-radius: 18px;
      border: 1px solid rgba(107, 201, 218, 0.28);
      box-shadow:
        inset 0 1px 0 rgba(255, 255, 255, 0.7),
        0 14px 32px rgba(43, 126, 143, 0.1);
    }}
    .capture-slider-row {{
      display: grid;
      grid-template-columns: auto 1fr auto;
      gap: 10px;
      align-items: center;
      margin-top: 12px;
    }}
    .capture-slider-label {{
      color: var(--muted);
      font-size: 0.72rem;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }}
    .capture-slider {{
      width: 100%;
      accent-color: var(--green-strong);
    }}
    .capture-current {{
      margin-top: 8px;
      color: var(--muted);
      font-size: 0.78rem;
      text-align: right;
      font-variant-numeric: tabular-nums;
    }}
    .history-empty {{
      color: var(--muted);
      font-size: 0.9rem;
      padding: 18px 0 4px;
    }}
    .page-header {{
      position: relative;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 18px;
      margin-bottom: 18px;
      padding: 12px 16px 12px 12px;
      background:
        linear-gradient(90deg, rgba(46, 167, 195, 0.12), transparent 42%),
        rgba(255, 255, 255, 0.92);
      border: 1px solid rgba(34, 87, 98, 0.14);
      border-radius: 8px;
      box-shadow: 0 14px 34px rgba(43, 126, 143, 0.12);
      backdrop-filter: blur(12px);
      overflow: hidden;
    }}
    .page-header::before {{
      content: "";
      position: absolute;
      inset: 0 0 auto 0;
      height: 3px;
      background: linear-gradient(90deg, var(--green-strong), var(--aqua-strong));
    }}
    .brand {{
      position: relative;
      z-index: 1;
      display: flex;
      align-items: center;
      gap: 14px;
      min-width: 0;
    }}
    .brand-logo {{
      width: clamp(118px, 16vw, 158px);
      height: clamp(118px, 16vw, 158px);
      flex: 0 0 auto;
      display: block;
      object-fit: contain;
      object-position: center;
      border-radius: 8px;
      background: #ffffff;
      border: 1px solid rgba(46, 167, 195, 0.18);
      box-shadow: 0 10px 24px rgba(43, 126, 143, 0.12);
    }}
    .brand-title {{
      display: flex;
      flex-direction: column;
      gap: 8px;
      min-width: 0;
    }}
    .brand-kicker {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      width: fit-content;
      padding: 4px 8px;
      border: 1px solid rgba(61, 169, 80, 0.22);
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.78);
      color: var(--green-strong);
      font-size: 0.72rem;
      font-weight: 800;
      line-height: 1;
      letter-spacing: 0;
    }}
    .brand-kicker::before {{
      content: "";
      width: 7px;
      height: 7px;
      border-radius: 999px;
      background: var(--green-strong);
      box-shadow: 0 0 0 4px rgba(61, 169, 80, 0.12);
    }}
    .brand-meta {{
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
      flex-wrap: wrap;
    }}
    .brand-subtitle {{
      display: flex;
      align-items: baseline;
      gap: 7px;
      flex-wrap: nowrap;
      color: var(--muted);
      font-size: 0.82rem;
      line-height: 1.35;
      letter-spacing: 0;
      white-space: nowrap;
    }}
    .brand-subtitle-main {{
      color: #2f5d64;
      font-family: "Segoe Script", "Brush Script MT", cursive;
      font-size: 0.88rem;
      font-weight: 400;
      letter-spacing: 0.01em;
    }}
    .brand-subtitle-detail {{
      color: var(--muted);
      font-family: "HGP行書体", "HG行書体", "Yu Mincho", "BIZ UDPMincho", serif;
      font-weight: 400;
    }}
    .brand-subtitle-divider {{
      color: rgba(34, 87, 98, 0.32);
      font-weight: 800;
    }}
    .header-telemetry {{
      position: relative;
      z-index: 1;
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 0;
      flex: 0 0 auto;
      min-width: 0;
      padding: 9px 0;
    }}
    .telemetry-chip {{
      display: flex;
      align-items: center;
      gap: 6px;
      padding: 4px 16px;
      border-left: 1px solid rgba(34, 87, 98, 0.16);
    }}
    .telemetry-chip:first-child {{
      border-left: 0;
    }}
    .telemetry-icon {{
      width: 22px;
      height: 22px;
      flex: 0 0 22px;
      color: var(--aqua-strong);
    }}
    .telemetry-value {{
      color: var(--ink);
      font-size: 1.2rem;
      font-weight: 800;
      line-height: 1.1;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }}
    .telemetry-unit {{
      color: var(--muted);
      font-size: 0.78rem;
      font-weight: 800;
      line-height: 1;
      white-space: nowrap;
    }}
    @media (max-width: 700px) {{
      .page-header {{
        flex-direction: column;
        align-items: stretch;
        padding: 12px;
      }}
      .brand {{
        align-items: flex-start;
      }}
      .brand-logo {{
        width: 112px;
        height: 112px;
      }}
      .brand-meta {{
        gap: 7px;
      }}
      .brand-subtitle {{
        flex-wrap: wrap;
        white-space: normal;
      }}
      .header-telemetry {{
        justify-content: flex-start;
        flex-wrap: wrap;
        width: 100%;
        padding: 2px 0 0;
      }}
      .telemetry-chip {{
        padding: 4px 12px 4px 0;
        border-left: 0;
        border-right: 1px solid rgba(34, 87, 98, 0.16);
      }}
      .card-inner {{
        grid-template-columns: 1fr;
      }}
      .body {{
        height: auto;
      }}
      .photo {{
        max-height: 240px;
      }}
    }}
  </style>
</head>
<body>
  <main class="wrap">
    <div class="page-header">
      <div class="brand">
        <img class="brand-logo" src="/assets/dashboard_logo.png" alt="植物鉢中の水分ロガー 自動水やり機の開発">
        <div class="brand-title">
          <div class="brand-kicker">LIVE DASHBOARD</div>
          <h1 id="title">{title}</h1>
          <div class="brand-meta">
            <div class="brand-subtitle">
              <span class="brand-subtitle-main">Plant Condition Report</span>
              <span class="brand-subtitle-divider">/</span>
              <span class="brand-subtitle-detail">植物鉢中の水分ロガー・自動水やり機の開発</span>
            </div>
          </div>
        </div>
      </div>
      <div id="header-telemetry" class="header-telemetry" aria-label="PNFAST2 最新環境値"></div>
    </div>
    <section id="history-panel" class="history-panel"></section>
    <section id="grid" class="grid"></section>
  </main>
  <script src="/assets/vendor/plotly-3.4.0.min.js"></script>
  <script>
    const captureSelections = {{}};
    const trendViewportByPlant = {{}};
    const trendSeriesVisibilityByPlant = {{}};
    const trendAxisModeByPlant = {{}};
    const OVERVIEW_TARGET_ID = '__overview__';
    const TREND_VIEWPORT_STORAGE_KEY = 'plantDashboardTrendViewportsV2';
    const TREND_SERIES_STORAGE_KEY = 'plantDashboardTrendSeriesVisibilityV1';
    const TREND_AXIS_STORAGE_KEY = 'plantDashboardTrendAxisModeV1';
    const TREND_SERIES_DEFS = [
      {{ key: 'moisture', label: '水分', color: '#0f766e' }},
      {{ key: 'humidity', label: '湿度', color: '#38bdf8' }},
      {{ key: 'temperature', label: '温度', color: '#f97316' }},
    ];
    let activeHistoryTargetId = OVERVIEW_TARGET_ID;
    let lastRenderSignature = '';
    const uploadState = {{
      busy: false,
      level: '',
      message: '',
    }};

    function loadTrendViewportsFromStorage() {{
      try {{
        const raw = window.sessionStorage.getItem(TREND_VIEWPORT_STORAGE_KEY);
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object') return;
        for (const [plantId, viewport] of Object.entries(parsed)) {{
          if (!viewport || !Array.isArray(viewport.range) || viewport.range.length !== 2) continue;
          trendViewportByPlant[plantId] = {{
            range: normalizeRange(viewport.range),
            followLatest: viewport.followLatest !== false,
          }};
        }}
      }} catch (_error) {{
      }}
    }}

    function persistTrendViewports() {{
      try {{
        window.sessionStorage.setItem(
          TREND_VIEWPORT_STORAGE_KEY,
          JSON.stringify(trendViewportByPlant),
        );
      }} catch (_error) {{
      }}
    }}

    function loadTrendSeriesVisibilityFromStorage() {{
      try {{
        const raw = window.sessionStorage.getItem(TREND_SERIES_STORAGE_KEY);
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object') return;
        for (const [plantId, visibility] of Object.entries(parsed)) {{
          if (!visibility || typeof visibility !== 'object') continue;
          trendSeriesVisibilityByPlant[plantId] = {{
            moisture: visibility.moisture !== false,
            humidity: visibility.humidity !== false,
            temperature: visibility.temperature !== false,
          }};
        }}
      }} catch (_error) {{
      }}
    }}

    function persistTrendSeriesVisibility() {{
      try {{
        window.sessionStorage.setItem(
          TREND_SERIES_STORAGE_KEY,
          JSON.stringify(trendSeriesVisibilityByPlant),
        );
      }} catch (_error) {{
      }}
    }}

    function loadTrendAxisModesFromStorage() {{
      try {{
        const raw = window.sessionStorage.getItem(TREND_AXIS_STORAGE_KEY);
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object') return;
        for (const [plantId, axisKey] of Object.entries(parsed)) {{
          if (typeof axisKey !== 'string') continue;
          trendAxisModeByPlant[plantId] = axisKey;
        }}
      }} catch (_error) {{
      }}
    }}

    function persistTrendAxisModes() {{
      try {{
        window.sessionStorage.setItem(
          TREND_AXIS_STORAGE_KEY,
          JSON.stringify(trendAxisModeByPlant),
        );
      }} catch (_error) {{
      }}
    }}

    function normalizeTrendSeries(points) {{
      if (Array.isArray(points)) {{
        return {{
          moisture: points,
          humidity: [],
          temperature: [],
        }};
      }}
      if (!points || typeof points !== 'object') {{
        return {{
          moisture: [],
          humidity: [],
          temperature: [],
        }};
      }}
      return {{
        moisture: Array.isArray(points.moisture) ? points.moisture : [],
        humidity: Array.isArray(points.humidity) ? points.humidity : [],
        temperature: Array.isArray(points.temperature) ? points.temperature : [],
      }};
    }}

    function getTrendSeriesVisibility(plantId) {{
      const current = trendSeriesVisibilityByPlant[plantId];
      if (current && typeof current === 'object') {{
        return {{
          moisture: current.moisture !== false,
          humidity: current.humidity !== false,
          temperature: current.temperature !== false,
        }};
      }}
      const defaults = {{
        moisture: true,
        humidity: true,
        temperature: true,
      }};
      trendSeriesVisibilityByPlant[plantId] = defaults;
      return defaults;
    }}

    function getTrendSeriesDef(axisKey) {{
      return TREND_SERIES_DEFS.find((item) => item.key === axisKey) || TREND_SERIES_DEFS[0];
    }}

    function getAvailableTrendAxisKeys(series) {{
      const available = TREND_SERIES_DEFS
        .filter((def) => Array.isArray(series[def.key]) && series[def.key].length > 0)
        .map((def) => def.key);
      return available.length > 0 ? available : ['moisture'];
    }}

    function getTrendAxisMode(plantId, series) {{
      const available = getAvailableTrendAxisKeys(series);
      const current = trendAxisModeByPlant[plantId];
      if (available.includes(current)) return current;
      const fallback = available.includes('moisture') ? 'moisture' : available[0];
      trendAxisModeByPlant[plantId] = fallback;
      persistTrendAxisModes();
      return fallback;
    }}

    function cycleTrendAxisMode(plantId, series) {{
      const available = getAvailableTrendAxisKeys(series);
      if (available.length < 2) return getTrendAxisMode(plantId, series);
      const current = getTrendAxisMode(plantId, series);
      const currentIndex = available.indexOf(current);
      const nextAxis = available[(currentIndex + 1) % available.length];
      trendAxisModeByPlant[plantId] = nextAxis;
      persistTrendAxisModes();
      return nextAxis;
    }}

    function parseTimeMs(value) {{
      if (value === null || value === undefined || value === '') return Number.NaN;
      if (value instanceof Date) return value.getTime();
      if (typeof value === 'number') {{
        return Number.isFinite(value) ? value : Number.NaN;
      }}
      const text = String(value).trim();
      if (!text) return Number.NaN;
      if (/^[+-]?\\d+(?:\\.\\d+)?$/.test(text)) {{
        const numeric = Number(text);
        return Number.isFinite(numeric) ? numeric : Number.NaN;
      }}

      let normalized = text;
      const hasExplicitTimezone = /(?:Z|[+-]\\d{{2}}:\\d{{2}})$/i.test(normalized);
      const looksIsoLike = /^\\d{{4}}-\\d{{2}}-\\d{{2}}(?:[ T]\\d{{2}}:\\d{{2}}(?::\\d{{2}}(?:\\.\\d+)?)?)?$/.test(normalized);
      if (!hasExplicitTimezone && looksIsoLike) {{
        normalized = normalized.replace(' ', 'T');
        if (/^\\d{{4}}-\\d{{2}}-\\d{{2}}$/.test(normalized)) {{
          normalized += 'T00:00:00';
        }}
        normalized += 'Z';
      }}

      const dt = new Date(normalized);
      return dt.getTime();
    }}

    function normalizeTimeValue(value) {{
      if (!value) return value;
      const ms = parseTimeMs(value);
      if (Number.isNaN(ms)) return value;
      return new Date(ms).toISOString();
    }}

    function normalizeRange(range) {{
      if (!Array.isArray(range) || range.length !== 2) return range;
      return [normalizeTimeValue(range[0]), normalizeTimeValue(range[1])];
    }}

    function persistCurrentTrendViewports() {{
      snapshotTrendViewports();
    }}

    async function fetchData() {{
      const res = await fetch('/api/latest', {{cache: 'no-store'}});
      if (!res.ok) throw new Error('fetch failed: ' + res.status);
      return await res.json();
    }}

    function fmtPercent(value) {{
      if (value === '' || value === null || value === undefined) return '-';
      const num = Number(value);
      if (!Number.isFinite(num)) return '-';
      return `${{num.toFixed(1)}} %`;
    }}

    function dropletIcon() {{
      return `<svg class="metric-icon" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M12 2.8C9.7 6.1 6 9.7 6 13.8A6 6 0 0 0 18 13.8C18 9.7 14.3 6.1 12 2.8Z" fill="currentColor"/>
        <path d="M9.4 14.2A3.3 3.3 0 0 0 12.7 17" fill="none" stroke="#fffdf8" stroke-width="1.4" stroke-linecap="round"/>
      </svg>`;
    }}

    function sensorIcon() {{
      return `<svg class="metric-icon" viewBox="0 0 24 24" aria-hidden="true" style="transform: rotate(180deg);">
        <path d="M12 2.2 18.2 6.6 16.4 20.2H7.6L5.8 6.6Z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>
        <path d="M12 6.4V15.8" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
        <path d="M9.3 9.6h5.4M8.7 13h6.6" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>
        <circle cx="12" cy="17.6" r="1.2" fill="currentColor"/>
      </svg>`;
    }}

    function pictureIcon() {{
      return `<svg viewBox="0 0 24 24" aria-hidden="true">
        <rect x="3.5" y="5" width="17" height="14" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.6"/>
        <circle cx="9" cy="10" r="1.7" fill="currentColor"/>
        <path d="M6.4 17 11 12.8 13.9 15.2 17.8 11.6 20 14.1" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>`;
    }}

    function buildTrendChartId(plantId) {{
      return `trend-chart-${{plantId}}`;
    }}

    function buildTrendAxisSwitcherId(plantId) {{
      return `trend-axis-switcher-${{plantId}}`;
    }}

    function buildTrendAxisLabelId(plantId) {{
      return `trend-axis-label-${{plantId}}`;
    }}

    function buildTrendPlaceholder(plantId, points) {{
      const normalizedTrend = normalizeTrendSeries(points);
      const hasTrend = Object.values(normalizedTrend).some(
        (series) => Array.isArray(series) && series.length > 0,
      );
      if (!hasTrend) {{
        return `<div class="chart-empty">No trend data yet</div>`;
      }}
      return `
        <div class="chart-stack">
          <div class="trend-toggle-row" id="trend-toggle-${{plantId}}" data-plant-id="${{plantId}}"></div>
          <div class="trend-axis-label" id="${{buildTrendAxisLabelId(plantId)}}" aria-hidden="true"></div>
          <div class="trend-axis-switcher" id="${{buildTrendAxisSwitcherId(plantId)}}" title="目盛クリックで軸切替" aria-label="目盛クリックで軸切替"></div>
          <div class="chart plotly-chart" id="${{buildTrendChartId(plantId)}}" data-plant-id="${{plantId}}"></div>
        </div>`;
    }}

    function isRangeFollowingLatest(range, latestTime) {{
      if (!Array.isArray(range) || range.length !== 2 || !latestTime) return false;
      const rangeStartMs = parseTimeMs(range[0]);
      const rangeEndMs = parseTimeMs(range[1]);
      const latestMs = parseTimeMs(latestTime);
      if (
        Number.isNaN(rangeStartMs) ||
        Number.isNaN(rangeEndMs) ||
        Number.isNaN(latestMs)
      ) {{
        return false;
      }}
      const spanMs = Math.max(1, Math.abs(rangeEndMs - rangeStartMs));
      const toleranceMs = Math.max(60 * 1000, Math.min(10 * 60 * 1000, spanMs * 0.02));
      return Math.abs(rangeEndMs - latestMs) <= toleranceMs;
    }}

    function alignRangeToLatest(range, latestTime) {{
      if (!Array.isArray(range) || range.length !== 2 || !latestTime) return range;
      const latestMs = parseTimeMs(latestTime);
      const rangeStartMs = parseTimeMs(range[0]);
      const rangeEndMs = parseTimeMs(range[1]);
      if (
        Number.isNaN(latestMs) ||
        Number.isNaN(rangeStartMs) ||
        Number.isNaN(rangeEndMs)
      ) {{
        return range;
      }}
      const spanMs = Math.max(1, rangeEndMs - rangeStartMs);
      return [
        new Date(latestMs - spanMs).toISOString(),
        new Date(latestMs).toISOString(),
      ];
    }}

    function shouldSnapRangeToLatest(range, latestTime) {{
      if (!Array.isArray(range) || range.length !== 2 || !latestTime) return false;
      const latestMs = parseTimeMs(latestTime);
      const rangeStartMs = parseTimeMs(range[0]);
      const rangeEndMs = parseTimeMs(range[1]);
      if (
        Number.isNaN(latestMs) ||
        Number.isNaN(rangeStartMs) ||
        Number.isNaN(rangeEndMs)
      ) {{
        return false;
      }}
      const spanMs = Math.max(1, rangeEndMs - rangeStartMs);
      const toleranceMs = Math.max(5 * 60 * 1000, Math.min(6 * 60 * 60 * 1000, spanMs * 0.1));
      return Math.abs(rangeEndMs - latestMs) <= toleranceMs;
    }}

    function getChartRange(chartNode) {{
      const range = chartNode?._fullLayout?.xaxis?.range || chartNode?.layout?.xaxis?.range;
      return Array.isArray(range) && range.length === 2 ? normalizeRange(range) : null;
    }}

    function getChartLatestTime(chartNode) {{
      const fullX = chartNode?._fullData?.[0]?.x;
      if (Array.isArray(fullX) && fullX.length) {{
        return fullX[fullX.length - 1];
      }}
      const rawX = chartNode?.data?.[0]?.x;
      if (Array.isArray(rawX) && rawX.length) {{
        return rawX[rawX.length - 1];
      }}
      return null;
    }}

    function snapshotTrendViewports() {{
      const chartNodes = document.querySelectorAll('.plotly-chart[data-plant-id]');
      for (const chartNode of chartNodes) {{
        const plantId = chartNode.dataset.plantId;
        const range = getChartRange(chartNode);
        const latestTime = getChartLatestTime(chartNode);
        if (!plantId || !range) continue;
        const followLatest = isRangeFollowingLatest(range, latestTime);
        trendViewportByPlant[plantId] = {{
          range: followLatest ? alignRangeToLatest(range, latestTime) : [range[0], range[1]],
          followLatest: followLatest,
        }};
      }}
      persistTrendViewports();
    }}

    function defaultTrendRange(points) {{
      if (!Array.isArray(points) || points.length < 1) return null;
      const startMs = parseTimeMs(points[0]?.t || '');
      const endMs = parseTimeMs(points[points.length - 1]?.t || '');
      if (Number.isNaN(startMs) || Number.isNaN(endMs)) return null;
      return [
        new Date(startMs).toISOString(),
        new Date(endMs).toISOString(),
      ];
    }}

    function buildAxisFormatConfig(range) {{
      const fallback = {{ tickformat: '%m/%d', dtick: 24 * 60 * 60 * 1000 }};
      if (!Array.isArray(range) || range.length !== 2) return fallback;
      const startMs = parseTimeMs(range[0]);
      const endMs = parseTimeMs(range[1]);
      if (Number.isNaN(startMs) || Number.isNaN(endMs)) return fallback;
      const spanMs = Math.abs(endMs - startMs);
      const oneHour = 60 * 60 * 1000;
      const oneDay = 24 * oneHour;
      const oneMonth = 31 * oneDay;

      if (spanMs <= oneDay) {{
        if (spanMs <= 6 * oneHour) return {{ tickformat: '%H:%M', dtick: oneHour }};
        if (spanMs <= 12 * oneHour) return {{ tickformat: '%H:%M', dtick: 2 * oneHour }};
        return {{ tickformat: '%H:%M', dtick: 4 * oneHour }};
      }}

      if (spanMs <= oneMonth) {{
        if (spanMs <= 7 * oneDay) return {{ tickformat: '%m/%d', dtick: oneDay }};
        if (spanMs <= 14 * oneDay) return {{ tickformat: '%m/%d', dtick: 2 * oneDay }};
        return {{ tickformat: '%m/%d', dtick: 7 * oneDay }};
      }}

      if (spanMs <= 92 * oneDay) return {{ tickformat: '%Y/%m', dtick: 'M1' }};
      if (spanMs <= 366 * oneDay) return {{ tickformat: '%Y/%m', dtick: 'M2' }};
      return {{ tickformat: '%Y/%m', dtick: 'M3' }};
    }}

    function applyAxisFormat(chartEl, range) {{
      if (!window.Plotly || !chartEl) return;
      const nextConfig = buildAxisFormatConfig(range);
      const currentConfig = chartEl.__axisFormat || {{}};
      if (
        currentConfig.tickformat === nextConfig.tickformat &&
        currentConfig.dtick === nextConfig.dtick
      ) {{
        return;
      }}
      chartEl.__axisFormat = nextConfig;
      chartEl.__applyingAxisFormat = true;
      Plotly.relayout(chartEl, {{
        'xaxis.tickformat': nextConfig.tickformat,
        'xaxis.dtick': nextConfig.dtick,
      }}).finally(() => {{
        chartEl.__applyingAxisFormat = false;
      }});
    }}

    function extractRelayoutRange(eventData) {{
      if (!eventData || typeof eventData !== 'object') return null;
      if (Array.isArray(eventData['xaxis.range']) && eventData['xaxis.range'].length === 2) {{
        return normalizeRange(eventData['xaxis.range']);
      }}
      const rangeStart = eventData['xaxis.range[0]'];
      const rangeEnd = eventData['xaxis.range[1]'];
      if (rangeStart && rangeEnd) {{
        return normalizeRange([rangeStart, rangeEnd]);
      }}
      return null;
    }}

    function resolveInitialTrendRange(points, savedViewport) {{
      const moisturePoints = normalizeTrendSeries(points).moisture;
      if (!savedViewport || !Array.isArray(savedViewport.range) || savedViewport.range.length !== 2) {{
        return defaultTrendRange(moisturePoints);
      }}
      const savedRange = savedViewport.range;
      const latestTime = moisturePoints[moisturePoints.length - 1]?.t || '';
      if (!savedViewport.followLatest && !shouldSnapRangeToLatest(savedRange, latestTime)) {{
        return savedRange;
      }}
      const latestMs = parseTimeMs(latestTime);
      const savedStartMs = parseTimeMs(savedRange[0]);
      const savedEndMs = parseTimeMs(savedRange[1]);
      if (
        Number.isNaN(latestMs) ||
        Number.isNaN(savedStartMs) ||
        Number.isNaN(savedEndMs)
      ) {{
        return savedRange;
      }}
      const spanMs = Math.max(1, savedEndMs - savedStartMs);
      return [
        new Date(latestMs - spanMs).toISOString(),
        new Date(latestMs).toISOString(),
      ];
    }}

    function renderTrendSeriesToggleButtons(plantId, traces, onToggle) {{
      const row = document.getElementById(`trend-toggle-${{plantId}}`);
      if (!row) return;
      const visibility = getTrendSeriesVisibility(plantId);
      row.innerHTML = '';
      for (let index = 0; index < TREND_SERIES_DEFS.length; index += 1) {{
        const def = TREND_SERIES_DEFS[index];
        const trace = traces[index];
        if (!trace || !Array.isArray(trace.x) || trace.x.length < 1) continue;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'trend-toggle-button' + (visibility[def.key] ? ' is-active' : '');
        button.dataset.series = def.key;
        button.textContent = def.label;
        button.addEventListener('click', () => {{
          const nextVisibility = getTrendSeriesVisibility(plantId);
          nextVisibility[def.key] = !nextVisibility[def.key];
          trendSeriesVisibilityByPlant[plantId] = nextVisibility;
          persistTrendSeriesVisibility();
          button.classList.toggle('is-active', nextVisibility[def.key]);
          if (typeof onToggle === 'function') {{
            onToggle(index, nextVisibility[def.key]);
          }}
        }});
        row.appendChild(button);
      }}
    }}

    function positionTrendSeriesToggleRow(plantId, chartEl) {{
      const row = document.getElementById(`trend-toggle-${{plantId}}`);
      const stack = row ? row.closest('.chart-stack') : null;
      const rangeSelector = chartEl ? chartEl.querySelector('g.rangeselector') : null;
      if (!row || !stack || !rangeSelector) return;

      const rangeButtons = Array.from(rangeSelector.children || []).filter(
        (node) => node.tagName && node.tagName.toLowerCase() === 'g',
      );
      const anchor = rangeButtons[rangeButtons.length - 1] || rangeSelector;
      const stackRect = stack.getBoundingClientRect();
      const anchorRect = anchor.getBoundingClientRect();
      if (!stackRect.width || !anchorRect.width) return;

      const gap = 14;
      const modebar = chartEl.querySelector('.modebar');
      const modebarRect = modebar ? modebar.getBoundingClientRect() : null;
      const left = Math.max(8, Math.round(anchorRect.right - stackRect.left + gap));
      const top = Math.max(6, Math.round(anchorRect.top - stackRect.top));
      const maxRight = modebarRect
        ? Math.min(stackRect.width - 12, Math.round(modebarRect.left - stackRect.left - 12))
        : stackRect.width - 12;
      const maxWidth = Math.max(112, Math.round(maxRight - left));

      row.style.left = `${{left}}px`;
      row.style.right = 'auto';
      row.style.top = `${{top}}px`;
      row.style.maxWidth = `${{maxWidth}}px`;
    }}

    function scheduleTrendSeriesTogglePosition(plantId, chartEl) {{
      window.requestAnimationFrame(() => positionTrendSeriesToggleRow(plantId, chartEl));
      window.setTimeout(() => positionTrendSeriesToggleRow(plantId, chartEl), 80);
    }}

    function positionTrendAxisLabel(plantId, chartEl) {{
      const labelEl = document.getElementById(buildTrendAxisLabelId(plantId));
      const stack = labelEl ? labelEl.closest('.chart-stack') : null;
      const size = chartEl?._fullLayout?._size;
      if (!labelEl || !stack || !chartEl || !size || !Number.isFinite(size.h)) return;

      const stackRect = stack.getBoundingClientRect();
      const chartRect = chartEl.getBoundingClientRect();
      const labelHeight = labelEl.offsetHeight || 48;
      const plotTop = (chartRect.top - stackRect.top) + (Number(size.t) || 0);
      const plotCenter = plotTop + (Number(size.h) || 0) / 2;
      const top = Math.max(8, Math.round(plotCenter - labelHeight / 2));
      labelEl.style.top = `${{top}}px`;
    }}

    function scheduleTrendAxisLabelPosition(plantId, chartEl) {{
      window.requestAnimationFrame(() => positionTrendAxisLabel(plantId, chartEl));
      window.setTimeout(() => positionTrendAxisLabel(plantId, chartEl), 80);
    }}

    function updateTrendAxisLabel(plantId, axisKey) {{
      const labelEl = document.getElementById(buildTrendAxisLabelId(plantId));
      if (!labelEl) return;
      const axisDef = getTrendSeriesDef(axisKey);
      labelEl.textContent = axisDef.label;
      labelEl.dataset.axis = axisDef.key;
      labelEl.title = `縦軸: ${{axisDef.label}}`;
    }}

    function renderTrendPlot(plantId, points, unit) {{
      if (!window.Plotly) return;
      const series = normalizeTrendSeries(points);
      const moisturePoints = series.moisture;
      if (!moisturePoints || moisturePoints.length < 1) return;
      const chartId = buildTrendChartId(plantId);
      const chartEl = document.getElementById(chartId);
      if (!chartEl) return;

      const x = moisturePoints.map((p) => p.t);
      const y = moisturePoints.map((p) => Number(p.y));
      const isPercent = unit === 'percent';
      const pointCount = moisturePoints.length;
      const savedViewport = trendViewportByPlant[plantId];
      const latestTime = x[x.length - 1];
      const visibility = getTrendSeriesVisibility(plantId);
      const activeAxisKey = getTrendAxisMode(plantId, series);
      const shouldRestoreLatestRange = (
        !!savedViewport &&
        Array.isArray(savedViewport.range) &&
        savedViewport.range.length === 2 &&
        (savedViewport.followLatest || shouldSnapRangeToLatest(savedViewport.range, latestTime))
      );
      const initialRange = resolveInitialTrendRange(points, savedViewport);
      const axisFormatConfig = buildAxisFormatConfig(initialRange || [x[0], x[x.length - 1]]);
      const axisPosition = 0;
      updateTrendAxisLabel(plantId, activeAxisKey);
      function moistureAxisConfig(visible) {{
        const config = isPercent
          ? {{
              title: '水分量 (%)',
              range: [0, 100],
              tickvals: [0, 50, 100],
              ticktext: ['0', '50', '100%'],
            }}
          : {{
              title: '水分量 (raw)',
            }};
        return {{
          ...config,
          side: 'left',
          anchor: 'free',
          position: axisPosition,
          zeroline: false,
          gridcolor: 'rgba(0,0,0,0)',
          showline: visible,
          linecolor: '#0f766e',
          linewidth: visible ? 1 : 0,
          ticks: visible ? 'outside' : '',
          tickcolor: '#0f766e',
          tickwidth: visible ? 1 : 0,
          ticklen: visible ? 6 : 0,
          showticklabels: visible,
          tickfont: {{ color: '#0f766e' }},
          titlefont: {{ color: '#0f766e' }},
          title: visible ? config.title : '',
        }};
      }}
      function humidityAxisConfig(visible) {{
        return {{
          title: visible ? '湿度 (%)' : '',
          overlaying: 'y',
          side: 'left',
          anchor: 'free',
          position: axisPosition,
          range: [0, 100],
          tickvals: [0, 50, 100],
          ticktext: ['0', '50', '100'],
          zeroline: false,
          showgrid: false,
          showline: visible,
          linecolor: '#38bdf8',
          linewidth: visible ? 1 : 0,
          ticks: visible ? 'outside' : '',
          tickcolor: '#38bdf8',
          tickwidth: visible ? 1 : 0,
          ticklen: visible ? 6 : 0,
          showticklabels: visible,
          tickfont: {{ color: '#38bdf8' }},
          titlefont: {{ color: '#38bdf8' }},
        }};
      }}
      function temperatureAxisConfig(visible) {{
        return {{
          title: visible ? '温度 (℃)' : '',
          overlaying: 'y',
          side: 'left',
          anchor: 'free',
          position: axisPosition,
          range: [0, 40],
          tickvals: [0, 20, 40],
          ticktext: ['0', '20', '40'],
          zeroline: false,
          showgrid: false,
          showline: visible,
          linecolor: '#f97316',
          linewidth: visible ? 1 : 0,
          ticks: visible ? 'outside' : '',
          tickcolor: '#f97316',
          tickwidth: visible ? 1 : 0,
          ticklen: visible ? 6 : 0,
          showticklabels: visible,
          tickfont: {{ color: '#f97316' }},
          titlefont: {{ color: '#f97316' }},
        }};
      }}
      const yAxisLayouts = {{
        yaxis: moistureAxisConfig(activeAxisKey === 'moisture'),
        yaxis2: humidityAxisConfig(activeAxisKey === 'humidity'),
        yaxis3: temperatureAxisConfig(activeAxisKey === 'temperature'),
      }};

      const traces = [{{
        type: 'scatter',
        mode: pointCount >= 2 ? 'lines+markers' : 'markers',
        x: x,
        y: y,
        name: '水分',
        visible: visibility.moisture,
        line: {{
          color: '#0f766e',
          width: 2.4,
          shape: 'linear',
        }},
        marker: {{
          color: '#0f766e',
          size: pointCount >= 2 ? 5 : 8,
        }},
        hovertemplate: isPercent
          ? '時刻: %{{x|%Y/%m/%d %H:%M}}<br>水分量: %{{y:.1f}}%%<extra></extra>'
          : '時刻: %{{x|%Y/%m/%d %H:%M}}<br>水分量: %{{y}}<extra></extra>',
      }}];
      traces.push(
        Array.isArray(series.humidity) && series.humidity.length > 0
          ? {{
              type: 'scatter',
              mode: series.humidity.length >= 2 ? 'lines+markers' : 'markers',
              x: series.humidity.map((p) => p.t),
              y: series.humidity.map((p) => Number(p.y)),
              name: '湿度',
              visible: visibility.humidity,
              yaxis: 'y2',
              line: {{
                color: '#38bdf8',
                width: 2.2,
                shape: 'linear',
              }},
              marker: {{
                color: '#38bdf8',
                size: series.humidity.length >= 2 ? 5 : 8,
              }},
              hovertemplate: '時刻: %{{x|%Y/%m/%d %H:%M}}<br>湿度: %{{y:.1f}}%%<extra></extra>',
            }}
          : {{
              type: 'scatter',
              mode: 'lines',
              x: [],
              y: [],
              name: '湿度',
              visible: false,
              yaxis: 'y2',
              line: {{ color: '#38bdf8', width: 2.2, shape: 'linear' }},
              hoverinfo: 'skip',
            }},
      );
      traces.push(
        Array.isArray(series.temperature) && series.temperature.length > 0
          ? {{
              type: 'scatter',
              mode: series.temperature.length >= 2 ? 'lines+markers' : 'markers',
              x: series.temperature.map((p) => p.t),
              y: series.temperature.map((p) => Number(p.y)),
              name: '温度',
              visible: visibility.temperature,
              yaxis: 'y3',
              line: {{
                color: '#f97316',
                width: 2.2,
                shape: 'linear',
              }},
              marker: {{
                color: '#f97316',
                size: series.temperature.length >= 2 ? 5 : 8,
              }},
              hovertemplate: '時刻: %{{x|%Y/%m/%d %H:%M}}<br>温度: %{{y:.1f}}℃<extra></extra>',
            }}
          : {{
              type: 'scatter',
              mode: 'lines',
              x: [],
              y: [],
              name: '温度',
              visible: false,
              yaxis: 'y3',
              line: {{ color: '#f97316', width: 2.2, shape: 'linear' }},
              hoverinfo: 'skip',
            }},
      );

      const layout = {{
        margin: {{ l: 58, r: 40, t: 16, b: 48 }},
        paper_bgcolor: 'rgba(0,0,0,0)',
        plot_bgcolor: 'rgba(0,0,0,0)',
        dragmode: 'pan',
        uirevision: plantId,
        showlegend: false,
        xaxis: {{
          type: 'date',
          domain: [axisPosition, 1],
          showgrid: false,
          tickformat: axisFormatConfig.tickformat,
          dtick: axisFormatConfig.dtick,
          showline: true,
          linecolor: '#000000',
          linewidth: 1,
          ticks: 'outside',
          tickcolor: '#000000',
          tickwidth: 1,
          ticklen: 6,
          range: initialRange || undefined,
          rangeselector: {{
            x: 0,
            y: 1.16,
            buttons: [
              {{ count: 1, step: 'day', stepmode: 'backward', label: '日' }},
              {{ count: 7, step: 'day', stepmode: 'backward', label: '週' }},
              {{ count: 1, step: 'month', stepmode: 'backward', label: '月' }},
              {{ count: 1, step: 'year', stepmode: 'backward', label: '年' }},
              {{ step: 'all', label: '全体' }},
            ],
          }},
          rangeslider: {{
            visible: true,
            thickness: 0.12,
            bgcolor: 'rgba(221,244,251,0.7)',
            bordercolor: 'rgba(46,167,195,0.2)',
            borderwidth: 1,
          }},
        }},
        ...yAxisLayouts,
      }};

      const config = {{
        responsive: true,
        displaylogo: false,
        scrollZoom: true,
        modeBarButtonsToRemove: ['select2d', 'lasso2d', 'autoScale2d'],
      }};

      const plotPromise = Plotly.react(chartEl, traces, layout, config);
      const switcherEl = document.getElementById(buildTrendAxisSwitcherId(plantId));
      if (switcherEl) {{
        const activeAxis = getTrendSeriesDef(activeAxisKey);
        switcherEl.title = `目盛クリックで軸切替: 現在は${{activeAxis.label}}`;
        switcherEl.setAttribute('aria-label', switcherEl.title);
        switcherEl.onclick = () => {{
          cycleTrendAxisMode(plantId, series);
          renderTrendPlot(plantId, points, unit);
        }};
      }}
      renderTrendSeriesToggleButtons(plantId, traces, (traceIndex, enabled) => {{
        Plotly.restyle(chartEl, {{ visible: enabled }}, [traceIndex]);
      }});
      scheduleTrendSeriesTogglePosition(plantId, chartEl);
      scheduleTrendAxisLabelPosition(plantId, chartEl);
      if (plotPromise && typeof plotPromise.then === 'function') {{
        plotPromise.then(() => {{
          scheduleTrendSeriesTogglePosition(plantId, chartEl);
          scheduleTrendAxisLabelPosition(plantId, chartEl);
        }});
      }}
      chartEl.__axisFormat = axisFormatConfig;
      if (shouldRestoreLatestRange && Array.isArray(initialRange) && initialRange.length === 2) {{
        trendViewportByPlant[plantId] = {{
          range: normalizeRange(initialRange),
          followLatest: true,
        }};
        persistTrendViewports();
        chartEl.__restoringTrendRange = true;
        Plotly.relayout(chartEl, {{
          'xaxis.range': normalizeRange(initialRange),
        }}).finally(() => {{
          chartEl.__restoringTrendRange = false;
        }});
      }}
      if (typeof chartEl.removeListener === 'function' && chartEl.__trendRelayoutHandler) {{
        chartEl.removeListener('plotly_relayout', chartEl.__trendRelayoutHandler);
      }}
      const relayoutHandler = (eventData) => {{
        if (chartEl.__applyingAxisFormat || chartEl.__restoringTrendRange) return;
        const nextRange = extractRelayoutRange(eventData);
        if (nextRange) {{
          const followLatest = isRangeFollowingLatest(nextRange, latestTime);
          trendViewportByPlant[plantId] = {{
            range: followLatest ? alignRangeToLatest(nextRange, latestTime) : nextRange,
            followLatest: followLatest,
          }};
          persistTrendViewports();
          applyAxisFormat(chartEl, nextRange);
          return;
        }}
        if (Object.prototype.hasOwnProperty.call(eventData, 'xaxis.autorange')) {{
          delete trendViewportByPlant[plantId];
          persistTrendViewports();
          applyAxisFormat(chartEl, [x[0], x[x.length - 1]]);
        }}
      }};
      chartEl.__trendRelayoutHandler = relayoutHandler;
      chartEl.on('plotly_relayout', relayoutHandler);
    }}

    function fmtAxisTime(value) {{
      if (!value) return '';
      const dt = new Date(value);
      if (Number.isNaN(dt.getTime())) return String(value);
      return dt.toLocaleString('ja-JP', {{
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false
      }});
    }}

    function fmtTimestamp(value) {{
      if (!value) return '-';
      const dt = new Date(value);
      if (Number.isNaN(dt.getTime())) return value;
      return dt.toLocaleString('ja-JP', {{hour12: false}});
    }}

    function formatBytes(value) {{
      const num = Number(value);
      if (!Number.isFinite(num) || num <= 0) return '-';
      if (num >= 1024 * 1024) return `${{(num / (1024 * 1024)).toFixed(0)}} MB`;
      if (num >= 1024) return `${{(num / 1024).toFixed(0)}} KB`;
      return `${{num}} B`;
    }}

    function latestTrendPoint(points) {{
      if (!Array.isArray(points) || !points.length) return null;
      return points.reduce((latest, point) => {{
        if (!point || point.y === undefined || point.y === null || point.y === '') return latest;
        if (!latest) return point;
        const latestTime = new Date(latest.t || '').getTime();
        const pointTime = new Date(point.t || '').getTime();
        if (Number.isNaN(pointTime)) return latest;
        if (Number.isNaN(latestTime) || pointTime >= latestTime) return point;
        return latest;
      }}, null);
    }}

    function findPnfast2Telemetry(plants, overview) {{
      const candidates = [
        ...(Array.isArray(plants) ? plants : []),
        ...(overview ? [overview] : []),
      ];
      const target = candidates.find((plant) => {{
        const name = String(plant?.latest?.device_name || '').toUpperCase();
        return name === 'PNFAST2';
      }});
      const trend = target?.trend || {{}};
      return {{
        temperature: latestTrendPoint(trend.temperature),
        humidity: latestTrendPoint(trend.humidity),
      }};
    }}

    function fmtMeasurementValue(point) {{
      if (!point) return '-';
      const value = Number(point.y);
      if (!Number.isFinite(value)) return '-';
      return value.toFixed(1);
    }}

    function renderHeaderTelemetry(plants, overview) {{
      const headerTelemetry = document.getElementById('header-telemetry');
      if (!headerTelemetry) return;
      const telemetry = findPnfast2Telemetry(plants, overview);
      headerTelemetry.innerHTML = `
        <div class="telemetry-chip">
          <svg class="telemetry-icon" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M14 14.76V5a4 4 0 0 0-8 0v9.76a6 6 0 1 0 8 0Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
            <path d="M10 5v11" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
          </svg>
          <div class="telemetry-value">${{fmtMeasurementValue(telemetry.temperature)}}</div>
          <div class="telemetry-unit">°C</div>
        </div>
        <div class="telemetry-chip">
          <svg class="telemetry-icon" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M12 3.5S6.5 10 6.5 14.5a5.5 5.5 0 0 0 11 0C17.5 10 12 3.5 12 3.5Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
          </svg>
          <div class="telemetry-value">${{fmtMeasurementValue(telemetry.humidity)}}</div>
          <div class="telemetry-unit">%</div>
        </div>
      `;
    }}

    function applyUploadStatus(uploadInfo, statusNode) {{
      if (!statusNode) return;
      if (uploadState.busy) {{
        statusNode.className = 'upload-status';
        statusNode.textContent = uploadState.message || '画像を処理中です...';
        return;
      }}
      if (uploadState.message) {{
        statusNode.className = `upload-status ${{uploadState.level || ''}}`.trim();
        statusNode.textContent = uploadState.message;
        return;
      }}
      const lastResult = uploadInfo?.last_result;
      if (lastResult && lastResult.message) {{
        statusNode.className = `upload-status ${{lastResult.status === 'ok' ? 'ok' : 'error'}}`;
        const processedAt = fmtTimestamp(lastResult.processed_at || '');
        statusNode.textContent = `${{lastResult.message}}${{processedAt !== '-' ? ` (${{processedAt}})` : ''}}`;
        return;
      }}
      statusNode.className = 'upload-status';
      statusNode.textContent = '';
    }}

    async function uploadOverviewImage(file) {{
      if (!file) return null;
      const formData = new FormData();
      formData.append('image', file, file.name || 'upload.jpg');
      const response = await fetch('/api/upload-full-image', {{
        method: 'POST',
        body: formData,
      }});
      let payload = {{}};
      try {{
        payload = await response.json();
      }} catch (_error) {{
      }}
      if (!response.ok) {{
        throw new Error(payload.error || `upload failed: ${{response.status}}`);
      }}
      return payload;
    }}

    function buildImageUrl(url, version) {{
      if (!version) return url;
      return `${{url}}?v=${{encodeURIComponent(version)}}`;
    }}

    function restoreScrollPosition(savedX, savedY) {{
      window.requestAnimationFrame(() => {{
        window.requestAnimationFrame(() => {{
          window.scrollTo(savedX, savedY);
        }});
      }});
    }}

    function computeRenderSignature(data) {{
      return JSON.stringify(data);
    }}

    function render(data) {{
      const savedScrollX = window.scrollX;
      const savedScrollY = window.scrollY;
      snapshotTrendViewports();
      document.getElementById('title').textContent = data.title;

      const overview = data.overview || null;
      const plants = Array.isArray(data.plants) ? data.plants : [];
      const uploadInfo = data.upload || {{}};
      const grid = document.getElementById('grid');
      const historyPanel = document.getElementById('history-panel');
      renderHeaderTelemetry(plants, overview);
      grid.innerHTML = '';
      historyPanel.innerHTML = '';
      const validTargets = [
        ...(overview ? [OVERVIEW_TARGET_ID] : []),
        ...plants.map((plant) => plant.id),
      ];
      if (!validTargets.includes(activeHistoryTargetId)) {{
        activeHistoryTargetId = overview ? OVERVIEW_TARGET_ID : (plants[0]?.id || OVERVIEW_TARGET_ID);
      }}

      for (const plant of plants) {{
        const m = plant.latest || {{}};
        const ok = plant.latest_ok || {{}};
        const isError = !!m.show_error;
        const displayMoisture = m.status === 'OK' ? m.moisture_percent : ok.moisture_percent;
        const displayTimestamp = m.status === 'OK' ? m.timestamp : (ok.timestamp || m.timestamp);
        const history = Array.isArray(plant.capture_history) && plant.capture_history.length
          ? plant.capture_history
          : [{{
              label: 'today',
              timestamp: plant.capture_image_updated_at || '',
              url: plant.capture_image_url
            }}];
        const historyMaxIndex = Math.max(0, history.length - 1);
        const savedSelection = captureSelections[plant.id] || {{}};
        const savedIndex = Number(savedSelection.index);
        const savedFollowLatest = savedSelection.followLatest !== false;
        const selectedIndex = savedFollowLatest
          ? historyMaxIndex
          : Number.isFinite(savedIndex)
            ? Math.max(0, Math.min(historyMaxIndex, savedIndex))
            : historyMaxIndex;
        const selectedEntry = history[selectedIndex] || {{}};
        const cardImageEntry = history[historyMaxIndex] || selectedEntry || {{}};
        const cardImageUrl = buildImageUrl(
          cardImageEntry.url || plant.capture_image_url || plant.plant_image_url,
          cardImageEntry.timestamp || plant.capture_image_updated_at || plant.plant_image_updated_at || ''
        );
        const card = document.createElement('article');
        card.className = 'card' + (plant.id === activeHistoryTargetId ? ' active' : '');
        card.innerHTML = `
          <div class="card-inner">
            <img class="photo" src="${{cardImageUrl}}" alt="${{plant.name}}" loading="lazy">
            <div class="body">
              <div class="card-head">
                <h2 class="name${{isError ? ' name-error' : ''}}">${{plant.name}}</h2>
                <div class="updated">更新: ${{fmtTimestamp(displayTimestamp)}}</div>
              </div>
              <div class="summary-row">
                <div class="metric" aria-label="水分量">
                  ${{dropletIcon()}}
                  <div class="metric-body">
                    <div class="metric-value">${{fmtPercent(displayMoisture)}}</div>
                  </div>
                </div>
                <div class="metric" aria-label="デバイス名">
                  ${{sensorIcon()}}
                  <div class="metric-body">
                    <div class="metric-value">${{m.device_name || '-'}}</div>
                  </div>
                </div>
              </div>
              ${{isError && m.display_error_message ? `<div class="state-note">最新取得エラー: ${{m.display_error_message}}</div>` : ''}}
              <div class="chart-wrap">
                ${{buildTrendPlaceholder(plant.id, plant.trend || [])}}
              </div>
            </div>
          </div>`;
        function applyHistory(index, options = {{}}) {{
          const resolvedIndex = Math.max(0, Math.min(historyMaxIndex, Number(index)));
          const followLatest = options.followLatest ?? (resolvedIndex === historyMaxIndex);
          captureSelections[plant.id] = {{
            index: resolvedIndex,
            followLatest: followLatest
          }};
        }}
        applyHistory(selectedIndex, {{ followLatest: savedFollowLatest && selectedIndex === historyMaxIndex }});
        card.addEventListener('click', () => {{
          activeHistoryTargetId = plant.id;
          render(data);
        }});
        grid.appendChild(card);
        renderTrendPlot(plant.id, plant.trend || [], plant.trend_unit);
      }}

      const activeTarget = activeHistoryTargetId === OVERVIEW_TARGET_ID
        ? overview
        : (plants.find((plant) => plant.id === activeHistoryTargetId) || plants[0] || overview);
      if (!activeTarget) {{
        historyPanel.innerHTML = '<div class="history-empty">tracked plant image not available</div>';
        return;
      }}

      const activeHistory = Array.isArray(activeTarget.capture_history) && activeTarget.capture_history.length
        ? activeTarget.capture_history
        : [{{
            label: 'today',
            timestamp: activeTarget.capture_image_updated_at || '',
            url: activeTarget.capture_image_url
          }}];
      const historyMaxIndex = Math.max(0, activeHistory.length - 1);
      const savedSelection = captureSelections[activeTarget.id] || {{}};
      const savedIndex = Number(savedSelection.index);
      const savedFollowLatest = savedSelection.followLatest !== false;
      const selectedIndex = savedFollowLatest
        ? historyMaxIndex
        : Number.isFinite(savedIndex)
          ? Math.max(0, Math.min(historyMaxIndex, savedIndex))
          : historyMaxIndex;
      const selectedEntry = activeHistory[selectedIndex] || {{}};

      historyPanel.innerHTML = `
        <div class="capture-head">
          <div class="capture-title">撮影履歴: ${{activeHistoryTargetId === OVERVIEW_TARGET_ID ? '全体画像' : activeTarget.name}}</div>
          <div class="capture-meta-row">
            ${{activeHistoryTargetId === OVERVIEW_TARGET_ID ? '' : `<button class="capture-back" type="button" title="全体画像に戻る" aria-label="全体画像に戻る">${{pictureIcon()}}</button>`}}
            <div class="capture-meta">撮影: <span data-capture-time>${{fmtTimestamp(selectedEntry.timestamp || '')}}</span></div>
          </div>
        </div>
        <img class="capture-photo" src="${{buildImageUrl(selectedEntry.url || activeTarget.capture_image_url, selectedEntry.timestamp || activeTarget.capture_image_updated_at || '')}}" alt="${{activeTarget.name}} 撮影履歴画像" loading="lazy">
        <div class="capture-slider-row">
          <span class="capture-slider-label">${{activeHistory[0]?.label || '-'}}</span>
          <input class="capture-slider" type="range" min="0" max="${{historyMaxIndex}}" value="${{selectedIndex}}" step="1" ${{activeHistory.length <= 1 ? 'disabled' : ''}}>
          <span class="capture-slider-label">${{activeHistory[historyMaxIndex]?.label || '-'}}</span>
        </div>
        <div class="capture-current" data-capture-label>${{selectedEntry.label || ''}}</div>`;

      const capturePhoto = historyPanel.querySelector('.capture-photo');
      const captureTime = historyPanel.querySelector('[data-capture-time]');
      const captureLabel = historyPanel.querySelector('[data-capture-label]');
      const captureSlider = historyPanel.querySelector('.capture-slider');
      const captureBack = historyPanel.querySelector('.capture-back');
      const uploadInput = document.getElementById('overview-upload-input');
      const uploadStatus = document.querySelector('[data-upload-status]');
      function applyActiveHistory(index, options = {{}}) {{
        const resolvedIndex = Math.max(0, Math.min(historyMaxIndex, Number(index)));
        const followLatest = options.followLatest ?? (resolvedIndex === historyMaxIndex);
        captureSelections[activeTarget.id] = {{
          index: resolvedIndex,
          followLatest: followLatest
        }};
        const entry = activeHistory[resolvedIndex] || selectedEntry;
        capturePhoto.src = buildImageUrl(
          entry.url || activeTarget.capture_image_url,
          entry.timestamp || activeTarget.capture_image_updated_at || ''
        );
        captureTime.textContent = fmtTimestamp(entry.timestamp || '');
        captureLabel.textContent = entry.label || '';
        if (captureSlider) {{
          captureSlider.value = String(resolvedIndex);
        }}
      }}
      applyActiveHistory(selectedIndex, {{ followLatest: savedFollowLatest && selectedIndex === historyMaxIndex }});
      if (captureSlider) {{
        captureSlider.addEventListener('input', () => {{
          const sliderIndex = Number(captureSlider.value);
          applyActiveHistory(sliderIndex, {{ followLatest: sliderIndex === historyMaxIndex }});
        }});
      }}
      if (captureBack) {{
        captureBack.addEventListener('click', (event) => {{
          event.stopPropagation();
          activeHistoryTargetId = OVERVIEW_TARGET_ID;
          render(data);
        }});
      }}
      applyUploadStatus(uploadInfo, uploadStatus);
      if (uploadInput) {{
        uploadInput.addEventListener('change', async () => {{
          const file = uploadInput.files && uploadInput.files[0];
          if (!file || uploadState.busy) return;
          uploadState.busy = true;
          uploadState.level = '';
          uploadState.message = '画像をアップロードして処理しています...';
          applyUploadStatus(uploadInfo, uploadStatus);
          try {{
            const result = await uploadOverviewImage(file);
            uploadState.busy = false;
            uploadState.level = 'ok';
            uploadState.message = result.message || '画像を登録しました。';
            const refreshed = await fetchData();
            render(refreshed);
            lastRenderSignature = computeRenderSignature(refreshed);
          }} catch (error) {{
            uploadState.busy = false;
            uploadState.level = 'error';
            uploadState.message = error.message || '画像の登録に失敗しました。';
            applyUploadStatus(uploadInfo, uploadStatus);
          }} finally {{
            uploadInput.value = '';
          }}
        }});
      }}

      restoreScrollPosition(savedScrollX, savedScrollY);
    }}

    async function tick() {{
      try {{
        const data = await fetchData();
        const nextSignature = computeRenderSignature(data);
        if (nextSignature !== lastRenderSignature) {{
          render(data);
          lastRenderSignature = nextSignature;
        }}
        setTimeout(tick, Math.max(1000, (data.refresh_seconds || 15) * 1000));
      }} catch (e) {{
        console.error('failed to load dashboard data:', e);
        setTimeout(tick, 10000);
      }}
    }}
    window.addEventListener('pagehide', persistCurrentTrendViewports);
    window.addEventListener('beforeunload', persistCurrentTrendViewports);
    document.addEventListener('visibilitychange', () => {{
      if (document.visibilityState === 'hidden') {{
        persistCurrentTrendViewports();
      }}
    }});
    loadTrendViewportsFromStorage();
    loadTrendSeriesVisibilityFromStorage();
    loadTrendAxisModesFromStorage();
    tick();
  </script>
</body>
</html>
"""


def make_handler(cfg: DashboardConfig) -> type[BaseHTTPRequestHandler]:
    assets_root = Path("raspberrypi/assets").resolve()

    def current_plants_by_id() -> dict[str, PlantConfig]:
        return {plant.id: plant for plant in all_dashboard_plants(cfg)}

    class DashboardHandler(BaseHTTPRequestHandler):
        def _send_text(self, body: str, status: int = 200, content_type: str = "text/html; charset=utf-8") -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, obj: Any, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _upload_error(self, status: int, message: str) -> None:
            payload = {
                "status": "error",
                "error": message,
                "processed_at": datetime.now(JST).isoformat(),
            }
            write_upload_status(cfg, payload)
            self._send_json(payload, status=status)

        def _discard_request_body(self) -> None:
            content_length = int(self.headers.get("Content-Length", "0") or "0")
            if content_length > 0:
                self.rfile.read(content_length)

        def _parse_upload_form(self) -> tuple[str, bytes]:
            content_type = self.headers.get("Content-Type", "")
            content_length = int(self.headers.get("Content-Length", "0") or "0")
            if "multipart/form-data" not in content_type:
                raise ValueError("Expected multipart/form-data upload.")
            if content_length <= 0:
                raise ValueError("Upload body is empty.")
            if content_length > cfg.upload_max_bytes:
                raise ValueError(
                    f"Upload is too large. Limit: {cfg.upload_max_bytes // (1024 * 1024)} MB."
                )

            body = self.rfile.read(content_length)
            if len(body) != content_length:
                raise ValueError("Uploaded body was truncated.")

            message = BytesParser(policy=policy.default).parsebytes(
                (
                    f"Content-Type: {content_type}\r\n"
                    "MIME-Version: 1.0\r\n"
                    "\r\n"
                ).encode("utf-8")
                + body
            )
            if not message.is_multipart():
                raise ValueError("Upload body could not be parsed.")

            for part in message.iter_parts():
                if part.get_content_disposition() != "form-data":
                    continue
                if part.get_param("name", header="content-disposition") != "image":
                    continue

                filename = Path(part.get_filename() or "upload.jpg").name or "upload.jpg"
                data = part.get_payload(decode=True) or b""
                if not data:
                    raise ValueError("Uploaded file is empty.")
                return filename, data

            raise ValueError("Form field 'image' is required.")

        def _handle_full_image_upload(self) -> None:
            if not cfg.upload_enabled:
                self._upload_error(HTTPStatus.NOT_FOUND, "Image upload is disabled.")
                return

            upload_options = build_upload_options(cfg)
            incoming_dir = upload_options.plants_root / ".incoming"
            incoming_dir.mkdir(parents=True, exist_ok=True)
            try:
                filename, data = self._parse_upload_form()
            except ValueError as exc:
                self._upload_error(HTTPStatus.BAD_REQUEST, str(exc))
                return

            temp_path = incoming_dir / f"{datetime.now(JST).strftime('%Y%m%d_%H%M%S_%f')}_{Path(filename).name}"
            temp_path.write_bytes(data)
            try:
                result = process_uploaded_image(
                    temp_path,
                    original_filename=filename,
                    options=upload_options,
                )
            except RuntimeError as exc:
                self._upload_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            except Exception as exc:
                self._upload_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc) or exc.__class__.__name__)
                return
            finally:
                temp_path.unlink(missing_ok=True)

            self._send_json(result, status=HTTPStatus.CREATED)

        def _handle_daily_capture_trigger(self) -> None:
            self._discard_request_body()
            if not cfg.daily_capture_trigger_enabled:
                self.send_error(HTTPStatus.NOT_FOUND, "daily capture trigger is disabled")
                return

            remote_addr = normalize_remote_addr(self.client_address[0] if self.client_address else "")
            if not daily_capture_trigger_allowed(cfg, remote_addr):
                self.send_error(HTTPStatus.FORBIDDEN, "trigger source is not allowed")
                return

            try:
                trigger_result = trigger_daily_capture_task(cfg)
            except RuntimeError as exc:
                self._send_json(
                    {
                        "status": "error",
                        "error": str(exc),
                        "processed_at": datetime.now(JST).isoformat(),
                        "source_address": remote_addr,
                    },
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return

            trigger_result["status"] = "already_running" if trigger_result.get("already_running") else "accepted"
            trigger_result["processed_at"] = datetime.now(JST).isoformat()
            trigger_result["source_address"] = remote_addr
            self._send_json(trigger_result, status=HTTPStatus.ACCEPTED)

        def _send_file(self, path: Path) -> None:
            if not path.exists() or not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "image not found")
                return

            mime, _ = mimetypes.guess_type(path.name)
            if mime is None and path.suffix.lower() == ".heic":
                mime = "image/heic"
            if mime is None:
                mime = "application/octet-stream"

            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=60")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = unquote(self.path.split("?", 1)[0])

            if path == "/":
                self._send_text(render_html(cfg.title))
                return

            if path == "/api/latest":
                self._send_json(build_plant_payload(cfg))
                return

            if path.startswith("/images/"):
                plants_by_id = current_plants_by_id()
                target_path = path.removeprefix("/images/")
                target_id, _, variant_path = target_path.partition("/")
                variant, _, remainder = variant_path.partition("/")
                plant = plants_by_id.get(target_id)
                if plant is not None:
                    if variant == "capture":
                        image_path, _ = resolve_preferred_image_path(
                            plant.capture_image_path,
                            plant.capture_fallback_image_path,
                        )
                    elif variant == "history" and remainder:
                        image_path = resolve_capture_history_file(plant, remainder)
                        if image_path is None:
                            self.send_error(HTTPStatus.NOT_FOUND, "history image not found")
                            return
                    else:
                        image_path, _ = resolve_preferred_image_path(
                            plant.plant_image_path,
                            plant.capture_fallback_image_path,
                        )
                    self._send_file(image_path)
                    return
                self.send_error(HTTPStatus.NOT_FOUND, "plant image not found")
                return

            if path.startswith("/assets/"):
                relative_path = path.removeprefix("/assets/").strip("/")
                asset_path = (assets_root / relative_path).resolve()
                try:
                    asset_path.relative_to(assets_root)
                except ValueError:
                    self.send_error(HTTPStatus.NOT_FOUND, "asset not found")
                    return
                self._send_file(asset_path)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "not found")

        def do_POST(self) -> None:  # noqa: N802
            path = unquote(self.path.split("?", 1)[0])
            if path == "/api/upload-full-image":
                self._handle_full_image_upload()
                return
            if path == "/api/trigger-daily-tagged-capture":
                self._handle_daily_capture_trigger()
                return
            self.send_error(HTTPStatus.NOT_FOUND, "not found")

        def log_message(self, fmt: str, *args: object) -> None:
            return

    return DashboardHandler


def main() -> int:
    args = parse_args()
    cfg = load_config(args.config)
    handler = make_handler(cfg)
    server = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    print(f"Dashboard listening on http://{cfg.host}:{cfg.port}")
    print(f"CSV primary: {cfg.csv_path}")
    if cfg.csv_fallback_paths:
        print(f"CSV fallbacks: {[str(p) for p in cfg.csv_fallback_paths]}")
    if cfg.upload_enabled:
        print(f"Upload root: {resolve_upload_root(cfg)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped by user.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
