#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from raspberrypi.sam3_find_plant_centers import (
    build_result_items,
    clear_sam3_decoder_device_cache,
    load_image,
    resolve_device,
    save_mask_overlay,
)


DEFAULT_SAM3_ROOT = Path(r"C:\Web_image\sam3")
DEFAULT_CHECKPOINT_PATH = Path(r"C:\Web_image\models\sam3\sam3.pt")
MIN_PLANT_BASE_OVERLAP_RATIO = 0.02
MIN_PLANT_MASK_COVERAGE_RATIO = 0.02
MIN_POTTED_MASK_COVERAGE_RATIO = 0.02


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Match AprilTag detections to SAM3 potted-plant masks using tag-bbox overlap."
    )
    parser.add_argument("--image", type=Path, required=True, help="Reference image for SAM3 masks")
    parser.add_argument(
        "--apriltag-image",
        type=Path,
        action="append",
        dest="apriltag_images",
        help="Optional image used for AprilTag detection. Can be repeated. Defaults to --image.",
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
        "--top-k",
        type=int,
        default=20,
        help="Maximum number of potted-plant detections to keep (default: 20)",
    )
    parser.add_argument(
        "--confidence-threshold",
        type=float,
        default=0.5,
        help="Minimum SAM3 confidence threshold (default: 0.5)",
    )
    parser.add_argument(
        "--json-output",
        type=Path,
        help="Optional path to save match results JSON",
    )
    parser.add_argument(
        "--combined-output",
        type=Path,
        help="Optional path to save semantic-mask + AprilTag combined visualization",
    )
    parser.add_argument(
        "--mask-overlay-output",
        type=Path,
        help="Optional path to save the semantic mask overlay alone",
    )
    return parser.parse_args()


def detect_apriltags(image_path: Path) -> list[dict[str, Any]]:
    img = cv2.imread(str(image_path))
    if img is None:
        raise FileNotFoundError(f"failed to read image: {image_path}")
    detector = cv2.aruco.ArucoDetector(
        cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_36h11),
        cv2.aruco.DetectorParameters(),
    )
    corners, ids, _ = detector.detectMarkers(img)
    detections: list[dict[str, Any]] = []
    if ids is None:
        return detections
    for pts, tag_id in zip(corners, ids.flatten()):
        points = pts.reshape(-1, 2)
        area_px = abs(cv2.contourArea(points.astype(np.float32)))
        center_xy = [float(points[:, 0].mean()), float(points[:, 1].mean())]
        left = int(np.floor(points[:, 0].min()))
        top = int(np.floor(points[:, 1].min()))
        right = int(np.ceil(points[:, 0].max())) + 1
        bottom = int(np.ceil(points[:, 1].max())) + 1
        detections.append(
            {
                "tag_id": int(tag_id),
                "plant_id": f"plant-{int(tag_id) + 1:03d}",
                "area_px": round(float(area_px), 1),
                "center_xy": [round(center_xy[0], 1), round(center_xy[1], 1)],
                "bbox_xyxy": [left, top, right, bottom],
                "bbox_area_px": int(max(1, right - left) * max(1, bottom - top)),
                "points": [[int(round(x)), int(round(y))] for x, y in points],
                "source_image": str(image_path.resolve()),
            }
        )
    return detections


def union_apriltags(apriltag_images: list[Path]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    all_detections: list[dict[str, Any]] = []
    best_by_tag_id: dict[int, dict[str, Any]] = {}
    for image_path in apriltag_images:
        for detection in detect_apriltags(image_path):
            all_detections.append(detection)
            tag_id = int(detection["tag_id"])
            current = best_by_tag_id.get(tag_id)
            if current is None or float(detection["area_px"]) > float(current["area_px"]):
                best_by_tag_id[tag_id] = detection
    selected = [best_by_tag_id[tag_id] for tag_id in sorted(best_by_tag_id)]
    return selected, all_detections


def run_sam3_masks(
    image_path: Path,
    sam3_root: Path,
    checkpoint_path: Path,
    device_name: str,
    confidence_threshold: float,
    top_k: int,
    prompt: str,
) -> tuple[Image.Image, list[dict[str, Any]], list[np.ndarray]]:
    try:
        import torch
    except ModuleNotFoundError as exc:
        raise RuntimeError("torch is not installed for this Python interpreter") from exc

    from sam3 import build_sam3_image_model
    from sam3.model.sam3_image_processor import Sam3Processor

    image = load_image(image_path)
    image_array = np.asarray(image)
    bpe_path = sam3_root / "assets" / "bpe_simple_vocab_16e6.txt.gz"
    if not bpe_path.is_file():
        raise FileNotFoundError(f"BPE vocab not found: {bpe_path}")

    if device_name == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        autocast_context = torch.autocast(device_type="cuda", dtype=torch.bfloat16)
    else:
        autocast_context = nullcontext()

    with torch.inference_mode(), autocast_context:
        model = build_sam3_image_model(
            bpe_path=str(bpe_path),
            checkpoint_path=str(checkpoint_path),
            device=device_name,
            load_from_HF=False,
        )
        clear_sam3_decoder_device_cache(model, device_name)
        processor = Sam3Processor(
            model,
            device=device_name,
            confidence_threshold=confidence_threshold,
        )
        state = processor.set_image(image)
        state = processor.set_text_prompt(prompt=prompt, state=state)

    detections, masks = build_result_items(
        image_array=image_array,
        boxes=state["boxes"],
        scores=state["scores"],
        masks=state["masks"],
        center_mode="mask",
        top_k=top_k,
        image_width=image.width,
        image_height=image.height,
        texture_window_size=31,
    )
    return image, detections, masks


def bbox_overlap_metrics(box_a: list[float], box_b: list[float]) -> dict[str, float]:
    ax0, ay0, ax1, ay1 = [float(v) for v in box_a]
    bx0, by0, bx1, by1 = [float(v) for v in box_b]
    inter_left = max(ax0, bx0)
    inter_top = max(ay0, by0)
    inter_right = min(ax1, bx1)
    inter_bottom = min(ay1, by1)
    inter_width = max(0.0, inter_right - inter_left)
    inter_height = max(0.0, inter_bottom - inter_top)
    overlap_area = inter_width * inter_height
    area_a = max(1.0, (ax1 - ax0) * (ay1 - ay0))
    area_b = max(1.0, (bx1 - bx0) * (by1 - by0))
    union_area = max(1.0, area_a + area_b - overlap_area)
    return {
        "overlap_area": round(overlap_area, 1),
        "iou": round(overlap_area / union_area, 4),
        "box_a_coverage": round(overlap_area / area_a, 4),
        "box_b_coverage": round(overlap_area / area_b, 4),
    }


def build_ranked_mask_map(
    detections: list[dict[str, Any]],
    masks: list[np.ndarray],
) -> dict[int, np.ndarray]:
    return {
        int(det["rank"]): np.asarray(mask, dtype=bool)
        for det, mask in zip(detections, masks)
    }


def build_plant_base_weight_map(
    plant_mask: np.ndarray,
) -> np.ndarray:
    ys, xs = np.nonzero(plant_mask)
    if len(xs) == 0:
        return np.zeros_like(plant_mask, dtype=np.float32)

    center_x = float(xs.mean())
    min_y = float(ys.min())
    max_y = float(ys.max())
    mask_width = max(1.0, float(xs.max() - xs.min()))
    mask_height = max(1.0, max_y - min_y)

    yy, xx = np.indices(plant_mask.shape, dtype=np.float32)
    sigma_x = max(12.0, mask_width * 0.2)
    x_weight = np.exp(-((xx - center_x) ** 2) / (2.0 * sigma_x * sigma_x))

    lower_start_y = min_y + mask_height * 0.35
    y_weight = np.clip((yy - lower_start_y) / max(1.0, max_y - lower_start_y), 0.0, 1.0)

    weight_map = x_weight * y_weight
    return np.where(plant_mask, weight_map, 0.0).astype(np.float32)


def build_mask_upper_weight_map(mask: np.ndarray) -> np.ndarray:
    ys, _xs = np.nonzero(mask)
    if len(ys) == 0:
        return np.zeros_like(mask, dtype=np.float32)

    min_y = float(ys.min())
    max_y = float(ys.max())
    yy, _xx = np.indices(mask.shape, dtype=np.float32)
    y_weight = np.clip((max_y - yy) / max(1.0, max_y - min_y), 0.0, 1.0)
    return np.where(mask, y_weight, 0.0).astype(np.float32)


def build_mask_lower_region(mask: np.ndarray, *, top_cut_ratio: float) -> np.ndarray:
    ys, _xs = np.nonzero(mask)
    if len(ys) == 0:
        return np.zeros_like(mask, dtype=bool)

    min_y = float(ys.min())
    max_y = float(ys.max())
    cut_y = min_y + (max_y - min_y) * float(top_cut_ratio)
    yy, _xx = np.indices(mask.shape)
    return mask & (yy >= cut_y)


def bridge_overlap_score_metrics(
    pot_mask: np.ndarray,
    potted_mask: np.ndarray,
) -> dict[str, float]:
    overlap_mask = pot_mask & potted_mask
    overlap_px = int(overlap_mask.sum())
    pot_area = int(pot_mask.sum())
    potted_area = int(potted_mask.sum())
    union_px = max(1, pot_area + potted_area - overlap_px)
    pot_upper_weight = build_mask_upper_weight_map(pot_mask)
    potted_lower_weight = build_plant_base_weight_map(potted_mask)
    weighted_map = pot_upper_weight * potted_lower_weight
    weighted_score = float(weighted_map[overlap_mask].sum())
    potted_weight_total = float(potted_lower_weight.sum())
    return {
        "overlap_px": overlap_px,
        "iou": round(overlap_px / union_px, 4),
        "pot_coverage": round(overlap_px / max(1, pot_area), 4),
        "potted_coverage": round(overlap_px / max(1, potted_area), 4),
        "bridge_overlap_score": round(weighted_score, 2),
        "bridge_overlap_ratio": round(weighted_score / max(1e-6, potted_weight_total), 4),
    }


def mask_overlap_metrics(
    pot_mask: np.ndarray,
    plant_mask: np.ndarray,
    base_weight_map: np.ndarray,
) -> dict[str, float]:
    overlap_mask = pot_mask & plant_mask
    overlap_px = int(overlap_mask.sum())
    pot_area = int(pot_mask.sum())
    plant_area = int(plant_mask.sum())
    union_px = max(1, pot_area + plant_area - overlap_px)
    base_overlap_score = float(base_weight_map[overlap_mask].sum())
    base_weight_total = float(base_weight_map.sum())
    return {
        "overlap_px": overlap_px,
        "iou": round(overlap_px / union_px, 4),
        "potted_coverage": round(overlap_px / max(1, pot_area), 4),
        "plant_coverage": round(overlap_px / max(1, plant_area), 4),
        "base_overlap_score": round(base_overlap_score, 2),
        "base_overlap_ratio": round(base_overlap_score / max(1e-6, base_weight_total), 4),
    }


def match_plants_to_potted(
    tag_matches: list[dict[str, Any]],
    plant_detections: list[dict[str, Any]],
    plant_masks: list[np.ndarray],
    pot_detections: list[dict[str, Any]],
    pot_masks: list[np.ndarray],
) -> list[dict[str, Any]]:
    plant_masks_by_rank = build_ranked_mask_map(plant_detections, plant_masks)
    pot_masks_by_rank = build_ranked_mask_map(pot_detections, pot_masks)
    pot_detections_by_rank = {int(detection["rank"]): detection for detection in pot_detections}
    results: list[dict[str, Any]] = []

    def rank_plant_candidates(potted_detection: dict[str, Any]) -> list[dict[str, Any]]:
        potted_rank = int(potted_detection["rank"])
        potted_mask = pot_masks_by_rank.get(potted_rank)
        if potted_mask is None:
            return []
        potted_bbox = potted_detection["bbox_xyxy"]
        plant_candidates: list[dict[str, Any]] = []
        for plant in plant_detections:
            plant_rank = int(plant["rank"])
            plant_mask = plant_masks_by_rank.get(plant_rank)
            if plant_mask is None:
                continue
            base_weight_map = build_plant_base_weight_map(plant_mask=plant_mask)
            metrics = mask_overlap_metrics(
                pot_mask=potted_mask,
                plant_mask=plant_mask,
                base_weight_map=base_weight_map,
            )
            if metrics["overlap_px"] <= 0:
                continue
            bbox_metrics = bbox_overlap_metrics(potted_bbox, plant["bbox_xyxy"])
            plant_candidates.append(
                {
                    "rank": plant_rank,
                    "mask_overlap_px": metrics["overlap_px"],
                    "mask_iou": metrics["iou"],
                    "potted_mask_coverage": metrics["potted_coverage"],
                    "plant_mask_coverage": metrics["plant_coverage"],
                    "base_overlap_score": metrics["base_overlap_score"],
                    "base_overlap_ratio": metrics["base_overlap_ratio"],
                    "bbox_overlap_area": bbox_metrics["overlap_area"],
                    "bbox_iou": bbox_metrics["iou"],
                }
            )
        plant_candidates.sort(
            key=lambda item: (
                float(item["base_overlap_ratio"]),
                float(item["base_overlap_score"]),
                float(item["mask_overlap_px"]),
                float(item["potted_mask_coverage"]),
                float(item["mask_iou"]),
                -int(item["rank"]),
            ),
            reverse=True,
        )
        return plant_candidates

    def select_plant_candidate(plant_candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
        return next(
            (
                item
                for item in plant_candidates
                if float(item["base_overlap_ratio"]) >= MIN_PLANT_BASE_OVERLAP_RATIO
                or (
                    float(item["plant_mask_coverage"]) >= MIN_PLANT_MASK_COVERAGE_RATIO
                    and float(item["potted_mask_coverage"]) >= MIN_POTTED_MASK_COVERAGE_RATIO
                )
            ),
            None,
        )

    for tag in tag_matches:
        potted_detection = tag.get("matched_detection")
        if not isinstance(potted_detection, dict):
            results.append(
                {
                    **tag,
                    "matched_plant_rank": None,
                    "matched_plant_detection": None,
                    "plant_overlap_candidates": [],
                }
            )
            continue
        potted_rank = int(potted_detection["rank"])
        if pot_masks_by_rank.get(potted_rank) is None:
            results.append(
                {
                    **tag,
                    "matched_plant_rank": None,
                    "matched_plant_detection": None,
                    "plant_overlap_candidates": [],
                }
            )
            continue
        plant_candidates = rank_plant_candidates(potted_detection)
        matched_plant_candidate = select_plant_candidate(plant_candidates)
        original_potted_rank = potted_rank
        if matched_plant_candidate is None:
            for potted_candidate in tag.get("pot_to_potted_candidates", []):
                if not isinstance(potted_candidate, dict):
                    continue
                candidate_rank = int(potted_candidate.get("rank") or 0)
                if candidate_rank == original_potted_rank:
                    continue
                candidate_detection = pot_detections_by_rank.get(candidate_rank)
                if candidate_detection is None:
                    continue
                candidate_plant_candidates = rank_plant_candidates(candidate_detection)
                candidate_plant_match = select_plant_candidate(candidate_plant_candidates)
                if candidate_plant_match is None:
                    continue
                potted_rank = candidate_rank
                potted_detection = candidate_detection
                plant_candidates = candidate_plant_candidates
                matched_plant_candidate = candidate_plant_match
                break
        matched_plant_rank = matched_plant_candidate["rank"] if matched_plant_candidate else None
        matched_plant_detection = next(
            (plant for plant in plant_detections if int(plant["rank"]) == matched_plant_rank),
            None,
        )
        results.append(
            {
                **tag,
                "matched_rank": potted_rank,
                "matched_detection": potted_detection,
                "plant_overlap_candidates": plant_candidates,
                "matched_plant_rank": matched_plant_rank,
                "matched_plant_detection": matched_plant_detection,
            }
        )
    return results


def match_pots_to_potted(
    tag_matches: list[dict[str, Any]],
    potted_detections: list[dict[str, Any]],
    potted_masks: list[np.ndarray],
    pot_detections: list[dict[str, Any]],
    pot_masks: list[np.ndarray],
) -> list[dict[str, Any]]:
    potted_masks_by_rank = build_ranked_mask_map(potted_detections, potted_masks)
    pot_masks_by_rank = build_ranked_mask_map(pot_detections, pot_masks)
    results: list[dict[str, Any]] = []
    for tag in tag_matches:
        pot_detection = tag.get("matched_detection")
        if not isinstance(pot_detection, dict):
            results.append(
                {
                    **tag,
                    "matched_pot_rank": None,
                    "matched_pot_detection": None,
                    "pot_mask_overlap_candidates": tag.get("mask_overlap_candidates", []),
                    "pot_to_potted_candidates": [],
                    "matched_rank": None,
                    "matched_detection": None,
                    "mask_overlap_candidates": [],
                }
            )
            continue

        pot_rank = int(pot_detection["rank"])
        pot_mask = pot_masks_by_rank.get(pot_rank)
        if pot_mask is None:
            results.append(
                {
                    **tag,
                    "matched_pot_rank": pot_rank,
                    "matched_pot_detection": pot_detection,
                    "pot_mask_overlap_candidates": tag.get("mask_overlap_candidates", []),
                    "pot_to_potted_candidates": [],
                    "matched_rank": None,
                    "matched_detection": None,
                    "mask_overlap_candidates": [],
                }
            )
            continue

        potted_candidates: list[dict[str, Any]] = []
        for potted in potted_detections:
            potted_rank = int(potted["rank"])
            potted_mask = potted_masks_by_rank.get(potted_rank)
            if potted_mask is None:
                continue
            metrics = bridge_overlap_score_metrics(pot_mask=pot_mask, potted_mask=potted_mask)
            if metrics["overlap_px"] <= 0:
                continue
            bbox_metrics = bbox_overlap_metrics(pot_detection["bbox_xyxy"], potted["bbox_xyxy"])
            potted_candidates.append(
                {
                    "rank": potted_rank,
                    "overlap_px": metrics["overlap_px"],
                    "mask_iou": metrics["iou"],
                    "pot_mask_coverage": metrics["pot_coverage"],
                    "potted_mask_coverage": metrics["potted_coverage"],
                    "bridge_overlap_score": metrics["bridge_overlap_score"],
                    "bridge_overlap_ratio": metrics["bridge_overlap_ratio"],
                    "bbox_overlap_area": bbox_metrics["overlap_area"],
                    "bbox_iou": bbox_metrics["iou"],
                }
            )
        potted_candidates.sort(
            key=lambda item: (
                float(item["bridge_overlap_ratio"]),
                float(item["bridge_overlap_score"]),
                float(item["overlap_px"]),
                float(item["potted_mask_coverage"]),
                float(item["mask_iou"]),
                -int(item["rank"]),
            ),
            reverse=True,
        )
        potted_rank = potted_candidates[0]["rank"] if potted_candidates else None
        potted_detection = next(
            (potted for potted in potted_detections if int(potted["rank"]) == potted_rank),
            None,
        )
        results.append(
            {
                **tag,
                "matched_pot_rank": pot_rank,
                "matched_pot_detection": pot_detection,
                "pot_mask_overlap_candidates": tag.get("mask_overlap_candidates", []),
                "pot_to_potted_candidates": potted_candidates,
                "mask_overlap_candidates": potted_candidates,
                "matched_rank": potted_rank,
                "matched_detection": potted_detection,
            }
        )
    return results


def match_tags_to_masks(
    tag_detections: list[dict[str, Any]],
    pot_detections: list[dict[str, Any]],
    masks: list[np.ndarray],
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for tag in tag_detections:
        cx, cy = tag["center_xy"]
        x = int(round(float(cx)))
        y = int(round(float(cy)))
        left, top, right, bottom = [int(value) for value in tag["bbox_xyxy"]]
        overlap_candidates: list[dict[str, Any]] = []
        containing_ranks: list[int] = []
        for det, mask in zip(pot_detections, masks):
            yy = max(0, min(mask.shape[0] - 1, y))
            xx = max(0, min(mask.shape[1] - 1, x))
            if bool(mask[yy, xx]):
                containing_ranks.append(int(det["rank"]))
            clip_left = max(0, min(mask.shape[1], left))
            clip_top = max(0, min(mask.shape[0], top))
            clip_right = max(clip_left + 1, min(mask.shape[1], right))
            clip_bottom = max(clip_top + 1, min(mask.shape[0], bottom))
            overlap_px = int(mask[clip_top:clip_bottom, clip_left:clip_right].sum())
            if overlap_px <= 0:
                continue
            bbox_area_px = max(1, (clip_right - clip_left) * (clip_bottom - clip_top))
            overlap_candidates.append(
                {
                    "rank": int(det["rank"]),
                    "overlap_px": overlap_px,
                    "bbox_overlap_ratio": round(overlap_px / bbox_area_px, 4),
                    "mask_area_px": int(mask.sum()),
                    "mask_coverage_ratio": round(overlap_px / max(1, int(mask.sum())), 4),
                }
            )
        overlap_candidates.sort(
            key=lambda item: (
                int(item["overlap_px"]),
                float(item["bbox_overlap_ratio"]),
                -int(item["rank"]),
            ),
            reverse=True,
        )
        primary_rank = overlap_candidates[0]["rank"] if overlap_candidates else None
        primary_detection = next((det for det in pot_detections if det["rank"] == primary_rank), None)
        matches.append(
            {
                **tag,
                "mask_ranks_containing_center": containing_ranks,
                "mask_overlap_candidates": overlap_candidates,
                "matched_rank": primary_rank,
                "matched_detection": primary_detection,
            }
        )
    return matches


def match_tags_to_pot_masks(
    tag_detections: list[dict[str, Any]],
    pot_detections: list[dict[str, Any]],
    pot_masks: list[np.ndarray],
) -> list[dict[str, Any]]:
    lower_pot_masks = [
        build_mask_lower_region(np.asarray(mask, dtype=bool), top_cut_ratio=0.2)
        for mask in pot_masks
    ]
    return match_tags_to_masks(tag_detections, pot_detections, lower_pot_masks)


def save_combined_overlay(
    image: Image.Image,
    pot_detections: list[dict[str, Any]],
    masks: list[np.ndarray],
    tag_matches: list[dict[str, Any]],
    output_path: Path,
) -> None:
    temp_mask_path = output_path.with_name(f".{output_path.stem}_maskbase{output_path.suffix}")
    save_mask_overlay(image, pot_detections, masks, temp_mask_path)
    base = Image.open(temp_mask_path).convert("RGB")
    temp_mask_path.unlink(missing_ok=True)
    draw = ImageDraw.Draw(base)
    font = ImageFont.load_default()

    for tag in tag_matches:
        points = [tuple(point) for point in tag["points"]]
        left, top, right, bottom = [int(value) for value in tag["bbox_xyxy"]]
        draw.rectangle((left, top, right, bottom), outline="cyan", width=6)
        draw.line(points + [points[0]], fill="lime", width=12)
        matched_plant = tag.get("matched_plant_detection")
        if isinstance(matched_plant, dict):
            px0, py0, px1, py1 = [int(round(value)) for value in matched_plant["bbox_xyxy"]]
            draw.rectangle((px0, py0, px1, py1), outline="orange", width=6)
        x = left
        y = max(0, top - 42)
        if tag["mask_overlap_candidates"]:
            top_match = tag["mask_overlap_candidates"][0]
            match_text = f"#{top_match['rank']} ov={top_match['overlap_px']}"
        else:
            match_text = "none"
        if tag.get("matched_plant_rank") is not None:
            plant_candidate = (tag.get("plant_overlap_candidates") or [{}])[0]
            plant_text = (
                f"#{tag['matched_plant_rank']}"
                f" base={plant_candidate.get('base_overlap_ratio', 0)}"
                f" ov={plant_candidate.get('mask_overlap_px', 0)}"
            )
            label = f"{tag['plant_id']} -> pot {match_text} / plant {plant_text}"
        else:
            label = f"{tag['plant_id']} -> pot {match_text} / plant none"
        draw.rectangle((x, y, x + max(280, 8 * len(label)), y + 36), fill="black")
        draw.text((x + 6, y + 6), label, fill="lime", font=font)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    base.save(output_path, quality=92)


def main() -> int:
    args = parse_args()
    image_path = args.image.expanduser().resolve()
    apriltag_images = (
        [path.expanduser().resolve() for path in args.apriltag_images]
        if args.apriltag_images
        else [image_path]
    )
    sam3_root = args.sam3_root.expanduser().resolve()
    checkpoint_path = args.checkpoint.expanduser().resolve()
    json_output_path = args.json_output.expanduser().resolve() if args.json_output else None
    combined_output_path = args.combined_output.expanduser().resolve() if args.combined_output else None
    mask_overlay_output_path = (
        args.mask_overlay_output.expanduser().resolve() if args.mask_overlay_output else None
    )

    if not image_path.is_file():
        print(f"image not found: {image_path}", file=sys.stderr)
        return 2
    for apriltag_image in apriltag_images:
        if not apriltag_image.is_file():
            print(f"apriltag image not found: {apriltag_image}", file=sys.stderr)
            return 2
    if not sam3_root.is_dir():
        print(f"SAM 3 root not found: {sam3_root}", file=sys.stderr)
        return 2
    if not checkpoint_path.is_file():
        print(f"checkpoint not found: {checkpoint_path}", file=sys.stderr)
        return 2

    device_name = resolve_device(args.device)
    image, pot_detections, masks = run_sam3_masks(
        image_path=image_path,
        sam3_root=sam3_root,
        checkpoint_path=checkpoint_path,
        device_name=device_name,
        confidence_threshold=args.confidence_threshold,
        top_k=args.top_k,
        prompt="potted plant",
    )
    _, raw_pot_detections, raw_pot_masks = run_sam3_masks(
        image_path=image_path,
        sam3_root=sam3_root,
        checkpoint_path=checkpoint_path,
        device_name=device_name,
        confidence_threshold=args.confidence_threshold,
        top_k=args.top_k,
        prompt="pot",
    )
    _, plant_detections, plant_masks = run_sam3_masks(
        image_path=image_path,
        sam3_root=sam3_root,
        checkpoint_path=checkpoint_path,
        device_name=device_name,
        confidence_threshold=args.confidence_threshold,
        top_k=args.top_k,
        prompt="plant",
    )
    tag_detections, all_tag_detections = union_apriltags(apriltag_images)
    matches = match_tags_to_pot_masks(tag_detections, raw_pot_detections, raw_pot_masks)
    matches = match_pots_to_potted(
        matches,
        pot_detections,
        masks,
        raw_pot_detections,
        raw_pot_masks,
    )
    matches = match_plants_to_potted(
        matches,
        plant_detections,
        plant_masks,
        pot_detections,
        masks,
    )

    if mask_overlay_output_path is not None:
        save_mask_overlay(image, pot_detections, masks, mask_overlay_output_path)
    if combined_output_path is not None:
        save_combined_overlay(image, pot_detections, masks, matches, combined_output_path)

    result = {
        "reference_image": str(image_path),
        "apriltag_images": [str(path) for path in apriltag_images],
        "device": device_name,
        "prompt": "potted plant",
        "tag_count": len(tag_detections),
        "pot_count": len(pot_detections),
        "raw_pot_count": len(raw_pot_detections),
        "plant_count": len(plant_detections),
        "tags": matches,
        "all_tag_detections": all_tag_detections,
        "pot_detections": raw_pot_detections,
        "potted_plant_detections": pot_detections,
        "plant_detections": plant_detections,
    }
    if json_output_path is not None:
        json_output_path.parent.mkdir(parents=True, exist_ok=True)
        json_output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
