"""Required preflight never turns missing capabilities into a passing skip."""

import argparse

from coding_harness.config import SandboxConfig
from coding_harness.runtime.doctor import docker_report

parser = argparse.ArgumentParser()
parser.add_argument("--required", action="store_true")
parser.add_argument("--image", help="Locally available immutable sha256 image ID or digest")
args = parser.parse_args()
report = docker_report(SandboxConfig(image=args.image))
print(report.model_dump_json())
raise SystemExit(4 if args.required and report.status == "BLOCKED_ENVIRONMENT" else 0)
