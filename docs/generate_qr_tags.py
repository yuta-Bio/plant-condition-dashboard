#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


DEFAULT_OUTPUT_DIR = Path("docs/qr_tags")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate printable QR tags for plant IDs.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--prefix",
        default="plant-",
        help="ID prefix (default: plant-)",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=1,
        help="Starting numeric ID (default: 1)",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=7,
        help="Number of QR tags to generate (default: 7)",
    )
    parser.add_argument(
        "--digits",
        type=int,
        default=3,
        help="Zero-padding width for numeric suffixes (default: 3)",
    )
    parser.add_argument(
        "--module-size",
        type=int,
        default=18,
        help="Pixel size per QR module (default: 18)",
    )
    parser.add_argument(
        "--quiet-zone",
        type=int,
        default=4,
        help="White border width in QR modules (default: 4)",
    )
    parser.add_argument(
        "--columns",
        type=int,
        default=2,
        help="Column count for printable sheet (default: 2)",
    )
    return parser.parse_args()


def build_payloads(prefix: str, start: int, count: int, digits: int) -> list[str]:
    return [f"{prefix}{index:0{digits}d}" for index in range(start, start + count)]


def encode_qr(payload: str, module_size: int, quiet_zone: int) -> Image.Image:
    params = cv2.QRCodeEncoder_Params()
    params.version = 0
    params.correction_level = 0
    params.mode = -1
    encoder = cv2.QRCodeEncoder_create(params)
    qr = encoder.encode(payload)
    padded = np.pad(qr, quiet_zone, mode="constant", constant_values=255)
    scaled = np.repeat(np.repeat(padded, module_size, axis=0), module_size, axis=1)
    rgb = np.stack([scaled, scaled, scaled], axis=-1)
    return Image.fromarray(rgb, mode="RGB")


def compose_tag_image(payload: str, qr_image: Image.Image) -> Image.Image:
    font = ImageFont.load_default()
    caption_lines = [
        payload,
        "Attach this label to the pot.",
    ]
    text_heights: list[int] = []
    text_widths: list[int] = []
    drawer = ImageDraw.Draw(Image.new("RGB", (10, 10), "white"))
    for line in caption_lines:
        bbox = drawer.textbbox((0, 0), line, font=font)
        text_widths.append(bbox[2] - bbox[0])
        text_heights.append(bbox[3] - bbox[1])

    margin = 24
    gap = 10
    width = max(qr_image.width + margin * 2, max(text_widths) + margin * 2)
    height = margin + qr_image.height + gap + sum(text_heights) + gap * (len(caption_lines) - 1) + margin
    canvas = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(canvas)

    qr_left = (width - qr_image.width) // 2
    canvas.paste(qr_image, (qr_left, margin))

    text_top = margin + qr_image.height + gap
    for line, line_height in zip(caption_lines, text_heights):
        bbox = draw.textbbox((0, 0), line, font=font)
        line_width = bbox[2] - bbox[0]
        draw.text(((width - line_width) // 2, text_top), line, fill="black", font=font)
        text_top += line_height + gap

    draw.rectangle((0, 0, width - 1, height - 1), outline="black", width=2)
    return canvas


def build_sheet(
    tag_images: list[tuple[str, Image.Image]],
    columns: int,
    subtitle: str,
) -> Image.Image:
    if not tag_images:
        raise ValueError("tag_images must not be empty")

    columns = max(1, columns)
    rows = int(math.ceil(len(tag_images) / columns))
    cell_width = max(image.width for _, image in tag_images)
    cell_height = max(image.height for _, image in tag_images)
    padding = 24
    header_height = 56
    width = padding + columns * (cell_width + padding)
    height = header_height + padding + rows * (cell_height + padding)

    sheet = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    title = "Plant QR Tags"
    draw.text((padding, 16), title, fill="black", font=font)
    draw.text((padding, 32), subtitle, fill="black", font=font)

    for index, (_, image) in enumerate(tag_images):
        row = index // columns
        col = index % columns
        left = padding + col * (cell_width + padding)
        top = header_height + padding + row * (cell_height + padding)
        x = left + (cell_width - image.width) // 2
        y = top + (cell_height - image.height) // 2
        sheet.paste(image, (x, y))

    return sheet


def main() -> int:
    args = parse_args()
    output_dir = args.output_dir.expanduser().resolve()
    payloads = build_payloads(args.prefix, args.start, args.count, args.digits)

    output_dir.mkdir(parents=True, exist_ok=True)
    tag_images: list[tuple[str, Image.Image]] = []
    manifest_items: list[dict[str, str]] = []

    for payload in payloads:
        qr_image = encode_qr(payload, args.module_size, args.quiet_zone)
        tag_image = compose_tag_image(payload, qr_image)
        output_path = output_dir / f"{payload}.png"
        tag_image.save(output_path)
        tag_images.append((payload, tag_image))
        manifest_items.append(
            {
                "id": payload,
                "payload": payload,
                "image": output_path.name,
            }
        )

    subtitle = f"IDs: {payloads[0]} to {payloads[-1]}"
    sheet = build_sheet(tag_images, args.columns, subtitle)
    sheet_path = output_dir / "qr_tag_sheet.png"
    sheet.save(sheet_path)

    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "count": len(manifest_items),
                "sheet": sheet_path.name,
                "items": manifest_items,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    print(f"Generated {len(manifest_items)} QR tags in {output_dir}")
    print(f"Sheet: {sheet_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
