#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps

from raspberrypi.plant_capture_utils import bbox_to_crop_rect


JST = ZoneInfo("Asia/Tokyo")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class UploadPipelineOptions:
    plants_root: Path
    fallback_image_path: str
    sensor_plant_name: str
    sensor_match_device_names: tuple[str, ...]
    sam3_root: Path | None = None
    sam3_checkpoint: Path | None = None


def sanitize_filename(filename: str) -> str:
    safe_name = SAFE_NAME_RE.sub("_", Path(filename).name).strip("._")
    return safe_name or "upload.jpg"


def build_demo_percent(plant_id: str) -> float:
    seed = sum(ord(char) for char in plant_id)
    return round(42.0 + (seed % 21), 1)


def load_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_existing_manifest(plants_root: Path) -> dict[str, dict[str, Any]]:
    manifest_path = plants_root / "manifest.json"
    payload = load_json_object(manifest_path)
    result: dict[str, dict[str, Any]] = {}
    for item in payload.get("plants", []):
        if not isinstance(item, dict):
            continue
        plant_id = str(item.get("id", "")).strip()
        if plant_id:
            result[plant_id] = item
    return result


def to_manifest_relative_path(manifest_root: Path, target_path: Path) -> str:
    return target_path.resolve().relative_to(manifest_root.resolve()).as_posix()


def precise_matching_available(options: UploadPipelineOptions) -> bool:
    return (
        options.sam3_root is not None
        and options.sam3_checkpoint is not None
        and options.sam3_root.is_dir()
        and options.sam3_checkpoint.is_file()
        and importlib.util.find_spec("sam3") is not None
    )


def detect_precise_matches(image_path: Path, options: UploadPipelineOptions) -> tuple[list[dict[str, Any]], str]:
    from raspberrypi.match_apriltag_potted_plants import (
        match_pots_to_potted,
        match_plants_to_potted,
        match_tags_to_pot_masks,
        run_sam3_masks,
        union_apriltags,
    )
    from raspberrypi.sam3_find_plant_centers import resolve_device

    device_name = resolve_device("auto")
    _image, potted_detections, potted_masks = run_sam3_masks(
        image_path=image_path,
        sam3_root=options.sam3_root or Path(),
        checkpoint_path=options.sam3_checkpoint or Path(),
        device_name=device_name,
        confidence_threshold=0.5,
        top_k=20,
        prompt="potted plant",
    )
    _image, pot_detections, pot_masks = run_sam3_masks(
        image_path=image_path,
        sam3_root=options.sam3_root or Path(),
        checkpoint_path=options.sam3_checkpoint or Path(),
        device_name=device_name,
        confidence_threshold=0.5,
        top_k=20,
        prompt="pot",
    )
    _image, plant_detections, plant_masks = run_sam3_masks(
        image_path=image_path,
        sam3_root=options.sam3_root or Path(),
        checkpoint_path=options.sam3_checkpoint or Path(),
        device_name=device_name,
        confidence_threshold=0.5,
        top_k=20,
        prompt="plant",
    )
    tag_detections, _all_tag_detections = union_apriltags([image_path])
    matches = match_tags_to_pot_masks(tag_detections, pot_detections, pot_masks)
    matches = match_pots_to_potted(
        matches,
        potted_detections,
        potted_masks,
        pot_detections,
        pot_masks,
    )
    matches = match_plants_to_potted(
        matches,
        plant_detections,
        plant_masks,
        potted_detections,
        potted_masks,
    )
    return matches, "apriltag+sam3"


def detect_fallback_matches(image_path: Path) -> tuple[list[dict[str, Any]], str]:
    from raspberrypi.match_apriltag_potted_plants import detect_apriltags

    detections = detect_apriltags(image_path)
    return [
        {
            **item,
            "matched_rank": None,
            "matched_detection": None,
            "matched_plant_rank": None,
            "matched_plant_detection": None,
        }
        for item in detections
    ], "apriltag-heuristic"


def detect_tag_matches(image_path: Path, options: UploadPipelineOptions) -> tuple[list[dict[str, Any]], str]:
    if precise_matching_available(options):
        try:
            return detect_precise_matches(image_path, options)
        except Exception:
            pass
    return detect_fallback_matches(image_path)


def expand_bbox(
    bbox_xyxy: list[float],
    image_width: int,
    image_height: int,
    *,
    scale_x: float,
    scale_y: float,
) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = [float(value) for value in bbox_xyxy]
    center_x = (x0 + x1) / 2.0
    center_y = (y0 + y1) / 2.0
    width = max(1.0, (x1 - x0) * scale_x)
    height = max(1.0, (y1 - y0) * scale_y)
    return bbox_to_crop_rect(
        [
            center_x - width / 2.0,
            center_y - height / 2.0,
            center_x + width / 2.0,
            center_y + height / 2.0,
        ],
        image_width=image_width,
        image_height=image_height,
    )


def heuristic_crop_from_tag_bbox(
    bbox_xyxy: list[float],
    image_width: int,
    image_height: int,
) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = [float(value) for value in bbox_xyxy]
    tag_width = max(1.0, x1 - x0)
    tag_height = max(1.0, y1 - y0)
    return bbox_to_crop_rect(
        [
            x0 - tag_width * 2.8,
            y0 - tag_height * 6.0,
            x1 + tag_width * 2.8,
            y1 + tag_height * 2.2,
        ],
        image_width=image_width,
        image_height=image_height,
    )


def resolve_crop_box(
    tag_match: dict[str, Any],
    image_width: int,
    image_height: int,
) -> tuple[tuple[int, int, int, int], str]:
    matched_plant = tag_match.get("matched_plant_detection")
    if isinstance(matched_plant, dict) and isinstance(matched_plant.get("bbox_xyxy"), list):
        return (
            expand_bbox(
                matched_plant["bbox_xyxy"],
                image_width=image_width,
                image_height=image_height,
                scale_x=1.16,
                scale_y=1.18,
            ),
            "matched_plant_bbox",
        )

    matched_pot = tag_match.get("matched_detection")
    if isinstance(matched_pot, dict) and isinstance(matched_pot.get("bbox_xyxy"), list):
        return (
            expand_bbox(
                matched_pot["bbox_xyxy"],
                image_width=image_width,
                image_height=image_height,
                scale_x=1.08,
                scale_y=1.08,
            ),
            "matched_pot_bbox",
        )

    return (
        heuristic_crop_from_tag_bbox(
            tag_match["bbox_xyxy"],
            image_width=image_width,
            image_height=image_height,
        ),
        "tag_heuristic",
    )


def open_rgb_image(image_path: Path) -> Image.Image:
    try:
        image = Image.open(image_path)
    except Exception as exc:
        suffix = image_path.suffix.lower()
        if suffix in {".heic", ".heif"}:
            raise RuntimeError(
                "HEIC upload is not supported by the current Python environment. Please upload JPG or PNG."
            ) from exc
        raise RuntimeError(f"Failed to open uploaded image: {exc}") from exc
    return ImageOps.exif_transpose(image).convert("RGB")


def save_jpeg(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="JPEG", quality=92)


def process_uploaded_image(
    source_path: Path,
    *,
    original_filename: str,
    options: UploadPipelineOptions,
) -> dict[str, Any]:
    plants_root = options.plants_root.resolve()
    plants_root.mkdir(parents=True, exist_ok=True)

    now = datetime.now(JST)
    date_label = now.strftime("%Y-%m-%d")
    timestamp_label = now.strftime("%Y%m%d_%H%M%S")
    safe_name = sanitize_filename(original_filename)
    archived_source_path = plants_root / "uploads" / f"{timestamp_label}_{safe_name}"
    archived_source_path.parent.mkdir(parents=True, exist_ok=True)
    archived_source_path.write_bytes(source_path.read_bytes())

    source_image = open_rgb_image(archived_source_path)
    image_width, image_height = source_image.size
    tag_matches, processing_mode = detect_tag_matches(archived_source_path, options)

    overview_dir = plants_root / "overview"
    overview_history_dir = overview_dir / "history"
    overview_latest_image = overview_dir / "latest.jpg"
    overview_latest_metadata = overview_dir / "latest.json"
    overview_history_image = overview_history_dir / f"{date_label}.jpg"
    overview_history_metadata = overview_history_dir / f"{date_label}.json"
    save_jpeg(source_image, overview_latest_image)
    save_jpeg(source_image, overview_history_image)
    overview_metadata = {
        "captured_at_local": now.isoformat(),
        "capture_source": "dashboard_upload",
        "upload_filename": safe_name,
        "source_image_path": str(archived_source_path),
        "processing_mode": processing_mode,
    }
    write_json(overview_latest_metadata, overview_metadata)
    write_json(overview_history_metadata, overview_metadata)
    if not tag_matches:
        status_payload = {
            "status": "ok",
            "message": "Saved the uploaded full image, but no AprilTag was detected for plant crops.",
            "processed_at": now.isoformat(),
            "processing_mode": processing_mode,
            "source_image_path": str(archived_source_path),
            "overview_history_image": str(overview_history_image),
            "detected_plants": [],
        }
        write_json(plants_root / "upload_status.json", status_payload)
        return status_payload

    existing_manifest = load_existing_manifest(plants_root)

    manifest_by_id = dict(existing_manifest)
    detected_items: list[dict[str, Any]] = []

    for tag_match in sorted(tag_matches, key=lambda item: int(item.get("tag_id", 0))):
        plant_id = str(tag_match.get("plant_id", "")).strip()
        if not plant_id:
            continue
        crop_box, crop_kind = resolve_crop_box(tag_match, image_width=image_width, image_height=image_height)
        crop_image = source_image.crop(crop_box)

        plant_dir = plants_root / plant_id
        history_dir = plant_dir / "history"
        plant_image_path = plant_dir / "plant_image.jpg"
        latest_capture_path = plant_dir / "latest.jpg"
        latest_metadata_path = plant_dir / "latest.json"
        history_capture_path = history_dir / f"{date_label}.jpg"
        history_metadata_path = history_dir / f"{date_label}.json"

        save_jpeg(crop_image, plant_image_path)
        save_jpeg(crop_image, latest_capture_path)
        save_jpeg(crop_image, history_capture_path)

        metadata_payload = {
            "captured_at_local": now.isoformat(),
            "capture_source": "dashboard_upload",
            "upload_filename": safe_name,
            "source_image_path": str(archived_source_path),
            "processing_mode": processing_mode,
            "plant_id": plant_id,
            "tag_id": int(tag_match.get("tag_id", 0)),
            "crop_box_xyxy": list(crop_box),
            "crop_kind": crop_kind,
            "matched_rank": int(tag_match.get("matched_rank") or 0),
            "matched_plant_rank": int(tag_match.get("matched_plant_rank") or 0),
            "matched_detection": tag_match.get("matched_detection"),
            "matched_plant_detection": tag_match.get("matched_plant_detection"),
        }
        write_json(latest_metadata_path, metadata_payload)
        write_json(history_metadata_path, metadata_payload)

        existing = existing_manifest.get(plant_id, {})
        default_name = options.sensor_plant_name if plant_id == "plant-001" and options.sensor_plant_name else plant_id
        match_device_names = existing.get("match_device_names")
        if not isinstance(match_device_names, list):
            match_device_names = list(options.sensor_match_device_names) if plant_id == "plant-001" else []
        manifest_by_id[plant_id] = {
            "id": plant_id,
            "name": str(existing.get("name") or default_name),
            "tag_id": int(tag_match.get("tag_id", 0)),
            "matched_rank": int(tag_match.get("matched_rank") or 0),
            "matched_plant_rank": int(tag_match.get("matched_plant_rank") or 0),
            "match_device_names": match_device_names,
            "demo_device_name": str(existing.get("demo_device_name") or f"DEMO-{plant_id.upper()}"),
            "demo_moisture_percent": float(existing.get("demo_moisture_percent", build_demo_percent(plant_id))),
            "capture_fallback_image_path": str(existing.get("capture_fallback_image_path") or options.fallback_image_path),
            "plant_image_path": to_manifest_relative_path(plants_root, plant_image_path),
            "capture_image_path": to_manifest_relative_path(plants_root, latest_capture_path),
            "capture_history_dir": to_manifest_relative_path(plants_root, history_dir),
        }
        detected_items.append(
            {
                "plant_id": plant_id,
                "tag_id": int(tag_match.get("tag_id", 0)),
                "crop_kind": crop_kind,
                "crop_box_xyxy": list(crop_box),
            }
        )

    manifest = {
        "generated_at_local": now.isoformat(),
        "capture_source": "dashboard_upload",
        "source_image_path": str(archived_source_path),
        "plants": sorted(
            manifest_by_id.values(),
            key=lambda item: (int(item.get("tag_id", 10_000)), str(item.get("id", ""))),
        ),
    }
    write_json(plants_root / "manifest.json", manifest)

    status_payload = {
        "status": "ok",
        "message": f"Registered {len(detected_items)} plant crop(s) from the uploaded full image.",
        "processed_at": now.isoformat(),
        "processing_mode": processing_mode,
        "source_image_path": str(archived_source_path),
        "overview_history_image": str(overview_history_image),
        "detected_plants": detected_items,
    }
    write_json(plants_root / "upload_status.json", status_payload)
    return status_payload
