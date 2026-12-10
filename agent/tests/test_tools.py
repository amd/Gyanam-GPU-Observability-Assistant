# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for agent tool wrappers (mocked repo and InfluxDB)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.src.tools import InfluxDBConfig, Tools
from collector.src.influxdb_query import AvailabilityResult, FleetEntry, MetricSummary

NOW = datetime.now(UTC)
WS  = NOW - timedelta(hours=1)

INFLUXDB = InfluxDBConfig(
    url="http://influxdb:8086",
    token="test-token",
    org="test-org",
    bucket="gpu_metrics",
)


def _mock_alert(alert_id=1, node="ARQ-1027", severity="Critical",
                message_id="Thermal.1.0.OverTemperature",
                origin="/redfish/v1/Chassis/OAM_3/Sensors/GPU_3_DIE_TEMP",
                occurred_at=None):
    a = MagicMock()
    a.id = alert_id
    a.target_name = node
    a.severity = severity
    a.message_id = message_id
    a.origin_of_condition = origin
    a.occurred_at = occurred_at or NOW - timedelta(minutes=10)
    return a


def _mock_repo(alert=None, cper=None, alert_history_rows=None, target_host=None):
    repo = MagicMock()
    repo.get_alert = AsyncMock(return_value=alert)
    repo.get_alert_cper = AsyncMock(return_value=cper)
    target = MagicMock()
    target.host = target_host or "10.0.0.1"
    repo.get_target_by_name = AsyncMock(return_value=target)

    # Mock alert_session_factory context manager for get_alert_history
    session = MagicMock()
    rows = alert_history_rows or []
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: rows))
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    repo.alert_session_factory = MagicMock(return_value=cm)
    return repo


def _tools(repo=None, influxdb=None):
    return Tools(repo or _mock_repo(), influxdb or INFLUXDB)


# ---- get_alert_context ----

async def test_get_alert_context_found():
    alert = _mock_alert()
    cper = {"ip_block": "UMC (HBM memory)"}
    repo = _mock_repo(alert=alert, cper=cper)
    tools = _tools(repo=repo)

    ctx = await tools.get_alert_context(1)
    assert ctx["found"] is True
    assert ctx["node"] == "ARQ-1027"
    assert ctx["severity"] == "Critical"
    assert ctx["cper_available"] is True
    assert ctx["cper_decoded"]["ip_block"] == "UMC (HBM memory)"


async def test_get_alert_context_not_found():
    repo = _mock_repo(alert=None)
    tools = _tools(repo=repo)

    ctx = await tools.get_alert_context(9999)
    assert ctx["found"] is False
    assert ctx["severity"] is None
    assert ctx["cper_decoded"] is None


async def test_get_alert_context_no_cper():
    alert = _mock_alert()
    repo = _mock_repo(alert=alert, cper=None)
    tools = _tools(repo=repo)

    ctx = await tools.get_alert_context(1)
    assert ctx["cper_available"] is False
    assert ctx["cper_decoded"] is None


# ---- get_cper_status ----

async def test_get_cper_status_with_cper():
    cper = {"ip_block": "PCS_XGMI"}
    repo = _mock_repo(cper=cper)
    tools = _tools(repo=repo)

    result = await tools.get_cper_status(1)
    assert result["cper_available"] is True
    assert result["cper_decoded"]["ip_block"] == "PCS_XGMI"


async def test_get_cper_status_no_cper():
    repo = _mock_repo(cper=None)
    tools = _tools(repo=repo)

    result = await tools.get_cper_status(1)
    assert result["cper_available"] is False


# ---- get_alert_history ----

async def test_get_alert_history_returns_rows():
    row = MagicMock()
    row.id = 42
    row.severity = "Critical"
    row.message_id = "Thermal.1.0.OverTemperature"
    row.origin_of_condition = "/Chassis/OAM_3/Sensors/GPU_3_DIE_TEMP"
    row.occurred_at = NOW - timedelta(minutes=5)

    repo = _mock_repo(alert_history_rows=[row])
    tools = _tools(repo=repo)

    history = await tools.get_alert_history("ARQ-1027", hours=1.0)
    assert len(history) == 1
    assert history[0]["alert_id"] == 42
    assert history[0]["severity"] == "Critical"


async def test_get_alert_history_empty():
    repo = _mock_repo(alert_history_rows=[])
    tools = _tools(repo=repo)

    history = await tools.get_alert_history("ARQ-1027")
    assert history == []


# ---- check_availability ----

async def test_check_availability_returns_structured_result():
    mock_result = AvailabilityResult(
        available=["gpu_die_temp_celsius"],
        unavailable=[],
        dme_available=["GPU_AFID_ERRORS"],
        dme_unavailable=[],
        coverage={"gpu_die_temp_celsius": WS},
    )
    tools = _tools()
    with patch("agent.src.tools._check_availability", AsyncMock(return_value=mock_result)):
        result = await tools.check_availability("ARQ-1027", ["gpu_die_temp_celsius"], WS, NOW)

    assert "gpu_die_temp_celsius" in result["available"]
    assert "GPU_AFID_ERRORS" in result["dme_available"]
    assert result["coverage"]["gpu_die_temp_celsius"] is not None


# ---- get_metric_history ----

async def test_get_metric_history_returns_summaries():
    mock_summaries = {
        "gpu_die_temp_celsius": MetricSummary(
            sensor_name="gpu_die_temp_celsius",
            min=63.0, max=83.0, avg=73.0, last=83.0,
            trend="rising", point_count=10,
        )
    }
    tools = _tools()
    with patch("agent.src.tools._get_metric_history", AsyncMock(return_value=mock_summaries)):
        result = await tools.get_metric_history("ARQ-1027", ["gpu_die_temp_celsius"])

    assert "gpu_die_temp_celsius" in result
    s = result["gpu_die_temp_celsius"]
    assert s["min"] == 63.0
    assert s["trend"] == "rising"
    assert s["point_count"] == 10


# ---- get_fleet_metric_snapshot ----

async def test_get_fleet_metric_snapshot_returns_entries():
    mock_entries = [
        FleetEntry(node_name="ARQ-1027", gpu_index=3, latest_value=83.0, timestamp=NOW),
        FleetEntry(node_name="ARQ-1028", gpu_index=7, latest_value=45.0, timestamp=NOW),
    ]
    tools = _tools()
    with patch("agent.src.tools._get_fleet_metric_snapshot", AsyncMock(return_value=mock_entries)):
        result = await tools.get_fleet_metric_snapshot("gpu_die_temp_celsius")

    assert len(result) == 2
    assert result[0]["node_name"] == "ARQ-1027"
    assert result[0]["gpu_index"] == 3
    assert result[1]["latest_value"] == 45.0


# ---- call dispatcher ----

async def test_call_dispatches_get_cper_status():
    repo = _mock_repo(cper={"ip_block": "UMC"})
    tools = _tools(repo=repo)
    result = await tools.call("get_cper_status", {"alert_id": 1})
    assert result["cper_available"] is True


async def test_call_dispatches_check_availability():
    mock_result = AvailabilityResult(available=["vr_status"])
    tools = _tools()
    with patch("agent.src.tools._check_availability", AsyncMock(return_value=mock_result)):
        result = await tools.call("check_availability", {
            "node": "ARQ-1027",
            "sensor_names": ["vr_status"],
            "window_start": WS.isoformat(),
            "window_end":   NOW.isoformat(),
        })
    assert "vr_status" in result["available"]


async def test_call_unknown_tool_raises():
    tools = _tools()
    with pytest.raises(ValueError, match="Unknown tool"):
        await tools.call("nonexistent_tool", {})


async def test_call_parses_iso_window_strings():
    """Ensure ISO string window args are parsed to datetime before dispatch."""
    mock_result = AvailabilityResult()
    tools = _tools()
    with patch("agent.src.tools._check_availability", AsyncMock(return_value=mock_result)) as mock:
        await tools.call("check_availability", {
            "node": "ARQ-1027",
            "sensor_names": ["gpu_die_temp_celsius"],
            "window_start": WS.isoformat(),
            "window_end":   NOW.isoformat(),
        })
    # Verify _check_availability received datetime objects, not strings
    call_args = mock.call_args[0]
    assert isinstance(call_args[6], datetime)  # window_start
    assert isinstance(call_args[7], datetime)  # window_end
