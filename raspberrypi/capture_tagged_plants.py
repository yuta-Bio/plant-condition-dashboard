#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import sleep
from typing import Any

from PIL import Image

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from raspberrypi.plant_capture_utils import (
    bbox_to_crop_rect,
    bbox_to_focus_window,
    build_refine_positions,
    compute_sharpness_score,
    focus_window_to_eval_box,
)
from raspberrypi.history_alignment import DEFAULT_CHECKPOINT_PATH, DEFAULT_SAM3_ROOT, HistoryAligner, PlantMaskCache


DEFAULT_OUTPUT_DIR = Path("plants")
DEFAULT_CAPTURE_OUTPUT_ROOT = Path("temp/tracked_plant_capture")
DEFAULT_WORK_DIR = Path("temp/tagged_plant_capture")
DEFAULT_SSH_KEY = Path(os.environ.get("PLANT_DASHBOARD_SSH_KEY", "~/.ssh/id_ed25519")).expanduser()
DEFAULT_REMOTE_HOST = os.environ.get("PLANT_DASHBOARD_REMOTE_HOST", "pi@plant-pi.local")
DEFAULT_REMOTE_REPO = os.environ.get("PLANT_DASHBOARD_REMOTE_REPO", "/opt/plant-condition-dashboard")
DEFAULT_REMOTE_CAMERA_SCRIPT = f"{DEFAULT_REMOTE_REPO}/raspberrypi/camera_capture.py"
DEFAULT_REMOTE_OUTPUT_DIR = "/var/lib/plant_node/camera/tagged_plants"
DEFAULT_REMOTE_MIRROR_ROOT = f"{DEFAULT_REMOTE_REPO}/plants"
DEFAULT_REMOTE_CAPTURE_MIRROR_ROOT = f"{DEFAULT_REMOTE_REPO}/temp/tracked_plant_capture"
DEFAULT_REMOTE_COMMAND_RETRIES = 4
DEFAULT_REMOTE_RETRY_DELAY_SECONDS = 5.0
DEFAULT_REMOTE_COMMAND_TIMEOUT_SECONDS = 90.0
RETRYABLE_REMOTE_ERROR_SNIPPETS = (
    "connection timed out during banner exchange",
    "connection timed out",
    "operation timed out",
    "connection reset by peer",
    "connection closed by remote host",
    "connection refused",
    "kex_exchange_identification",
    "resource temporarily unavailable",
    "no route to host",
    "network is unreachable",
    "broken pipe",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Capture AF-focused crops for AprilTag-matched plants and save by plant id."
    )
    parser.add_argument("--matches-json", type=Path, required=True, help="AprilTag/SAM3 match result JSON")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Local plants output dir (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=DEFAULT_WORK_DIR,
        help=f"Local staging dir for temporary full captures (default: {DEFAULT_WORK_DIR})",
    )
    parser.add_argument(
        "--capture-output-root",
        type=Path,
        default=DEFAULT_CAPTURE_OUTPUT_ROOT,
        help=f"Local output root for focused crop history (default: {DEFAULT_CAPTURE_OUTPUT_ROOT})",
    )
    parser.add_argument(
        "--metadata-path",
        type=Path,
        help="Stable plant metadata JSON. Defaults to plant_metadata.json under --output-dir.",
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
        help=f"Remote temporary output directory (default: {DEFAULT_REMOTE_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--remote-mirror-root",
        default=DEFAULT_REMOTE_MIRROR_ROOT,
        help=f"Remote plants root to mirror final crops/manifest (default: {DEFAULT_REMOTE_MIRROR_ROOT})",
    )
    parser.add_argument(
        "--remote-capture-mirror-root",
        default=DEFAULT_REMOTE_CAPTURE_MIRROR_ROOT,
        help=(
            "Remote temp root to mirror focused crop history "
            f"(default: {DEFAULT_REMOTE_CAPTURE_MIRROR_ROOT})"
        ),
    )
    parser.add_argument(
        "--focus-window-scale",
        type=float,
        default=0.25,
        help="AF window size as a fraction of bbox width/height (default: 0.25)",
    )
    parser.add_argument(
        "--focus-window-min-size",
        type=int,
        default=128,
        help="Minimum AF window width/height in pixels (default: 128)",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=1.0,
        help="Camera warm-up time per capture (default: 1.0)",
    )
    parser.add_argument(
        "--af-wait-seconds",
        type=float,
        default=5.0,
        help="Autofocus timeout passed to camera_capture.py (default: 5.0)",
    )
    parser.add_argument(
        "--refine-span",
        type=float,
        default=0.6,
        help="Lens-position span around autofocus result for refinement (default: 0.6)",
    )
    parser.add_argument(
        "--refine-step",
        type=float,
        default=0.3,
        help="Lens-position step for refinement (default: 0.3)",
    )
    parser.add_argument(
        "--refine-eval-scale",
        type=float,
        default=0.5,
        help="Scale factor for the local sharpness evaluation window inside the AF window (default: 0.5)",
    )
    parser.add_argument(
        "--fallback-image-path",
        default="raspberrypi/assets/IMG_3251.jpg",
        help="Fallback image path stored in manifest for dashboard use",
    )
    parser.add_argument(
        "--run-label",
        help="Optional run label. Defaults to current local timestamp",
    )
    parser.add_argument(
        "--disable-history-alignment",
        action="store_true",
        help="Disable tag+mask history stabilization and keep raw plant bbox crops",
    )
    parser.add_argument(
        "--sam3-root",
        type=Path,
        default=DEFAULT_SAM3_ROOT,
        help=f"SAM 3 repository root for history alignment (default: {DEFAULT_SAM3_ROOT})",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=DEFAULT_CHECKPOINT_PATH,
        help=f"SAM 3 checkpoint path for history alignment (default: {DEFAULT_CHECKPOINT_PATH})",
    )
    parser.add_argument(
        "--history-alignment-device",
        choices=["auto", "cuda", "cpu"],
        default="auto",
        help="Execution device for history alignment mask refinement (default: auto)",
    )
    parser.add_argument(
        "--history-alignment-confidence-threshold",
        type=float,
        default=0.5,
        help="Minimum SAM3 confidence threshold for history alignment (default: 0.5)",
    )
    parser.add_argument(
        "--history-alignment-top-k",
        type=int,
        default=20,
        help="Maximum number of plant detections to inspect for history alignment (default: 20)",
    )
    return parser.parse_args()


def is_remote_command(command: list[str]) -> bool:
    return bool(command) and Path(command[0]).name.lower() in {"ssh", "scp"}


def is_retryable_remote_failure(command: list[str], stdout: str, stderr: str) -> bool:
    if not is_remote_command(command):
        return False
    text = f"{stdout}\n{stderr}".lower()
    return any(snippet in text for snippet in RETRYABLE_REMOTE_ERROR_SNIPPETS)


def summarize_command_output(stdout: str, stderr: str) -> str:
    merged = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    if not merged:
        return "no output"
    return merged.splitlines()[0][:240]


def run_command(command: list[str]) -> str:
    attempts = max(1, DEFAULT_REMOTE_COMMAND_RETRIES if is_remote_command(command) else 1)
    timeout = DEFAULT_REMOTE_COMMAND_TIMEOUT_SECONDS if is_remote_command(command) else None
    for attempt in range(1, attempts + 1):
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise RuntimeError(f"command not found: {command[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if attempt < attempts and is_remote_command(command):
                summary = summarize_command_output(stdout, stderr)
                print(
                    f"[remote] retry {attempt}/{attempts - 1} after timeout ({timeout:.0f}s): {summary}",
                    flush=True,
                )
                sleep(DEFAULT_REMOTE_RETRY_DELAY_SECONDS * attempt)
                continue
            raise RuntimeError(
                f"command timed out after {timeout:.0f}s: {shlex.join(command)}\n"
                f"stdout:\n{stdout}\n"
                f"stderr:\n{stderr}"
            ) from exc
        if completed.returncode == 0:
            return completed.stdout
        if attempt < attempts and is_retryable_remote_failure(command, completed.stdout, completed.stderr):
            summary = summarize_command_output(completed.stdout, completed.stderr)
            print(
                f"[remote] retry {attempt}/{attempts - 1} after transient failure: {summary}",
                flush=True,
            )
            sleep(DEFAULT_REMOTE_RETRY_DELAY_SECONDS * attempt)
            continue
        raise RuntimeError(
            f"command failed ({completed.returncode}): {shlex.join(command)}\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )
    raise RuntimeError(f"command failed after retries: {shlex.join(command)}")


def run_ssh(ssh_key: Path, remote_host: str, remote_command: str) -> str:
    return run_command(
        [
            "ssh",
            "-i",
            str(ssh_key),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectionAttempts=1",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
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
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectionAttempts=1",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            source,
            destination,
        ]
    )


def load_json(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def choose_focus_point(detection: dict[str, Any]) -> tuple[str, list[float]]:
    for key in ("body_point_xy", "texture_point_xy", "center_xy"):
        point = detection.get(key)
        if isinstance(point, list) and len(point) == 2:
            return key, [float(point[0]), float(point[1])]
    raise ValueError(f"missing focus point in detection: {detection}")


def build_demo_percent(plant_id: str) -> float:
    seed = sum(ord(char) for char in plant_id)
    return round(42.0 + (seed % 21), 1)


def to_manifest_relative_path(manifest_root: Path, target_path: Path) -> str:
    return Path(os.path.relpath(target_path, manifest_root)).as_posix()


def load_existing_manifest(output_dir: Path) -> dict[str, dict[str, Any]]:
    manifest_path = output_dir / "manifest.json"
    if not manifest_path.is_file():
        return {}
    payload = load_json(manifest_path)
    result: dict[str, dict[str, Any]] = {}
    for item in payload.get("plants", []):
        if isinstance(item, dict):
            plant_id = str(item.get("id", "")).strip()
            if plant_id:
                result[plant_id] = item
    return result


def load_plant_metadata(metadata_path: Path) -> dict[str, dict[str, Any]]:
    if not metadata_path.is_file():
        return {}
    payload = load_json(metadata_path)
    result: dict[str, dict[str, Any]] = {}
    for item in payload.get("plants", []):
        if isinstance(item, dict):
            plant_id = str(item.get("id", "")).strip()
            if plant_id:
                result[plant_id] = item
    return result


def apply_stable_metadata(
    plant_id: str,
    existing: dict[str, Any],
    metadata_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    metadata = metadata_by_id.get(plant_id)
    if not metadata:
        return existing
    merged = dict(existing)
    for key in ("name", "match_device_names", "demo_device_name", "demo_moisture_percent"):
        if key in metadata and metadata[key] not in (None, ""):
            merged[key] = metadata[key]
    return merged


def seed_manifest_from_existing_captures(
    output_dir: Path,
    capture_output_root: Path,
    existing_manifest: dict[str, dict[str, Any]],
    metadata_by_id: dict[str, dict[str, Any]],
    fallback_image_path: str,
) -> dict[str, dict[str, Any]]:
    manifest_by_id = {
        plant_id: apply_stable_metadata(plant_id, dict(item), metadata_by_id)
        for plant_id, item in existing_manifest.items()
    }
    candidate_ids = set(manifest_by_id)
    for root in (output_dir, capture_output_root):
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if child.is_dir() and child.name.startswith("plant-"):
                candidate_ids.add(child.name)

    for plant_id in sorted(candidate_ids):
        if plant_id in manifest_by_id:
            continue
        plant_image_latest = output_dir / plant_id / "plant_image.jpg"
        capture_dir = capture_output_root / plant_id
        latest_image = capture_dir / "latest.jpg"
        latest_metadata = capture_dir / "latest.json"
        history_dir = capture_dir / "history"
        if not (
            plant_image_latest.is_file()
            and latest_image.is_file()
            and latest_metadata.is_file()
            and history_dir.is_dir()
        ):
            continue

        metadata = load_json(latest_metadata)
        try:
            tag_id = int(metadata["tag_id"])
        except (KeyError, TypeError, ValueError):
            continue

        existing = apply_stable_metadata(plant_id, existing_manifest.get(plant_id, {}), metadata_by_id)
        match_device_names = existing.get("match_device_names")
        if not isinstance(match_device_names, list):
            match_device_names = []
        manifest_by_id[plant_id] = {
            "id": plant_id,
            "name": str(existing.get("name") or plant_id),
            "tag_id": tag_id,
            "matched_rank": int(metadata.get("matched_rank") or existing.get("matched_rank") or 0),
            "matched_plant_rank": int(metadata.get("matched_plant_rank") or existing.get("matched_plant_rank") or 0),
            "match_device_names": match_device_names,
            "demo_device_name": str(existing.get("demo_device_name") or f"DEMO-{plant_id.upper()}"),
            "demo_moisture_percent": float(existing.get("demo_moisture_percent", build_demo_percent(plant_id))),
            "capture_fallback_image_path": str(existing.get("capture_fallback_image_path") or fallback_image_path),
            "plant_image_path": to_manifest_relative_path(output_dir, plant_image_latest),
            "capture_image_path": to_manifest_relative_path(output_dir, latest_image),
            "capture_history_dir": to_manifest_relative_path(output_dir, history_dir),
        }
    return manifest_by_id


def run_remote_capture(
    *,
    ssh_key: Path,
    remote_host: str,
    remote_camera_script: str,
    remote_output_dir: str,
    image_width: int,
    image_height: int,
    delay_seconds: float,
    output_stem: str,
    af_mode: str,
    af_wait_seconds: float | None = None,
    af_window_xywh: tuple[int, int, int, int] | None = None,
    lens_position: float | None = None,
) -> tuple[str, str]:
    remote_image = f"{remote_output_dir}/{output_stem}.jpg"
    remote_json = f"{remote_output_dir}/{output_stem}.json"
    parts = [
        "python3",
        remote_camera_script,
        "--output",
        remote_image,
        "--metadata-output",
        remote_json,
        "--width",
        str(image_width),
        "--height",
        str(image_height),
        "--hflip",
        "--vflip",
        "--delay-seconds",
        str(delay_seconds),
        "--af-mode",
        af_mode,
    ]
    if af_window_xywh is not None:
        parts.extend(["--af-window", ",".join(str(value) for value in af_window_xywh)])
    if af_wait_seconds is not None:
        parts.extend(["--af-wait-seconds", str(af_wait_seconds)])
    if lens_position is not None:
        parts.extend(["--lens-position", str(lens_position)])
    run_ssh(ssh_key, remote_host, shlex.join(parts))
    return remote_image, remote_json


def sync_to_remote(ssh_key: Path, remote_host: str, local_path: Path, remote_path: str) -> None:
    run_ssh(ssh_key, remote_host, shlex.join(["mkdir", "-p", str(Path(remote_path).parent).replace("\\", "/")]))
    run_scp(ssh_key, str(local_path), f"{remote_host}:{remote_path}")


def archive_legacy_capture_artifacts(plant_dir: Path, archive_root: Path, plant_id: str) -> None:
    legacy_targets = [
        plant_dir / "latest.jpg",
        plant_dir / "latest.json",
        plant_dir / "history",
    ]
    existing_targets = [path for path in legacy_targets if path.exists()]
    if not existing_targets:
        return
    archive_dir = archive_root / plant_id
    archive_dir.mkdir(parents=True, exist_ok=True)
    for path in existing_targets:
        destination = archive_dir / path.name
        if destination.exists():
            if destination.is_dir():
                shutil.rmtree(destination)
            else:
                destination.unlink()
        shutil.move(str(path), str(destination))


def main() -> int:
    args = parse_args()
    matches_path = args.matches_json.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()
    capture_output_root = args.capture_output_root.expanduser().resolve()
    work_root = args.work_dir.expanduser().resolve()
    ssh_key = args.ssh_key.expanduser().resolve()
    run_label = args.run_label or datetime.now().strftime("%Y%m%d_%H%M%S")

    if not matches_path.is_file():
        print(f"matches json not found: {matches_path}", file=sys.stderr)
        return 2
    if not ssh_key.is_file():
        print(f"ssh key not found: {ssh_key}", file=sys.stderr)
        return 2

    matches_payload = load_json(matches_path)
    reference_image = Path(str(matches_payload.get("reference_image", ""))).expanduser()
    if not reference_image.is_absolute():
        reference_image = (matches_path.parent / reference_image).resolve()
    if not reference_image.is_file():
        print(f"reference image not found: {reference_image}", file=sys.stderr)
        return 2

    with Image.open(reference_image) as reference:
        image_width = int(reference.width)
        image_height = int(reference.height)

    output_dir.mkdir(parents=True, exist_ok=True)
    capture_output_root.mkdir(parents=True, exist_ok=True)
    work_dir = work_root / run_label
    work_dir.mkdir(parents=True, exist_ok=True)
    existing_manifest = load_existing_manifest(output_dir)
    metadata_path = (args.metadata_path or (output_dir / "plant_metadata.json")).expanduser().resolve()
    metadata_by_id = load_plant_metadata(metadata_path)
    legacy_archive_root = output_dir.parent / "temp" / "legacy_potted_plant_crops" / run_label
    history_aligner = None
    if not args.disable_history_alignment:
        history_aligner = HistoryAligner(
            PlantMaskCache(
                sam3_root=args.sam3_root,
                checkpoint_path=args.checkpoint,
                device=args.history_alignment_device,
                confidence_threshold=args.history_alignment_confidence_threshold,
                top_k=args.history_alignment_top_k,
            )
        )

    remote_output_dir = f"{args.remote_output_dir.rstrip('/')}/{run_label}"
    run_ssh(
        ssh_key,
        args.remote_host,
        shlex.join(
            [
                "mkdir",
                "-p",
                remote_output_dir,
                args.remote_mirror_root,
                args.remote_capture_mirror_root,
            ]
        ),
    )

    manifest_by_id = seed_manifest_from_existing_captures(
        output_dir=output_dir,
        capture_output_root=capture_output_root,
        existing_manifest=existing_manifest,
        metadata_by_id=metadata_by_id,
        fallback_image_path=args.fallback_image_path,
    )
    capture_date = datetime.now().strftime("%Y-%m-%d")

    try:
        for tag in matches_payload.get("tags", []):
            if not isinstance(tag, dict):
                continue
            plant_id = str(tag.get("plant_id", "")).strip()
            matched_detection = tag.get("matched_detection")
            matched_plant_detection = tag.get("matched_plant_detection")
            detection = matched_plant_detection if isinstance(matched_plant_detection, dict) else matched_detection
            if not plant_id or not isinstance(detection, dict):
                continue

            print(f"[capture] {plant_id}: start", flush=True)

            focus_source, focus_point_xy = choose_focus_point(detection)
            bbox_xyxy = [float(value) for value in detection["bbox_xyxy"]]
            focus_window = bbox_to_focus_window(
                bbox_xyxy=bbox_xyxy,
                focus_point_xy=focus_point_xy,
                image_width=image_width,
                image_height=image_height,
                scale=args.focus_window_scale,
                min_size=args.focus_window_min_size,
            )
            crop_box = bbox_to_crop_rect(
                bbox_xyxy=bbox_xyxy,
                image_width=image_width,
                image_height=image_height,
            )
            eval_box = focus_window_to_eval_box(
                focus_window_xywh=focus_window,
                image_width=image_width,
                image_height=image_height,
                scale=args.refine_eval_scale,
            )

            staging_dir = work_dir / plant_id
            staging_dir.mkdir(parents=True, exist_ok=True)
            auto_stem = f"{plant_id}_auto"
            remote_auto_image, remote_auto_json = run_remote_capture(
                ssh_key=ssh_key,
                remote_host=args.remote_host,
                remote_camera_script=args.remote_camera_script,
                remote_output_dir=remote_output_dir,
                image_width=image_width,
                image_height=image_height,
                delay_seconds=args.delay_seconds,
                output_stem=auto_stem,
                af_mode="auto",
                af_wait_seconds=args.af_wait_seconds,
                af_window_xywh=focus_window,
            )
            print(f"[capture] {plant_id}: autofocus probe complete", flush=True)
            local_auto_image = staging_dir / f"{auto_stem}.jpg"
            local_auto_json = staging_dir / f"{auto_stem}.json"
            run_scp(ssh_key, f"{args.remote_host}:{remote_auto_image}", str(local_auto_image))
            run_scp(ssh_key, f"{args.remote_host}:{remote_auto_json}", str(local_auto_json))

            autofocus_metadata = load_json(local_auto_json)
            autofocus_lens = float(autofocus_metadata.get("LensPosition", 1.0))
            best_image = local_auto_image
            best_metadata = autofocus_metadata
            best_score = compute_sharpness_score(local_auto_image, eval_box)
            best_lens = autofocus_lens
            refinement_samples = [
                {
                    "mode": "auto",
                    "lens_position": round(autofocus_lens, 3),
                    "sharpness_score": round(best_score, 3),
                }
            ]

            for lens_position in build_refine_positions(
                auto_lens_position=autofocus_lens,
                span=args.refine_span,
                step=args.refine_step,
            ):
                print(f"[capture] {plant_id}: refine lens={lens_position:.3f}", flush=True)
                stem = f"{plant_id}_lens_{lens_position:.3f}".replace(".", "_")
                remote_image, remote_json = run_remote_capture(
                    ssh_key=ssh_key,
                    remote_host=args.remote_host,
                    remote_camera_script=args.remote_camera_script,
                    remote_output_dir=remote_output_dir,
                    image_width=image_width,
                    image_height=image_height,
                    delay_seconds=max(0.4, args.delay_seconds * 0.5),
                    output_stem=stem,
                    af_mode="manual",
                    lens_position=lens_position,
                )
                local_image = staging_dir / f"{stem}.jpg"
                local_json = staging_dir / f"{stem}.json"
                run_scp(ssh_key, f"{args.remote_host}:{remote_image}", str(local_image))
                run_scp(ssh_key, f"{args.remote_host}:{remote_json}", str(local_json))
                metadata = load_json(local_json)
                score = compute_sharpness_score(local_image, eval_box)
                refinement_samples.append(
                    {
                        "mode": "manual",
                        "lens_position": round(float(metadata.get("LensPosition", lens_position)), 3),
                        "sharpness_score": round(score, 3),
                    }
                )
                if score > best_score:
                    best_image = local_image
                    best_metadata = metadata
                    best_score = score
                    best_lens = float(metadata.get("LensPosition", lens_position))

            plant_dir = output_dir / plant_id
            plant_dir.mkdir(parents=True, exist_ok=True)
            plant_image_latest = plant_dir / "plant_image.jpg"
            capture_dir = capture_output_root / plant_id
            history_dir = capture_dir / "history"
            capture_dir.mkdir(parents=True, exist_ok=True)
            history_dir.mkdir(parents=True, exist_ok=True)
            latest_image = capture_dir / "latest.jpg"
            latest_metadata = capture_dir / "latest.json"
            history_image = history_dir / f"{capture_date}.jpg"
            history_metadata = history_dir / f"{capture_date}.json"
            previous_metadata = load_json(latest_metadata) if latest_metadata.is_file() else {}
            previous_capture_image = latest_image if latest_image.is_file() else None

            if isinstance(matched_plant_detection, dict):
                plant_bbox = bbox_to_crop_rect(
                    bbox_xyxy=[float(value) for value in matched_plant_detection["bbox_xyxy"]],
                    image_width=image_width,
                    image_height=image_height,
                )
            else:
                plant_bbox = crop_box

            history_alignment_payload: dict[str, Any] | None = None
            plant_capture: Image.Image
            if (
                history_aligner is not None
                and previous_capture_image is not None
                and previous_metadata
                and isinstance(tag.get("points"), list)
            ):
                history_alignment = history_aligner.align_to_previous_capture(
                    plant_id=plant_id,
                    tag_id=int(tag["tag_id"]),
                    previous_capture_image_path=previous_capture_image,
                    previous_metadata=previous_metadata,
                    current_full_image_path=best_image,
                    current_reference_image_path=reference_image,
                    current_tag_points=tag["points"],
                    current_plant_bbox_xyxy=list(plant_bbox),
                    current_matched_plant_rank=int(tag.get("matched_plant_rank") or 0),
                )
                if history_alignment is not None:
                    plant_capture, history_alignment_payload = history_alignment
                else:
                    with Image.open(best_image) as full_image:
                        plant_capture = full_image.crop(plant_bbox)
            else:
                with Image.open(best_image) as full_image:
                    plant_capture = full_image.crop(plant_bbox)

            plant_capture.save(latest_image)
            plant_capture.save(history_image)
            with Image.open(reference_image) as source_image:
                plant_image = source_image.crop(plant_bbox)
                plant_image.save(plant_image_latest)
            print(f"[capture] {plant_id}: local crops saved", flush=True)

            metadata_payload = dict(best_metadata)
            metadata_payload["plant_id"] = plant_id
            metadata_payload["tag_id"] = int(tag["tag_id"])
            metadata_payload["matched_rank"] = int(tag.get("matched_rank") or 0)
            metadata_payload["matched_plant_rank"] = int(tag.get("matched_plant_rank") or 0)
            metadata_payload["matched_plant_detection"] = matched_plant_detection
            metadata_payload["focus_source"] = focus_source
            metadata_payload["focus_point_xy"] = [round(value, 1) for value in focus_point_xy]
            metadata_payload["focus_window_xywh"] = list(focus_window)
            metadata_payload["focus_eval_box_xywh"] = list(eval_box)
            metadata_payload["capture_crop_kind"] = (
                "history_aligned_previous_bbox"
                if history_alignment_payload is not None
                and history_alignment_payload.get("selected_stage") != "raw_fallback"
                else "plant_bbox"
            )
            metadata_payload["crop_box_xyxy"] = list(crop_box)
            metadata_payload["plant_image_crop_box_xyxy"] = list(plant_bbox)
            metadata_payload["autofocus_lens_position"] = round(autofocus_lens, 3)
            metadata_payload["selected_lens_position"] = round(best_lens, 3)
            metadata_payload["selected_sharpness_score"] = round(best_score, 3)
            metadata_payload["focus_refinement"] = refinement_samples
            metadata_payload["source_matches_json"] = str(matches_path)
            metadata_payload["source_reference_image"] = str(reference_image)
            if history_alignment_payload is not None:
                metadata_payload["history_alignment"] = history_alignment_payload
            latest_metadata.write_text(json.dumps(metadata_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            history_metadata.write_text(json.dumps(metadata_payload, ensure_ascii=False, indent=2), encoding="utf-8")

            existing = apply_stable_metadata(
                plant_id,
                manifest_by_id.get(plant_id, existing_manifest.get(plant_id, {})),
                metadata_by_id,
            )
            match_device_names = existing.get("match_device_names")
            if not isinstance(match_device_names, list):
                match_device_names = []
            manifest_by_id[plant_id] = {
                "id": plant_id,
                "name": str(existing.get("name") or plant_id),
                "tag_id": int(tag["tag_id"]),
                "matched_rank": int(tag.get("matched_rank") or 0),
                "matched_plant_rank": int(tag.get("matched_plant_rank") or 0),
                "match_device_names": match_device_names,
                "demo_device_name": str(existing.get("demo_device_name") or f"DEMO-{plant_id.upper()}"),
                "demo_moisture_percent": float(
                    existing.get("demo_moisture_percent", build_demo_percent(plant_id))
                ),
                "capture_fallback_image_path": str(
                    existing.get("capture_fallback_image_path") or args.fallback_image_path
                ),
                "plant_image_path": to_manifest_relative_path(output_dir, plant_image_latest),
                "capture_image_path": to_manifest_relative_path(output_dir, latest_image),
                "capture_history_dir": to_manifest_relative_path(output_dir, history_dir),
            }

            remote_plant_dir = f"{args.remote_mirror_root.rstrip('/')}/{plant_id}"
            remote_capture_dir = f"{args.remote_capture_mirror_root.rstrip('/')}/{plant_id}"
            sync_to_remote(ssh_key, args.remote_host, plant_image_latest, f"{remote_plant_dir}/plant_image.jpg")
            sync_to_remote(ssh_key, args.remote_host, latest_image, f"{remote_capture_dir}/latest.jpg")
            sync_to_remote(ssh_key, args.remote_host, latest_metadata, f"{remote_capture_dir}/latest.json")
            sync_to_remote(
                ssh_key,
                args.remote_host,
                history_image,
                f"{remote_capture_dir}/history/{history_image.name}",
            )
            sync_to_remote(
                ssh_key,
                args.remote_host,
                history_metadata,
                f"{remote_capture_dir}/history/{history_metadata.name}",
            )
            print(f"[capture] {plant_id}: mirrored to {args.remote_host}", flush=True)
            archive_legacy_capture_artifacts(plant_dir=plant_dir, archive_root=legacy_archive_root, plant_id=plant_id)

        manifest = {
            "generated_at_local": datetime.now().astimezone().isoformat(),
            "run_label": run_label,
            "source_matches_json": str(matches_path),
            "plants": sorted(
                manifest_by_id.values(),
                key=lambda item: (int(item.get("tag_id", 10_000)), str(item.get("id", ""))),
            ),
        }
        manifest_path = output_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        sync_to_remote(ssh_key, args.remote_host, manifest_path, f"{args.remote_mirror_root.rstrip('/')}/manifest.json")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        run_ssh(ssh_key, args.remote_host, shlex.join(["rm", "-rf", remote_output_dir]))

    print(f"saved tagged plants to: {output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
