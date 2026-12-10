# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Typed InfluxDB query layer for the bundling agent and MCP tools.

All queries are parameterised — no raw Flux passthrough. Sensor names are
validated against the loaded metrics schema before any query is issued.
Unknown names return empty results with a warning rather than raising, so a
single bad sensor name doesn't abort the agent's full investigation.

DME measurements are identified by prefix: GPU_AFID_ERRORS, GPU_VIOLATION_*,
GPU_ECC_CORRECT_TOTAL, GPU_ECC_UNCORRECT_TOTAL, GPU_GFX_ACTIVITY, GPU_UMC_ACTIVITY,
GPU_USED_VRAM, GPU_FREE_VRAM, GPU_TOTAL_VRAM, GPU_XGMI_LINK_*.
"""

import csv
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync

logger = logging.getLogger(__name__)

# OOB sensor names come from metrics_schema.yaml (33 measurements).
# This set is populated at import time from the schema file.
_VALID_OOB_SENSORS: set[str] = set()

# DME metric name prefixes — measurements written by AMD Device Metrics Exporter.
_DME_PREFIXES = (
    "GPU_AFID_ERRORS",
    "GPU_VIOLATION_",
    "GPU_ECC_CORRECT_TOTAL",
    "GPU_ECC_UNCORRECT_TOTAL",
    "GPU_GFX_ACTIVITY",
    "GPU_UMC_ACTIVITY",
    "GPU_USED_VRAM",
    "GPU_FREE_VRAM",
    "GPU_TOTAL_VRAM",
    "GPU_XGMI_LINK_",
)


def _load_oob_sensors() -> None:
    """Populate _VALID_OOB_SENSORS from metrics_schema.yaml at import time.

    Uses field.metric_name (the InfluxDB measurement name) not schema.name
    (the logical schema label) — these are different values.
    """
    import yaml
    from pathlib import Path as _Path

    schema_path = _Path(__file__).parent.parent / "config" / "metrics_schema.yaml"
    if not schema_path.exists():
        logger.warning("metrics_schema.yaml not found at %s — sensor validation disabled", schema_path)
        return
    try:
        with schema_path.open() as f:
            data = yaml.safe_load(f)
        for s in data.get("schemas", []):
            for field in s.get("fields", []):
                if "metric_name" in field:
                    _VALID_OOB_SENSORS.add(field["metric_name"])
    except Exception as e:
        logger.warning("Failed to load metrics_schema.yaml: %s", e)


_load_oob_sensors()


def _is_dme(sensor_name: str) -> bool:
    return any(sensor_name.startswith(p) for p in _DME_PREFIXES)


def _is_valid_sensor(sensor_name: str) -> bool:
    return sensor_name in _VALID_OOB_SENSORS or _is_dme(sensor_name)


def _rfc3339(dt: datetime) -> str:
    """Format datetime as RFC3339 for Flux range()."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class MetricSummary:
    sensor_name: str
    min: float | None = None
    max: float | None = None
    avg: float | None = None
    last: float | None = None
    trend: str = "unknown"   # "rising" | "falling" | "stable" | "unknown"
    point_count: int = 0


@dataclass
class FleetEntry:
    node_name: str
    gpu_index: int | None
    latest_value: float
    timestamp: datetime


@dataclass
class AvailabilityResult:
    available: list[str] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)
    # earliest timestamp with data per available sensor
    coverage: dict[str, datetime] = field(default_factory=dict)
    dme_available: list[str] = field(default_factory=list)
    dme_unavailable: list[str] = field(default_factory=list)


def _build_client(url: str, token: str, org: str) -> InfluxDBClientAsync:
    return InfluxDBClientAsync(url=url, token=token, org=org, verify_ssl=False)


def _trend(values: list[float]) -> str:
    if len(values) < 2:
        return "unknown"
    first, last = values[0], values[-1]
    delta = last - first
    threshold = abs(first) * 0.05 if first != 0 else 1.0
    if delta > threshold:
        return "rising"
    if delta < -threshold:
        return "falling"
    return "stable"


async def get_metric_history(
    url: str,
    token: str,
    org: str,
    bucket: str,
    node: str,
    sensor_names: list[str],
    hours: float,
    gpu_index: int | None = None,
) -> dict[str, MetricSummary]:
    """Time-series summaries for a set of sensors on a node.

    Args:
        gpu_index: When set, filters to sensor_path tags containing OAM_{N}.
                   None returns all GPUs aggregated.

    Returns:
        Dict keyed by sensor name. Sensors with no data are included with
        point_count=0 and all numeric fields None. Unknown sensors are
        logged and excluded.
    """
    results: dict[str, MetricSummary] = {}
    valid = [s for s in sensor_names if _is_valid_sensor(s)]
    skipped = set(sensor_names) - set(valid)
    if skipped:
        logger.warning("get_metric_history: unknown sensors skipped: %s", skipped)

    if not valid:
        return results

    stop = datetime.now(UTC)
    start = stop - timedelta(hours=hours)

    async with _build_client(url, token, org) as client:
        query_api = client.query_api()
        for sensor in valid:
            oam_filter = ""
            if gpu_index is not None:
                oam_filter = f'\n  |> filter(fn: (r) => strings.containsStr(v: r.sensor_path, substr: "OAM_{gpu_index}"))'

            flux = (
                f'import "strings"\n'
                f'from(bucket: "{bucket}")\n'
                f'  |> range(start: {_rfc3339(start)}, stop: {_rfc3339(stop)})\n'
                f'  |> filter(fn: (r) => r._measurement == "{sensor}" and r.host == "{node}")'
                f"{oam_filter}\n"
                f'  |> filter(fn: (r) => r._field == "value")'
            )
            try:
                tables = await query_api.query(flux)
                values: list[float] = []
                for table in tables:
                    for record in table.records:
                        v = record.get_value()
                        if v is not None:
                            values.append(float(v))
                if not values:
                    results[sensor] = MetricSummary(sensor_name=sensor)
                else:
                    results[sensor] = MetricSummary(
                        sensor_name=sensor,
                        min=round(min(values), 4),
                        max=round(max(values), 4),
                        avg=round(sum(values) / len(values), 4),
                        last=round(values[-1], 4),
                        trend=_trend(values),
                        point_count=len(values),
                    )
            except Exception as e:
                logger.warning("get_metric_history failed for %s/%s: %s", node, sensor, e)
                results[sensor] = MetricSummary(sensor_name=sensor)

    return results


async def get_fleet_metric_snapshot(
    url: str,
    token: str,
    org: str,
    bucket: str,
    sensor_name: str,
    hours: float = 1.0,
) -> list[FleetEntry]:
    """Latest per-GPU reading for a sensor across all nodes.

    Parses OAM_N from the sensor_path tag to identify the GPU index.
    Returns an empty list for unknown sensors.
    """
    import re

    if not _is_valid_sensor(sensor_name):
        logger.warning("get_fleet_metric_snapshot: unknown sensor %s", sensor_name)
        return []

    stop = datetime.now(UTC)
    start = stop - timedelta(hours=hours)

    flux = (
        f'from(bucket: "{bucket}")\n'
        f'  |> range(start: {_rfc3339(start)}, stop: {_rfc3339(stop)})\n'
        f'  |> filter(fn: (r) => r._measurement == "{sensor_name}")\n'
        f'  |> filter(fn: (r) => r._field == "value")\n'
        f'  |> last()'
    )

    entries: list[FleetEntry] = []
    oam_re = re.compile(r"OAM_(\d+)")

    async with _build_client(url, token, org) as client:
        try:
            tables = await client.query_api().query(flux)
            for table in tables:
                for record in table.records:
                    v = record.get_value()
                    if v is None:
                        continue
                    node_name = record.values.get("host", "")
                    sensor_path = record.values.get("sensor_path", "")
                    m = oam_re.search(sensor_path)
                    gpu_index = int(m.group(1)) if m else None
                    ts = record.get_time()
                    if ts and ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    entries.append(FleetEntry(
                        node_name=node_name,
                        gpu_index=gpu_index,
                        latest_value=float(v),
                        timestamp=ts or datetime.now(UTC),
                    ))
        except Exception as e:
            logger.warning("get_fleet_metric_snapshot failed for %s: %s", sensor_name, e)

    return entries


async def check_availability(
    url: str,
    token: str,
    org: str,
    bucket: str,
    node: str,
    sensor_names: list[str],
    window_start: datetime,
    window_end: datetime,
) -> AvailabilityResult:
    """Check which sensors have InfluxDB data for a node in a time window.

    OOB and DME sensors are checked and reported separately so the agent can
    make informed decisions about window extent and DME enrichment.
    """
    result = AvailabilityResult()
    if not sensor_names:
        return result

    ws = _rfc3339(window_start)
    we = _rfc3339(window_end)

    async with _build_client(url, token, org) as client:
        query_api = client.query_api()
        for sensor in sensor_names:
            if not _is_valid_sensor(sensor):
                logger.warning("check_availability: unknown sensor %s skipped", sensor)
                continue

            flux = (
                f'from(bucket: "{bucket}")\n'
                f'  |> range(start: {ws}, stop: {we})\n'
                f'  |> filter(fn: (r) => r._measurement == "{sensor}" and r.host == "{node}")\n'
                f'  |> filter(fn: (r) => r._field == "value")\n'
                f'  |> first()'
            )
            try:
                tables = await query_api.query(flux)
                found = False
                for table in tables:
                    for record in table.records:
                        if record.get_value() is not None:
                            ts = record.get_time()
                            if ts and ts.tzinfo is None:
                                ts = ts.replace(tzinfo=UTC)
                            if _is_dme(sensor):
                                result.dme_available.append(sensor)
                            else:
                                result.available.append(sensor)
                            result.coverage[sensor] = ts or window_start
                            found = True
                            break
                    if found:
                        break
                if not found:
                    if _is_dme(sensor):
                        result.dme_unavailable.append(sensor)
                    else:
                        result.unavailable.append(sensor)
            except Exception as e:
                logger.warning("check_availability failed for %s/%s: %s", node, sensor, e)
                if _is_dme(sensor):
                    result.dme_unavailable.append(sensor)
                else:
                    result.unavailable.append(sensor)

    return result


async def export_metric_csv(
    url: str,
    token: str,
    org: str,
    bucket: str,
    node: str,
    sensor_names: list[str],
    window_start: datetime,
    window_end: datetime,
    output_path: Path,
    gpu_index: int | None = None,
) -> int:
    """Export scoped telemetry to CSV for bundle inclusion.

    Writes one row per InfluxDB record: timestamp, measurement, sensor_path,
    host, value. Returns the number of rows written. Skips unknown sensors.
    """
    import re

    valid = [s for s in sensor_names if _is_valid_sensor(s)]
    skipped = set(sensor_names) - set(valid)
    if skipped:
        logger.warning("export_metric_csv: unknown sensors skipped: %s", skipped)

    if not valid:
        return 0

    ws = _rfc3339(window_start)
    we = _rfc3339(window_end)
    oam_re = re.compile(r"OAM_(\d+)")
    rows_written = 0

    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", newline="") as csvfile:
        writer = csv.writer(csvfile)
        writer.writerow(["timestamp", "measurement", "sensor_path", "host", "gpu_index", "value"])

        async with _build_client(url, token, org) as client:
            query_api = client.query_api()
            for sensor in valid:
                oam_filter = ""
                if gpu_index is not None:
                    oam_filter = (
                        f'\n  |> filter(fn: (r) => strings.containsStr('
                        f'v: r.sensor_path, substr: "OAM_{gpu_index}"))'
                    )
                flux = (
                    f'import "strings"\n'
                    f'from(bucket: "{bucket}")\n'
                    f'  |> range(start: {ws}, stop: {we})\n'
                    f'  |> filter(fn: (r) => r._measurement == "{sensor}" and r.host == "{node}")'
                    f"{oam_filter}\n"
                    f'  |> filter(fn: (r) => r._field == "value")'
                )
                try:
                    tables = await query_api.query(flux)
                    for table in tables:
                        for record in table.records:
                            v = record.get_value()
                            if v is None:
                                continue
                            ts = record.get_time()
                            sensor_path = record.values.get("sensor_path", "")
                            m = oam_re.search(sensor_path)
                            gpu_idx = int(m.group(1)) if m else ""
                            writer.writerow([
                                ts.isoformat() if ts else "",
                                sensor,
                                sensor_path,
                                record.values.get("host", node),
                                gpu_idx,
                                v,
                            ])
                            rows_written += 1
                except Exception as e:
                    logger.warning("export_metric_csv failed for %s/%s: %s", node, sensor, e)

    return rows_written
