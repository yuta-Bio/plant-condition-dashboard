#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


DEFAULT_CAPTURE_ROOT = Path("temp/tracked_plant_capture")
DEFAULT_OUTPUT_ROOT = Path("temp/history_gif")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build an animated GIF from tracked plant history JPEGs."
    )
    parser.add_argument("--plant-id", required=True, help="Plant id such as plant-001")
    parser.add_argument(
        "--capture-root",
        type=Path,
        default=DEFAULT_CAPTURE_ROOT,
        help=f"Tracked capture root (default: {DEFAULT_CAPTURE_ROOT})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Output GIF path. Defaults to temp/history_gif/<plant-id>_history.gif",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=800,
        help="Resize output frames to this width while preserving aspect ratio (default: 800)",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=3.0,
        help="Frames per second for the GIF (default: 3.0)",
    )
    parser.add_argument(
        "--loop",
        type=int,
        default=0,
        help="GIF loop count. 0 means infinite loop (default: 0)",
    )
    parser.add_argument(
        "--overlay-date",
        action="store_true",
        help="Draw the date filename on each frame",
    )
    return parser.parse_args()


def collect_history_images(history_dir: Path) -> list[Path]:
    if not history_dir.is_dir():
        raise FileNotFoundError(f"history directory not found: {history_dir}")
    return sorted(path for path in history_dir.glob("*.jpg") if path.is_file())


def fit_width(image: Image.Image, width: int) -> Image.Image:
    if width <= 0:
        raise ValueError(f"width must be positive: {width}")
    if image.width == width:
        return image.copy()
    height = max(1, round(image.height * (width / image.width)))
    return image.resize((width, height), Image.Resampling.LANCZOS)


def draw_date_overlay(image: Image.Image, label: str) -> Image.Image:
    frame = image.copy()
    draw = ImageDraw.Draw(frame)
    font = ImageFont.load_default()
    padding = 10
    text_bbox = draw.textbbox((0, 0), label, font=font)
    text_width = text_bbox[2] - text_bbox[0]
    text_height = text_bbox[3] - text_bbox[1]
    box = (
        padding,
        padding,
        padding + text_width + 12,
        padding + text_height + 10,
    )
    draw.rounded_rectangle(box, radius=8, fill=(0, 0, 0))
    draw.text((padding + 6, padding + 5), label, fill=(255, 255, 255), font=font)
    return frame


def main() -> int:
    args = parse_args()
    capture_root = args.capture_root.expanduser().resolve()
    history_dir = capture_root / args.plant_id / "history"
    output_path = (
        args.output.expanduser().resolve()
        if args.output is not None
        else (DEFAULT_OUTPUT_ROOT / f"{args.plant_id}_history.gif").resolve()
    )

    image_paths = collect_history_images(history_dir)
    if not image_paths:
        raise FileNotFoundError(f"no history frames found in: {history_dir}")

    duration_ms = max(1, round(1000 / args.fps))
    frames: list[Image.Image] = []
    frame_labels: list[str] = []
    for image_path in image_paths:
        with Image.open(image_path) as source:
            frame = fit_width(source.convert("RGB"), args.width)
        label = image_path.stem
        if args.overlay_date:
            frame = draw_date_overlay(frame, label)
        frames.append(frame)
        frame_labels.append(label)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(
        output_path,
        save_all=True,
        append_images=frames[1:],
        duration=duration_ms,
        loop=args.loop,
        optimize=False,
        disposal=2,
    )

    summary = {
        "plant_id": args.plant_id,
        "history_dir": str(history_dir),
        "output_gif": str(output_path),
        "frame_count": len(frames),
        "width": args.width,
        "fps": args.fps,
        "duration_ms": duration_ms,
        "loop": args.loop,
        "overlay_date": bool(args.overlay_date),
        "frames": frame_labels,
    }
    summary_path = output_path.with_suffix(".json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
