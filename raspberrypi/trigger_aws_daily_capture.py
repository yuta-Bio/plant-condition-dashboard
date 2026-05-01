#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path


DEFAULT_EC2_HOST = os.environ.get("PLANT_DASHBOARD_EC2_HOST", "ubuntu@ec2-host.example.com")
DEFAULT_EC2_KEY = os.path.expanduser(
    os.environ.get("PLANT_DASHBOARD_EC2_KEY", "~/.ssh/ec2_plant_dashboard_ed25519")
)
DEFAULT_REMOTE_TUNNEL_HOST = "raspi-via-tunnel"
DEFAULT_REMOTE_PORT = 2222
DEFAULT_EC2_REPO = os.environ.get("PLANT_DASHBOARD_EC2_REPO", "/home/ubuntu/plant-condition-dashboard")
DEFAULT_EC2_VENV = os.environ.get("PLANT_DASHBOARD_EC2_VENV", "/home/ubuntu/plant-condition-dashboard/.venv-sam3-cpu")
DEFAULT_EC2_RASPI_KEY = os.environ.get("PLANT_DASHBOARD_EC2_RASPI_KEY", "/home/ubuntu/.ssh/raspi_from_ec2_ed25519")
DEFAULT_EC2_SAM3_ROOT = "/home/ubuntu/sam3"
DEFAULT_EC2_CHECKPOINT = "/home/ubuntu/models/sam3/sam3.pt"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Start the AWS-hosted daily tagged plant capture pipeline from Raspberry Pi."
    )
    parser.add_argument("--ec2-host", default=DEFAULT_EC2_HOST, help=f"SSH host alias for EC2 (default: {DEFAULT_EC2_HOST})")
    parser.add_argument(
        "--ec2-key",
        default=DEFAULT_EC2_KEY,
        help=f"SSH private key path on the Pi for connecting to EC2 (default: {DEFAULT_EC2_KEY})",
    )
    parser.add_argument(
        "--remote-tunnel-host",
        default=DEFAULT_REMOTE_TUNNEL_HOST,
        help=f"SSH host alias configured on EC2 for the reverse tunnel back to this Pi (default: {DEFAULT_REMOTE_TUNNEL_HOST})",
    )
    parser.add_argument(
        "--remote-port",
        type=int,
        default=DEFAULT_REMOTE_PORT,
        help=f"Port opened on EC2 and forwarded to this Pi's SSH port (default: {DEFAULT_REMOTE_PORT})",
    )
    parser.add_argument("--ec2-repo", default=DEFAULT_EC2_REPO, help=f"Repo path on EC2 (default: {DEFAULT_EC2_REPO})")
    parser.add_argument(
        "--ec2-venv",
        default=DEFAULT_EC2_VENV,
        help=f"Python venv path on EC2. Set empty to use system python3 (default: {DEFAULT_EC2_VENV})",
    )
    parser.add_argument(
        "--ec2-raspi-key",
        default=DEFAULT_EC2_RASPI_KEY,
        help=f"Private key path on EC2 for connecting back to the Pi tunnel (default: {DEFAULT_EC2_RASPI_KEY})",
    )
    parser.add_argument(
        "--sam3-root",
        default=DEFAULT_EC2_SAM3_ROOT,
        help=f"SAM3 repo path on EC2 (default: {DEFAULT_EC2_SAM3_ROOT})",
    )
    parser.add_argument(
        "--checkpoint",
        default=DEFAULT_EC2_CHECKPOINT,
        help=f"SAM3 checkpoint path on EC2 (default: {DEFAULT_EC2_CHECKPOINT})",
    )
    parser.add_argument(
        "--output-dir",
        default="plants",
        help="Output directory on EC2 for mirrored dashboard plant files (default: plants)",
    )
    parser.add_argument(
        "--device",
        choices=["auto", "cuda", "cpu"],
        default="cpu",
        help="SAM3 execution device on EC2 (default: cpu)",
    )
    parser.add_argument(
        "--run-label",
        help="Optional run label. Defaults to current local timestamp on the Pi.",
    )
    parser.add_argument(
        "--capture-full-now",
        action="store_true",
        help="Ask the EC2 pipeline to capture a fresh full image through the tunnel before matching.",
    )
    parser.add_argument(
        "--disable-history-alignment",
        action="store_true",
        help="Disable history-alignment SAM3 refinement on EC2.",
    )
    parser.add_argument(
        "--remote-command",
        help="Override the EC2 command. Intended for connectivity smoke tests.",
    )
    return parser.parse_args()


def ec2_python_command(args: argparse.Namespace) -> str:
    run_label = args.run_label or datetime.now().strftime("%Y%m%d_%H%M%S")
    venv = args.ec2_venv.strip()
    python_bin = "python3" if not venv else f"{venv.rstrip('/')}/bin/python"
    parts = [
        python_bin,
        "-u",
        "raspberrypi/daily_tagged_plant_capture.py",
        "--output-dir",
        args.output_dir,
        "--ssh-key",
        args.ec2_raspi_key,
        "--remote-host",
        args.remote_tunnel_host,
        "--sam3-root",
        args.sam3_root,
        "--checkpoint",
        args.checkpoint,
        "--device",
        args.device,
        "--history-alignment-device",
        args.device,
        "--run-label",
        run_label,
    ]
    if args.capture_full_now:
        parts.append("--capture-full-now")
    if args.disable_history_alignment:
        parts.append("--disable-history-alignment")
    return " ".join(shlex.quote(part) for part in parts)


def build_remote_command(args: argparse.Namespace) -> str:
    if args.remote_command:
        return args.remote_command
    return (
        "set -eu; "
        f"cd {shlex.quote(args.ec2_repo)}; "
        "git pull --ff-only; "
        f"{ec2_python_command(args)}"
    )


def main() -> int:
    args = parse_args()
    ssh_command = [
        "ssh",
        "-i",
        args.ec2_key,
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=6",
        "-R",
        f"{args.remote_port}:localhost:22",
        args.ec2_host,
        build_remote_command(args),
    ]
    completed = subprocess.run(ssh_command, text=True)
    return int(completed.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
