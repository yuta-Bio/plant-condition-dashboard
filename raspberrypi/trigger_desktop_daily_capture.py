#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from datetime import datetime
from time import sleep
from urllib import error, request


DEFAULT_TRIGGER_URL = os.environ.get(
    "PLANT_DASHBOARD_TRIGGER_URL",
    "http://desktop.local:8080/api/trigger-daily-tagged-capture",
)
RETRYABLE_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Notify the Windows desktop hub to start the daily tagged plant capture pipeline."
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_TRIGGER_URL,
        help=f"Desktop trigger endpoint URL (default: {DEFAULT_TRIGGER_URL})",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=10.0,
        help="HTTP timeout per request (default: 10.0)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=4,
        help="Maximum number of HTTP attempts (default: 4)",
    )
    parser.add_argument(
        "--retry-delay-seconds",
        type=float,
        default=5.0,
        help="Base delay before retrying (default: 5.0)",
    )
    return parser.parse_args()


def build_payload() -> bytes:
    payload = {
        "triggered_at_local": datetime.now().astimezone().isoformat(),
        "source_host": socket.gethostname(),
        "source_service": "plant_camera_capture.service",
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def main() -> int:
    args = parse_args()
    payload = build_payload()
    attempts = max(1, args.retries)

    for attempt in range(1, attempts + 1):
        req = request.Request(
            args.url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=max(1.0, args.timeout_seconds)) as response:
                body = response.read().decode("utf-8", errors="replace")
                print(body)
                return 0
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            message = f"http {exc.code}: {body or exc.reason}"
            if exc.code in RETRYABLE_HTTP_STATUSES and attempt < attempts:
                print(f"[trigger] retry {attempt}/{attempts - 1} after {message}", file=sys.stderr)
                sleep(max(0.0, args.retry_delay_seconds) * attempt)
                continue
            print(f"trigger failed: {message}", file=sys.stderr)
            return 1
        except (error.URLError, TimeoutError, OSError) as exc:
            if attempt < attempts:
                print(f"[trigger] retry {attempt}/{attempts - 1} after {exc}", file=sys.stderr)
                sleep(max(0.0, args.retry_delay_seconds) * attempt)
                continue
            print(f"trigger failed: {exc}", file=sys.stderr)
            return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
