from __future__ import annotations

import argparse
import asyncio
import csv
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from bleak import BleakScanner

from .client import load_config, read_moisture_once
from .parser import parse_moisture_raw
from .scanner import match_target


JST = ZoneInfo("Asia/Tokyo")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BLE moisture receiver")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("configs/receiver.toml"),
        help="Path to TOML config file",
    )
    return parser.parse_args()


def ensure_csv_header(csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if csv_path.exists():
        return

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "timestamp",
                "device_name",
                "mac_address",
                "moisture_raw",
                "rssi",
                "status",
                "error_message",
            ]
        )


def append_csv_row(
    csv_path: Path,
    *,
    device_name: str,
    mac_address: str,
    moisture_raw: int | None,
    rssi: int | None,
    status: str,
    error_message: str = "",
) -> None:
    timestamp = datetime.now(JST).isoformat()
    with csv_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                timestamp,
                device_name,
                mac_address,
                "" if moisture_raw is None else moisture_raw,
                "" if rssi is None else rssi,
                status,
                error_message,
            ]
        )


def select_best_target_from_discovered(
    cfg: Any, discovered: dict[Any, tuple[Any, Any]]
) -> tuple[object, object, int | None] | None:
    best: tuple[object, object, int | None] | None = None
    best_score = -10_000

    for _key, value in discovered.items():
        if not isinstance(value, tuple) or len(value) != 2:
            continue

        device, adv_data = value
        matched, rssi = match_target(
            device,
            adv_data,
            cfg.target_name_or_address,
            cfg.service_uuid,
            cfg.min_rssi,
        )
        if not matched:
            continue

        score = -9_999 if rssi is None else int(rssi)
        if best is None or score > best_score:
            best = (device, adv_data, rssi)
            best_score = score

    return best


def resolve_csv_device_name(cfg: Any, device: object, adv_data: object, fallback_address: str) -> str:
    target = cfg.target_name_or_address.strip()
    if target:
        return target

    local_name = (getattr(adv_data, "local_name", None) or "").strip()
    if local_name:
        return local_name

    device_name = (getattr(device, "name", None) or "").strip()
    if device_name:
        return device_name

    if fallback_address.strip():
        return fallback_address.strip()

    return "UNKNOWN"


async def run(config_path: Path) -> None:
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    cfg = load_config(config_path)
    ensure_csv_header(cfg.csv_path)

    print(
        f"Start receiver event loop: target={cfg.target_name_or_address} "
        f"service={cfg.service_uuid} char={cfg.moisture_char_uuid} "
        f"event_gap={cfg.event_gap_seconds:.1f}s "
        f"scan_poll={max(0.5, cfg.scan_poll_seconds):.1f}s"
    )
    last_event_ts = 0.0
    last_success_ts = 0.0
    last_success_address = ""
    success_cooldown_seconds = 12.0
    scan_poll_seconds = max(0.5, cfg.scan_poll_seconds)

    print("Scanner started. Waiting for target advertisements ...")
    while True:
        discovered = await BleakScanner.discover(timeout=scan_poll_seconds, return_adv=True)
        candidate = select_best_target_from_discovered(cfg, discovered)
        now = time.monotonic()

        if candidate is None:
            continue

        if (now - last_event_ts) < cfg.event_gap_seconds:
            continue

        device, adv_data, rssi = candidate
        candidate_address = (getattr(device, "address", "") or "").strip()
        if (
            candidate_address
            and candidate_address == last_success_address
            and (now - last_success_ts) < success_cooldown_seconds
        ):
            continue

        last_event_ts = now
        print(
            f"{datetime.now().isoformat(timespec='seconds')} "
            f"matched advertisement: name={getattr(device, 'name', None)} "
            f"address={candidate_address} rssi={rssi}"
        )

        started = time.monotonic()
        last_address = candidate_address
        last_rssi: int | None = rssi
        csv_device_name = resolve_csv_device_name(cfg, device, adv_data, last_address)
        last_error = "unknown error"
        success = False

        for attempt in range(1, cfg.max_attempts + 1):
            elapsed = time.monotonic() - started
            remaining = cfg.total_timeout_seconds - elapsed
            if remaining <= 1.0:
                last_error = f"time budget exceeded ({cfg.total_timeout_seconds:.0f}s)"
                break

            read_timeout = min(cfg.read_timeout_seconds, max(1.0, remaining))
            print(f"Attempt {attempt}/{cfg.max_attempts} (read_timeout={read_timeout:.1f}s)")
            print(f"Found target: name={getattr(device, 'name', None)} address={last_address} rssi={last_rssi}")
            print(f"Reading characteristic: {cfg.moisture_char_uuid}")

            try:
                payload = await read_moisture_once(device, cfg.moisture_char_uuid, read_timeout)
                moisture_raw = parse_moisture_raw(payload)
                append_csv_row(
                    cfg.csv_path,
                    device_name=csv_device_name,
                    mac_address=last_address,
                    moisture_raw=moisture_raw,
                    rssi=last_rssi,
                    status="OK",
                )
                print(f"{datetime.now().isoformat(timespec='seconds')} moisture_raw={moisture_raw}")
                last_success_ts = time.monotonic()
                last_success_address = last_address
                success = True
                break
            except asyncio.CancelledError as exc:
                # On some Windows BLE paths, service discovery can be cancelled internally.
                # Treat it as a read attempt failure and continue retry flow.
                last_error = exc.__class__.__name__
                print(f"Attempt {attempt} failed: {last_error}")
            except Exception as exc:
                last_error = str(exc).strip()
                if not last_error:
                    last_error = exc.__class__.__name__
                print(f"Attempt {attempt} failed: {last_error}")

        if not success and last_error != "unknown error":
            append_csv_row(
                cfg.csv_path,
                device_name=csv_device_name,
                mac_address=last_address,
                moisture_raw=None,
                rssi=last_rssi,
                status="ERROR",
                error_message=last_error,
            )


def main() -> None:
    args = parse_args()
    try:
        asyncio.run(run(args.config))
    except KeyboardInterrupt:
        print("Stopped by user.")


if __name__ == "__main__":
    main()
