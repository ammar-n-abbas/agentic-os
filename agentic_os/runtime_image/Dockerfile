# The agents' shell toolbox. The kernel runs one container from this image per
# run (aos-shell-*), with the workspace at /workspace and NO network unless the
# operator passes --shell-net. Anything agents need offline must be installed here.
FROM python:3.12-slim

ENV PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends \
        git curl jq less procps ripgrep tree file ca-certificates \
    && pip install pytest ruff requests beautifulsoup4 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
