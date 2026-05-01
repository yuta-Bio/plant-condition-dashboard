#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from bleak import BleakScanner

DEFAULT_DEVICE_NAMES = ("PNFAST1",)
MANUFACTURER_COMPANY_ID = 0xFFFF
ADV_PAYLOAD_VERSION = 1
ADV_FLAG_TEMPERATURE_VALID = 0x01
ADV_FLAG_HUMIDITY_VALID = 0x02
ADV_PAYLOAD_BYTES = 8
TEMPERATURE_MISSING_X100 = -32768
HUMIDITY_MISSING_X100 = 0xFFFF
CSV_COLUMNS = [
    "timestamp",
    "device_name",
    "mac_address",
    "moisture_raw",
    "temperature_c_x100",
    "humidity_rh_x100",
    "rssi",
    "status",
    "error_message",
]

SCAN_TIMEOUT_SECONDS = 15.0
TOTAL_TIMEOUT_SECONDS = 25.0
MAX_ATTEMPTS = 2  # initial + one immediate retry
JST = ZoneInfo("Asia/Tokyo")
ERROR_LOG_GRACE_PERIOD = timedelta(hours=2)
SERVICE_RECOVERY_ERROR_PATTERNS = (
    "org.bluez.error.inprogress",
    "no bluetooth adapter found",
    "no bluetooth adapters found",
    "org.freedesktop.dbus.error.accessdenied",
)
SERVICE_RECOVERY_CONSECUTIVE_THRESHOLD = 5


@dataclass
class ReadResult:
    timestamp: str
    device_name: str
    mac_address: str
    moisture_raw: Optional[int]
    temperature_c_x100: Optional[int]
    humidity_rh_x100: Optional[int]
    rssi: Optional[int]
    status: str
    error_message: str


@dataclass
class LoggingState:
    last_ok_at: Optional[datetime]
    error_recorded_since_last_ok: bool
    last_success_address: str
    monitoring_started_at: datetime


def normalize_device_names(values: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        for piece in str(raw).split(","):
            name = piece.strip()
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            ordered.append(name)
    return tuple(ordered) if ordered else DEFAULT_DEVICE_NAMES


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BLE advertisement receiver for plant node")
    parser.add_argument(
        "--device-name",
        dest="device_names",
        action="append",
        default=None,
        help="BLE Local Name or MAC address to scan for. Repeat or separate with commas for multiple targets.",
    )
    parser.add_argument("--csv", type=Path, default=Path("data/moisture_log.csv"), help="CSV output path")
    parser.add_argument("--log-file", type=Path, default=None, help="Optional log file path")
    parser.add_argument("--min-rssi", type=int, default=None, help="Optional RSSI filter (e.g. -90)")
    parser.add_argument(
        "--continuous",
        action="store_true",
        help="Run continuously and execute one scan/read cycle every --loop-seconds",
    )
    parser.add_argument(
        "--loop-seconds",
        type=float,
        default=60.0,
        help="Cycle interval in seconds when --continuous is enabled",
    )
    args = parser.parse_args()
    args.device_names = normalize_device_names(args.device_names)
    return args


def setup_logging(log_file: Optional[Path]) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )


def ensure_csv_schema(csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if not csv_path.exists():
        with csv_path.open("w", newline="", encoding="utf-8") as fp:
            writer = csv.writer(fp)
            writer.writerow(CSV_COLUMNS)
        return

    with csv_path.open("r", newline="", encoding="utf-8") as fp:
        reader = csv.DictReader(fp)
        existing_fieldnames = list(reader.fieldnames or [])
        if existing_fieldnames == CSV_COLUMNS:
            return
        existing_rows = list(reader)

    upgraded_fieldnames = list(CSV_COLUMNS)
    for fieldname in existing_fieldnames:
        if fieldname and fieldname not in upgraded_fieldnames:
            upgraded_fieldnames.append(fieldname)

    with csv_path.open("w", newline="", encoding="utf-8") as fp:
        writer = csv.DictWriter(fp, fieldnames=upgraded_fieldnames)
        writer.writeheader()
        for row in existing_rows:
            writer.writerow({fieldname: row.get(fieldname, "") for fieldname in upgraded_fieldnames})


def append_result(csv_path: Path, result: ReadResult) -> None:
    with csv_path.open("a", newline="", encoding="utf-8") as fp:
        writer = csv.writer(fp)
        writer.writerow(
            [
                result.timestamp,
                result.device_name,
                result.mac_address,
                "" if result.moisture_raw is None else result.moisture_raw,
                "" if result.temperature_c_x100 is None else result.temperature_c_x100,
                "" if result.humidity_rh_x100 is None else result.humidity_rh_x100,
                "" if result.rssi is None else result.rssi,
                result.status,
                result.error_message,
            ]
        )


def now_iso() -> str:
    return datetime.now(JST).isoformat()


def parse_logged_timestamp(value: str) -> Optional[datetime]:
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=JST)
        return parsed
    except ValueError:
        return None


def create_logging_state() -> LoggingState:
    return LoggingState(
        last_ok_at=None,
        error_recorded_since_last_ok=False,
        last_success_address="",
        monitoring_started_at=datetime.now(JST),
    )


def load_logging_states(csv_path: Path, device_names: tuple[str, ...]) -> dict[str, LoggingState]:
    states = {device_name: create_logging_state() for device_name in device_names}
    if not csv_path.exists():
        return states

    try:
        with csv_path.open("r", newline="", encoding="utf-8") as fp:
            reader = csv.DictReader(fp)
            for row in reader:
                row_device_name = row.get("device_name", "").strip()
                if row_device_name not in states:
                    continue
                state = states[row_device_name]
                status = (row.get("status") or "").strip().upper()
                if status == "OK":
                    state.last_ok_at = parse_logged_timestamp(row.get("timestamp", ""))
                    state.error_recorded_since_last_ok = False
                    address = row.get("mac_address", "").strip()
                    if address:
                        state.last_success_address = address
                elif status == "ERROR":
                    state.error_recorded_since_last_ok = True
        return states
    except Exception as exc:
        logging.warning("failed to load logging state: %s", exc)
        return states


def should_append_result(result: ReadResult, state: LoggingState) -> bool:
    timestamp = parse_logged_timestamp(result.timestamp) or datetime.now(JST)

    if result.status == "OK":
        state.last_ok_at = timestamp
        state.error_recorded_since_last_ok = False
        if result.mac_address:
            state.last_success_address = result.mac_address
        return True

    if state.error_recorded_since_last_ok:
        return False

    baseline = state.last_ok_at or state.monitoring_started_at
    if timestamp - baseline < ERROR_LOG_GRACE_PERIOD:
        return False

    state.error_recorded_since_last_ok = True
    return True


def is_service_recovery_error_message(message: str) -> bool:
    text = message.strip().lower()
    if not text:
        return False
    return any(pattern in text for pattern in SERVICE_RECOVERY_ERROR_PATTERNS)


def match_target_name_or_address(device: object, adv_data: object, target: str) -> bool:
    target_text = target.strip().lower()
    if not target_text:
        return False

    local_name = (getattr(adv_data, "local_name", None) or getattr(device, "name", None) or "").strip().lower()
    address = (getattr(device, "address", "") or "").strip().lower()

    if target_text == local_name:
        return True
    if target_text == address:
        return True
    if local_name and (local_name.startswith(target_text) or target_text.startswith(local_name)):
        return True
    return False


def parse_advertised_sensor_values(adv_data: object) -> tuple[int, Optional[int], Optional[int]] | None:
    manufacturer_data = getattr(adv_data, "manufacturer_data", None) or {}
    payload = manufacturer_data.get(MANUFACTURER_COMPANY_ID)
    if payload is None:
        return None

    raw = bytes(payload)
    if len(raw) < ADV_PAYLOAD_BYTES:
        return None
    if raw[0] != ADV_PAYLOAD_VERSION:
        return None

    flags = raw[1]
    moisture_raw = int.from_bytes(raw[2:4], byteorder="little", signed=False)
    temperature_c_x100 = int.from_bytes(raw[4:6], byteorder="little", signed=True)
    humidity_rh_x100 = int.from_bytes(raw[6:8], byteorder="little", signed=False)

    if not (flags & ADV_FLAG_TEMPERATURE_VALID) or temperature_c_x100 == TEMPERATURE_MISSING_X100:
        temperature_c_x100 = None
    if not (flags & ADV_FLAG_HUMIDITY_VALID) or humidity_rh_x100 == HUMIDITY_MISSING_X100:
        humidity_rh_x100 = None

    return moisture_raw, temperature_c_x100, humidity_rh_x100


def score_discovered_match(
    device: object,
    adv_data: object,
    target_name: str,
    min_rssi: Optional[int],
    fallback_address: str = "",
) -> tuple[int, Optional[int], tuple[int, Optional[int], Optional[int]]] | None:
    rssi = adv_data.rssi if adv_data is not None else getattr(device, "rssi", None)
    matched_target = match_target_name_or_address(device, adv_data, target_name)
    matched_fallback = bool(fallback_address.strip()) and match_target_name_or_address(
        device,
        adv_data,
        fallback_address,
    )
    payload_values = parse_advertised_sensor_values(adv_data)
    if payload_values is None:
        return None
    if not matched_target and not matched_fallback:
        return None
    if min_rssi is not None and rssi is not None and rssi < min_rssi:
        return None

    score = -9_999 if rssi is None else int(rssi)
    score += 10_000
    return score, rssi, payload_values


def select_best_target_from_discovered(
    discovered: dict[object, tuple[object, object]],
    device_name: str,
    min_rssi: Optional[int],
    fallback_address: str = "",
) -> tuple[object, Optional[int], tuple[int, Optional[int], Optional[int]]] | None:
    best: tuple[object, Optional[int], tuple[int, Optional[int], Optional[int]]] | None = None
    best_score = -10_000

    for _, (device, adv_data) in discovered.items():
        scored = score_discovered_match(
            device,
            adv_data,
            device_name,
            min_rssi,
            fallback_address=fallback_address,
        )
        if scored is None:
            continue
        score, rssi, payload_values = scored
        if best is None or score > best_score:
            best = (device, rssi, payload_values)
            best_score = score

    return best


async def scan_targets(
    device_names: tuple[str, ...],
    timeout: float,
    min_rssi: Optional[int],
    fallback_addresses: dict[str, str] | None = None,
) -> dict[str, tuple[object, Optional[int], tuple[int, Optional[int], Optional[int]]]]:
    deadline = time.monotonic() + timeout
    scan_poll_seconds = 0.5
    scanner = BleakScanner()
    scanner_started = False
    best_by_target: dict[str, tuple[object, Optional[int], tuple[int, Optional[int], Optional[int]]]] = {}

    try:
        await scanner.start()
        scanner_started = True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            discovered = scanner.discovered_devices_and_advertisement_data
            for device_name in device_names:
                best = select_best_target_from_discovered(
                    discovered,
                    device_name,
                    min_rssi,
                    fallback_address=(fallback_addresses or {}).get(device_name, ""),
                )
                if best is not None:
                    best_by_target[device_name] = best
            if len(best_by_target) == len(device_names):
                return best_by_target

            await asyncio.sleep(min(scan_poll_seconds, max(0.1, remaining)))
    finally:
        if scanner_started:
            try:
                await scanner.stop()
            except Exception as exc:
                logging.warning("failed to stop scanner cleanly: %s", exc)

    return best_by_target


async def run_once(
    args: argparse.Namespace,
    last_known_addresses: dict[str, str],
) -> tuple[list[ReadResult], dict[str, str]]:
    start_monotonic = time.monotonic()
    remaining_targets = list(args.device_names)
    success_by_target: dict[str, tuple[str, Optional[int], tuple[int, Optional[int], Optional[int]]]] = {}
    error_by_target = {device_name: "unknown error" for device_name in args.device_names}

    for attempt in range(1, MAX_ATTEMPTS + 1):
        elapsed = time.monotonic() - start_monotonic
        remaining = TOTAL_TIMEOUT_SECONDS - elapsed
        if remaining <= 2.0:
            for device_name in remaining_targets:
                error_by_target[device_name] = f"time budget exceeded ({TOTAL_TIMEOUT_SECONDS:.0f}s)"
            break

        scan_timeout = min(SCAN_TIMEOUT_SECONDS, max(3.0, remaining - 2.0))
        logging.info(
            "attempt=%d/%d scan_timeout=%.1fs targets=%s",
            attempt,
            MAX_ATTEMPTS,
            scan_timeout,
            ", ".join(remaining_targets),
        )

        try:
            matched_targets = await scan_targets(
                tuple(remaining_targets),
                scan_timeout,
                args.min_rssi,
                fallback_addresses=last_known_addresses,
            )
            for device_name, (device, rssi, sensor_values) in matched_targets.items():
                last_address = getattr(device, "address", "")
                success_by_target[device_name] = (last_address, rssi, sensor_values)
                last_known_addresses[device_name] = last_address or last_known_addresses.get(device_name, "")
                moisture_raw, temperature_c_x100, humidity_rh_x100 = sensor_values
                logging.info("found target name=%s address=%s rssi=%s", device_name, last_address, rssi)
                logging.info(
                    "advertisement decode success target=%s moisture_raw=%d temperature_c_x100=%s humidity_rh_x100=%s",
                    device_name,
                    moisture_raw,
                    "" if temperature_c_x100 is None else temperature_c_x100,
                    "" if humidity_rh_x100 is None else humidity_rh_x100,
                )

            remaining_targets = [
                device_name for device_name in remaining_targets if device_name not in success_by_target
            ]
            if not remaining_targets:
                break
            for device_name in remaining_targets:
                error_by_target[device_name] = (
                    f"advertisement with payload not found within scan timeout: {device_name}"
                )
        except asyncio.CancelledError as exc:
            last_error = exc.__class__.__name__
            for device_name in remaining_targets:
                error_by_target[device_name] = last_error
            logging.warning("attempt=%d failed: %s", attempt, last_error)
        except Exception as exc:
            last_error = str(exc).strip() or exc.__class__.__name__
            for device_name in remaining_targets:
                error_by_target[device_name] = last_error
            logging.warning("attempt=%d failed: %s", attempt, last_error)

    timestamp = now_iso()
    results: list[ReadResult] = []
    for device_name in args.device_names:
        if device_name in success_by_target:
            mac_address, rssi, sensor_values = success_by_target[device_name]
            moisture_raw, temperature_c_x100, humidity_rh_x100 = sensor_values
            results.append(
                ReadResult(
                    timestamp=timestamp,
                    device_name=device_name,
                    mac_address=mac_address,
                    moisture_raw=moisture_raw,
                    temperature_c_x100=temperature_c_x100,
                    humidity_rh_x100=humidity_rh_x100,
                    rssi=rssi,
                    status="OK",
                    error_message="",
                )
            )
            continue

        results.append(
            ReadResult(
                timestamp=timestamp,
                device_name=device_name,
                mac_address=last_known_addresses.get(device_name, ""),
                moisture_raw=None,
                temperature_c_x100=None,
                humidity_rh_x100=None,
                rssi=None,
                status="ERROR",
                error_message=error_by_target.get(device_name, "unknown error"),
            )
        )

    return results, last_known_addresses


async def run_continuous(args: argparse.Namespace, states: dict[str, LoggingState]) -> int:
    logging.info(
        "receiver start (continuous) targets=%s loop_seconds=%.1f",
        ", ".join(args.device_names),
        args.loop_seconds,
    )
    consecutive_service_recovery_errors = 0
    last_known_addresses = {
        device_name: state.last_success_address for device_name, state in states.items()
    }
    while True:
        cycle_started = time.monotonic()
        results, last_known_addresses = await run_once(args, last_known_addresses)
        ok_results = [result for result in results if result.status == "OK"]
        error_results = [result for result in results if result.status != "OK"]
        for result in results:
            state = states[result.device_name]
            if should_append_result(result, state):
                append_result(args.csv, result)
            else:
                logging.info(
                    "skip csv append target=%s status=%s message=%s",
                    result.device_name,
                    result.status,
                    result.error_message,
                )
        for result in ok_results:
            logging.info(
                "cycle end target=%s status=OK moisture_raw=%s temperature_c_x100=%s humidity_rh_x100=%s",
                result.device_name,
                result.moisture_raw,
                result.temperature_c_x100,
                result.humidity_rh_x100,
            )
        for result in error_results:
            logging.error(
                "cycle end target=%s status=ERROR message=%s",
                result.device_name,
                result.error_message,
            )

        if ok_results:
            consecutive_service_recovery_errors = 0
        else:
            if error_results and all(
                is_service_recovery_error_message(result.error_message) for result in error_results
            ):
                consecutive_service_recovery_errors += 1
                logging.warning(
                    "service recovery candidate streak=%d/%d message=%s",
                    consecutive_service_recovery_errors,
                    SERVICE_RECOVERY_CONSECUTIVE_THRESHOLD,
                    error_results[0].error_message,
                )
                if consecutive_service_recovery_errors >= SERVICE_RECOVERY_CONSECUTIVE_THRESHOLD:
                    logging.error(
                        "exiting receiver so systemd can reinitialize bluetooth after repeated infrastructure error"
                    )
                    return 1
            else:
                consecutive_service_recovery_errors = 0

        elapsed = time.monotonic() - cycle_started
        sleep_seconds = max(0.0, args.loop_seconds - elapsed)
        if sleep_seconds > 0:
            await asyncio.sleep(sleep_seconds)


def main() -> int:
    args = parse_args()
    setup_logging(args.log_file)
    ensure_csv_schema(args.csv)
    logging_states = load_logging_states(args.csv, args.device_names)
    for device_name, state in logging_states.items():
        if state.last_success_address:
            logging.info(
                "loaded last known address target=%s fallback=%s",
                device_name,
                state.last_success_address,
            )

    if args.loop_seconds <= 0:
        raise SystemExit("--loop-seconds must be > 0")

    if not args.continuous:
        logging.info("receiver start (one-shot) targets=%s", ", ".join(args.device_names))
        last_known_addresses = {
            device_name: state.last_success_address for device_name, state in logging_states.items()
        }
        results, _ = asyncio.run(run_once(args, last_known_addresses))
        all_ok = True
        for result in results:
            state = logging_states[result.device_name]
            if should_append_result(result, state):
                append_result(args.csv, result)
            else:
                logging.info(
                    "skip csv append target=%s status=%s message=%s",
                    result.device_name,
                    result.status,
                    result.error_message,
                )
            if result.status != "OK":
                all_ok = False

        if all_ok:
            logging.info("receiver end status=OK")
            return 0

        for result in results:
            if result.status != "OK":
                logging.error(
                    "receiver end target=%s status=ERROR message=%s",
                    result.device_name,
                    result.error_message,
                )
        return 1

    return asyncio.run(run_continuous(args, logging_states))


if __name__ == "__main__":
    raise SystemExit(main())
