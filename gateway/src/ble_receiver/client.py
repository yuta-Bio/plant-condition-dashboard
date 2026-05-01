from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from bleak import BleakClient

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib


@dataclass(slots=True)
class ReceiverConfig:
    target_name_or_address: str
    service_uuid: str
    moisture_char_uuid: str
    scan_poll_seconds: float
    read_timeout_seconds: float
    total_timeout_seconds: float
    max_attempts: int
    min_rssi: Optional[int]
    csv_path: Path
    event_gap_seconds: float
    heartbeat_seconds: float


def load_config(path: Path) -> ReceiverConfig:
    data = tomllib.loads(path.read_text(encoding="utf-8"))

    ble = data.get("ble", {})
    logging_cfg = data.get("logging", {})

    return ReceiverConfig(
        target_name_or_address=str(ble.get("device_name_or_address", "PLANT_NODE_01")),
        service_uuid=str(ble.get("service_uuid", "12345678-1234-5678-1234-56789abcdef0")),
        moisture_char_uuid=str(ble.get("moisture_char_uuid", "12345678-1234-5678-1234-56789abcdef1")),
        scan_poll_seconds=float(ble.get("scan_poll_seconds", 2.0)),
        read_timeout_seconds=float(ble.get("read_timeout_seconds", 6.0)),
        total_timeout_seconds=float(ble.get("total_timeout_seconds", 25.0)),
        max_attempts=int(ble.get("max_attempts", 2)),
        min_rssi=int(ble["min_rssi"]) if "min_rssi" in ble else None,
        csv_path=Path(logging_cfg.get("csv_path", "data/moisture_log.csv")),
        event_gap_seconds=float(
            logging_cfg.get("event_gap_seconds", logging_cfg.get("interval_seconds", 1.0))
        ),
        heartbeat_seconds=float(logging_cfg.get("heartbeat_seconds", 15.0)),
    )


async def read_moisture_once(target: Any, moisture_char_uuid: str, read_timeout_seconds: float) -> bytes:
    async with BleakClient(target, timeout=read_timeout_seconds) as client:
        payload = await asyncio.wait_for(client.read_gatt_char(moisture_char_uuid), timeout=read_timeout_seconds)
        return bytes(payload)
