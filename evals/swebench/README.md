# SWE-bench evaluation

Run `grade.py` with the Python environment containing the official SWE-bench Docker grader.
It forwards the standard grader arguments. On Windows it writes the Linux evaluation script
and prediction diff with LF line endings. This launcher has been exercised with SWE-bench 5.0.2.

For a same-budget example with optional read-only assistants, see the [Pylint #6528 comparison](pylint-6528-investigations.md).

```powershell
python grade.py --dataset_name sample.json --predictions_path predictions.jsonl --run_id trial-01
```

Projects whose tests use external services can run against dedicated Docker fixtures. Start the
services, then pass `--fixture-config path/to/services.json` before the regular grader arguments.
The trusted JSON file names the grader's Docker network, optional environment variables, and
optional read-only mounts. Mount source paths are relative to the configuration file.

```json
{
  "network": "project-test-services",
  "env": {"REQUESTS_CA_BUNDLE": "/opt/test-service-ca.pem"},
  "mounts": {"service-ca.pem": "/opt/test-service-ca.pem"}
}
```

Record the service images, DNS aliases and trust configuration with the results. Validate
each environment using the same images, services, test patch and scoring rules for the
unmodified project, reference repair and candidate repair. Give the model only the original
project snapshot and public issue. The fixture configuration applies exclusively to grading
containers and can be omitted for a standard run.

For offline Python candidate runs, `python-worker.Dockerfile` accepts a protocol-compatible
worker image, a compatible Debian-based Python project runtime and a pytest version as the
`WORKER_IMAGE`, `PROJECT_IMAGE` and `PYTEST_VERSION` build arguments. Use trusted image
references and record the resulting image ID. Build from an empty context. The image removes
pip and its bundled wheels after installing the test runner so they cannot provide a newer
copy of the project under evaluation. Preinstall project-specific dependencies during trusted
image preparation when required.

### Historical Requests service fixture

From this directory, use the grader's Python environment to provision the test services:

```powershell
python fixtures/requests/prepare.py results/requests-services
python grade.py --fixture-config results/requests-services/fixture.json --dataset_name sample.json --predictions_path predictions.jsonl --run_id trial-02
docker compose -f fixtures/requests/compose.yaml down
```

The Docker network is internal. It provides HTTP and HTTPS using upstream httpbin and a
second independent HTTP server for the historical suite's cross-host redirect. The suite's
designated connection-timeout address is reserved without a listener. Only the grading
container trusts the fixture certificate. Re-run preparation into a new output directory
after recreating the services so the grader trusts the current certificate.
