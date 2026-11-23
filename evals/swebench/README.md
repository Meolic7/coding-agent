# SWE-bench evaluation

Run `grade.py` with the Python environment containing the official SWE-bench Docker grader.
It forwards the standard grader arguments. On Windows it writes the Linux evaluation script
and prediction diff with LF line endings. This launcher has been exercised with SWE-bench 5.0.2.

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
