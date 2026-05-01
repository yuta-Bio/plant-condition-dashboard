# Firmware

Seeed XIAO BLE (nRF52840) firmware for BLE advertisement mode.

## Behavior
- Wake every 1 hour
- Sample moisture raw ADC (`A0`)
- Sample DHT20 temperature and humidity over I2C
- Advertise moisture / temperature / humidity in manufacturer-specific data for exactly 10 seconds
- Return to low-power wait

## Current BLE Timing
- Advertising interval: `20-50 ms` (`Bluefruit.Advertising.setInterval(32, 80)`)
- Advertising window: `10 s`
- Advertising type: `non-connectable scannable undirected`
- TX power: `0 dBm`
- LED on-time during advertising: `1 s`
- Rationale: keep the XIAO visible long enough for the Raspberry Pi continuous scan/decode cycle while staying inside the receiver's `25 s` budget

## Power Investigation Env
- `xiao_lowpower_blink_2min`
- Does not initialize BLE, advertise, or send/receive
- Turns the built-in LED on for `1.0 s` every `2 minutes`
- Uses `RTC2` compare wakeups and otherwise stays in low-power wait
- Intended to measure battery life with no BLE activity while still verifying the board is periodically alive

## TPL5110 A1 Sleep Env
- `xiao_tpl5110_a1_sleep`
- Intended for testing with the TPL5110 low-power timer module ([Switch Science SKU 3249](https://www.switch-science.com/products/3249?variant=42381962379462))
- This is the minimum reproduction path: no BLE, no sensors, no serial dependency
- Immediately configures `A1` as the DONE output and forces it `LOW` on boot
- Turns the built-in LED on for `1.0 s` so power-on is visually obvious
- After the LED turns off, repeatedly outputs a `HIGH/LOW` pulse train on `A1` until the TPL5110 cuts power
- Intended for direct `XIAO A1 -> TPL5110 Done` wiring
- If the DONE wire is disconnected, the XIAO should stay powered until the TPL5110 timeout/watchdog behavior occurs instead of shutting off immediately
- This pulse-train approach follows Adafruit's recommendation to keep toggling DONE so the TPL catches it reliably on boards that are sensitive to a single edge

## TPL5110 BLE TX Env
- `xiao_tpl5110_ble_tx`
- Intended to verify that the TPL5110 power-cycle path still works while using the same BLE advertisement format as `xiao_tx`
- Immediately forces `A1` `LOW` on boot, samples moisture on `A0`, attempts DHT20 temperature/humidity sampling, then advertises with the same device name, manufacturer payload, interval, TX power, and `3 s` advertisement window as `xiao_tx`
- After the BLE window finishes, it does not enter the normal firmware sleep interval; instead it repeatedly pulses `A1` so the TPL5110 can cut power and later restart the board on its own timer
- This env is for "one boot = one BLE burst = DONE = power off", which makes it suitable for Raspberry Pi receive verification under the timer-controlled power cycle

## 2-Minute BLE Battery-Test Env
- `xiao_tx_lowpower_2min`
- Reuses the normal `xiao_tx` firmware path: moisture + DHT20 sampling and non-connectable BLE advertisement payload transmission
- Overrides only the wake interval to `2 minutes` for battery-life testing
- Forces low-power wait to use an RTC-driven wake path with `sd_app_evt_wait()` instead of the longer `delay()` loop
- Disables USB CDC serial for the test env (`Serial.end()`; no USB log output)
- Explicitly enables nRF52840 DCDC regulators after SoftDevice start
- Still does not use `system off`; this env is meant to minimize `System ON` idle current while preserving 2-minute autonomous wakeups
- Intended to measure "periodic BLE telemetry every 2 minutes" battery life under the same protocol as the Raspberry Pi receiver

## 1-Hour BLE Env for PNFAST2 / PNFAST3
- `xiao_tx_pnfast2`
- `xiao_tx_pnfast3`
- Reuses the original internal-timer sleep path from `xiao_tx`; this is not the TPL5110 external-timer path
- Keeps the default `1 hour` wake interval from `main.cpp`
- Changes only the BLE Local Name / logged device name through a build-time override
- Intended for additional individuals when you want the same telemetry format and interval but a different device identity

## Build and Upload
Run PlatformIO from the repository root so it uses the root `platformio.ini`.

```powershell
pio run -e xiao_tx
pio run -e xiao_tx -t upload
```

```powershell
pio run -e xiao_tx_pnfast2
pio run -e xiao_tx_pnfast2 -t upload
```

```powershell
pio run -e xiao_tx_pnfast3
pio run -e xiao_tx_pnfast3 -t upload
```

```powershell
pio run -e xiao_tx_lowpower_2min
pio run -e xiao_tx_lowpower_2min -t upload
```

```powershell
pio run -e xiao_lowpower_blink_2min
pio run -e xiao_lowpower_blink_2min -t upload
```

```powershell
pio run -e xiao_tpl5110_a1_sleep
pio run -e xiao_tpl5110_a1_sleep -t upload
```

```powershell
pio run -e xiao_tpl5110_ble_tx
pio run -e xiao_tpl5110_ble_tx -t upload
```

## Recommended Pattern for Additional Individuals
- Keep using the shared `main.cpp` path and override only per-device settings with `build_flags`
- Today the repo uses `PLANT_NODE_DEVICE_NAME`; if needed later, add the same pattern for wake interval or calibration constants instead of copying source files
- For a new individual, duplicate the `xiao_tx_pnfast2` env block, change only the env name and `PLANT_NODE_DEVICE_NAME`, then `pio run -e <env> -t upload`
- This keeps behavior aligned across devices and avoids code drift between nearly identical firmware files

## Serial Log Keywords
- `boot/wake`
- `moisture raw=...`
- `temperature_c_x100=...`
- `humidity_rh_x100=...`
- `adv start`
- `adv stop`
- `sleep enter`
