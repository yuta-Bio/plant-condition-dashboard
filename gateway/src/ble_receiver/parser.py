from __future__ import annotations


def parse_moisture_raw(payload: bytes) -> int:
    """Decode uint16 little-endian raw ADC moisture value."""
    if len(payload) != 2:
        raise ValueError(f"Expected 2 bytes, got {len(payload)} bytes")

    return int.from_bytes(payload, byteorder="little", signed=False)
