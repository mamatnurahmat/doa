# ============================================================
# Dockerfile for DOA (DevOps AI Agents)
# ============================================================
FROM python:3.12-slim

LABEL maintainer="DevOps Team"
LABEL description="DOA (DevOps AI Agents) - Unified Environment"

# Install system dependencies (including git, gh, etc.)
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    gnupg \
    && rm -rf /var/lib/apt/lists/*

# Install GitHub CLI (gh)
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
    | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
    | tee /etc/apt/sources.list.d/github-cli.list > /dev/null \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Install Python dependencies using requirements.txt
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

# Copy all agent scripts
COPY agent-*.py /app/

# Create workspace directory
RUN mkdir -p /app/workspace

WORKDIR /app/workspace

# Default entrypoint (to be overridden by docker-compose)
ENTRYPOINT ["python"]
