# Publication Checklist

Use this before pushing the repository to a public GitHub remote.

## Keep

- Source code under `firmware/`, `gateway/src/`, `gateway/tests/`, `raspberrypi/`, and `docs/`.
- Example configuration files that use placeholders such as `plant-pi.local`, `desktop.local`, `/opt/plant-condition-dashboard`, and `~/.ssh/id_ed25519`.
- Generated tag examples under `docs/qr_tags/` and `docs/apriltag_tags/` if they are meant to be printable assets.
- `plants/plant_metadata.example.json` as a template for user plant labels and BLE mappings.

## Remove Or Keep Ignored

- Real measurement CSV files: `gateway/data/*.csv`, `data/*.csv`, and `moisture_log.csv`.
- Runtime plant files: `plants/manifest.json`, `plants/<plant-id>/`, overview images, crop history, and uploaded photos.
- Local task and capture output: `temp/`, `task_logs/`, SAM3 output, annotated images, and intermediate JSON.
- Python environments and caches: `.venv/`, `gateway/.venv/`, `__pycache__/`, `.pytest_cache/`, and `*.egg-info/`.
- Local credentials and host-specific settings: `.env`, `*.local.toml`, local PowerShell overrides, SSH key paths, real LAN IPs, EC2 hosts, and usernames.
- Operator logs from private development, including large assistant or incident logs.

## Before First Public Push

1. Run `rg -n "yuta|uemur|192\\.168\\.|10\\.|172\\.|F:\\\\|C:\\\\Users|/home/.+/.ssh|BEGIN .*PRIVATE KEY|token|secret|password" -S .`.
2. Confirm the result contains only placeholder documentation or intentionally generic examples.
3. Run `rg --files` and check that no virtual environment, real CSV, plant photo, or runtime manifest appears.
4. Add a `LICENSE` file if the project should be reusable by others.
5. Initialize the repository, commit the cleaned tree, and only then add the public remote.
