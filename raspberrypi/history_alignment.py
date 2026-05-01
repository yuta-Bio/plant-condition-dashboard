from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from raspberrypi.match_apriltag_potted_plants import run_sam3_masks
from raspberrypi.sam3_find_plant_centers import resolve_device


DEFAULT_SAM3_ROOT = Path(r"C:\Web_image\sam3")
DEFAULT_CHECKPOINT_PATH = Path(r"C:\Web_image\models\sam3\sam3.pt")
MIN_FINAL_EDGE_CORR = 0.3
MIN_FINAL_MASK_IOU = 0.9
MAX_FINAL_ROTATION_DEG = 25.0


def load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected object json: {path}")
    return payload


def resolve_path(path_text: str, relative_to: Path) -> Path:
    path = Path(path_text).expanduser()
    return path if path.is_absolute() else (relative_to / path).resolve()


def find_tag_points(matches_path: Path, *, plant_id: str, tag_id: int) -> np.ndarray:
    matches_payload = load_json(matches_path)
    for tag in matches_payload.get("tags", []):
        if not isinstance(tag, dict):
            continue
        if str(tag.get("plant_id", "")).strip() == plant_id and int(tag.get("tag_id", -1)) == tag_id:
            return np.asarray(tag["points"], dtype=np.float32)
    raise KeyError(f"tag entry not found for {plant_id=} {tag_id=}")


def estimate_tag_rigid_transform(current_points: np.ndarray, previous_points: np.ndarray) -> np.ndarray:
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
    return np.asarray(
        [
            [rotation[0, 0], rotation[0, 1], translation[0]],
            [rotation[1, 0], rotation[1, 1], translation[1]],
        ],
        dtype=np.float32,
    )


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


def preprocess_for_ecc(image: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    grad_x = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    grad_y = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    magnitude = cv2.magnitude(grad_x, grad_y)
    return cv2.normalize(magnitude, None, 0.0, 1.0, cv2.NORM_MINMAX)


def preprocess_binary_mask(mask: np.ndarray) -> np.ndarray:
    mask_u8 = mask.astype(np.uint8) * 255
    mask_u8 = cv2.GaussianBlur(mask_u8, (5, 5), 0)
    return mask_u8.astype(np.float32) / 255.0


def build_mask_alignment_focus_mask(mask: np.ndarray) -> np.ndarray:
    mask_u8 = mask.astype(np.uint8) * 255
    kernel_size = max(9, int(round(max(mask.shape) * 0.03)))
    if kernel_size % 2 == 0:
        kernel_size += 1
    kernel = np.ones((kernel_size, kernel_size), dtype=np.uint8)
    dilated = cv2.dilate(mask_u8, kernel, iterations=1)
    if dilated.max() == 0:
        dilated[:] = 255
    return dilated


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


def warp_to_homogeneous(warp: np.ndarray) -> np.ndarray:
    return np.vstack([warp.astype(np.float32), np.asarray([0.0, 0.0, 1.0], dtype=np.float32)])


def rotation_degrees_from_warp(warp: np.ndarray) -> float:
    return float(math.degrees(math.atan2(float(warp[1, 0]), float(warp[0, 0]))))


def crop_image(image: np.ndarray, rect_xyxy: tuple[int, int, int, int]) -> np.ndarray:
    x1, y1, x2, y2 = rect_xyxy
    return image[y1:y2, x1:x2].copy()


def crop_image_with_padding(
    image: np.ndarray,
    rect_xyxy: tuple[int, int, int, int],
    *,
    fill_value: int | tuple[int, int, int],
) -> np.ndarray:
    x1, y1, x2, y2 = rect_xyxy
    target_width = max(1, x2 - x1)
    target_height = max(1, y2 - y1)

    if image.ndim == 2:
        canvas = np.full((target_height, target_width), fill_value, dtype=image.dtype)
    else:
        channel_count = image.shape[2]
        fill = np.asarray(fill_value, dtype=image.dtype)
        if fill.ndim == 0:
            fill = np.full((channel_count,), fill.item(), dtype=image.dtype)
        canvas = np.empty((target_height, target_width, channel_count), dtype=image.dtype)
        canvas[...] = fill

    src_x1 = max(0, x1)
    src_y1 = max(0, y1)
    src_x2 = min(image.shape[1], x2)
    src_y2 = min(image.shape[0], y2)
    if src_x1 >= src_x2 or src_y1 >= src_y2:
        return canvas

    dst_x1 = src_x1 - x1
    dst_y1 = src_y1 - y1
    dst_x2 = dst_x1 + (src_x2 - src_x1)
    dst_y2 = dst_y1 + (src_y2 - src_y1)
    canvas[dst_y1:dst_y2, dst_x1:dst_x2] = image[src_y1:src_y2, src_x1:src_x2]
    return canvas


def fit_image_to_canvas(
    image: np.ndarray,
    target_size: tuple[int, int],
    *,
    fill_value: int | tuple[int, int, int],
    interpolation: int,
) -> np.ndarray:
    target_width, target_height = target_size
    if target_width <= 0 or target_height <= 0:
        raise ValueError(f"invalid target size: {target_size}")

    source_height, source_width = image.shape[:2]
    if source_width <= 0 or source_height <= 0:
        raise ValueError(f"invalid source image shape: {image.shape}")

    scale = min(target_width / source_width, target_height / source_height)
    resized_width = max(1, int(round(source_width * scale)))
    resized_height = max(1, int(round(source_height * scale)))
    resized = cv2.resize(image, (resized_width, resized_height), interpolation=interpolation)

    if image.ndim == 2:
        canvas = np.full((target_height, target_width), fill_value, dtype=image.dtype)
    else:
        channel_count = image.shape[2]
        fill = np.asarray(fill_value, dtype=image.dtype)
        if fill.ndim == 0:
            fill = np.full((channel_count,), fill.item(), dtype=image.dtype)
        canvas = np.empty((target_height, target_width, channel_count), dtype=image.dtype)
        canvas[...] = fill

    offset_x = (target_width - resized_width) // 2
    offset_y = (target_height - resized_height) // 2
    canvas[offset_y : offset_y + resized_height, offset_x : offset_x + resized_width] = resized
    return canvas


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
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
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


class PlantMaskCache:
    def __init__(
        self,
        *,
        sam3_root: Path = DEFAULT_SAM3_ROOT,
        checkpoint_path: Path = DEFAULT_CHECKPOINT_PATH,
        device: str = "auto",
        confidence_threshold: float = 0.5,
        top_k: int = 20,
    ) -> None:
        self.sam3_root = sam3_root.expanduser().resolve()
        self.checkpoint_path = checkpoint_path.expanduser().resolve()
        self.device_name = resolve_device(device)
        self.confidence_threshold = confidence_threshold
        self.top_k = top_k
        self._cache: dict[Path, tuple[list[dict[str, Any]], list[np.ndarray]]] = {}

    def _load(self, image_path: Path) -> tuple[list[dict[str, Any]], list[np.ndarray]]:
        resolved = image_path.expanduser().resolve()
        cached = self._cache.get(resolved)
        if cached is not None:
            return cached
        _image, detections, masks = run_sam3_masks(
            image_path=resolved,
            sam3_root=self.sam3_root,
            checkpoint_path=self.checkpoint_path,
            device_name=self.device_name,
            confidence_threshold=self.confidence_threshold,
            top_k=self.top_k,
            prompt="plant",
        )
        cached = (detections, [np.asarray(mask, dtype=bool) for mask in masks])
        self._cache[resolved] = cached
        return cached

    def select_mask(
        self,
        *,
        image_path: Path,
        target_bbox_xyxy: np.ndarray,
        target_rank: int,
    ) -> tuple[np.ndarray, dict[str, Any]]:
        detections, masks = self._load(image_path)
        best_index = -1
        best_score = -1.0
        for index, detection in enumerate(detections):
            detection_bbox = np.asarray(detection["bbox_xyxy"], dtype=np.float32)
            score = bbox_iou(target_bbox_xyxy, detection_bbox)
            if int(detection.get("rank", 0)) == target_rank:
                score += 1.0
            if score > best_score:
                best_index = index
                best_score = score
        if best_index < 0:
            raise RuntimeError(f"failed to select plant mask for {image_path}")
        return masks[best_index], detections[best_index]


class HistoryAligner:
    def __init__(self, mask_cache: PlantMaskCache) -> None:
        self.mask_cache = mask_cache

    def align_to_previous_capture(
        self,
        *,
        plant_id: str,
        tag_id: int,
        previous_capture_image_path: Path,
        previous_metadata: dict[str, Any],
        current_full_image_path: Path,
        current_reference_image_path: Path,
        current_tag_points: list[list[float]],
        current_plant_bbox_xyxy: list[int],
        current_matched_plant_rank: int,
    ) -> tuple[Image.Image, dict[str, Any]] | None:
        previous_matches_path = resolve_path(
            str(previous_metadata.get("source_matches_json", "")),
            previous_capture_image_path.parent,
        )
        previous_reference_image_path = resolve_path(
            str(previous_metadata.get("source_reference_image", "")),
            previous_capture_image_path.parent,
        )
        if not previous_matches_path.is_file() or not previous_reference_image_path.is_file():
            return None

        previous_bbox = np.asarray(previous_metadata.get("plant_image_crop_box_xyxy", []), dtype=np.float32)
        if previous_bbox.shape != (4,):
            return None

        previous_tag_points = find_tag_points(previous_matches_path, plant_id=plant_id, tag_id=tag_id)
        current_tag_points_np = np.asarray(current_tag_points, dtype=np.float32)
        tag_rigid = estimate_tag_rigid_transform(current_tag_points_np, previous_tag_points)

        previous_template = cv2.imread(str(previous_capture_image_path), cv2.IMREAD_COLOR)
        current_full = cv2.imread(str(current_full_image_path), cv2.IMREAD_COLOR)
        if previous_template is None or current_full is None:
            return None

        previous_reference = cv2.imread(str(previous_reference_image_path), cv2.IMREAD_COLOR)
        if previous_reference is None:
            return None

        prev_height, prev_width = previous_reference.shape[:2]
        warped_current_full = cv2.warpAffine(
            current_full,
            tag_rigid,
            (prev_width, prev_height),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(255, 255, 255),
        )

        rect = (
            int(round(previous_bbox[0])),
            int(round(previous_bbox[1])),
            int(round(previous_bbox[2])),
            int(round(previous_bbox[3])),
        )
        target_size = (max(1, rect[2] - rect[0]), max(1, rect[3] - rect[1]))
        if previous_template.shape[1] != target_size[0] or previous_template.shape[0] != target_size[1]:
            previous_template = fit_image_to_canvas(
                previous_template,
                target_size,
                fill_value=(255, 255, 255),
                interpolation=cv2.INTER_LINEAR,
            )
        current_tag_crop = crop_image_with_padding(warped_current_full, rect, fill_value=(255, 255, 255))

        previous_mask_full, previous_mask_detection = self.mask_cache.select_mask(
            image_path=previous_reference_image_path,
            target_bbox_xyxy=previous_bbox,
            target_rank=int(previous_metadata.get("matched_plant_rank") or 0),
        )
        current_mask_full, current_mask_detection = self.mask_cache.select_mask(
            image_path=current_reference_image_path,
            target_bbox_xyxy=np.asarray(current_plant_bbox_xyxy, dtype=np.float32),
            target_rank=current_matched_plant_rank,
        )

        warped_current_mask_full = cv2.warpAffine(
            current_mask_full.astype(np.uint8) * 255,
            tag_rigid,
            (prev_width, prev_height),
            flags=cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        ) > 0
        previous_mask_crop = crop_image(previous_mask_full.astype(np.uint8), rect) > 0
        current_mask_tag_crop = crop_image_with_padding(
            warped_current_mask_full.astype(np.uint8),
            rect,
            fill_value=0,
        ) > 0

        current_mask_crop, refined_mask_crop, mask_cc, mask_warp = refine_with_mask_ecc(
            previous_mask_crop,
            current_mask_tag_crop,
            current_tag_crop,
        )

        tag_edge_corr = compute_edge_correlation(previous_template, current_tag_crop)
        mask_edge_corr = compute_edge_correlation(previous_template, current_mask_crop)
        tag_mask_iou = compute_mask_iou(previous_mask_crop, current_mask_tag_crop)
        refined_mask_iou = compute_mask_iou(previous_mask_crop, refined_mask_crop)
        use_mask_refinement = mask_cc is not None and (
            refined_mask_iou >= tag_mask_iou + 0.02
            or (refined_mask_iou >= tag_mask_iou and mask_edge_corr >= tag_edge_corr)
        )

        selected_stage = "tag_plus_mask" if use_mask_refinement else "tag_rigid"
        selected_image = current_mask_crop if use_mask_refinement else current_tag_crop
        selected_edge_corr = mask_edge_corr if use_mask_refinement else tag_edge_corr
        selected_mask_iou = refined_mask_iou if use_mask_refinement else tag_mask_iou

        tag_rotation_deg = rotation_degrees_from_warp(tag_rigid)
        mask_rotation_deg = None if mask_warp is None else rotation_degrees_from_warp(mask_warp)
        final_rotation_deg = tag_rotation_deg
        if use_mask_refinement and mask_warp is not None:
            combined_warp = warp_to_homogeneous(mask_warp) @ warp_to_homogeneous(tag_rigid)
            final_rotation_deg = rotation_degrees_from_warp(combined_warp[:2, :])

        fallback_reasons: list[str] = []
        if selected_edge_corr < MIN_FINAL_EDGE_CORR:
            fallback_reasons.append("edge_corr_below_threshold")
        if selected_mask_iou < MIN_FINAL_MASK_IOU:
            fallback_reasons.append("mask_iou_below_threshold")
        if abs(final_rotation_deg) > MAX_FINAL_ROTATION_DEG:
            fallback_reasons.append("rotation_above_threshold")

        if fallback_reasons:
            raw_current_crop = crop_image_with_padding(
                current_full,
                tuple(int(round(v)) for v in current_plant_bbox_xyxy),
                fill_value=(255, 255, 255),
            )
            selected_stage = "raw_fallback"
            selected_image = raw_current_crop

        history_alignment = {
            "applied": True,
            "reference_capture_image_path": str(previous_capture_image_path),
            "reference_source_reference_image": str(previous_reference_image_path),
            "reference_bbox_xyxy": list(rect),
            "selected_stage": selected_stage,
            "tag_rigid_current_to_previous": tag_rigid.round(6).tolist(),
            "mask_euclidean_after_tag_alignment": None if mask_warp is None else mask_warp.round(6).tolist(),
            "tag_aligned_edge_corr": round(tag_edge_corr, 4),
            "tag_plus_mask_edge_corr": round(mask_edge_corr, 4),
            "tag_aligned_mask_iou": round(tag_mask_iou, 4),
            "tag_plus_mask_iou": round(refined_mask_iou, 4),
            "mask_ecc_cc": None if mask_cc is None else round(mask_cc, 5),
            "tag_rigid_rotation_deg": round(tag_rotation_deg, 4),
            "mask_euclidean_rotation_deg": None if mask_rotation_deg is None else round(mask_rotation_deg, 4),
            "selected_edge_corr": round(selected_edge_corr, 4),
            "selected_mask_iou": round(selected_mask_iou, 4),
            "selected_rotation_deg": round(final_rotation_deg, 4),
            "thresholds": {
                "min_edge_corr": MIN_FINAL_EDGE_CORR,
                "min_mask_iou": MIN_FINAL_MASK_IOU,
                "max_rotation_deg": MAX_FINAL_ROTATION_DEG,
            },
            "fallback_to_raw": bool(fallback_reasons),
            "fallback_reasons": fallback_reasons,
            "previous_mask_selected_rank": int(previous_mask_detection.get("rank", 0)),
            "current_mask_selected_rank": int(current_mask_detection.get("rank", 0)),
        }
        return Image.fromarray(cv2.cvtColor(selected_image, cv2.COLOR_BGR2RGB)), history_alignment
