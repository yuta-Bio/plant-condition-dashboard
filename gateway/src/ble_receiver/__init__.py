"""BLE receiver package for the plant condition dashboard gateway."""

from .parser import parse_moisture_raw

__all__ = ["parse_moisture_raw"]
