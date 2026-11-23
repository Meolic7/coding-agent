"""Start the historical Requests network dependencies and export their public trust bundle."""

import argparse
import json
import shutil
import subprocess
from pathlib import Path

import certifi


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for public grading assets")
    output = parser.parse_args().output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    compose = ["docker", "compose", "-f", str(Path(__file__).with_name("compose.yaml"))]
    subprocess.run([*compose, "up", "-d", "--wait"], check=True)
    cert = output / "service.crt"
    subprocess.run([*compose, "cp", "httpbin:/tmp/server.crt", str(cert)], check=True)
    # Session.send can use certifi directly without consulting REQUESTS_CA_BUNDLE.
    package = output / "trust" / "certifi"
    shutil.copytree(
        Path(certifi.__file__).parent, package, ignore=shutil.ignore_patterns("__pycache__")
    )
    with (package / "cacert.pem").open("ab") as bundle:
        bundle.write(b"\n" + cert.read_bytes())
    config = {
        "network": "harness-swebench-requests-fixture",
        "env": {
            "PYTHONPATH": "/opt/fixture-trust",
            "REQUESTS_CA_BUNDLE": "/opt/fixture-trust/certifi/cacert.pem",
            "NO_PROXY": "*",
            "no_proxy": "*",
            "PIP_NO_INDEX": "1",
        },
        "mounts": {"trust": "/opt/fixture-trust"},
    }
    target = output / "fixture.json"
    target.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print(target)


if __name__ == "__main__":
    main()
