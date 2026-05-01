#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from shutil import copy2

from PIL import Image, ImageDraw, ImageFont


DEFAULT_OUTPUT_DIR = Path("temp/qr_focus_sweep")
DEFAULT_SSH_KEY = Path(os.environ.get("PLANT_DASHBOARD_SSH_KEY", "~/.ssh/id_ed25519")).expanduser()
DEFAULT_REMOTE_HOST = os.environ.get("PLANT_DASHBOARD_REMOTE_HOST", "pi@plant-pi.local")
DEFAULT_REMOTE_REPO = os.environ.get("PLANT_DASHBOARD_REMOTE_REPO", "/opt/plant-condition-dashboard")
DEFAULT_REMOTE_CAMERA_SCRIPT = f"{DEFAULT_REMOTE_REPO}/raspberrypi/camera_capture.py"
DEFAULT_REMOTE_OUTPUT_DIR = "/var/lib/plant_node/camera/qr_sweep"


def parse_rect(value: str) -> tuple[int, int, int, int]:
    parts = [part.strip() for part in value.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("rectangle must be x,y,width,height")
    try:
        x, y, width, height = (int(part) for part in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("rectangle values must be integers") from exc
    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError("rectangle width/height must be > 0")
    return x, y, width, height


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Capture a 9-point manual focus sweep on the Raspberry Pi and decode QR codes locally."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Local output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--ssh-key",
        type=Path,
        default=DEFAULT_SSH_KEY,
        help=f"SSH private key path (default: {DEFAULT_SSH_KEY})",
    )
    parser.add_argument(
        "--remote-host",
        default=DEFAULT_REMOTE_HOST,
        help=f"SSH target (default: {DEFAULT_REMOTE_HOST})",
    )
    parser.add_argument(
        "--remote-camera-script",
        default=DEFAULT_REMOTE_CAMERA_SCRIPT,
        help=f"Remote camera_capture.py path (default: {DEFAULT_REMOTE_CAMERA_SCRIPT})",
    )
    parser.add_argument(
        "--remote-output-dir",
        default=DEFAULT_REMOTE_OUTPUT_DIR,
        help=f"Remote output directory (default: {DEFAULT_REMOTE_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--lens-min",
        type=float,
        default=0.8,
        help="Minimum manual lens position (default: 0.8)",
    )
    parser.add_argument(
        "--lens-max",
        type=float,
        default=2.4,
        help="Maximum manual lens position (default: 2.4)",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=9,
        help="Number of focus sweep points (default: 9)",
    )
    parser.add_argument(
        "--af-window",
        type=parse_rect,
        help="Optional QR autofocus window in output pixel coordinates: x,y,width,height",
    )
    parser.add_argument(
        "--af-wait-seconds",
        type=float,
        default=5.0,
        help="Maximum time to wait for autofocus when --af-window is used (default: 5.0)",
    )
    parser.add_argument(
        "--sweep-half-span",
        type=float,
        default=0.8,
        help="Half span around autofocus lens position for the 9-point sweep (default: 0.8)",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=4608,
        help="Capture width passed to camera_capture.py (default: 4608)",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=2592,
        help="Capture height passed to camera_capture.py (default: 2592)",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=1.0,
        help="Warm-up time per capture (default: 1.0)",
    )
    parser.add_argument(
        "--af-settle-seconds",
        type=float,
        default=0.2,
        help="Extra delay after setting manual lens position (default: 0.2)",
    )
    return parser.parse_args()


def run_command(command: list[str]) -> str:
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        raise RuntimeError(
            f"command failed ({completed.returncode}): {' '.join(command)}\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )
    return completed.stdout


def run_ssh(ssh_key: Path, remote_host: str, remote_command: str) -> str:
    return run_command(
        [
            "ssh",
            "-i",
            str(ssh_key),
            "-o",
            "BatchMode=yes",
            remote_host,
            remote_command,
        ]
    )


def run_scp(ssh_key: Path, source: str, destination: str) -> None:
    run_command(
        [
            "scp",
            "-i",
            str(ssh_key),
            source,
            destination,
        ]
    )


def build_lens_positions(lens_min: float, lens_max: float, count: int) -> list[float]:
    count = max(1, int(count))
    if count == 1:
        return [round(float(lens_min), 3)]
    step = (float(lens_max) - float(lens_min)) / (count - 1)
    return [round(float(lens_min) + step * index, 3) for index in range(count)]


def build_centered_lens_positions(center: float, half_span: float, count: int) -> list[float]:
    return build_lens_positions(max(0.0, center - half_span), center + half_span, count)


def decode_qr(image_path: Path) -> list[dict[str, object]]:
    try:
        import zxingcpp
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "zxing-cpp is required for QR decoding. Install with: py -3.12 -m pip install zxing-cpp"
        ) from exc

    image = Image.open(image_path)
    results = []
    for barcode in zxingcpp.read_barcodes(image):
        position = barcode.position
        points = [
            [int(position.top_left.x), int(position.top_left.y)],
            [int(position.top_right.x), int(position.top_right.y)],
            [int(position.bottom_right.x), int(position.bottom_right.y)],
            [int(position.bottom_left.x), int(position.bottom_left.y)],
        ]
        results.append(
            {
                "text": barcode.text,
                "format": str(barcode.format),
                "valid": bool(barcode.valid),
                "points": points,
            }
        )
    return results


def annotate_image(image_path: Path, detections: list[dict[str, object]], output_path: Path) -> None:
    image = Image.open(image_path).convert("RGB")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()
    for detection in detections:
        points = [tuple(point) for point in detection["points"]]
        draw.line(points + [points[0]], fill="lime", width=12)
        min_x = min(point[0] for point in points)
        min_y = max(0, min(point[1] for point in points) - 28)
        label = str(detection["text"])
        draw.rectangle((min_x, min_y, min_x + max(220, 8 * len(label)), min_y + 24), fill="black")
        draw.text((min_x + 6, min_y + 5), label, fill="lime", font=font)
    image.save(output_path, quality=92)


def main() -> int:
    args = parse_args()
    output_dir = args.output_dir.expanduser().resolve()
    ssh_key = args.ssh_key.expanduser().resolve()

    if not ssh_key.is_file():
        print(f"ssh key not found: {ssh_key}", file=sys.stderr)
        return 2

    output_dir.mkdir(parents=True, exist_ok=True)
    summary_path = output_dir / "results.json"
    best_image_path = output_dir / "best.jpg"
    best_annotated_path = output_dir / "best_annotated.jpg"
    run_ssh(
        ssh_key,
        args.remote_host,
        f"mkdir -p {shlex.quote(args.remote_output_dir)}",
    )

    autofocus_probe: dict[str, object] | None = None
    if args.af_window is not None:
        probe_stem = "autofocus_probe"
        remote_image = f"{args.remote_output_dir}/{probe_stem}.jpg"
        remote_json = f"{args.remote_output_dir}/{probe_stem}.json"
        remote_command = shlex.join(
            [
                "python3",
                args.remote_camera_script,
                "--output",
                remote_image,
                "--metadata-output",
                remote_json,
                "--width",
                str(args.width),
                "--height",
                str(args.height),
                "--hflip",
                "--vflip",
                "--delay-seconds",
                str(args.delay_seconds),
                "--af-mode",
                "auto",
                "--af-window",
                ",".join(str(value) for value in args.af_window),
                "--af-wait-seconds",
                str(args.af_wait_seconds),
                "--af-settle-seconds",
                str(args.af_settle_seconds),
            ]
        )
        run_ssh(ssh_key, args.remote_host, remote_command)

        local_image = output_dir / f"{probe_stem}.jpg"
        local_json = output_dir / f"{probe_stem}.json"
        run_scp(ssh_key, f"{args.remote_host}:{remote_image}", str(local_image))
        run_scp(ssh_key, f"{args.remote_host}:{remote_json}", str(local_json))
        metadata = json.loads(local_json.read_text(encoding="utf-8"))
        autofocus_lens = float(metadata.get("LensPosition", args.lens_min))
        autofocus_probe = {
            "image": str(local_image),
            "metadata_json": str(local_json),
            "captured_at_local": metadata.get("captured_at_local"),
            "lens_position": autofocus_lens,
            "af_window": list(args.af_window),
        }
        lens_positions = build_centered_lens_positions(
            center=autofocus_lens,
            half_span=args.sweep_half_span,
            count=args.count,
        )
    else:
        lens_positions = build_lens_positions(args.lens_min, args.lens_max, args.count)

    items: list[dict[str, object]] = []
    best_item: dict[str, object] | None = None

    for index, lens_position in enumerate(lens_positions, start=1):
        stem = f"sweep_{index:02d}_lp{lens_position:.3f}"
        remote_image = f"{args.remote_output_dir}/{stem}.jpg"
        remote_json = f"{args.remote_output_dir}/{stem}.json"
        remote_command = shlex.join(
            [
            "python3",
            args.remote_camera_script,
            "--output",
            remote_image,
            "--metadata-output",
            remote_json,
            "--width",
            str(args.width),
            "--height",
            str(args.height),
            "--hflip",
            "--vflip",
            "--delay-seconds",
            str(args.delay_seconds),
            "--af-mode",
            "manual",
                "--lens-position",
                str(lens_position),
                "--af-settle-seconds",
                str(args.af_settle_seconds),
            ]
        )
        run_ssh(ssh_key, args.remote_host, remote_command)

        local_image = output_dir / f"{stem}.jpg"
        local_json = output_dir / f"{stem}.json"
        run_scp(ssh_key, f"{args.remote_host}:{remote_image}", str(local_image))
        run_scp(ssh_key, f"{args.remote_host}:{remote_json}", str(local_json))

        metadata = json.loads(local_json.read_text(encoding="utf-8"))
        detections = decode_qr(local_image)
        annotated_path = output_dir / f"{stem}_annotated.jpg"
        annotate_image(local_image, detections, annotated_path)

        item = {
            "index": index,
            "lens_position": lens_position,
            "image": str(local_image),
            "metadata_json": str(local_json),
            "annotated_image": str(annotated_path),
            "captured_at_local": metadata.get("captured_at_local"),
            "decode_count": len(detections),
            "detections": detections,
        }
        items.append(item)

        if best_item is None or item["decode_count"] > best_item["decode_count"]:
            best_item = item

    summary = {
        "autofocus_probe": autofocus_probe,
        "lens_positions": lens_positions,
        "count": len(items),
        "items": items,
        "best": best_item,
    }
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if best_item is not None:
        copy2(Path(best_item["image"]), best_image_path)
        copy2(Path(best_item["annotated_image"]), best_annotated_path)

    print(f"Saved sweep results to {summary_path}")
    if best_item is not None:
        print(
            f"Best lens position: {best_item['lens_position']:.3f} "
            f"(decode_count={best_item['decode_count']})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
