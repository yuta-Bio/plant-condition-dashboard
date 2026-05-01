#!/usr/bin/env python3
from __future__ import annotations

import argparse
import html
import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


DEFAULT_OUTPUT_DIR = Path("docs/apriltag_tags")
DEFAULT_DICTIONARY_NAME = "DICT_APRILTAG_36h11"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate printable AprilTag labels for plant IDs.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--prefix",
        default="plant-",
        help="Plant ID prefix (default: plant-)",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=1,
        help="Starting plant number (default: 1)",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=7,
        help="Number of AprilTags to generate (default: 7)",
    )
    parser.add_argument(
        "--tag-id-start",
        type=int,
        default=0,
        help="Starting AprilTag ID (default: 0)",
    )
    parser.add_argument(
        "--digits",
        type=int,
        default=3,
        help="Zero-padding width for plant IDs (default: 3)",
    )
    parser.add_argument(
        "--dictionary",
        default=DEFAULT_DICTIONARY_NAME,
        help=f"OpenCV aruco dictionary name (default: {DEFAULT_DICTIONARY_NAME})",
    )
    parser.add_argument(
        "--tag-size",
        type=int,
        default=480,
        help="Marker image size in pixels before caption layout (default: 480)",
    )
    parser.add_argument(
        "--border-bits",
        type=int,
        default=1,
        help="Marker border bits passed to OpenCV (default: 1)",
    )
    parser.add_argument(
        "--columns",
        type=int,
        default=2,
        help="Column count for printable sheet (default: 2)",
    )
    parser.add_argument(
        "--output-format",
        choices=("png", "svg"),
        default="png",
        help="Output format for individual labels (default: png)",
    )
    return parser.parse_args()


def resolve_dictionary(name: str) -> tuple[object, int]:
    if not hasattr(cv2, "aruco"):
        raise RuntimeError("OpenCV aruco module is not available in this Python environment")
    aruco = cv2.aruco
    if not hasattr(aruco, name):
        raise ValueError(f"unknown aruco dictionary: {name}")
    dictionary_id = getattr(aruco, name)
    return aruco.getPredefinedDictionary(dictionary_id), int(dictionary_id)


def build_items(prefix: str, start: int, count: int, digits: int, tag_id_start: int) -> list[dict[str, object]]:
    items = []
    for index in range(count):
        plant_number = start + index
        plant_id = f"{prefix}{plant_number:0{digits}d}"
        items.append(
            {
                "plant_id": plant_id,
                "tag_id": tag_id_start + index,
            }
        )
    return items


def make_marker_matrix(dictionary: object, tag_id: int, border_bits: int) -> np.ndarray:
    marker_modules = int(dictionary.markerSize) + border_bits * 2
    return cv2.aruco.generateImageMarker(dictionary, tag_id, marker_modules, None, border_bits)


def make_marker_image(dictionary: object, tag_id: int, tag_size: int, border_bits: int) -> Image.Image:
    marker = cv2.aruco.generateImageMarker(dictionary, tag_id, tag_size, None, border_bits)
    rgb = np.stack([marker, marker, marker], axis=-1)
    return Image.fromarray(rgb, mode="RGB")


def compose_label(marker_image: Image.Image, plant_id: str, tag_id: int, dictionary_name: str) -> Image.Image:
    font = ImageFont.load_default()
    lines = [
        plant_id,
        f"AprilTag {tag_id}",
        dictionary_name,
    ]
    measure = ImageDraw.Draw(Image.new("RGB", (10, 10), "white"))
    line_sizes = []
    for line in lines:
        bbox = measure.textbbox((0, 0), line, font=font)
        line_sizes.append((bbox[2] - bbox[0], bbox[3] - bbox[1]))

    margin = 24
    gap = 8
    width = max(marker_image.width + margin * 2, max(size[0] for size in line_sizes) + margin * 2)
    height = margin + marker_image.height + gap + sum(size[1] for size in line_sizes) + gap * (len(lines) - 1) + margin
    canvas = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(canvas)

    marker_left = (width - marker_image.width) // 2
    canvas.paste(marker_image, (marker_left, margin))

    text_top = margin + marker_image.height + gap
    for line, (_, line_height) in zip(lines, line_sizes):
        bbox = draw.textbbox((0, 0), line, font=font)
        line_width = bbox[2] - bbox[0]
        draw.text(((width - line_width) // 2, text_top), line, fill="black", font=font)
        text_top += line_height + gap

    draw.rectangle((0, 0, width - 1, height - 1), outline="black", width=2)
    return canvas


def build_sheet(labels: list[tuple[str, Image.Image]], columns: int, title: str, subtitle: str) -> Image.Image:
    if not labels:
        raise ValueError("labels must not be empty")

    columns = max(1, columns)
    rows = int(math.ceil(len(labels) / columns))
    cell_width = max(image.width for _, image in labels)
    cell_height = max(image.height for _, image in labels)
    padding = 24
    header_height = 56
    width = padding + columns * (cell_width + padding)
    height = header_height + padding + rows * (cell_height + padding)

    sheet = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    draw.text((padding, 16), title, fill="black", font=font)
    draw.text((padding, 32), subtitle, fill="black", font=font)

    for index, (_, image) in enumerate(labels):
        row = index // columns
        col = index % columns
        left = padding + col * (cell_width + padding)
        top = header_height + padding + row * (cell_height + padding)
        x = left + (cell_width - image.width) // 2
        y = top + (cell_height - image.height) // 2
        sheet.paste(image, (x, y))

    return sheet


def compose_label_svg(
    marker_matrix: np.ndarray,
    plant_id: str,
    tag_id: int,
    dictionary_name: str,
    tag_size: int,
) -> str:
    module_count = int(marker_matrix.shape[0])
    module_size = max(1, int(round(tag_size / module_count)))
    marker_size_px = module_count * module_size
    margin = 24
    gap = 8
    font_size = 16
    line_height = 18
    lines = [
        plant_id,
        f"AprilTag {tag_id}",
        dictionary_name,
    ]
    width = marker_size_px + margin * 2
    height = margin + marker_size_px + gap + line_height * len(lines) + gap * (len(lines) - 1) + margin
    marker_left = (width - marker_size_px) // 2
    marker_top = margin

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '  <rect width="100%" height="100%" fill="white"/>',
        '  <g fill="black" shape-rendering="crispEdges">',
    ]

    for row_index, row in enumerate(marker_matrix):
        run_start: int | None = None
        for col_index, value in enumerate(row):
            is_black = int(value) == 0
            if is_black and run_start is None:
                run_start = col_index
            is_last = col_index == len(row) - 1
            if run_start is not None and ((not is_black) or is_last):
                run_end = col_index + 1 if is_last and is_black else col_index
                rect_x = marker_left + run_start * module_size
                rect_y = marker_top + row_index * module_size
                rect_width = (run_end - run_start) * module_size
                parts.append(
                    f'    <rect x="{rect_x}" y="{rect_y}" width="{rect_width}" height="{module_size}"/>'
                )
                run_start = None

    parts.append("  </g>")

    text_y = margin + marker_size_px + gap + font_size
    text_x = width // 2
    for line in lines:
        parts.append(
            '  <text'
            f' x="{text_x}" y="{text_y}"'
            ' text-anchor="middle"'
            f' font-family="monospace" font-size="{font_size}" fill="black">{html.escape(line)}</text>'
        )
        text_y += line_height + gap

    parts.append(f'  <rect x="1" y="1" width="{width - 2}" height="{height - 2}" fill="none" stroke="black" stroke-width="2"/>')
    parts.append("</svg>")
    return "\n".join(parts)


def verify_marker_image(image: Image.Image, dictionary: object, expected_tag_id: int) -> bool:
    bgr_image = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2BGR)
    detector = cv2.aruco.ArucoDetector(dictionary, cv2.aruco.DetectorParameters())
    corners, ids, _ = detector.detectMarkers(bgr_image)
    if ids is None or len(ids) != 1:
        return False
    return int(ids[0][0]) == expected_tag_id


def main() -> int:
    args = parse_args()
    output_dir = args.output_dir.expanduser().resolve()
    dictionary, dictionary_id = resolve_dictionary(args.dictionary)
    items = build_items(args.prefix, args.start, args.count, args.digits, args.tag_id_start)

    output_dir.mkdir(parents=True, exist_ok=True)
    labels: list[tuple[str, Image.Image]] = []
    manifest_items: list[dict[str, object]] = []

    for item in items:
        tag_id = int(item["tag_id"])
        marker_image = make_marker_image(dictionary, tag_id, args.tag_size, args.border_bits)
        label_image = compose_label(
            marker_image=marker_image,
            plant_id=str(item["plant_id"]),
            tag_id=tag_id,
            dictionary_name=args.dictionary,
        )
        verified = verify_marker_image(label_image, dictionary, tag_id)

        if args.output_format == "png":
            output_path = output_dir / f"{item['plant_id']}.png"
            label_image.save(output_path)
            labels.append((str(item["plant_id"]), label_image))
        else:
            marker_matrix = make_marker_matrix(dictionary, tag_id, args.border_bits)
            output_path = output_dir / f"{item['plant_id']}.svg"
            output_path.write_text(
                compose_label_svg(
                    marker_matrix=marker_matrix,
                    plant_id=str(item["plant_id"]),
                    tag_id=tag_id,
                    dictionary_name=args.dictionary,
                    tag_size=args.tag_size,
                )
                + "\n",
                encoding="utf-8",
            )

        manifest_items.append(
            {
                "plant_id": item["plant_id"],
                "tag_id": item["tag_id"],
                "dictionary": args.dictionary,
                "dictionary_id": dictionary_id,
                "image": output_path.name,
                "verified": verified,
            }
        )

    sheet_path: Path | None = None
    if args.output_format == "png":
        subtitle = f"{args.dictionary}: tag {items[0]['tag_id']} to tag {items[-1]['tag_id']}"
        sheet = build_sheet(labels, args.columns, "Plant AprilTags", subtitle)
        sheet_path = output_dir / "apriltag_sheet.png"
        sheet.save(sheet_path)

    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "dictionary": args.dictionary,
                "dictionary_id": dictionary_id,
                "count": len(manifest_items),
                "output_format": args.output_format,
                "sheet": sheet_path.name if sheet_path is not None else None,
                "items": manifest_items,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    print(f"Generated {len(manifest_items)} AprilTags in {output_dir}")
    print(f"Sheet: {sheet_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
