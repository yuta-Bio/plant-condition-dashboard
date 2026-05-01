#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import signal
import shutil
import sys
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep


def parse_rect(value: str) -> tuple[int, int, int, int]:
    parts = [part.strip() for part in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("rectangle must be x,y,width,height")
    try:
        x, y, width, height = (int(part) for part in parts)
    except ValueError as exc:  # pragma: no cover - argparse path
        raise argparse.ArgumentTypeError("rectangle values must be integers") from exc
    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError("rectangle width/height must be > 0")
    return x, y, width, height


def build_still_config(
    picam2: object,
    width: int | None,
    height: int | None,
    hflip: bool = False,
    vflip: bool = False,
) -> object:
    size = None
    if width and height:
        size = (width, height)

    config_kwargs: dict[str, object] = {}
    if size is not None:
        config_kwargs["main"] = {"size": size}
    if hflip or vflip:
        from libcamera import Transform

        config_kwargs["transform"] = Transform(hflip=hflip, vflip=vflip)

    return picam2.create_still_configuration(**config_kwargs)


def capture_once(
    picam2: object,
    output_path: Path,
    metadata_output_path: Path | None,
    archive_dir_path: Path | None,
) -> dict[str, object]:
    temp_output_path = output_path.with_name(f".{output_path.stem}.tmp{output_path.suffix}")
    metadata = picam2.capture_metadata()
    picam2.capture_file(str(temp_output_path))
    os.replace(temp_output_path, output_path)
    captured_local = datetime.now().astimezone()
    metadata["captured_at_local"] = captured_local.isoformat()
    metadata["captured_at_utc"] = captured_local.astimezone(timezone.utc).isoformat()
    metadata_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2)

    if metadata_output_path is not None:
        metadata_output_path.write_text(metadata_json, encoding="utf-8")

    if archive_dir_path is not None:
        archive_dir_path.mkdir(parents=True, exist_ok=True)
        archive_stem = captured_local.strftime("%Y-%m-%d")
        archive_image_path = archive_dir_path / f"{archive_stem}{output_path.suffix}"
        archive_metadata_path = archive_dir_path / f"{archive_stem}.json"
        shutil.copy2(output_path, archive_image_path)
        archive_metadata_path.write_text(metadata_json, encoding="utf-8")

    return metadata


def resolve_frame_size(
    picam2: object,
    width: int | None,
    height: int | None,
) -> tuple[int, int]:
    if width and height:
        return width, height
    sensor_width, sensor_height = picam2.sensor_resolution
    return int(sensor_width), int(sensor_height)


def clamp_af_window(
    rect: tuple[int, int, int, int],
    frame_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    x, y, width, height = rect
    frame_width, frame_height = frame_size
    x = max(0, min(x, frame_width - 1))
    y = max(0, min(y, frame_height - 1))
    width = max(1, min(width, frame_width - x))
    height = max(1, min(height, frame_height - y))
    return x, y, width, height


def rect_to_libcamera_window(
    rect: tuple[int, int, int, int],
    frame_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    x, y, width, height = clamp_af_window(rect, frame_size)
    frame_width, frame_height = frame_size
    scaled_x = max(0, min(65535, round(x * 65535 / frame_width)))
    scaled_y = max(0, min(65535, round(y * 65535 / frame_height)))
    scaled_width = max(1, min(65535 - scaled_x, round(width * 65535 / frame_width)))
    scaled_height = max(1, min(65535 - scaled_y, round(height * 65535 / frame_height)))
    return scaled_x, scaled_y, scaled_width, scaled_height


def apply_focus_controls(
    picam2: object,
    args: argparse.Namespace,
    frame_size: tuple[int, int],
) -> None:
    if args.af_mode == "off":
        return

    from libcamera import controls

    control_values: dict[str, object] = {}
    if args.af_mode == "manual":
        if args.lens_position is None:
            raise ValueError("--lens-position is required when --af-mode=manual")
        control_values["AfMode"] = controls.AfModeEnum.Manual
        control_values["LensPosition"] = float(args.lens_position)
        picam2.set_controls(control_values)
        sleep(max(0.0, args.af_settle_seconds))
        return

    if args.af_mode == "auto":
        control_values["AfMode"] = controls.AfModeEnum.Auto
    elif args.af_mode == "continuous":
        control_values["AfMode"] = controls.AfModeEnum.Continuous
    else:  # pragma: no cover - argparse constrains choices
        raise ValueError(f"unsupported af mode: {args.af_mode}")

    if args.af_window is not None:
        control_values["AfMetering"] = controls.AfMeteringEnum.Windows
        control_values["AfWindows"] = [rect_to_libcamera_window(args.af_window, frame_size)]

    picam2.set_controls(control_values)
    sleep(max(0.0, args.af_settle_seconds))

    if args.af_mode == "auto":
        picam2.set_controls({"AfTrigger": controls.AfTriggerEnum.Start})
        deadline = monotonic() + max(0.0, args.af_wait_seconds)
        while monotonic() < deadline:
            metadata = picam2.capture_metadata()
            if metadata.get("AfState") in (
                controls.AfStateEnum.Focused,
                controls.AfStateEnum.Failed,
            ):
                break
            sleep(0.2)
        sleep(max(0.0, args.af_settle_seconds))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Capture a still image from Raspberry Pi camera")
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output image path",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=2.0,
        help="Warm-up time before capture",
    )
    parser.add_argument(
        "--print-metadata",
        action="store_true",
        help="Print capture metadata as JSON",
    )
    parser.add_argument(
        "--metadata-output",
        type=Path,
        help="Optional path to save capture metadata JSON",
    )
    parser.add_argument(
        "--archive-dir",
        type=Path,
        help="Optional directory to retain one still image per local day",
    )
    parser.add_argument(
        "--continuous",
        action="store_true",
        help="Keep the camera open and capture repeatedly",
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=2.0,
        help="Target interval between captures in continuous mode",
    )
    parser.add_argument(
        "--width",
        type=int,
        help="Optional output width",
    )
    parser.add_argument(
        "--height",
        type=int,
        help="Optional output height",
    )
    parser.add_argument(
        "--hflip",
        action="store_true",
        help="Horizontally flip the captured image",
    )
    parser.add_argument(
        "--vflip",
        action="store_true",
        help="Vertically flip the captured image",
    )
    parser.add_argument(
        "--af-mode",
        choices=["off", "auto", "continuous", "manual"],
        default="off",
        help="Autofocus mode to apply before capture (default: off)",
    )
    parser.add_argument(
        "--lens-position",
        type=float,
        help="Manual lens position for --af-mode=manual",
    )
    parser.add_argument(
        "--af-window",
        type=parse_rect,
        help="Autofocus window in output pixel coordinates: x,y,width,height",
    )
    parser.add_argument(
        "--af-wait-seconds",
        type=float,
        default=5.0,
        help="Maximum time to wait for single-shot autofocus (default: 5.0)",
    )
    parser.add_argument(
        "--af-settle-seconds",
        type=float,
        default=0.2,
        help="Extra delay after applying focus controls (default: 0.2)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    try:
        from picamera2 import Picamera2
    except ModuleNotFoundError:
        print(
            "picamera2 is not installed. Install it with: sudo apt install -y python3-picamera2",
            file=sys.stderr,
        )
        return 2

    output_path = args.output.expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_output_path = args.metadata_output.expanduser().resolve() if args.metadata_output else None
    if metadata_output_path is not None:
        metadata_output_path.parent.mkdir(parents=True, exist_ok=True)
    archive_dir_path = args.archive_dir.expanduser().resolve() if args.archive_dir else None
    if archive_dir_path is not None:
        archive_dir_path.mkdir(parents=True, exist_ok=True)

    picam2 = None
    stop_requested = False

    def handle_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    previous_sigint = signal.signal(signal.SIGINT, handle_signal)
    previous_sigterm = signal.signal(signal.SIGTERM, handle_signal)
    try:
        picam2 = Picamera2()
        config = build_still_config(
            picam2,
            args.width,
            args.height,
            hflip=args.hflip,
            vflip=args.vflip,
        )
        picam2.configure(config)
        picam2.start()
        sleep(max(0.0, args.delay_seconds))
        frame_size = resolve_frame_size(picam2, args.width, args.height)
        apply_focus_controls(picam2, args, frame_size)
        if args.continuous:
            interval_seconds = max(0.5, args.interval_seconds)
            while not stop_requested:
                loop_started = monotonic()
                metadata = capture_once(picam2, output_path, metadata_output_path, archive_dir_path)
                print(f"saved: {output_path}")
                if args.print_metadata:
                    print(json.dumps(metadata, ensure_ascii=False, sort_keys=True))
                while not stop_requested:
                    sleep_for = interval_seconds - (monotonic() - loop_started)
                    if sleep_for <= 0:
                        break
                    sleep(min(0.2, sleep_for))
            return 0
        metadata = capture_once(picam2, output_path, metadata_output_path, archive_dir_path)
    except Exception as exc:  # pragma: no cover - hardware dependent
        print(f"capture failed: {exc}", file=sys.stderr)
        return 1
    finally:  # pragma: no branch - cleanup path if start() partially failed
        try:
            if picam2 is not None:
                picam2.stop()
        except Exception:
            pass
        with suppress(Exception):
            signal.signal(signal.SIGINT, previous_sigint)
        with suppress(Exception):
            signal.signal(signal.SIGTERM, previous_sigterm)

    print(f"saved: {output_path}")
    if args.print_metadata:
        print(json.dumps(metadata, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
