# syntax=docker/dockerfile:1
# Image doa untuk worker dan `doa api` di container/Kubernetes.
# Mode cloud (Docker Build Cloud) tidak butuh Docker daemon: cukup docker CLI + buildx berdriver cloud.
#
#   docker build -t doa .                        → worker build + `doa api` (target default)
#   docker build --target scanner -t doa:scan .  → worker DevSecOps (`doa worker --role scan`): + git, Trivy, Semgrep
ARG DOCKER_CLI=docker:29.1-cli
ARG BUILDX=docker/buildx-bin:0.38.0
ARG TRIVY=aquasec/trivy:0.58.1
ARG SEMGREP_VERSION=1.175.0

FROM ${DOCKER_CLI} AS docker-cli
FROM ${BUILDX} AS buildx
FROM ${TRIVY} AS trivy

FROM python:3.11-slim AS doa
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

# ── worker DevSecOps: Trivy (fs + image) dan Semgrep, versi sama dengan pipeline devsecops ──
FROM doa AS scanner
ARG SEMGREP_VERSION
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends git openssh-client ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "semgrep==${SEMGREP_VERSION}"
COPY --from=trivy /usr/local/bin/trivy /usr/local/bin/trivy
ENV TRIVY_CACHE_DIR=/var/lib/doa/trivy-cache \
    SCAN_WORK_DIR=/var/lib/doa/scans \
    EIO_BACKEND=posix \
    SEMGREP_SEND_METRICS=off
USER 10001
CMD ["worker", "--role", "scan"]

# target default (tanpa --target): image worker build + API
FROM doa
