# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Agent sidecar entry point.

Exposes POST /investigate — called by the collector's AlertManager bundle
callback after a Critical or Warning alert is persisted. Returns immediately
with bundle_id; investigation runs asynchronously.

The agent imports collector.src directly (shared codebase, same Docker volume).
It constructs its own TargetRepository from the same environment variables the
collector uses — separate connection pool, same Postgres/SQLite instances.

Environment variables:
    DATABASE_URL          — SQLite URL for targets/logs
    ALERTS_DATABASE_URL   — Postgres URL for alerts + bundles
    ENCRYPTION_KEY        — Fernet key for credential encryption
    INFLUXDB_URL          — InfluxDB base URL
    INFLUXDB_TOKEN        — InfluxDB auth token
    INFLUXDB_ORG          — InfluxDB org
    INFLUXDB_BUCKET       — InfluxDB bucket
    LLM_MODEL             — LiteLLM model string (empty = grounded-only mode)
    LLM_URL               — Optional LLM base URL
    LLM_API_KEY           — Optional LLM API key
    LLM_VERIFY_SSL        — "true" to verify SSL (default false)
    AGENT_HOST            — Bind host (default 0.0.0.0)
    AGENT_PORT            — Bind port (default 8082)
    AGENT_MAX_STEPS       — Max tool-calling iterations (default 10)
    AGENT_INCLUDE_EXAMPLES — "true" to include worked examples in prompt
    BUNDLE_OUTPUT_DIR     — Directory where bundles are written
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from collector.src.database.repository import TargetRepository
from collector.src.export.bundler import execute_bundle
from collector.src.log_collector import LogCollector

from .agent import investigate
from .llm import LLMClient, llm_from_env
from .tools import InfluxDBConfig, Tools


async def _llm_from_db_or_env(repository: TargetRepository | None) -> LLMClient | None:
    """Return an LLMClient, preferring DB-persisted settings over env vars.

    Priority:
        1. AgentSettings row in SQLite (set via the UI at /settings/llm)
        2. LLM_MODEL / LLM_URL / LLM_API_KEY environment variables
        3. None — grounded-fallback mode

    DB settings win when present so operators can reconfigure the LLM via the
    web UI without restarting the container.
    """
    if repository is not None:
        try:
            settings = await repository.get_agent_settings()
            if settings and settings.model:
                import json as _json
                api_key = repository.encryption.decrypt(settings.encrypted_api_key) \
                    if settings.encrypted_api_key else ""
                extra_headers: dict = {}
                if settings.extra_headers_json:
                    try:
                        extra_headers = _json.loads(settings.extra_headers_json)
                    except (ValueError, TypeError):
                        pass
                return LLMClient(
                    model         = settings.model,
                    url           = settings.base_url or "",
                    api_key       = api_key,
                    verify_ssl    = settings.verify_ssl,
                    extra_headers = extra_headers,
                )
        except Exception as exc:
            logger.warning("Could not read AgentSettings from DB: %s — falling back to env", exc)

    return llm_from_env()

logger = logging.getLogger(__name__)

# ── Global state ──────────────────────────────────────────────────────────────

_repository:        TargetRepository | None = None
_tools:             Tools | None            = None
_llm:               LLMClient | None        = None
_log_collector:     object | None           = None   # LogCollector
_include_examples:  bool                    = False
_bundle_output_dir: str                     = "/data/bundles"


# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _repository, _tools, _llm, _log_collector, _include_examples, _bundle_output_dir

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s UTC - %(name)s - %(levelname)s - %(message)s",
    )

    database_url        = os.environ.get("DATABASE_URL",        "sqlite:///data/targets.db")
    alerts_database_url = os.environ.get("ALERTS_DATABASE_URL", "")
    encryption_key      = os.environ.get("ENCRYPTION_KEY",      "")
    _bundle_output_dir  = os.environ.get("BUNDLE_OUTPUT_DIR",   "/data/bundles")
    _include_examples   = os.environ.get("AGENT_INCLUDE_EXAMPLES", "false").lower() == "true"

    if not alerts_database_url:
        logger.warning(
            "ALERTS_DATABASE_URL not set — bundle persistence unavailable. "
            "Investigations will run but bundles will not be stored."
        )

    if encryption_key:
        _repository = TargetRepository(
            database_url        = database_url,
            encryption_key      = encryption_key,
            alerts_database_url = alerts_database_url or database_url,
        )
        await _repository.init_db()
        logger.info("Repository initialised")
    else:
        logger.warning("ENCRYPTION_KEY not set — repository unavailable")

    influxdb = InfluxDBConfig(
        url    = os.environ.get("INFLUXDB_URL",    "http://influxdb:8086"),
        token  = os.environ.get("INFLUXDB_TOKEN",  ""),
        org    = os.environ.get("INFLUXDB_ORG",    "prometheus"),
        bucket = os.environ.get("INFLUXDB_BUCKET", "gpu_metrics"),
    )

    if _repository:
        _tools = Tools(repository=_repository, influxdb=influxdb)
        _log_collector = LogCollector(
            repository   = _repository,
            storage_dir  = _bundle_output_dir,
            max_concurrent = 1,
            task_timeout = int(os.environ.get("AGENT_TASK_TIMEOUT", "1800")),
            download_timeout = int(os.environ.get("AGENT_DOWNLOAD_TIMEOUT", "1800")),
        )

    _llm = await _llm_from_db_or_env(_repository)
    if _llm:
        logger.info("LLM configured: %s", _llm.model)
    else:
        logger.info("LLM_MODEL not set — running in grounded-fallback mode only")

    max_steps = int(os.environ.get("AGENT_MAX_STEPS", "10"))
    logger.info(
        "Agent sidecar ready (max_steps=%d, include_examples=%s, bundle_dir=%s)",
        max_steps, _include_examples, _bundle_output_dir,
    )

    yield

    if _repository:
        await _repository.close()
    logger.info("Agent sidecar shutdown complete")


# ── App ───────────────────────────────────────────────────────────────────────

def create_app() -> FastAPI:
    return FastAPI(
        title       = "Gyanam Agent Sidecar",
        description = "Agentic evidence bundling for AMD Instinct GPU fleets",
        version     = "1.0.0",
        lifespan    = lifespan,
    )


app = create_app()


# ── Request / response models ─────────────────────────────────────────────────

class InvestigatePayload(BaseModel):
    alert_id: int
    severity: str   # "Critical" | "Warning"
    node:     str


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {
        "status":        "ok",
        "llm":           _llm.model if _llm else None,
        "grounded_only": _llm is None,
    }


@app.post("/reload-llm")
async def reload_llm():
    """Re-read LLM settings from the DB without restarting the container.

    Called by the API service after the operator saves new settings at
    /settings/llm. Returns the newly active model name.
    """
    global _llm
    if _repository is None:
        raise HTTPException(status_code=503, detail="Repository not initialised")
    _llm = await _llm_from_db_or_env(_repository)
    if _llm:
        logger.info("LLM reloaded from DB: %s", _llm.model)
    else:
        logger.info("LLM reloaded — no model configured, grounded-fallback mode")
    return {
        "ok":            True,
        "llm":           _llm.model if _llm else None,
        "grounded_only": _llm is None,
    }


@app.post("/investigate")
async def investigate_endpoint(payload: InvestigatePayload):
    """Called by the collector's bundle_callback after a Critical/Warning alert.

    Returns immediately with bundle_id. Investigation runs as an asyncio task.
    """
    if _repository is None:
        raise HTTPException(status_code=503, detail="Repository not initialised")
    if _tools is None:
        raise HTTPException(status_code=503, detail="Tools not initialised")

    # Create a pending bundle record immediately so callers have an ID
    bundle = await _repository.create_bundle(
        alert_id=payload.alert_id,
        node=payload.node,
    )

    # Fire-and-forget — investigation runs async, bundler executes BundleSpec
    asyncio.create_task(
        _run_investigation(bundle.id, payload.alert_id, payload.severity)
    )

    return {"bundle_id": bundle.id, "status": "pending"}


async def _run_investigation(bundle_id: int, alert_id: int, severity: str) -> None:
    """Run investigation and update bundle status. Exceptions are logged."""
    try:
        await _repository.update_bundle(bundle_id, status="assembling")

        # Fetch alert context first to get the real node name
        alert_ctx = await _tools.get_alert_context(alert_id)
        real_node = alert_ctx.get("node") or "unknown"
        if real_node != "unknown":
            await _repository.update_bundle(bundle_id, node=real_node)

        spec = await investigate(
            alert_id         = alert_id,
            severity         = severity,
            tools            = _tools,
            llm              = _llm or _no_llm_client(),
            include_examples = _include_examples,
        )

        await execute_bundle(
            bundle_id         = bundle_id,
            spec              = spec,
            alert_id          = alert_id,
            repository        = _repository,
            log_collector     = _log_collector,
            influxdb_url      = os.environ.get("INFLUXDB_URL",    "http://influxdb:8086"),
            influxdb_token    = os.environ.get("INFLUXDB_TOKEN",  ""),
            influxdb_org      = os.environ.get("INFLUXDB_ORG",    "prometheus"),
            influxdb_bucket   = os.environ.get("INFLUXDB_BUCKET", "gpu_metrics"),
            bundle_output_dir = _bundle_output_dir,
        )
        logger.info(
            "Bundle assembly complete for alert %d (bundle %d, tier=%s)",
            alert_id, bundle_id, spec._confidence_tier,
        )
    except Exception as e:
        logger.error(
            "Investigation failed for alert %d (bundle %d): %s",
            alert_id, bundle_id, e, exc_info=True,
        )
        if _repository:
            await _repository.update_bundle(bundle_id, status="failed")


def _no_llm_client() -> LLMClient:
    """Stub LLMClient with is_configured=False for grounded-only mode."""
    client = LLMClient(model="")
    return client


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    host = os.environ.get("AGENT_HOST", "0.0.0.0")
    port = int(os.environ.get("AGENT_PORT", "8082"))
    uvicorn.run(app, host=host, port=port, log_level="info")
