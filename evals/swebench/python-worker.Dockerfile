# Build with trusted local worker and project runtime images, outside agent execution.
ARG PROJECT_IMAGE
ARG WORKER_IMAGE
FROM ${PROJECT_IMAGE} AS project
FROM ${WORKER_IMAGE}
ARG PYTEST_VERSION
USER root
COPY --from=project /usr/local /opt/project
RUN /opt/project/bin/python -m pip install --no-cache-dir "pytest==${PYTEST_VERSION}" \
    && /opt/project/bin/python -m pip uninstall -y pip \
    && python -m pip uninstall -y pip \
    && find /usr/local/lib /opt/project/lib -path '*/ensurepip/_bundled/*.whl' -delete \
    && /opt/project/bin/pytest --version
ENV HARNESS_PROJECT_BIN=/opt/project/bin
USER 10001:10001
