#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from raspberrypi.match_apriltag_potted_plants import run_sam3_masks
from raspberrypi.sam3_find_plant_centers import resolve_device


DEFAULT_OUTPUT_ROOT = Path("temp/history_alignment_experiment")
DEFAULT_CAPTURE_ROOT = Path("temp/tracked_plant_capture")
DEFAULT_SAM3_ROOT = Path(r"C:\Web_image\sam3")
DEFAULT_CHECKPOINT_PATH = Path(r"C:\Web_image\models\sam3\sam3.pt")


@dataclass(frozen=True)
class HistoryEntry:
    date: str
    image_path: Path
    metadata_path: Path
    metadata: dict[str, Any]
    matches_path: Path
    reference_image_path: Path
    tag_points: np.ndarray
    plant_bbox_xyxy: np.ndarray
    matched_plant_rank: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Experimentally align tracked plant history crops using the previous day's image."
    )
    parser.add_argument("--plant-id", default="plant-004", help="Plant id to process")
    parser.add_argument(
        "--dates",
        nargs=2,
        default=["2026-03-27", "2026-03-28"],
        metavar=("PREVIOUS_DATE", "CURRENT_DATE"),
        help="Two history dates to align",
    )
    parser.add_argument(
        "--capture-root",
        type=Path,
        default=DEFAULT_CAPTURE_ROOT,
        help=f"Tracked capture root (default: {DEFAULT_CAPTURE_ROOT})",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help=f"Output root (default: {DEFAULT_OUTPUT_ROOT})",
    )
    parser.add_argument(
        "--pad-ratio",
        type=float,
        default=0.45,
        help="Crop padding ratio around the union bbox (default: 0.45)",
    )
    parser.add_argument(
        "--min-pad-px",
        type=int,
        default=96,
        help="Minimum crop padding in pixels (default: 96)",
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
        help="Execution device for SAM3 mask refinement (default: auto)",
    )
    parser.add_argument(
        "--confidence-threshold",
        type=float,
        default=0.5,
        help="Minimum SAM3 confidence threshold for mask refinement (default: 0.5)",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=20,
        help="Maximum number of plant detections to inspect for mask refinement (default: 20)",
    )
    return parser.parse_args()


def load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected object json: {path}")
    return payload


def resolve_path(path_text: str, relative_to: Path) -> Path:
    path = Path(path_text).expanduser()
    return path if path.is_absolute() else (relative_to / path).resolve()


def find_tag_entry(matches_payload: dict[str, Any], *, plant_id: str, tag_id: int) -> dict[str, Any]:
    for tag in matches_payload.get("tags", []):
        if not isinstance(tag, dict):
            continue
        if str(tag.get("plant_id", "")).strip() == plant_id and int(tag.get("tag_id", -1)) == tag_id:
            return tag
    raise KeyError(f"tag entry not found for {plant_id=} {tag_id=}")


def load_history_entry(capture_root: Path, plant_id: str, date: str) -> HistoryEntry:
    image_path = capture_root / plant_id / "history" / f"{date}.jpg"
    metadata_path = capture_root / plant_id / "history" / f"{date}.json"
    metadata = load_json(metadata_path)
    matches_path = resolve_path(str(metadata["source_matches_json"]), metadata_path.parent)
    matches_payload = load_json(matches_path)
    reference_image_path = resolve_path(str(metadata["source_reference_image"]), metadata_path.parent)
    tag_entry = find_tag_entry(matches_payload, plant_id=plant_id, tag_id=int(metadata["tag_id"]))
    tag_points = np.asarray(tag_entry["points"], dtype=np.float32)
    plant_bbox_xyxy = np.asarray(metadata["plant_image_crop_box_xyxy"], dtype=np.float32)
    return HistoryEntry(
        date=date,
        image_path=image_path,
        metadata_path=metadata_path,
        metadata=metadata,
        matches_path=matches_path,
        reference_image_path=reference_image_path,
        tag_points=tag_points,
        plant_bbox_xyxy=plant_bbox_xyxy,
        matched_plant_rank=int(metadata.get("matched_plant_rank") or 0),
    )


def load_bgr_image(path: Path) -> np.ndarray:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise FileNotFoundError(f"failed to load image: {path}")
    return image


def bbox_to_corners(bbox_xyxy: np.ndarray) -> np.ndarray:
    x1, y1, x2, y2 = bbox_xyxy.tolist()
    return np.asarray(
        [
            [x1, y1],
            [x2, y1],
            [x2, y2],
            [x1, y2],
        ],
        dtype=np.float32,
    )


def corners_to_bbox(points: np.ndarray) -> np.ndarray:
    xs = points[:, 0]
    ys = points[:, 1]
    return np.asarray([xs.min(), ys.min(), xs.max(), ys.max()], dtype=np.float32)


def estimate_tag_rigid_transform(current_points: np.ndarray, previous_points: np.ndarray) -> np.ndarray:
    if current_points.shape != previous_points.shape or current_points.ndim != 2 or current_points.shape[1] != 2:
        raise ValueError("tag points must be Nx2 arrays with matching shape")

    current_centroid = current_points.mean(axis=0)
    previous_centroid = previous_points.mean(axis=0)
    current_centered = current_points - current_centroid
    previous_centered = previous_points - previous_centroid

    covariance = current_centered.T @ previous_centered
    u, _s, vt = np.linalg.svd(covariance)
    rotation = vt.T @ u.T
    if np.linalg.det(rotation) < 0:
        vt[-1, :] *= -1.0
        rotation = vt.T @ u.T

    translation = previous_centroid - rotation @ current_centroid
    rigid = np.asarray(
        [
            [rotation[0, 0], rotation[0, 1], translation[0]],
            [rotation[1, 0], rotation[1, 1], translation[1]],
        ],
        dtype=np.float32,
    )
    return rigid


def bbox_iou(box_a: np.ndarray, box_b: np.ndarray) -> float:
    ax1, ay1, ax2, ay2 = [float(value) for value in box_a.tolist()]
    bx1, by1, bx2, by2 = [float(value) for value in box_b.tolist()]
    inter_left = max(ax1, bx1)
    inter_top = max(ay1, by1)
    inter_right = min(ax2, bx2)
    inter_bottom = min(ay2, by2)
    inter_width = max(0.0, inter_right - inter_left)
    inter_height = max(0.0, inter_bottom - inter_top)
    inter_area = inter_width * inter_height
    area_a = max(1.0, (ax2 - ax1) * (ay2 - ay1))
    area_b = max(1.0, (bx2 - bx1) * (by2 - by1))
    return float(inter_area / max(1.0, area_a + area_b - inter_area))


def select_mask_for_entry(entry: HistoryEntry, sam3_root: Path, checkpoint_path: Path, device_name: str, confidence_threshold: float, top_k: int) -> tuple[np.ndarray, dict[str, Any]]:
    _image, detections, masks = run_sam3_masks(
        image_path=entry.reference_image_path,
        sam3_root=sam3_root,
        checkpoint_path=checkpoint_path,
        device_name=device_name,
        confidence_threshold=confidence_threshold,
        top_k=top_k,
        prompt="plant",
    )
    target_bbox = entry.plant_bbox_xyxy
    best_index = -1
    best_score = -1.0
    for index, detection in enumerate(detections):
        rank = int(detection.get("rank", 0))
        detection_bbox = np.asarray(detection["bbox_xyxy"], dtype=np.float32)
        score = bbox_iou(target_bbox, detection_bbox)
        if rank == entry.matched_plant_rank:
            score += 1.0
        if score > best_score:
            best_score = score
            best_index = index
    if best_index < 0:
        raise RuntimeError(f"failed to select plant mask for {entry.reference_image_path}")
    return np.asarray(masks[best_index], dtype=bool), detections[best_index]


def compute_crop_rect(
    base_bbox_xyxy: np.ndarray,
    transformed_bbox_xyxy: np.ndarray,
    frame_width: int,
    frame_height: int,
    *,
    pad_ratio: float,
    min_pad_px: int,
) -> tuple[int, int, int, int]:
    union_bbox = np.asarray(
        [
            min(float(base_bbox_xyxy[0]), float(transformed_bbox_xyxy[0])),
            min(float(base_bbox_xyxy[1]), float(transformed_bbox_xyxy[1])),
            max(float(base_bbox_xyxy[2]), float(transformed_bbox_xyxy[2])),
            max(float(base_bbox_xyxy[3]), float(transformed_bbox_xyxy[3])),
        ],
        dtype=np.float32,
    )
    width = float(union_bbox[2] - union_bbox[0])
    height = float(union_bbox[3] - union_bbox[1])
    pad = max(min_pad_px, int(round(max(width, height) * pad_ratio)))
    x1 = max(0, int(np.floor(union_bbox[0] - pad)))
    y1 = max(0, int(np.floor(union_bbox[1] - pad)))
    x2 = min(frame_width, int(np.ceil(union_bbox[2] + pad)))
    y2 = min(frame_height, int(np.ceil(union_bbox[3] + pad)))
    return x1, y1, x2, y2


def crop_image(image: np.ndarray, rect_xyxy: tuple[int, int, int, int]) -> np.ndarray:
    x1, y1, x2, y2 = rect_xyxy
    return image[y1:y2, x1:x2].copy()


def preprocess_for_ecc(image: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    grad_x = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    grad_y = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    magnitude = cv2.magnitude(grad_x, grad_y)
    magnitude = cv2.normalize(magnitude, None, 0.0, 1.0, cv2.NORM_MINMAX)
    return magnitude


def preprocess_binary_mask(mask: np.ndarray) -> np.ndarray:
    mask_u8 = mask.astype(np.uint8) * 255
    mask_u8 = cv2.GaussianBlur(mask_u8, (5, 5), 0)
    return mask_u8.astype(np.float32) / 255.0


def build_focus_mask(shape: tuple[int, int]) -> np.ndarray:
    height, width = shape
    mask = np.zeros((height, width), dtype=np.uint8)
    margin_x = max(12, int(round(width * 0.1)))
    margin_y = max(12, int(round(height * 0.1)))
    cv2.rectangle(mask, (margin_x, margin_y), (width - margin_x, height - margin_y), 255, thickness=-1)
    return mask


def build_mask_alignment_focus_mask(mask: np.ndarray) -> np.ndarray:
    mask_u8 = mask.astype(np.uint8) * 255
    kernel_size = max(9, int(round(max(mask.shape) * 0.03)))
    if kernel_size % 2 == 0:
        kernel_size += 1
    kernel = np.ones((kernel_size, kernel_size), dtype=np.uint8)
    dilated = cv2.dilate(mask_u8, kernel, iterations=1)
    if dilated.max() == 0:
        return build_focus_mask(mask.shape)
    return dilated


def refine_with_ecc(
    template_bgr: np.ndarray, input_bgr: np.ndarray, initial_warp: np.ndarray | None = None
) -> tuple[np.ndarray, float | None, np.ndarray | None]:
    template = preprocess_for_ecc(template_bgr)
    moving = preprocess_for_ecc(input_bgr)
    warp = np.eye(2, 3, dtype=np.float32) if initial_warp is None else initial_warp.astype(np.float32).copy()
    mask = build_focus_mask(template.shape)
    criteria = (
        cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT,
        150,
        1e-5,
    )
    try:
        cc, warp = cv2.findTransformECC(
            template,
            moving,
            warp,
            cv2.MOTION_EUCLIDEAN,
            criteria,
            inputMask=mask,
            gaussFiltSize=5,
        )
    except cv2.error:
        return input_bgr.copy(), None, None
    aligned = cv2.warpAffine(
        input_bgr,
        warp,
        (template_bgr.shape[1], template_bgr.shape[0]),
        flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REFLECT,
    )
    return aligned, float(cc), warp


def refine_with_mask_ecc(
    template_mask: np.ndarray,
    moving_mask: np.ndarray,
    moving_image: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, float | None, np.ndarray | None]:
    template = preprocess_binary_mask(template_mask)
    moving = preprocess_binary_mask(moving_mask)
    warp = np.eye(2, 3, dtype=np.float32)
    focus_mask = build_mask_alignment_focus_mask(template_mask)
    criteria = (
        cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT,
        150,
        1e-5,
    )
    try:
        cc, warp = cv2.findTransformECC(
            template,
            moving,
            warp,
            cv2.MOTION_EUCLIDEAN,
            criteria,
            inputMask=focus_mask,
            gaussFiltSize=5,
        )
    except cv2.error:
        return moving_image.copy(), moving_mask.copy(), None, None

    aligned_image = cv2.warpAffine(
        moving_image,
        warp,
        (moving_image.shape[1], moving_image.shape[0]),
        flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REFLECT,
    )
    aligned_mask = cv2.warpAffine(
        moving_mask.astype(np.uint8) * 255,
        warp,
        (moving_mask.shape[1], moving_mask.shape[0]),
        flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    ) > 0
    return aligned_image, aligned_mask, float(cc), warp


def compute_edge_correlation(reference_bgr: np.ndarray, candidate_bgr: np.ndarray) -> float:
    ref = preprocess_for_ecc(reference_bgr).reshape(-1)
    cand = preprocess_for_ecc(candidate_bgr).reshape(-1)
    if ref.std() < 1e-6 or cand.std() < 1e-6:
        return 0.0
    corr = np.corrcoef(ref, cand)[0, 1]
    return float(np.clip(corr, -1.0, 1.0))


def compute_mask_iou(reference_mask: np.ndarray, candidate_mask: np.ndarray) -> float:
    intersection = np.logical_and(reference_mask, candidate_mask).sum()
    union = np.logical_or(reference_mask, candidate_mask).sum()
    return 0.0 if union == 0 else float(intersection / union)


def resize_like(reference_bgr: np.ndarray, candidate_bgr: np.ndarray) -> np.ndarray:
    return cv2.resize(candidate_bgr, (reference_bgr.shape[1], reference_bgr.shape[0]), interpolation=cv2.INTER_LINEAR)


def make_overlay(reference_bgr: np.ndarray, candidate_bgr: np.ndarray) -> np.ndarray:
    ref = cv2.cvtColor(reference_bgr, cv2.COLOR_BGR2RGB)
    cand = cv2.cvtColor(candidate_bgr, cv2.COLOR_BGR2RGB)
    if ref.shape != cand.shape:
        cand = cv2.resize(cand, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_LINEAR)
    blank = np.zeros_like(ref[:, :, 0])
    overlay = np.stack([ref[:, :, 1], cand[:, :, 1], blank], axis=2)
    return cv2.cvtColor(overlay, cv2.COLOR_RGB2BGR)


def to_pil(image_bgr: np.ndarray) -> Image.Image:
    return Image.fromarray(cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB))


def make_labeled_panel(items: list[tuple[str, np.ndarray]]) -> Image.Image:
    images = [to_pil(image) for _, image in items]
    font = ImageFont.load_default()
    label_height = 22
    gap = 12
    width = sum(image.width for image in images) + gap * max(0, len(images) - 1)
    height = max(image.height for image in images) + label_height
    panel = Image.new("RGB", (width, height), (18, 18, 18))
    draw = ImageDraw.Draw(panel)
    x = 0
    for (label, _), image in zip(items, images, strict=True):
        panel.paste(image, (x, label_height))
        draw.text((x, 4), label, fill=(235, 235, 235), font=font)
        x += image.width + gap
    return panel


def save_image(path: Path, image_bgr: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(path), image_bgr):
        raise OSError(f"failed to save image: {path}")


def main() -> int:
    args = parse_args()
    capture_root = args.capture_root.expanduser().resolve()
    output_dir = (args.output_root.expanduser() / args.plant_id / f"{args.dates[0]}_to_{args.dates[1]}").resolve()
    shutil.rmtree(output_dir, ignore_errors=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    sam3_root = args.sam3_root.expanduser().resolve()
    checkpoint_path = args.checkpoint.expanduser().resolve()
    device_name = resolve_device(args.device)

    previous = load_history_entry(capture_root, args.plant_id, args.dates[0])
    current = load_history_entry(capture_root, args.plant_id, args.dates[1])

    previous_full = load_bgr_image(previous.reference_image_path)
    current_full = load_bgr_image(current.reference_image_path)
    previous_mask_full, previous_mask_detection = select_mask_for_entry(
        previous,
        sam3_root=sam3_root,
        checkpoint_path=checkpoint_path,
        device_name=device_name,
        confidence_threshold=args.confidence_threshold,
        top_k=args.top_k,
    )
    current_mask_full, current_mask_detection = select_mask_for_entry(
        current,
        sam3_root=sam3_root,
        checkpoint_path=checkpoint_path,
        device_name=device_name,
        confidence_threshold=args.confidence_threshold,
        top_k=args.top_k,
    )

    tag_rigid = estimate_tag_rigid_transform(current.tag_points, previous.tag_points)
    current_full_tag_aligned = cv2.warpAffine(
        current_full,
        tag_rigid,
        (previous_full.shape[1], previous_full.shape[0]),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REFLECT,
    )

    current_bbox_corners = bbox_to_corners(current.plant_bbox_xyxy).reshape(1, 4, 2)
    transformed_current_bbox = corners_to_bbox(cv2.transform(current_bbox_corners, tag_rigid).reshape(4, 2))
    current_mask_tag_aligned_full = cv2.warpAffine(
        current_mask_full.astype(np.uint8) * 255,
        tag_rigid,
        (previous_full.shape[1], previous_full.shape[0]),
        flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    ) > 0
    crop_rect_xyxy = compute_crop_rect(
        previous.plant_bbox_xyxy,
        transformed_current_bbox,
        previous_full.shape[1],
        previous_full.shape[0],
        pad_ratio=args.pad_ratio,
        min_pad_px=args.min_pad_px,
    )

    previous_stabilized = crop_image(previous_full, crop_rect_xyxy)
    current_stabilized_tag = crop_image(current_full_tag_aligned, crop_rect_xyxy)
    previous_mask_crop = crop_image(previous_mask_full.astype(np.uint8), crop_rect_xyxy) > 0
    current_mask_tag_crop = crop_image(current_mask_tag_aligned_full.astype(np.uint8), crop_rect_xyxy) > 0
    raw_current_crop = load_bgr_image(current.image_path)
    raw_current_resized = resize_like(previous_stabilized, raw_current_crop)
    current_stabilized_mask, current_mask_refined, mask_cc, mask_warp = refine_with_mask_ecc(
        previous_mask_crop,
        current_mask_tag_crop,
        current_stabilized_tag,
    )

    scores = {
        "naive_resized_edge_corr": round(compute_edge_correlation(previous_stabilized, raw_current_resized), 4),
        "tag_aligned_edge_corr": round(compute_edge_correlation(previous_stabilized, current_stabilized_tag), 4),
        "tag_plus_mask_edge_corr": round(compute_edge_correlation(previous_stabilized, current_stabilized_mask), 4),
        "tag_aligned_mask_iou": round(compute_mask_iou(previous_mask_crop, current_mask_tag_crop), 4),
        "tag_plus_mask_iou": round(compute_mask_iou(previous_mask_crop, current_mask_refined), 4),
        "mask_ecc_cc": None if mask_cc is None else round(mask_cc, 5),
    }

    stabilized_history_dir = output_dir / "stabilized_history"
    save_image(stabilized_history_dir / f"{previous.date}.jpg", previous_stabilized)
    save_image(stabilized_history_dir / f"{current.date}.jpg", current_stabilized_mask)
    save_image(output_dir / "previous_reference_crop.jpg", previous_stabilized)
    save_image(output_dir / "current_raw_history_crop.jpg", raw_current_crop)
    save_image(output_dir / "current_raw_resized_to_previous.jpg", raw_current_resized)
    save_image(output_dir / "current_tag_aligned_crop.jpg", current_stabilized_tag)
    save_image(output_dir / "current_tag_plus_mask_crop.jpg", current_stabilized_mask)
    save_image(output_dir / "overlay_raw_resized.jpg", make_overlay(previous_stabilized, raw_current_resized))
    save_image(output_dir / "overlay_tag_aligned.jpg", make_overlay(previous_stabilized, current_stabilized_tag))
    save_image(output_dir / "overlay_tag_plus_mask.jpg", make_overlay(previous_stabilized, current_stabilized_mask))
    save_image(output_dir / "previous_mask_crop.jpg", previous_mask_crop.astype(np.uint8) * 255)
    save_image(output_dir / "current_tag_aligned_mask_crop.jpg", current_mask_tag_crop.astype(np.uint8) * 255)
    save_image(output_dir / "current_tag_plus_mask_mask_crop.jpg", current_mask_refined.astype(np.uint8) * 255)

    comparison_panel = make_labeled_panel(
        [
            ("previous stabilized", previous_stabilized),
            ("current raw resized", raw_current_resized),
            ("current tag aligned", current_stabilized_tag),
            ("current tag+mask", current_stabilized_mask),
        ]
    )
    comparison_panel.save(output_dir / "comparison_panel.jpg", quality=95)

    animation_frames = [
        to_pil(previous_stabilized),
        to_pil(current_stabilized_mask),
    ]
    animation_frames[0].save(
        output_dir / "blink_previous_vs_current.gif",
        save_all=True,
        append_images=animation_frames[1:],
        duration=750,
        loop=0,
    )

    report = {
        "plant_id": args.plant_id,
        "dates": {
            "previous": previous.date,
            "current": current.date,
        },
        "inputs": {
            "previous_history_image": str(previous.image_path),
            "current_history_image": str(current.image_path),
            "previous_reference_image": str(previous.reference_image_path),
            "current_reference_image": str(current.reference_image_path),
            "previous_matches_json": str(previous.matches_path),
            "current_matches_json": str(current.matches_path),
        },
        "geometry": {
            "previous_tag_points": previous.tag_points.round(3).tolist(),
            "current_tag_points": current.tag_points.round(3).tolist(),
            "previous_plant_bbox_xyxy": previous.plant_bbox_xyxy.round(3).tolist(),
            "current_plant_bbox_xyxy": current.plant_bbox_xyxy.round(3).tolist(),
            "transformed_current_plant_bbox_xyxy": transformed_current_bbox.round(3).tolist(),
            "stabilized_crop_rect_xyxy": list(crop_rect_xyxy),
            "previous_mask_selected_rank": int(previous_mask_detection.get("rank", 0)),
            "current_mask_selected_rank": int(current_mask_detection.get("rank", 0)),
            "tag_rigid_current_to_previous": tag_rigid.round(6).tolist(),
            "mask_euclidean_after_tag_alignment": None if mask_warp is None else mask_warp.round(6).tolist(),
        },
        "scores": scores,
        "outputs": {
            "stabilized_history_dir": str(stabilized_history_dir),
            "comparison_panel": str(output_dir / "comparison_panel.jpg"),
            "overlay_tag_plus_mask": str(output_dir / "overlay_tag_plus_mask.jpg"),
            "blink_gif": str(output_dir / "blink_previous_vs_current.gif"),
        },
        "notes": [
            "AprilTag corners are used as the primary registration anchor between days.",
            "A shared crop is chosen from the union of the previous plant bbox and the transformed current bbox.",
            "After rigid tag alignment, plant masks are re-segmented with SAM3 and used for an additional euclidean-only refinement.",
            "Only rotation + translation are allowed in both stages; scale and shear are not used.",
        ],
    }
    (output_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary_lines = [
        f"plant_id: {args.plant_id}",
        f"previous date: {previous.date}",
        f"current date: {current.date}",
        f"naive resized edge corr: {scores['naive_resized_edge_corr']}",
        f"tag aligned edge corr: {scores['tag_aligned_edge_corr']}",
        f"tag+mask edge corr: {scores['tag_plus_mask_edge_corr']}",
        f"tag aligned mask IoU: {scores['tag_aligned_mask_iou']}",
        f"tag+mask IoU: {scores['tag_plus_mask_iou']}",
        f"mask ECC correlation coefficient: {scores['mask_ecc_cc']}",
        "",
        "recommended files to inspect:",
        f"- comparison_panel.jpg : raw crop, tag alignment, mask refinement side by side",
        f"- overlay_tag_plus_mask.jpg : previous/current overlap check",
        f"- blink_previous_vs_current.gif : flicker check for stabilized history",
        f"- stabilized_history\\{previous.date}.jpg and stabilized_history\\{current.date}.jpg : saved history images",
        f"- previous_mask_crop.jpg / current_tag_plus_mask_mask_crop.jpg : mask-based refinement check",
        "",
        "quick read:",
        "- naive raw crop is not in a comparable frame, so history flickers strongly",
        "- tag-based rigid alignment stabilizes pot and tag positions first",
        "- plant mask refinement then nudges only rotation + translation using the plant silhouette",
        "",
        "outputs:",
        f"- {output_dir}",
    ]
    (output_dir / "README.txt").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")

    print(f"saved experiment outputs to: {output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
