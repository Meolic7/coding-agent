# Execution image preparation

This is a trusted, network-enabled preparation step. Agent tools never build images or install
dependencies from the network. Do not mount credentials or copy the source project into this image.
The build context contains only this directory and the package wheel; .dockerignore excludes the rest.

Use an immutable Debian-based **Python 3.12 Linux** base image digest selected by the operator. Tags
alone are not sufficient. The build command requires an explicit digest and never guesses one:

```sh
uv sync --locked --group dev --group sandbox
uv export --locked --no-dev --group sandbox --no-emit-project -o docker/requirements.lock
uv build --wheel
uv run python scripts/build_image.py --base-image python@sha256:ACTUAL_BASE_DIGEST
```

The placeholder must be replaced with the actual digest. The helper validates it, builds the wheel
into the execution image, inspects the resulting immutable image ID, and prints that ID as JSON.
Keep the result in the trusted user sandbox configuration as image = "sha256:...". The original
project, user home, Docker socket, control SQLite database and model credentials are never mounted.

Python dependencies, including pytest, are resolved and hash locked by uv. Git/ripgrep OS package
versions are recorded inside the resulting image; the execution image ID identifies the exact build.
Rebuilding later against a changed apt repository can produce a different image ID and must be
reverified. Image preparation was built successfully in this cloud environment; resource constraint
acceptance remains blocked. The observed base digest is recorded in base-image.json.

If the preparation network uses a private HTTPS trust root, pass an explicit public trust bundle:

    uv run python scripts/build_image.py --base-image python@sha256:ACTUAL_BASE_DIGEST --ca-cert /path/to/ca-bundle.pem

The bundle is mounted with BuildKit secret proxy_ca only for pip installation. TLS verification
stays enabled; the Dockerfile does not copy the bundle or retain PIP_CERT in runtime environment.
Build logs go to stderr and the resulting image ID is printed as JSON on stdout.

On a capable Docker host, run required preflight using that image ID and then the real Docker suite:

```sh
uv run python scripts/check_docker.py --required --image sha256:ACTUAL_IMAGE_ID
HARNESS_TEST_IMAGE=sha256:ACTUAL_IMAGE_ID uv run pytest -m "docker and not live_llm"
```

For PowerShell, assign $env:HARNESS_TEST_IMAGE before invoking pytest. A selected Docker test suite
fails preflight if the image or mandatory resource controls are unavailable; it does not skip all
tests and return success. Offline fake transport tests do not satisfy this acceptance.

The CLI now accepts explicit JSON scripts through the Docker backend; see ../README.md and
../examples/f01-script.json. Required preflight runs before workspace preparation and rejects missing
resource capabilities. Resource acceptance and Windows testing retain separate pending statuses.

The independent local10 grader uses the immutable image recorded in each versioned fixture manifest:

```sh
uv run harness --state-dir /CONTROL/grading eval validate-fixtures \
  --fixtures /ABSOLUTE/PATH/evals/local10 --suite local10 --json
uv run pytest -m docker tests/docker/test_fixture_grading.py
```

These commands require the fixture's recorded image to be available; HARNESS_TEST_IMAGE does not
silently replace a frozen fixture image. Changing that identity requires a fixture version update.
Each original/reference/empty grading job uses a fresh task volume and controlled trusted tests.
Missing resource controls fail before grading starts, rather than executing fixture tests on the host.
