from __future__ import annotations

from typing import Any
import re


_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"


def _normalize_uuid(value: str) -> str:
    raw = value.strip().lower().removeprefix("0x")
    if not raw:
        return raw
    if len(raw) == 4 and _HEX_RE.fullmatch(raw):
        return f"0000{raw}{_BASE_UUID_SUFFIX}"
    if len(raw) == 8 and _HEX_RE.fullmatch(raw):
        return f"{raw}{_BASE_UUID_SUFFIX}"
    return raw


def _match_name_or_address(device: Any, adv_data: Any, target_name_or_address: str) -> bool:
    target = target_name_or_address.strip().lower()
    if not target:
        return True

    name = (getattr(adv_data, "local_name", None) or getattr(device, "name", None) or "").strip().lower()
    address = (getattr(device, "address", "") or "").strip().lower()

    if target == address:
        return True
    if target == name:
        return True
    if name and (name.startswith(target) or target.startswith(name)):
        return True

    return False

def match_target(
    device: Any,
    adv_data: Any,
    target_name_or_address: str,
    service_uuid: str,
    min_rssi: int | None = None,
) -> tuple[bool, int | None]:
    target_service = _normalize_uuid(service_uuid)
    advertised_services = [_normalize_uuid(s) for s in (getattr(adv_data, "service_uuids", None) or [])]
    target_text = target_name_or_address.strip()

    if not target_text:
        # Service-only mode: useful when local_name is hidden by the adapter/OS.
        if not advertised_services:
            return False, None
        if target_service not in advertised_services:
            return False, None
    else:
        if not _match_name_or_address(device, adv_data, target_text):
            return False, None
        # If services are present, enforce UUID consistency to avoid false positives.
        if advertised_services and target_service not in advertised_services:
            return False, None

    rssi = getattr(adv_data, "rssi", None)
    if min_rssi is not None and rssi is not None and rssi < min_rssi:
        return False, None

    return True, rssi
