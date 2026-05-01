#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


DEFAULT_CAPTURE_ROOT = Path("temp/tracked_plant_capture")
DEFAULT_OUTPUT_ROOT = Path("temp/history_alignment_experiment")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the experimental history alignment for multiple tracked plants and collect a summary."
    )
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
        "--plant-id",
        action="append",
        dest="plant_ids",
        help="Optional plant id filter. Can be repeated.",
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


def discover_plant_ids(capture_root: Path, requested: list[str] | None) -> list[str]:
    if requested:
        return sorted(dict.fromkeys(requested))
    return sorted(path.name for path in capture_root.iterdir() if path.is_dir())


def history_exists(capture_root: Path, plant_id: str, dates: list[str]) -> bool:
    history_dir = capture_root / plant_id / "history"
    return all((history_dir / f"{date}.json").is_file() for date in dates)


def load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected object json: {path}")
    return payload


def build_output_dir(output_root: Path, plant_id: str, dates: list[str]) -> Path:
    return output_root / plant_id / f"{dates[0]}_to_{dates[1]}"


def main() -> int:
    args = parse_args()
    capture_root = args.capture_root.expanduser().resolve()
    output_root = args.output_root.expanduser().resolve()
    dates = list(args.dates)
    plant_ids = discover_plant_ids(capture_root, args.plant_ids)
    script_path = Path(__file__).resolve().with_name("experimental_history_alignment.py")

    batch_dir = output_root / f"batch_{dates[0]}_to_{dates[1]}"
    batch_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []

    for plant_id in plant_ids:
        if not history_exists(capture_root, plant_id, dates):
            print(f"[skip] {plant_id}: history not found for {dates[0]} and {dates[1]}", flush=True)
            continue

        command = [
            sys.executable,
            str(script_path),
            "--plant-id",
            plant_id,
            "--dates",
            dates[0],
            dates[1],
            "--capture-root",
            str(capture_root),
            "--output-root",
            str(output_root),
            "--device",
            args.device,
            "--confidence-threshold",
            str(args.confidence_threshold),
            "--top-k",
            str(args.top_k),
        ]
        print(f"[run] {plant_id}", flush=True)
        completed = subprocess.run(command, capture_output=True, text=True)
        if completed.returncode != 0:
            failures.append(
                {
                    "plant_id": plant_id,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                }
            )
            print(f"[fail] {plant_id}", flush=True)
            continue

        report_path = build_output_dir(output_root, plant_id, dates) / "report.json"
        report = load_json(report_path)
        scores = report.get("scores", {})
        rows.append(
            {
                "plant_id": plant_id,
                "tag_aligned_edge_corr": float(scores.get("tag_aligned_edge_corr", 0.0)),
                "tag_plus_mask_edge_corr": float(scores.get("tag_plus_mask_edge_corr", 0.0)),
                "edge_corr_gain": float(scores.get("tag_plus_mask_edge_corr", 0.0))
                - float(scores.get("tag_aligned_edge_corr", 0.0)),
                "tag_aligned_mask_iou": float(scores.get("tag_aligned_mask_iou", 0.0)),
                "tag_plus_mask_iou": float(scores.get("tag_plus_mask_iou", 0.0)),
                "mask_iou_gain": float(scores.get("tag_plus_mask_iou", 0.0))
                - float(scores.get("tag_aligned_mask_iou", 0.0)),
                "mask_ecc_cc": float(scores.get("mask_ecc_cc", 0.0) or 0.0),
                "report_path": str(report_path),
                "comparison_panel": str(build_output_dir(output_root, plant_id, dates) / "comparison_panel.jpg"),
                "overlay_path": str(build_output_dir(output_root, plant_id, dates) / "overlay_tag_plus_mask.jpg"),
            }
        )
        print(f"[done] {plant_id}", flush=True)

    rows.sort(key=lambda item: item["plant_id"])

    csv_path = batch_dir / "summary.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        fieldnames = [
            "plant_id",
            "tag_aligned_edge_corr",
            "tag_plus_mask_edge_corr",
            "edge_corr_gain",
            "tag_aligned_mask_iou",
            "tag_plus_mask_iou",
            "mask_iou_gain",
            "mask_ecc_cc",
            "report_path",
            "comparison_panel",
            "overlay_path",
        ]
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    summary = {
        "dates": {
            "previous": dates[0],
            "current": dates[1],
        },
        "plant_count": len(rows),
        "failure_count": len(failures),
        "plants": rows,
        "failures": failures,
    }
    (batch_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        f"dates: {dates[0]} -> {dates[1]}",
        f"successful plants: {len(rows)}",
        f"failures: {len(failures)}",
        "",
        "top mask IoU gains:",
    ]
    for row in sorted(rows, key=lambda item: item["mask_iou_gain"], reverse=True):
        lines.append(
            f"- {row['plant_id']}: mask_iou {row['tag_aligned_mask_iou']:.4f} -> {row['tag_plus_mask_iou']:.4f} "
            f"(gain {row['mask_iou_gain']:.4f}), edge_corr {row['tag_aligned_edge_corr']:.4f} -> "
            f"{row['tag_plus_mask_edge_corr']:.4f}"
        )
    if failures:
        lines.extend(["", "failures:"])
        for failure in failures:
            lines.append(f"- {failure['plant_id']}")
    (batch_dir / "README.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"saved batch summary to: {batch_dir}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
