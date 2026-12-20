# syntax=docker/dockerfile:1
# Image doa untuk worker dan `doa api` di container/Kubernetes.
# Mode cloud (Docker Build Cloud) tidak butuh Docker daemon: cukup docker CLI + buildx berdriver cloud.
ARG DOCKER_CLI=docker:29.1-cli
ARG BUILDX=docker/buildx-bin:0.38.0

FROM ${DOCKER_CLI} AS docker-cli
FROM ${BUILDX} AS buildx

FROM python:3.11-slim
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=buildx /buildx /usr/libexec/docker/cli-plugins/docker-buildx

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
 && useradd --create-home --uid 10001 doa

# Konfigurasi dari environment (Secret/ConfigMap); tidak ada file .env di image.
ENV PYTHONUNBUFFERED=1 \
    DOA_HOME=/home/doa/.doa \
    DOA_LOG_DIR=/var/lib/doa/logs \
    DOA_LOG_STDOUT=true \
    BUILDX_BIN=/usr/libexec/docker/cli-plugins/docker-buildx \
    BUILD_NETRC=
USER 10001
ENTRYPOINT ["doa"]
CMD ["worker"]
