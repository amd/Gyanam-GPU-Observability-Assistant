# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Gyanam MCP server — external interface for customer agents.

Implements the Model Context Protocol over HTTP (JSON-RPC 2.0 subset):
  POST /mcp  with body {"method": "tools/list"} → tool catalogue
  POST /mcp  with body {"method": "tools/call", "params": {...}} → tool result

Auth: all requests require a valid Gyanam session cookie or Basic Auth via
the existing get_current_user dependency. No anonymous access.

This server is for EXTERNAL agents only (customer Jira agent, Nabu skills,
etc.). The internal bundling agent calls repository and influxdb_query directly
as Python imports and never calls this endpoint.
"""

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from ..api.auth import get_current_user
from ..api.dependencies import get_repository
from ..config import get_config, get_settings
from .schemas import MCPCallRequest, MCPCallResponse, MCPContent, MCPToolSchema, MCPToolsListResponse
from .tools import (
    tool_check_availability,
    tool_get_alert_history,
    tool_get_bundle_manifest,
    tool_get_bundle_path,
    tool_get_cper_status,
    tool_get_fleet_metric_snapshot,
    tool_get_metric_history,
    tool_list_ready_bundles,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# ---- Tool catalogue ----

_TOOLS: list[MCPToolSchema] = [
    MCPToolSchema(
        name="get_cper_status",
        description="Get the decoded CPER record for an alert. Returns IP block, UMC location, ACA registers, and error class. Returns cper_available=false if no CPER exists for the alert.",
        inputSchema={
            "type": "object",
            "properties": {
                "alert_id": {"type": "integer", "description": "DB-assigned alert ID"},
            },
            "required": ["alert_id"],
        },
    ),
    MCPToolSchema(
        name="get_alert_history",
        description="Get recent alerts for a node. Returns alert_id, severity, message_id, origin_of_condition, and occurred_at for each alert.",
        inputSchema={
            "type": "object",
            "properties": {
                "node":     {"type": "string", "description": "Node name (partial match)"},
                "hours":    {"type": "number", "description": "Lookback window in hours (default 1.0)"},
                "severity": {"type": "string", "description": "Filter by severity: Critical or Warning (default all)"},
                "limit":    {"type": "integer", "description": "Max results 1-1000 (default 100)"},
            },
            "required": ["node"],
        },
    ),
    MCPToolSchema(
        name="check_availability",
        description="Check which sensors have InfluxDB data for a node in a time window. OOB and DME sensors are reported separately. Returns coverage timestamps per available sensor.",
        inputSchema={
            "type": "object",
            "properties": {
                "node":         {"type": "string"},
                "sensor_names": {"type": "array", "items": {"type": "string"}},
                "window_start": {"type": "string", "description": "ISO8601 datetime"},
                "window_end":   {"type": "string", "description": "ISO8601 datetime"},
            },
            "required": ["node", "sensor_names", "window_start", "window_end"],
        },
    ),
    MCPToolSchema(
        name="get_metric_history",
        description="Time-series summaries (min/max/avg/last/trend) for sensors on a node. Optionally scoped to a single GPU by gpu_index (0-7).",
        inputSchema={
            "type": "object",
            "properties": {
                "node":         {"type": "string"},
                "sensor_names": {"type": "array", "items": {"type": "string"}},
                "hours":        {"type": "number", "description": "Lookback in hours (default 1.0)"},
                "gpu_index":    {"type": "integer", "description": "OAM index 0-7 (default all GPUs)"},
            },
            "required": ["node", "sensor_names"],
        },
    ),
    MCPToolSchema(
        name="get_fleet_metric_snapshot",
        description="Latest per-GPU reading for a sensor across all nodes. Parses OAM_N from sensor_path to identify GPU index.",
        inputSchema={
            "type": "object",
            "properties": {
                "sensor_name": {"type": "string"},
                "hours":       {"type": "number", "description": "Lookback in hours (default 1.0)"},
            },
            "required": ["sensor_name"],
        },
    ),
    MCPToolSchema(
        name="list_ready_bundles",
        description="List complete or partial evidence bundles for a node within a time window. Returns bundle_id, status, size, window, and confidence tier. Only complete and partial bundles are returned. If window_start/window_end are omitted, the last 24 hours are used.",
        inputSchema={
            "type": "object",
            "properties": {
                "node":         {"type": "string"},
                "window_start": {"type": "string", "description": "ISO8601 datetime (optional, default = now - 24h)"},
                "window_end":   {"type": "string", "description": "ISO8601 datetime (optional, default = now)"},
            },
            "required": ["node"],
        },
    ),
    MCPToolSchema(
        name="get_bundle_path",
        description="Get the local filesystem path to a bundle.tar.gz. Pass this path to a Jira MCP attachment tool. Returns an error if the bundle is not ready or the file is missing.",
        inputSchema={
            "type": "object",
            "properties": {
                "bundle_id": {"type": "integer"},
            },
            "required": ["bundle_id"],
        },
    ),
    MCPToolSchema(
        name="get_bundle_manifest",
        description="Get the full manifest.json contents for a bundle. Includes BundleSpec, scope_rationale, hypothesis, evidence_present/absent, and confidence tier.",
        inputSchema={
            "type": "object",
            "properties": {
                "bundle_id": {"type": "integer"},
            },
            "required": ["bundle_id"],
        },
    ),
]


# ---- Dispatcher ----

async def _dispatch(name: str, arguments: dict, repository, influxdb_cfg: dict) -> Any:
    """Route a tool call to its implementation."""
    url   = influxdb_cfg["url"]
    token = influxdb_cfg["token"]
    org   = influxdb_cfg["org"]
    bucket = influxdb_cfg["bucket"]
    bundle_output_dir = influxdb_cfg["bundle_output_dir"]
    bundle_url_base   = influxdb_cfg.get("bundle_url_base", "")
    bundle_url_ttl_seconds = influxdb_cfg.get("bundle_url_ttl_seconds", 300)

    if name == "get_cper_status":
        return await tool_get_cper_status(arguments["alert_id"], repository)

    if name == "get_alert_history":
        return await tool_get_alert_history(
            node=arguments["node"],
            hours=arguments.get("hours", 1.0),
            severity=arguments.get("severity"),
            limit=arguments.get("limit", 100),
            repository=repository,
        )

    if name == "check_availability":
        return await tool_check_availability(
            node=arguments["node"],
            sensor_names=arguments["sensor_names"],
            window_start=arguments["window_start"],
            window_end=arguments["window_end"],
            influxdb_url=url, influxdb_token=token,
            influxdb_org=org, influxdb_bucket=bucket,
        )

    if name == "get_metric_history":
        return await tool_get_metric_history(
            node=arguments["node"],
            sensor_names=arguments["sensor_names"],
            hours=arguments.get("hours", 1.0),
            gpu_index=arguments.get("gpu_index"),
            influxdb_url=url, influxdb_token=token,
            influxdb_org=org, influxdb_bucket=bucket,
        )

    if name == "get_fleet_metric_snapshot":
        return await tool_get_fleet_metric_snapshot(
            sensor_name=arguments["sensor_name"],
            hours=arguments.get("hours", 1.0),
            influxdb_url=url, influxdb_token=token,
            influxdb_org=org, influxdb_bucket=bucket,
        )

    if name == "list_ready_bundles":
        return await tool_list_ready_bundles(
            node=arguments["node"],
            window_start=arguments.get("window_start"),
            window_end=arguments.get("window_end"),
            repository=repository,
        )

    if name == "get_bundle_path":
        return await tool_get_bundle_path(
            bundle_id=arguments["bundle_id"],
            repository=repository,
            bundle_output_dir=bundle_output_dir,
            bundle_url_base=bundle_url_base,
            bundle_url_ttl_seconds=bundle_url_ttl_seconds,
        )

    if name == "get_bundle_manifest":
        return await tool_get_bundle_manifest(
            bundle_id=arguments["bundle_id"],
            repository=repository,
        )

    raise ValueError(f"Unknown tool: {name}")


# ---- Route ----

@router.post("/mcp")
async def mcp_endpoint(
    request: Request,
    user: str = Depends(get_current_user),
    repository=Depends(get_repository),
):
    """MCP JSON-RPC endpoint. Accepts tools/list and tools/call.

    Only active when mcp.enabled = true in config. Returns 404 otherwise so
    the endpoint is not discoverable when disabled.
    """
    config = get_config()
    if not config.mcp.enabled:
        raise HTTPException(status_code=404, detail="MCP server is not enabled")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    method = body.get("method")

    if method == "tools/list":
        return JSONResponse({"tools": [t.model_dump() for t in _TOOLS]})

    if method == "tools/call":
        params = body.get("params", {})
        name = params.get("name")
        arguments = params.get("arguments", {})

        if not name:
            raise HTTPException(status_code=400, detail="params.name is required")

        # Gather InfluxDB config from app settings.
        settings = get_settings()
        config = get_config()
        influxdb_cfg = {
            "url":    settings.influxdb_url or config.influxdb.url,
            "token":  settings.influxdb_token,
            "org":    settings.influxdb_org or config.influxdb.org,
            "bucket": settings.influxdb_bucket or config.influxdb.bucket,
            "bundle_output_dir": config.mcp.bundle_output_dir,
            "bundle_url_base":   config.mcp.bundle_url_base,
            "bundle_url_ttl_seconds": config.mcp.bundle_url_ttl_seconds,
        }

        try:
            result = await _dispatch(name, arguments, repository, influxdb_cfg)
            return JSONResponse({
                "content": [{"type": "text", "text": json.dumps(result)}],
                "isError": False,
            })
        except ValueError as e:
            return JSONResponse(
                {
                    "content": [{"type": "text", "text": str(e)}],
                    "isError": True,
                },
                status_code=400,
            )
        except Exception as e:
            logger.error("MCP tool %s failed: %s", name, e, exc_info=True)
            return JSONResponse(
                {
                    "content": [{"type": "text", "text": f"Tool execution failed: {type(e).__name__}"}],
                    "isError": True,
                },
                status_code=500,
            )

    raise HTTPException(status_code=400, detail=f"Unknown method: {method}")
