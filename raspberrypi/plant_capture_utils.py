#!/usr/bin/env python3
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image


def clamp_rect(
    x: int,
    y: int,
    width: int,
    height: int,
    image_width: int,
    image_height: int,
) -> tuple[int, int, int, int]:
    x = max(0, min(x, image_width - 1))
    y = max(0, min(y, image_height - 1))
    width = max(1, min(width, image_width - x))
    height = max(1, min(height, image_height - y))
    return x, y, width, height


def bbox_to_crop_rect(
    bbox_xyxy: list[float],
    image_width: int,
    image_height: int,
) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = bbox_xyxy
    left = max(0, min(int(x0), image_width - 1))
    top = max(0, min(int(y0), image_height - 1))
    right = max(left + 1, min(int(x1 + 0.9999), image_width))
    bottom = max(top + 1, min(int(y1 + 0.9999), image_height))
    return left, top, right, bottom


def bbox_to_focus_window(
    bbox_xyxy: list[float],
    focus_point_xy: list[float],
    image_width: int,
    image_height: int,
    scale: float,
    min_size: int,
) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = bbox_xyxy
    bbox_width = max(1.0, x1 - x0)
    bbox_height = max(1.0, y1 - y0)
    center_x, center_y = focus_point_xy
    focus_width = max(float(min_size), bbox_width * scale)
    focus_height = max(float(min_size), bbox_height * scale)
    focus_x = int(round(center_x - focus_width / 2.0))
    focus_y = int(round(center_y - focus_height / 2.0))
    return clamp_rect(
        focus_x,
        focus_y,
        int(round(focus_width)),
        int(round(focus_height)),
        image_width,
        image_height,
    )


def focus_window_to_eval_box(
    focus_window_xywh: tuple[int, int, int, int],
    image_width: int,
    image_height: int,
    scale: float,
) -> tuple[int, int, int, int]:
    x, y, width, height = focus_window_xywh
    eval_width = max(32, int(round(width * scale)))
    eval_height = max(32, int(round(height * scale)))
    center_x = x + width / 2.0
    center_y = y + height / 2.0
    eval_x = int(round(center_x - eval_width / 2.0))
    eval_y = int(round(center_y - eval_height / 2.0))
    return clamp_rect(eval_x, eval_y, eval_width, eval_height, image_width, image_height)


def build_refine_positions(auto_lens_position: float, span: float, step: float) -> list[float]:
    positions = {round(float(auto_lens_position), 3)}
    steps = max(1, int(round(span / max(0.05, step))))
    for index in range(1, steps + 1):
        delta = step * index
        positions.add(round(max(0.0, auto_lens_position - delta), 3))
        positions.add(round(auto_lens_position + delta, 3))
    return sorted(positions)


def compute_sharpness_score(image_path: Path, eval_box_xywh: tuple[int, int, int, int]) -> float:
    x, y, width, height = eval_box_xywh
    with Image.open(image_path).convert("L") as full_image:
        crop = np.asarray(full_image.crop((x, y, x + width, y + height)), dtype=np.float32)

    if crop.size == 0:
        return 0.0

    padded = np.pad(crop, 1, mode="edge")
    laplacian = (
        padded[:-2, 1:-1]
        + padded[2:, 1:-1]
        + padded[1:-1, :-2]
        + padded[1:-1, 2:]
        - 4.0 * padded[1:-1, 1:-1]
    )
    return float(laplacian.var())
