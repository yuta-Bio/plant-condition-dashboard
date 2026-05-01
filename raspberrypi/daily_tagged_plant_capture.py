#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import sleep


DEFAULT_OUTPUT_DIR = Path("plants")
DEFAULT_WORK_DIR = Path("temp/daily_tagged_capture")
DEFAULT_SSH_KEY = Path(os.environ.get("PLANT_DASHBOARD_SSH_KEY", "~/.ssh/id_ed25519")).expanduser()
DEFAULT_REMOTE_HOST = os.environ.get("PLANT_DASHBOARD_REMOTE_HOST", "pi@plant-pi.local")
DEFAULT_REMOTE_REPO = os.environ.get("PLANT_DASHBOARD_REMOTE_REPO", "/opt/plant-condition-dashboard")
DEFAULT_REMOTE_CAMERA_SCRIPT = f"{DEFAULT_REMOTE_REPO}/raspberrypi/camera_capture.py"
DEFAULT_REMOTE_FULL_IMAGE = "/var/lib/plant_node/camera/plant_01_latest.jpg"
DEFAULT_REMOTE_FULL_METADATA = "/var/lib/plant_node/camera/plant_01_latest.json"
DEFAULT_REMOTE_FULL_ARCHIVE_DIR = "/var/lib/plant_node/camera/history"
DEFAULT_REMOTE_SWEEP_ROOT = "/var/lib/plant_node/camera/apriltag_daily"
DEFAULT_REMOTE_COMMAND_RETRIES = 4
DEFAULT_REMOTE_RETRY_DELAY_SECONDS = 5.0
DEFAULT_REMOTE_COMMAND_TIMEOUT_SECONDS = 90.0
DEFAULT_SAM3_ROOT = Path(os.environ.get("SAM3_ROOT", r"C:\Web_image\sam3"))
DEFAULT_CHECKPOINT_PATH = Path(os.environ.get("SAM3_CHECKPOINT", r"C:\Web_image\models\sam3\sam3.pt"))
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
        description="Run the daily PC-driven SAM3 + AprilTag + autofocus crop pipeline."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Final local plants output dir (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=DEFAULT_WORK_DIR,
        help=f"Temporary local working dir (default: {DEFAULT_WORK_DIR})",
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
        "--remote-full-image",
        default=DEFAULT_REMOTE_FULL_IMAGE,
        help=f"Remote full image path (default: {DEFAULT_REMOTE_FULL_IMAGE})",
    )
    parser.add_argument(
        "--remote-full-metadata",
        default=DEFAULT_REMOTE_FULL_METADATA,
        help=f"Remote full image metadata path (default: {DEFAULT_REMOTE_FULL_METADATA})",
    )
    parser.add_argument(
        "--remote-full-archive-dir",
        default=DEFAULT_REMOTE_FULL_ARCHIVE_DIR,
        help=f"Remote full image archive dir (default: {DEFAULT_REMOTE_FULL_ARCHIVE_DIR})",
    )
    parser.add_argument(
        "--remote-sweep-root",
        default=DEFAULT_REMOTE_SWEEP_ROOT,
        help=f"Remote temp root for AprilTag sweep images (default: {DEFAULT_REMOTE_SWEEP_ROOT})",
    )
    parser.add_argument(
        "--capture-full-now",
        action="store_true",
        help="Capture a fresh full image on Raspberry Pi before running SAM3",
    )
    parser.add_argument("--width", type=int, default=4608, help="Capture width (default: 4608)")
    parser.add_argument("--height", type=int, default=2592, help="Capture height (default: 2592)")
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=1.0,
        help="Warm-up time for fresh full capture and tag crop capture (default: 1.0)",
    )
    parser.add_argument("--lens-min", type=float, default=0.8, help="Focus sweep minimum lens position")
    parser.add_argument("--lens-max", type=float, default=2.4, help="Focus sweep maximum lens position")
    parser.add_argument("--lens-count", type=int, default=9, help="Focus sweep point count")
    parser.add_argument(
        "--run-label",
        help="Optional run label. Defaults to current local timestamp",
    )
    parser.add_argument(
        "--sam3-root",
        type=Path,
        default=DEFAULT_SAM3_ROOT,
        help=f"SAM 3 repository root for SAM3 matching and history alignment (default: {DEFAULT_SAM3_ROOT})",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=DEFAULT_CHECKPOINT_PATH,
        help=f"SAM 3 checkpoint path for SAM3 matching and history alignment (default: {DEFAULT_CHECKPOINT_PATH})",
    )
    parser.add_argument(
        "--device",
        choices=["auto", "cuda", "cpu"],
        default="auto",
        help="Execution device for SAM3 matching (default: auto)",
    )
    parser.add_argument(
        "--history-alignment-device",
        choices=["auto", "cuda", "cpu"],
        help="Execution device for history alignment. Defaults to --device.",
    )
    parser.add_argument(
        "--disable-history-alignment",
        action="store_true",
        help="Disable tag+mask history stabilization during focused plant capture",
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


def build_lens_positions(lens_min: float, lens_max: float, count: int) -> list[float]:
    count = max(1, int(count))
    if count == 1:
        return [round(float(lens_min), 3)]
    step = (float(lens_max) - float(lens_min)) / (count - 1)
    return [round(float(lens_min) + step * index, 3) for index in range(count)]


def main() -> int:
    args = parse_args()
    ssh_key = args.ssh_key.expanduser().resolve()
    if not ssh_key.is_file():
        print(f"ssh key not found: {ssh_key}", file=sys.stderr)
        return 2

    run_label = args.run_label or datetime.now().strftime("%Y%m%d_%H%M%S")
    work_dir = args.work_dir.expanduser().resolve() / run_label
    work_dir.mkdir(parents=True, exist_ok=True)
    reference_image = work_dir / f"full_{run_label}.jpg"
    reference_metadata = work_dir / f"full_{run_label}.json"
    sweep_dir = work_dir / "apriltag_sweep"
    sweep_dir.mkdir(parents=True, exist_ok=True)
    remote_sweep_dir = f"{args.remote_sweep_root.rstrip('/')}/{run_label}"

    if args.capture_full_now:
        print(f"[daily] capture full image on {args.remote_host}", flush=True)
        run_ssh(
            ssh_key,
            args.remote_host,
            shlex.join(
                [
                    "mkdir",
                    "-p",
                    str(Path(args.remote_full_image).parent).replace("\\", "/"),
                    args.remote_full_archive_dir,
                ]
            ),
        )
        run_ssh(
            ssh_key,
            args.remote_host,
            shlex.join(
                [
                    "python3",
                    args.remote_camera_script,
                    "--output",
                    args.remote_full_image,
                    "--metadata-output",
                    args.remote_full_metadata,
                    "--archive-dir",
                    args.remote_full_archive_dir,
                    "--width",
                    str(args.width),
                    "--height",
                    str(args.height),
                    "--hflip",
                    "--vflip",
                    "--delay-seconds",
                    str(args.delay_seconds),
                ]
            ),
        )

    run_scp(ssh_key, f"{args.remote_host}:{args.remote_full_image}", str(reference_image))
    run_scp(ssh_key, f"{args.remote_host}:{args.remote_full_metadata}", str(reference_metadata))

    print(f"[daily] start AprilTag sweep on {args.remote_host}", flush=True)
    run_ssh(ssh_key, args.remote_host, shlex.join(["mkdir", "-p", remote_sweep_dir]))
    for lens_position in build_lens_positions(args.lens_min, args.lens_max, args.lens_count):
        stem = f"lp{lens_position:.3f}"
        print(f"[daily] sweep lens={lens_position:.3f}", flush=True)
        remote_image = f"{remote_sweep_dir}/{stem}.jpg"
        remote_json = f"{remote_sweep_dir}/{stem}.json"
        run_ssh(
            ssh_key,
            args.remote_host,
            shlex.join(
                [
                    "python3",
                    args.remote_camera_script,
                    "--output",
                    remote_image,
                    "--metadata-output",
                    remote_json,
                    "--width",
                    str(args.width),
                    "--height",
                    str(args.height),
                    "--hflip",
                    "--vflip",
                    "--delay-seconds",
                    "0.6",
                    "--af-mode",
                    "manual",
                    "--lens-position",
                    f"{lens_position:.3f}",
                    "--af-settle-seconds",
                    "0.2",
                ]
            ),
        )
        run_scp(ssh_key, f"{args.remote_host}:{remote_image}", str(sweep_dir / f"{stem}.jpg"))
        run_scp(ssh_key, f"{args.remote_host}:{remote_json}", str(sweep_dir / f"{stem}.json"))

    matches_json = work_dir / "matches.json"
    combined_output = work_dir / "matches.jpg"
    mask_overlay_output = work_dir / "matches_masks.jpg"
    match_command = [
        sys.executable,
        str(Path("raspberrypi/match_apriltag_potted_plants.py").resolve()),
        "--image",
        str(reference_image),
    ]
    for image_path in sorted(sweep_dir.glob("*.jpg")):
        match_command.extend(["--apriltag-image", str(image_path)])
    match_command.extend(
        [
            "--sam3-root",
            str(args.sam3_root.expanduser()),
            "--checkpoint",
            str(args.checkpoint.expanduser()),
            "--device",
            args.device,
            "--json-output",
            str(matches_json),
            "--combined-output",
            str(combined_output),
            "--mask-overlay-output",
            str(mask_overlay_output),
        ]
    )
    print("[daily] match AprilTags to SAM3 detections", flush=True)
    run_command(match_command)

    capture_command = [
        sys.executable,
        str(Path("raspberrypi/capture_tagged_plants.py").resolve()),
        "--matches-json",
        str(matches_json),
        "--output-dir",
        str(args.output_dir.expanduser().resolve()),
        "--run-label",
        run_label,
        "--ssh-key",
        str(ssh_key),
        "--remote-host",
        args.remote_host,
        "--sam3-root",
        str(args.sam3_root.expanduser()),
        "--checkpoint",
        str(args.checkpoint.expanduser()),
        "--history-alignment-device",
        args.history_alignment_device or args.device,
    ]
    if args.disable_history_alignment:
        capture_command.append("--disable-history-alignment")
    print("[daily] capture tagged plants", flush=True)
    run_command(capture_command)

    summary = {
        "run_label": run_label,
        "reference_image": str(reference_image),
        "reference_metadata": str(reference_metadata),
        "sweep_dir": str(sweep_dir),
        "matches_json": str(matches_json),
        "matches_image": str(combined_output),
        "matches_mask_overlay": str(mask_overlay_output),
        "output_dir": str(args.output_dir.expanduser().resolve()),
    }
    (work_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
