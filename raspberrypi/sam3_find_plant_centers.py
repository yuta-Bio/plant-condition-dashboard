#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw


DEFAULT_SAM3_ROOT = Path(r"C:\Web_image\sam3")
DEFAULT_CHECKPOINT_PATH = Path(r"C:\Web_image\models\sam3\sam3.pt")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Detect plant regions in a single image with SAM 3 and print center points."
    )
    parser.add_argument("--image", type=Path, required=True, help="Input image path")
    parser.add_argument(
        "--prompt",
        default="plant",
        help="Text prompt for SAM 3 (default: plant)",
    )
    parser.add_argument(
        "--sam3-root",
        type=Path,
        default=DEFAULT_SAM3_ROOT,
        help=f"SAM 3 repository root (default: {DEFAULT_SAM3_ROOT})",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=DEFAULT_CHECKPOINT_PATH,
        help=f"SAM 3 checkpoint path (default: {DEFAULT_CHECKPOINT_PATH})",
    )
    parser.add_argument(
        "--device",
        choices=["auto", "cuda", "cpu"],
        default="auto",
        help="Execution device (default: auto)",
    )
    parser.add_argument(
        "--confidence-threshold",
        type=float,
        default=0.5,
        help="Minimum SAM 3 score threshold (default: 0.5)",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="Maximum number of detections to keep (default: 5)",
    )
    parser.add_argument(
        "--center-mode",
        choices=["mask", "box"],
        default="mask",
        help="Center calculation mode (default: mask)",
    )
    parser.add_argument(
        "--json-output",
        type=Path,
        help="Optional JSON output path",
    )
    parser.add_argument(
        "--annotated-output",
        type=Path,
        help="Optional path to save an annotated preview image",
    )
    parser.add_argument(
        "--mask-overlay-output",
        type=Path,
        help="Optional path to save a semantic mask overlay image",
    )
    parser.add_argument(
        "--texture-window-size",
        type=int,
        default=31,
        help="Odd local window size for texture scoring inside each mask (default: 31)",
    )
    return parser.parse_args()


def resolve_device(requested: str) -> str:
    import torch

    if requested == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    return requested


def load_image(image_path: Path) -> Image.Image:
    return Image.open(image_path).convert("RGB")


def clear_sam3_decoder_device_cache(model: Any, device_name: str) -> None:
    if device_name != "cpu":
        return
    decoder = getattr(getattr(model, "transformer", None), "decoder", None)
    if decoder is None:
        return
    # SAM3 5eb25fb precomputes decoder coordinate cache on cuda during init.
    # CPU inference needs the cache rebuilt on reference_boxes.device == cpu.
    if hasattr(decoder, "compilable_cord_cache"):
        decoder.compilable_cord_cache = None
    if hasattr(decoder, "compilable_stored_size"):
        decoder.compilable_stored_size = None
    if hasattr(decoder, "coord_cache"):
        decoder.coord_cache = {}


def compute_mask_center(mask: np.ndarray) -> tuple[int, int]:
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        raise ValueError("mask is empty")
    center_x = int(np.round(xs.mean()))
    center_y = int(np.round(ys.mean()))
    return center_x, center_y


def compute_box_center(box_xyxy: list[float]) -> tuple[int, int]:
    x0, y0, x1, y1 = box_xyxy
    return int(np.round((x0 + x1) / 2.0)), int(np.round((y0 + y1) / 2.0))


def compute_texture_focus_point(
    image_array: np.ndarray,
    mask_2d: np.ndarray,
    window_size: int,
) -> tuple[int, int, float] | None:
    if not mask_2d.any():
        return None

    try:
        import cv2
    except ModuleNotFoundError:
        return None

    gray = cv2.cvtColor(image_array, cv2.COLOR_RGB2GRAY)
    grad_x = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    grad_y = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    texture = cv2.magnitude(grad_x, grad_y)

    kernel = max(3, int(window_size))
    if kernel % 2 == 0:
        kernel += 1
    local_score = cv2.boxFilter(texture, ddepth=-1, ksize=(kernel, kernel), normalize=True)
    local_coverage = cv2.boxFilter(
        mask_2d.astype(np.float32),
        ddepth=-1,
        ksize=(kernel, kernel),
        normalize=True,
    )

    valid = mask_2d & (local_coverage >= 0.6)
    if not valid.any():
        valid = mask_2d

    masked_scores = np.where(valid, local_score, -1.0)
    flat_index = int(masked_scores.argmax())
    best_score = float(masked_scores.flat[flat_index])
    if best_score < 0:
        return None
    y, x = np.unravel_index(flat_index, masked_scores.shape)
    return int(x), int(y), best_score


def compute_body_focus_point(mask_2d: np.ndarray) -> tuple[int, int, float] | None:
    if not mask_2d.any():
        return None

    try:
        import cv2
    except ModuleNotFoundError:
        return None

    mask_u8 = (mask_2d.astype(np.uint8)) * 255
    distance = cv2.distanceTransform(mask_u8, cv2.DIST_L2, 5)
    flat_index = int(distance.argmax())
    best_score = float(distance.flat[flat_index])
    if best_score <= 0:
        return None
    y, x = np.unravel_index(flat_index, distance.shape)
    return int(x), int(y), best_score


def build_result_items(
    image_array: np.ndarray,
    boxes: Any,
    scores: Any,
    masks: Any,
    center_mode: str,
    top_k: int,
    image_width: int,
    image_height: int,
    texture_window_size: int,
) -> tuple[list[dict[str, Any]], list[np.ndarray]]:
    boxes_np = boxes.detach().float().cpu().numpy()
    scores_np = scores.detach().float().cpu().numpy()
    masks_np = masks.detach().float().cpu().numpy()

    entries: list[dict[str, Any]] = []
    for index, (box, score, mask) in enumerate(zip(boxes_np, scores_np, masks_np), start=1):
        mask_2d = np.squeeze(mask).astype(bool)
        if not mask_2d.any():
            continue
        x0, y0, x1, y1 = [float(v) for v in box.tolist()]
        bbox = [
            max(0.0, min(x0, float(image_width))),
            max(0.0, min(y0, float(image_height))),
            max(0.0, min(x1, float(image_width))),
            max(0.0, min(y1, float(image_height))),
        ]
        if center_mode == "box":
            center_x, center_y = compute_box_center(bbox)
        else:
            center_x, center_y = compute_mask_center(mask_2d)
        texture_focus = compute_texture_focus_point(
            image_array=image_array,
            mask_2d=mask_2d,
            window_size=texture_window_size,
        )
        body_focus = compute_body_focus_point(mask_2d=mask_2d)
        area_px = int(mask_2d.sum())
        item = {
            "raw_index": index,
            "score": float(score),
            "bbox_xyxy": [round(v, 1) for v in bbox],
            "center_xy": [center_x, center_y],
            "mask_area_px": area_px,
        }
        if texture_focus is not None:
            texture_x, texture_y, texture_score = texture_focus
            item["texture_point_xy"] = [texture_x, texture_y]
            item["texture_score"] = round(texture_score, 3)
        if body_focus is not None:
            body_x, body_y, body_radius = body_focus
            item["body_point_xy"] = [body_x, body_y]
            item["body_radius_px"] = round(body_radius, 3)
        entries.append({"item": item, "mask_2d": mask_2d})

    entries.sort(key=lambda entry: (-entry["item"]["score"], -entry["item"]["mask_area_px"]))
    entries = entries[: max(1, top_k)]

    items: list[dict[str, Any]] = []
    selected_masks: list[np.ndarray] = []
    for index, entry in enumerate(entries, start=1):
        entry["item"]["rank"] = index
        items.append(entry["item"])
        selected_masks.append(entry["mask_2d"])
    return items, selected_masks


def save_annotated_preview(
    image: Image.Image,
    detections: list[dict[str, Any]],
    output_path: Path,
) -> None:
    preview = image.copy()
    draw = ImageDraw.Draw(preview)
    for item in detections:
        x0, y0, x1, y1 = item["bbox_xyxy"]
        cx, cy = item["center_xy"]
        draw.rectangle((x0, y0, x1, y1), outline="red", width=4)
        draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill="yellow", outline="black")
        if "texture_point_xy" in item:
            tx, ty = item["texture_point_xy"]
            draw.ellipse((tx - 8, ty - 8, tx + 8, ty + 8), fill="cyan", outline="black")
        if "body_point_xy" in item:
            bx, by = item["body_point_xy"]
            draw.ellipse((bx - 8, by - 8, bx + 8, by + 8), fill="lime", outline="black")
        label = f"#{item['rank']} s={item['score']:.3f}"
        draw.text((x0 + 6, max(0, y0 - 20)), label, fill="yellow")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    preview.save(output_path)


def save_mask_overlay(
    image: Image.Image,
    detections: list[dict[str, Any]],
    masks: list[np.ndarray],
    output_path: Path,
) -> None:
    base = np.asarray(image.convert("RGB")).astype(np.float32)
    overlay = base.copy()
    alpha = 0.38
    palette = np.array(
        [
            [239, 83, 80],
            [66, 165, 245],
            [102, 187, 106],
            [255, 202, 40],
            [171, 71, 188],
            [255, 112, 67],
            [38, 198, 218],
            [156, 204, 101],
            [255, 167, 38],
            [92, 107, 192],
            [141, 110, 99],
            [124, 179, 66],
        ],
        dtype=np.float32,
    )
    for index, mask_2d in enumerate(masks):
        color = palette[index % len(palette)]
        overlay[mask_2d] = overlay[mask_2d] * (1.0 - alpha) + color * alpha

    preview = Image.fromarray(np.clip(overlay, 0, 255).astype(np.uint8), mode="RGB")
    draw = ImageDraw.Draw(preview)
    for item in detections:
        cx, cy = item["center_xy"]
        label = f"#{item['rank']}"
        draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill="white", outline="black")
        draw.text((cx + 10, max(0, cy - 10)), label, fill="white")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    preview.save(output_path)


def main() -> int:
    args = parse_args()
    image_path = args.image.expanduser().resolve()
    sam3_root = args.sam3_root.expanduser().resolve()
    checkpoint_path = args.checkpoint.expanduser().resolve()
    json_output_path = args.json_output.expanduser().resolve() if args.json_output else None
    annotated_output_path = (
        args.annotated_output.expanduser().resolve() if args.annotated_output else None
    )
    mask_overlay_output_path = (
        args.mask_overlay_output.expanduser().resolve() if args.mask_overlay_output else None
    )

    if not image_path.is_file():
        print(f"image not found: {image_path}", file=sys.stderr)
        return 2
    if not sam3_root.is_dir():
        print(f"SAM 3 root not found: {sam3_root}", file=sys.stderr)
        return 2
    if not checkpoint_path.is_file():
        print(f"checkpoint not found: {checkpoint_path}", file=sys.stderr)
        return 2

    try:
        import torch
    except ModuleNotFoundError:
        print("torch is not installed for this Python interpreter", file=sys.stderr)
        return 2

    device = resolve_device(args.device)

    try:
        from sam3 import build_sam3_image_model
        from sam3.model.sam3_image_processor import Sam3Processor
    except ModuleNotFoundError as exc:
        print(f"SAM 3 import failed: {exc}", file=sys.stderr)
        print("Install with: py -3.12 -m pip install -e C:\\Web_image\\sam3[notebooks]", file=sys.stderr)
        return 2

    image = load_image(image_path)
    image_array = np.asarray(image)

    bpe_path = sam3_root / "assets" / "bpe_simple_vocab_16e6.txt.gz"
    if not bpe_path.is_file():
        print(f"BPE vocab not found: {bpe_path}", file=sys.stderr)
        return 2

    if device == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        autocast_context = torch.autocast(device_type="cuda", dtype=torch.bfloat16)
    else:
        autocast_context = nullcontext()

    with torch.inference_mode(), autocast_context:
        model = build_sam3_image_model(
            bpe_path=str(bpe_path),
            checkpoint_path=str(checkpoint_path),
            device=device,
            load_from_HF=False,
        )
        clear_sam3_decoder_device_cache(model, device)
        processor = Sam3Processor(
            model,
            device=device,
            confidence_threshold=args.confidence_threshold,
        )
        state = processor.set_image(image)
        state = processor.set_text_prompt(prompt=args.prompt, state=state)

    detections, selected_masks = build_result_items(
        image_array=image_array,
        boxes=state["boxes"],
        scores=state["scores"],
        masks=state["masks"],
        center_mode=args.center_mode,
        top_k=args.top_k,
        image_width=image.width,
        image_height=image.height,
        texture_window_size=args.texture_window_size,
    )

    result = {
        "image_path": str(image_path),
        "prompt": args.prompt,
        "device": device,
        "image_size": {"width": image.width, "height": image.height},
        "center_mode": args.center_mode,
        "confidence_threshold": args.confidence_threshold,
        "detections": detections,
    }

    if json_output_path is not None:
        json_output_path.parent.mkdir(parents=True, exist_ok=True)
        json_output_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    if annotated_output_path is not None:
        save_annotated_preview(image, detections, annotated_output_path)
    if mask_overlay_output_path is not None:
        save_mask_overlay(image, detections, selected_masks, mask_overlay_output_path)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
