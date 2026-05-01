# BLE Protocol (XIAO -> RasPi Advertisement)

## Fixed parameters
- Device Local Name: `PNFAST1`
- Advertising type: `non-connectable scannable undirected`
- Manufacturer Company ID: `0xFFFF` (project-local payload ID)
- Advertisement payload version: `1`
- Wake interval: 1 hour
- Advertising window: 10 seconds

## Current BLE timing
- XIAO advertising interval: `20-50 ms` (`setInterval(32, 80)`)
- XIAO advertising window: `10 s`
- XIAO TX power: `0 dBm`
- XIAO LED on-time during advertising: `1 s`
- RasPi scan loop: one `BleakScanner` session, polling discovered devices every `0.5 s`
- RasPi service loop interval: `1 s`, so the next scan cycle starts immediately after the previous one finishes
- RasPi one-cycle scan budget: `25 s`, then immediately re-enter the next cycle under the current service setting

## Advertisement payload
- Bytes `0-1`: manufacturer company ID `0xFFFF` little-endian
- Byte `2`: payload version (`1`)
- Byte `3`: validity flags
  - bit `0`: temperature present
  - bit `1`: humidity present
- Bytes `4-5`: moisture `uint16`, little-endian, raw ADC reading from XIAO `A0`
- Bytes `6-7`: temperature `int16`, little-endian, `degree C x 100`
- Bytes `8-9`: humidity `uint16`, little-endian, `%RH x 100`
- Temperature missing sentinel: `0x8000` (`-32768`)
- Humidity missing sentinel: `0xFFFF` (`65535`)

Example:
- company `0xFFFF` -> bytes `FF FF`
- version `1` -> byte `01`
- moisture raw `1023` -> bytes `FF 03`
- temperature `23.45 C` -> bytes `29 09`
- humidity `56.78 %RH` -> bytes `2E 16`

## Timing model
1. XIAO wakes by internal timer cadence (1 hour).
2. It samples moisture raw ADC and DHT20 temperature / humidity.
3. It starts non-connectable advertising for up to 10 seconds.
4. RasPi scans and decodes moisture, temperature, and humidity directly from the advertisement payload.
5. XIAO stops advertising and returns to low-power wait.

## Error handling
- RasPi scan timeout (`15s`) -> CSV row with `ERROR`.
- RasPi connect/read failure -> one immediate retry (2 attempts total).
- Global receiver time budget is capped to `25s`.
- All outcomes are written to CSV so failures are visible.

## Assumptions
- Deep sleep is implemented as low-power wait with SoftDevice event sleep.
- Advertisement payload versioning is fixed at `1` in this revision.
- Dashboard currently uses only `moisture_raw`; temperature and humidity are recorded to CSV only.
