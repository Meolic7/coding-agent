# syntax=docker/dockerfile:1
# Supply an immutable Python 3.12 Linux image reference through the trusted build command.
ARG BASE_IMAGE=docker.io/library/python@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
FROM ${BASE_IMAGE}

LABEL com.coding-harness.worker-protocol="1"
LABEL com.coding-harness.workspace-fingerprint="1"
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ripgrep \
    && rm -rf /var/lib/apt/lists/*
COPY docker/requirements.lock /opt/harness/requirements.lock
RUN --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then \
        PIP_CERT=/run/secrets/proxy_ca python -m pip install --no-cache-dir --require-hashes -r /opt/harness/requirements.lock; \
    else \
        python -m pip install --no-cache-dir --require-hashes -r /opt/harness/requirements.lock; \
    fi
COPY dist/*.whl /opt/harness/wheels/
RUN python -m pip install --no-cache-dir --no-deps /opt/harness/wheels/*.whl \
    && rm -rf /opt/harness/wheels \
    && mkdir -p /workspace \
    && chown 10001:10001 /workspace \
    && dpkg-query -W git ripgrep > /opt/harness/system-packages.txt
ENV HARNESS_EXECUTION_PROTOCOL=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /workspace
USER 10001:10001
ENTRYPOINT []
CMD ["python", "-I", "-m", "coding_harness.runtime.sandbox_worker"]
