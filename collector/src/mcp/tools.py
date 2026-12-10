# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""MCP tool implementations — thin wrappers over repository and influxdb_query.

All tools are read-only. Credentials and raw BMC secrets are never returned.
get_bundle_path enforces a path-traversal guard: the resolved path must stay
within BUNDLE_OUTPUT_DIR.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..api.auth import mint_bundle_download_token
from ..database.repository import TargetRepository
from ..influxdb_query import (
    check_availability,
    get_fleet_metric_snapshot,
    get_metric_history,
)

logger = logging.getLogger(__name__)


def _parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


async def tool_get_cper_status(
    alert_id: int,
    repository: TargetRepository,
) -> dict:
    decoded = await repository.get_alert_cper(alert_id)
    if decoded is None:
        return {"cper_available": False, "alert_id": alert_id}
    # Never return raw BMC credentials — cper_decoded contains only decoded
    # hardware error records, no credentials.
    return {"cper_available": True, "alert_id": alert_id, "cper_decoded": decoded}


async def tool_get_alert_history(
    node: str,
    hours: float,
    severity: str | None,
    limit: int,
    repository: TargetRepository,
) -> list[dict]:
    from datetime import timedelta
    from sqlalchemy import select
    from ..database.models import Alert

    cutoff_naive = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=hours)
    async with repository.alert_session_factory() as session:
        q = (
            select(
                Alert.id,
                Alert.severity,
                Alert.message_id,
                Alert.origin_of_condition,
                Alert.occurred_at,
            )
            .where(
                Alert.target_name.ilike(f"%{node}%"),
                Alert.occurred_at >= cutoff_naive,
            )
            .order_by(Alert.occurred_at.desc())
            .limit(limit)
        )
        if severity:
            q = q.where(Alert.severity == severity)
        result = await session.execute(q)
        rows = result.all()

    return [
        {
            "alert_id": row.id,
            "severity": row.severity,
            "message_id": row.message_id,
            "origin_of_condition": row.origin_of_condition,
            "occurred_at": row.occurred_at.isoformat() if row.occurred_at else None,
        }
        for row in rows
    ]


async def tool_check_availability(
    node: str,
    sensor_names: list[str],
    window_start: str,
    window_end: str,
    influxdb_url: str,
    influxdb_token: str,
    influxdb_org: str,
    influxdb_bucket: str,
) -> dict:
    ws = _parse_iso(window_start)
    we = _parse_iso(window_end)
    result = await check_availability(
        influxdb_url, influxdb_token, influxdb_org, influxdb_bucket,
        node, sensor_names, ws, we,
    )
    return {
        "available": result.available,
        "unavailable": result.unavailable,
        "dme_available": result.dme_available,
        "dme_unavailable": result.dme_unavailable,
        "coverage": {k: _iso(v) for k, v in result.coverage.items()},
    }


async def tool_get_metric_history(
    node: str,
    sensor_names: list[str],
    hours: float,
    gpu_index: int | None,
    influxdb_url: str,
    influxdb_token: str,
    influxdb_org: str,
    influxdb_bucket: str,
) -> dict:
    summaries = await get_metric_history(
        influxdb_url, influxdb_token, influxdb_org, influxdb_bucket,
        node, sensor_names, hours, gpu_index,
    )
    return {
        name: {
            "min": s.min,
            "max": s.max,
            "avg": s.avg,
            "last": s.last,
            "trend": s.trend,
            "point_count": s.point_count,
        }
        for name, s in summaries.items()
    }


async def tool_get_fleet_metric_snapshot(
    sensor_name: str,
    hours: float,
    influxdb_url: str,
    influxdb_token: str,
    influxdb_org: str,
    influxdb_bucket: str,
) -> list[dict]:
    entries = await get_fleet_metric_snapshot(
        influxdb_url, influxdb_token, influxdb_org, influxdb_bucket,
        sensor_name, hours,
    )
    return [
        {
            "node_name": e.node_name,
            "gpu_index": e.gpu_index,
            "latest_value": e.latest_value,
            "timestamp": _iso(e.timestamp),
        }
        for e in entries
    ]


async def tool_list_ready_bundles(
    node: str,
    window_start: str | None = None,
    window_end: str | None = None,
    *,
    repository: TargetRepository,
) -> list[dict]:
    from datetime import timedelta

    now = datetime.now(UTC)
    ws = _parse_iso(window_start) if window_start else now - timedelta(hours=24)
    we = _parse_iso(window_end) if window_end else now
    bundles = await repository.list_bundles(node, ws, we)
    return [
        {
            "bundle_id": b.id,
            "alert_id": b.alert_id,
            "node": b.node,
            "status": b.status,
            "size_bytes": b.size_bytes,
            "window_start": _iso(b.window_start),
            "window_end": _iso(b.window_end),
            "agent_confidence_tier": b.agent_confidence_tier,
            "dme_enrichment_available": b.dme_enrichment_available,
            "created_at": _iso(b.created_at),
        }
        for b in bundles
    ]


async def tool_get_bundle_path(
    bundle_id: int,
    repository: TargetRepository,
    bundle_output_dir: str,
    bundle_url_base: str = "",
    bundle_url_ttl_seconds: int = 300,
) -> dict:
    bundle = await repository.get_bundle(bundle_id)
    if bundle is None:
        return {"error": f"bundle {bundle_id} not found"}
    if bundle.bundle_path is None:
        return {"error": f"bundle {bundle_id} has no path — status: {bundle.status}"}

    # Path traversal guard: resolved path must be within bundle_output_dir.
    output_dir = Path(bundle_output_dir).resolve()
    bundle_path = Path(bundle.bundle_path).resolve()
    if not str(bundle_path).startswith(str(output_dir)):
        logger.error(
            "Path traversal attempt: bundle %d path %s is outside %s",
            bundle_id, bundle_path, output_dir,
        )
        return {"error": "bundle path is outside the allowed directory"}

    if not bundle_path.exists():
        return {"error": f"bundle file not found on disk: {bundle_path}"}

    result = {
        "bundle_id": bundle_id,
        "path": str(bundle_path),
        "filename": bundle_path.name,
        "size_bytes": bundle.size_bytes,
    }

    # Same-host mode (no base URL configured) returns only the filesystem path,
    # exactly as before. Remote mode adds a short-lived signed download URL that
    # the orchestrating agent can fetch over HTTP without sharing the volume.
    if bundle_url_base:
        token = mint_bundle_download_token(bundle_id, ttl_seconds=bundle_url_ttl_seconds)
        result["download_url"] = (
            f"{bundle_url_base.rstrip('/')}"
            f"/logs/api/bundles/{bundle_id}/download/token?token={token}"
        )
        result["download_url_expires_at"] = _iso(
            datetime.now(UTC) + timedelta(seconds=bundle_url_ttl_seconds)
        )
    return result


async def tool_get_bundle_manifest(
    bundle_id: int,
    repository: TargetRepository,
) -> dict:
    bundle = await repository.get_bundle(bundle_id)
    if bundle is None:
        return {"error": f"bundle {bundle_id} not found"}
    if bundle.manifest is None:
        return {"error": f"bundle {bundle_id} has no manifest yet — status: {bundle.status}"}
    return bundle.manifest
