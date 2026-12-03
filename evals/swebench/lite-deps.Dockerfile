# Build from the matching historical solver, including its worker and pi installation.
ARG SOLVER_IMAGE=scratch
FROM python:3.9-slim-bookworm AS dependency_wheels
COPY requirements.txt /tmp/requirements.txt
COPY wheels/ /wheels/
RUN python -m pip install --no-compile --disable-pip-version-check --no-deps \
    --no-index --find-links=/wheels --only-binary=:all: --require-hashes \
    --target=/bench-deps -r /tmp/requirements.txt

FROM ${SOLVER_IMAGE}
USER root
COPY --from=dependency_wheels /bench-deps /opt/bench-deps
RUN /opt/project/bin/python -c "import pathlib,sysconfig; p=pathlib.Path(sysconfig.get_path('purelib'))/'zz_bench_deps.pth'; p.write_text(\"import sys; sys.path.insert(0, '/opt/bench-deps')\\n\")"
USER 10001:10001
