"""Explicit trusted image preparation. Never invoked by the Agent tool gateway."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--base-image", required=True, help="Immutable Debian-based Python 3.12 digest")
parser.add_argument(
    "--ca-cert", type=Path, help="Optional HTTPS trust bundle, mounted as a build secret"
)
args = parser.parse_args()
if not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", args.base_image):
    parser.error("--base-image must contain an actual sha256 digest")
root = Path(__file__).resolve().parents[1]
if not list((root / "dist").glob("*.whl")):
    parser.error("Build the package wheel with uv build --wheel first")
command = [
    "docker",
    "build",
    "--file",
    str(root / "docker" / "Dockerfile"),
    "--build-arg",
    f"BASE_IMAGE={args.base_image}",
    "--tag",
    "coding-harness-execution:local",
    str(root),
]
if args.ca_cert is not None:
    if not args.ca_cert.is_file():
        parser.error("--ca-cert must be an existing trust bundle")
    command[2:2] = ["--secret", f"id=proxy_ca,src={args.ca_cert.resolve()}"]
result = subprocess.run(command, stdout=sys.stderr, stderr=sys.stderr, check=False)
if result.returncode:
    raise SystemExit(result.returncode)
result = subprocess.run(
    [
        "docker",
        "image",
        "inspect",
        "--format",
        "{{.Id}}",
        "coding-harness-execution:local",
    ],
    check=True,
    capture_output=True,
    text=True,
    timeout=10,
)
image_id = result.stdout.strip()
if re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) is None:
    raise SystemExit("Image inspection did not return an immutable ID")
print(json.dumps({"image_id": image_id, "base_image": args.base_image}))
