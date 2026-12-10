# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for the InfluxDB query layer (mocked InfluxDBClientAsync)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.influxdb_query import (
    _is_dme,
    _is_valid_sensor,
    _trend,
    check_availability,
    export_metric_csv,
    get_fleet_metric_snapshot,
    get_metric_history,
)

URL = "http://influxdb:8086"
TOKEN = "test-token"
ORG = "test-org"
BUCKET = "gpu_metrics"
NODE = "ARQ-1027"
NOW = datetime(2026, 7, 20, 17, 25, 0, tzinfo=UTC)
WIN_START = NOW - timedelta(hours=1)


def _record(value, host=NODE, sensor_path="OAM_3/Sensors/HBM_TEMP", ts=None):
    r = MagicMock()
    r.get_value.return_value = value
    r.get_time.return_value = ts or NOW
    r.values = {"host": host, "sensor_path": sensor_path}
    return r


def _table(records):
    t = MagicMock()
    t.records = records
    return t


def _mock_client(tables):
    query_api = MagicMock()
    query_api.query = AsyncMock(return_value=tables)
    client = MagicMock()
    client.query_api.return_value = query_api
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


# ---- sensor validation ----

def test_valid_oob_sensor():
    assert _is_valid_sensor("gpu_die_temp_celsius")
    assert _is_valid_sensor("vr_status")
    assert _is_valid_sensor("retimer_metric")


def test_invalid_sensor():
    assert not _is_valid_sensor("nonexistent_sensor")
    assert not _is_valid_sensor("")


def test_dme_sensors_are_valid():
    assert _is_valid_sensor("GPU_AFID_ERRORS")
    assert _is_valid_sensor("GPU_VIOLATION_PPT_RESIDENCY_PERCENTAGE")
    assert _is_valid_sensor("GPU_ECC_CORRECT_TOTAL")
    assert _is_valid_sensor("GPU_XGMI_LINK_TX")


def test_is_dme():
    assert _is_dme("GPU_AFID_ERRORS")
    assert _is_dme("GPU_VIOLATION_VR_THERMAL_RESIDENCY_PERCENTAGE")
    assert not _is_dme("gpu_die_temp_celsius")
    assert not _is_dme("vr_status")


# ---- _trend ----

def test_trend_rising():
    assert _trend([10.0, 11.0, 12.0, 15.0]) == "rising"


def test_trend_falling():
    assert _trend([15.0, 14.0, 13.0, 10.0]) == "falling"


def test_trend_stable():
    assert _trend([10.0, 10.1, 9.9, 10.0]) == "stable"


def test_trend_unknown_single_point():
    assert _trend([10.0]) == "unknown"


def test_trend_unknown_empty():
    assert _trend([]) == "unknown"


# ---- get_metric_history ----

async def test_get_metric_history_returns_summary():
    records = [_record(63.0), _record(73.0), _record(83.0)]
    client = _mock_client([_table(records)])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await get_metric_history(
            URL, TOKEN, ORG, BUCKET, NODE, ["gpu_die_temp_celsius"], hours=1.0,
        )
    s = result["gpu_die_temp_celsius"]
    assert s.min == 63.0
    assert s.max == 83.0
    assert s.point_count == 3
    assert s.trend == "rising"


async def test_get_metric_history_no_data_returns_empty_summary():
    client = _mock_client([])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await get_metric_history(
            URL, TOKEN, ORG, BUCKET, NODE, ["gpu_die_temp_celsius"], hours=1.0,
        )
    s = result["gpu_die_temp_celsius"]
    assert s.point_count == 0
    assert s.min is None
    assert s.trend == "unknown"


async def test_get_metric_history_skips_unknown_sensor():
    client = _mock_client([])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await get_metric_history(
            URL, TOKEN, ORG, BUCKET, NODE, ["nonexistent_sensor"], hours=1.0,
        )
    assert "nonexistent_sensor" not in result


async def test_get_metric_history_exception_returns_empty_summary():
    query_api = MagicMock()
    query_api.query = AsyncMock(side_effect=Exception("connection refused"))
    client = MagicMock()
    client.query_api.return_value = query_api
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await get_metric_history(
            URL, TOKEN, ORG, BUCKET, NODE, ["gpu_die_temp_celsius"], hours=1.0,
        )
    assert result["gpu_die_temp_celsius"].point_count == 0


# ---- get_fleet_metric_snapshot ----

async def test_get_fleet_metric_snapshot_returns_entries():
    records = [
        _record(63.0, host="ARQ-1027", sensor_path="OAM_3/Sensors/GPU_3_DIE_TEMP"),
        _record(45.0, host="ARQ-1028", sensor_path="OAM_7/Sensors/GPU_7_DIE_TEMP"),
    ]
    client = _mock_client([_table(records)])
    with patch("src.influxdb_query._build_client", return_value=client):
        entries = await get_fleet_metric_snapshot(
            URL, TOKEN, ORG, BUCKET, "gpu_die_temp_celsius",
        )
    assert len(entries) == 2
    assert {e.node_name for e in entries} == {"ARQ-1027", "ARQ-1028"}


async def test_get_fleet_metric_snapshot_parses_gpu_index():
    records = [_record(63.0, sensor_path="OAM_5/Sensors/GPU_5_DIE_TEMP")]
    client = _mock_client([_table(records)])
    with patch("src.influxdb_query._build_client", return_value=client):
        entries = await get_fleet_metric_snapshot(
            URL, TOKEN, ORG, BUCKET, "gpu_die_temp_celsius",
        )
    assert entries[0].gpu_index == 5


async def test_get_fleet_metric_snapshot_none_gpu_index_when_no_oam():
    records = [_record(63.0, sensor_path="UBB/Sensors/SYSTEM_HEALTH")]
    client = _mock_client([_table(records)])
    with patch("src.influxdb_query._build_client", return_value=client):
        entries = await get_fleet_metric_snapshot(
            URL, TOKEN, ORG, BUCKET, "system_health",
        )
    assert entries[0].gpu_index is None


async def test_get_fleet_metric_snapshot_unknown_sensor_returns_empty():
    client = _mock_client([])
    with patch("src.influxdb_query._build_client", return_value=client):
        entries = await get_fleet_metric_snapshot(
            URL, TOKEN, ORG, BUCKET, "nonexistent_sensor",
        )
    assert entries == []


# ---- check_availability ----

async def test_check_availability_present_oob_sensor():
    client = _mock_client([_table([_record(100.0)])])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["gpu_die_temp_celsius"], WIN_START, NOW,
        )
    assert "gpu_die_temp_celsius" in result.available
    assert "gpu_die_temp_celsius" not in result.unavailable


async def test_check_availability_absent_sensor():
    client = _mock_client([])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["gpu_die_temp_celsius"], WIN_START, NOW,
        )
    assert "gpu_die_temp_celsius" in result.unavailable
    assert "gpu_die_temp_celsius" not in result.available


async def test_check_availability_dme_present_goes_to_dme_available():
    client = _mock_client([_table([_record(5.0)])])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["GPU_AFID_ERRORS"], WIN_START, NOW,
        )
    assert "GPU_AFID_ERRORS" in result.dme_available
    assert "GPU_AFID_ERRORS" not in result.available


async def test_check_availability_dme_absent_goes_to_dme_unavailable():
    client = _mock_client([])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["GPU_AFID_ERRORS"], WIN_START, NOW,
        )
    assert "GPU_AFID_ERRORS" in result.dme_unavailable
    assert "GPU_AFID_ERRORS" not in result.unavailable


async def test_check_availability_coverage_timestamp():
    ts = datetime(2026, 7, 20, 16, 30, 0, tzinfo=UTC)
    client = _mock_client([_table([_record(100.0, ts=ts)])])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["gpu_die_temp_celsius"], WIN_START, NOW,
        )
    assert result.coverage["gpu_die_temp_celsius"] == ts


async def test_check_availability_skips_unknown_sensor():
    client = _mock_client([])
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["nonexistent_sensor"], WIN_START, NOW,
        )
    assert "nonexistent_sensor" not in result.available
    assert "nonexistent_sensor" not in result.unavailable


# ---- export_metric_csv ----

async def test_export_metric_csv_writes_rows(tmp_path):
    records = [
        _record(63.0, sensor_path="OAM_3/Sensors/HBM_TEMP"),
        _record(65.0, sensor_path="OAM_3/Sensors/HBM_TEMP"),
    ]
    client = _mock_client([_table(records)])
    out = tmp_path / "telemetry.csv"
    with patch("src.influxdb_query._build_client", return_value=client):
        count = await export_metric_csv(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["gpu_die_temp_celsius"], WIN_START, NOW, out,
        )
    assert count == 2
    assert out.exists()
    lines = out.read_text().splitlines()
    assert lines[0] == "timestamp,measurement,sensor_path,host,gpu_index,value"
    assert len(lines) == 3  # header + 2 data rows


async def test_export_metric_csv_skips_unknown_sensor(tmp_path):
    client = _mock_client([])
    out = tmp_path / "telemetry.csv"
    with patch("src.influxdb_query._build_client", return_value=client):
        count = await export_metric_csv(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["nonexistent_sensor"], WIN_START, NOW, out,
        )
    assert count == 0


async def test_export_metric_csv_creates_parent_dirs(tmp_path):
    records = [_record(63.0)]
    client = _mock_client([_table(records)])
    out = tmp_path / "deep" / "nested" / "telemetry.csv"
    with patch("src.influxdb_query._build_client", return_value=client):
        await export_metric_csv(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["gpu_die_temp_celsius"], WIN_START, NOW, out,
        )
    assert out.exists()


async def test_export_metric_csv_gpu_index_in_row(tmp_path):
    records = [_record(63.0, sensor_path="OAM_7/Sensors/GPU_7_DIE_TEMP")]
    client = _mock_client([_table(records)])
    out = tmp_path / "telemetry.csv"
    with patch("src.influxdb_query._build_client", return_value=client):
        await export_metric_csv(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["gpu_die_temp_celsius"], WIN_START, NOW, out,
        )
    lines = out.read_text().splitlines()
    assert "7" in lines[1]  # gpu_index column


# ---- exception paths ----

async def test_get_fleet_metric_snapshot_exception_returns_empty():
    query_api = MagicMock()
    query_api.query = AsyncMock(side_effect=Exception("influx down"))
    client = MagicMock()
    client.query_api.return_value = query_api
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    with patch("src.influxdb_query._build_client", return_value=client):
        entries = await get_fleet_metric_snapshot(
            URL, TOKEN, ORG, BUCKET, "gpu_die_temp_celsius",
        )
    assert entries == []


async def test_check_availability_query_exception_marks_unavailable():
    query_api = MagicMock()
    query_api.query = AsyncMock(side_effect=Exception("influx down"))
    client = MagicMock()
    client.query_api.return_value = query_api
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["gpu_die_temp_celsius"], WIN_START, NOW,
        )
    assert "gpu_die_temp_celsius" in result.unavailable


async def test_check_availability_dme_query_exception_marks_unavailable():
    query_api = MagicMock()
    query_api.query = AsyncMock(side_effect=Exception("influx down"))
    client = MagicMock()
    client.query_api.return_value = query_api
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    with patch("src.influxdb_query._build_client", return_value=client):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["GPU_AFID_ERRORS"], WIN_START, NOW,
        )
    assert "GPU_AFID_ERRORS" in result.dme_unavailable


async def test_check_availability_empty_sensor_list():
    with patch("src.influxdb_query._build_client", return_value=_mock_client([])):
        result = await check_availability(
            URL, TOKEN, ORG, BUCKET, NODE, [], WIN_START, NOW,
        )
    assert result.available == [] and result.unavailable == []


async def test_export_metric_csv_query_exception_counts_zero(tmp_path):
    query_api = MagicMock()
    query_api.query = AsyncMock(side_effect=Exception("influx down"))
    client = MagicMock()
    client.query_api.return_value = query_api
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    out = tmp_path / "telemetry.csv"
    with patch("src.influxdb_query._build_client", return_value=client):
        count = await export_metric_csv(
            URL, TOKEN, ORG, BUCKET, NODE,
            ["gpu_die_temp_celsius"], WIN_START, NOW, out,
        )
    assert count == 0
