# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
#
# Agent sidecar image.
# Built from the repo root so both collector/ and agent/ are in context.
# The collector package is copied in so the agent can import it directly.

FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# ── Collector package (direct Python import — no HTTP) ──────────────────────
COPY collector/requirements.txt ./collector_requirements.txt
# Secure by default. Behind a TLS-intercepting proxy, build with
# --build-arg PIP_TRUSTED_HOST=1 (docker-compose reads it from PIP_TRUSTED_HOST).
ARG PIP_TRUSTED_HOST=""
RUN pip install --no-cache-dir \
    ${PIP_TRUSTED_HOST:+--trusted-host pypi.org --trusted-host files.pythonhosted.org} \
    -r collector_requirements.txt

# ── Agent dependencies ───────────────────────────────────────────────────────
COPY agent/requirements.txt ./agent_requirements.txt
ARG PIP_TRUSTED_HOST=""
RUN pip install --no-cache-dir \
    ${PIP_TRUSTED_HOST:+--trusted-host pypi.org --trusted-host files.pythonhosted.org} \
    -r agent_requirements.txt

# ── Source ───────────────────────────────────────────────────────────────────
COPY collector/src/ ./collector/src/
COPY collector/config/ ./collector/config/
COPY agent/src/ ./agent/src/
COPY scripts/ ./scripts/

# Bundle output directory (mounted as volume in docker-compose)
RUN mkdir -p /data/bundles

ENV PYTHONPATH=/app

EXPOSE 8082

CMD ["python", "-m", "agent.src.main"]
