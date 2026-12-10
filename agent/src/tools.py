# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Agent tool wrappers — direct Python imports over repository and influxdb_query.

The bundling agent calls these functions during its investigation loop. They
are thin typed wrappers that normalise return shapes to JSON-serializable dicts
so the LLM receives consistent, predictable inputs. No HTTP, no MCP protocol.

The Tools class is constructed once at agent startup with the TargetRepository
instance and InfluxDB connection params, then injected into the agent loop.
Tests inject mocks through the constructor — no env var patching needed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from collector.src.database.models import Alert
from collector.src.database.repository import TargetRepository
from collector.src.influxdb_query import (
    check_availability as _check_availability,
    get_fleet_metric_snapshot as _get_fleet_metric_snapshot,
    get_metric_history as _get_metric_history,
)

logger = logging.getLogger(__name__)


@dataclass
class InfluxDBConfig:
    url:    str
    token:  str
    org:    str
    bucket: str


def _iso_naive_utc(dt: datetime | None) -> str | None:
    """ISO-8601 string in naive UTC (no offset suffix).

    SQLAlchemy returns tz-aware datetimes for Postgres timestamptz columns
    while SQLite returns naive ones. The agent pipeline (LLM window bounds,
    validator comparisons, InfluxDB _rfc3339) assumes naive UTC, so strip the
    tzinfo instead of serialising an offset — this keeps comparisons and
    manifest timestamps consistent across SQLite and Postgres.
    """
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.isoformat()


class Tools:
    """Typed tool wrappers injected into the agent investigation loop.

    All methods return JSON-serializable dicts. Unknown or unavailable data
    is represented as None values rather than raising, so the agent can reason
    about what evidence is missing without crashing.
    """

    def __init__(self, repository: TargetRepository, influxdb: InfluxDBConfig) -> None:
        self._repo     = repository
        self._influxdb = influxdb

    # ---- Alert context (used to build the initial prompt) ----

    async def get_alert_context(self, alert_id: int) -> dict:
        """Fetch the full alert record needed to start investigation.

        Returns severity, message_id, origin_of_condition, occurred_at,
        and any existing CPER decode. All fields are present; absent values
        are None rather than missing keys.
        """
        alert = await self._repo.get_alert(alert_id)
        if alert is None:
            return {
                "alert_id":            alert_id,
                "found":               False,
                "severity":            None,
                "message_id":          None,
                "origin_of_condition": None,
                "occurred_at":         None,
                "cper_decoded":        None,
            }

        cper = await self._repo.get_alert_cper(alert_id)

        # Look up the BMC host (IP) — InfluxDB stores metrics tagged with
        # target.host, not target.target_name.
        target = await self._repo.get_target_by_name(alert.target_name)
        influxdb_host = target.host if target else alert.target_name

        return {
            "alert_id":            alert_id,
            "found":               True,
            "node":                alert.target_name,
            "influxdb_host":       influxdb_host,
            "severity":            alert.severity,
            "message_id":          alert.message_id,
            "origin_of_condition": alert.origin_of_condition,
            "occurred_at":         _iso_naive_utc(alert.occurred_at),
            "cper_decoded":        cper,
            "cper_available":      cper is not None,
        }

    # ---- Investigation tools ----

    async def get_cper_status(self, alert_id: int) -> dict:
        """Return the decoded CPER for an alert, or cper_available=False."""
        decoded = await self._repo.get_alert_cper(alert_id)
        if decoded is None:
            return {"cper_available": False, "alert_id": alert_id}
        return {"cper_available": True, "alert_id": alert_id, "cper_decoded": decoded}

    async def get_alert_history(
        self,
        node: str,
        hours: float = 1.0,
        severity: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Recent alerts for a node, ordered newest first."""
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=hours)
        async with self._repo.alert_session_factory() as session:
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
                    Alert.occurred_at >= cutoff,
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
                "alert_id":            row.id,
                "severity":            row.severity,
                "message_id":          row.message_id,
                "origin_of_condition": row.origin_of_condition,
                "occurred_at":         _iso_naive_utc(row.occurred_at),
            }
            for row in rows
        ]

    async def check_availability(
        self,
        node: str,
        sensor_names: list[str],
        window_start: datetime,
        window_end:   datetime,
        influxdb_host: str | None = None,
    ) -> dict:
        """Check which sensors have InfluxDB data in the window.

        OOB and DME sensors reported separately so the agent can make
        informed decisions about window extent and DME enrichment.
        """
        result = await _check_availability(
            self._influxdb.url,
            self._influxdb.token,
            self._influxdb.org,
            self._influxdb.bucket,
            influxdb_host or node,
            sensor_names,
            window_start,
            window_end,
        )
        return {
            "available":      result.available,
            "unavailable":    result.unavailable,
            "dme_available":  result.dme_available,
            "dme_unavailable": result.dme_unavailable,
            "coverage":       {
                k: v.isoformat() if v else None
                for k, v in result.coverage.items()
            },
        }

    async def get_metric_history(
        self,
        node: str,
        sensor_names: list[str],
        hours: float = 1.0,
        gpu_index: int | None = None,
        influxdb_host: str | None = None,
    ) -> dict:
        """Time-series summaries (min/max/avg/last/trend) for sensors on a node."""
        summaries = await _get_metric_history(
            self._influxdb.url,
            self._influxdb.token,
            self._influxdb.org,
            self._influxdb.bucket,
            influxdb_host or node,
            sensor_names,
            hours,
            gpu_index,
        )
        return {
            name: {
                "min":         s.min,
                "max":         s.max,
                "avg":         s.avg,
                "last":        s.last,
                "trend":       s.trend,
                "point_count": s.point_count,
            }
            for name, s in summaries.items()
        }

    async def get_fleet_metric_snapshot(
        self,
        sensor_name: str,
        hours: float = 1.0,
    ) -> list[dict]:
        """Latest per-GPU reading for a sensor across all nodes."""
        entries = await _get_fleet_metric_snapshot(
            self._influxdb.url,
            self._influxdb.token,
            self._influxdb.org,
            self._influxdb.bucket,
            sensor_name,
            hours,
        )
        return [
            {
                "node_name":     e.node_name,
                "gpu_index":     e.gpu_index,
                "latest_value":  e.latest_value,
                "timestamp":     e.timestamp.isoformat() if e.timestamp else None,
            }
            for e in entries
        ]

    async def call(self, tool_name: str, tool_args: dict) -> dict:
        """Dispatch a tool call by name. Used by the agent loop.

        Raises ValueError for unknown tool names so the loop can handle it
        as a model error rather than crashing.
        """
        if tool_name == "get_cper_status":
            return await self.get_cper_status(**tool_args)
        if tool_name == "get_alert_history":
            return await self.get_alert_history(**tool_args)
        if tool_name == "check_availability":
            # window args arrive as ISO strings from the LLM
            args = dict(tool_args)
            for key in ("window_start", "window_end"):
                if key in args and isinstance(args[key], str):
                    args[key] = datetime.fromisoformat(args[key])
            return await self.check_availability(**args)
        if tool_name == "get_metric_history":
            return await self.get_metric_history(**tool_args)
        if tool_name == "get_fleet_metric_snapshot":
            return await self.get_fleet_metric_snapshot(**tool_args)
        raise ValueError(f"Unknown tool: {tool_name!r}")
