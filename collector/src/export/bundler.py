# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Bundler pipeline — executes a BundleSpec and assembles bundle.tar.gz.

Called directly by the agent sidecar (direct Python import, no HTTP).
Collects all six evidence types in parallel, builds manifest.json, packages
everything into a tar.gz, and updates the EvidenceBundle record in Postgres.
"""

from __future__ import annotations

import asyncio
import json
import logging
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from ..influxdb_query import export_metric_csv
from .manifest import build_manifest

logger = logging.getLogger(__name__)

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


def _is_dme(name: str) -> bool:
    return any(name.startswith(p) for p in _DME_PREFIXES)


async def execute_bundle(
    bundle_id:         int,
    spec,                        # BundleSpec (from agent.src.schemas)
    alert_id:          int,
    repository,                  # TargetRepository
    log_collector,               # LogCollector
    influxdb_url:      str,
    influxdb_token:    str,
    influxdb_org:      str,
    influxdb_bucket:   str,
    bundle_output_dir: str = "/data/bundles",
    log_retry_delay: float = 2.0,
) -> Path:
    """Execute a BundleSpec and assemble a bundle.tar.gz.

    Args:
        bundle_id:         EvidenceBundle DB id (already created as "assembling").
        spec:              The BundleSpec the agent produced.
        alert_id:          DB alert ID.
        repository:        TargetRepository instance.
        log_collector:     LogCollector instance.
        influxdb_*:        InfluxDB connection params.
        bundle_output_dir: Root directory for bundle output.

    Returns:
        Path to the assembled bundle.tar.gz.
    """
    await repository.update_bundle(bundle_id, status="assembling")

    staging_dir = Path(bundle_output_dir) / str(bundle_id)
    staging_dir.mkdir(parents=True, exist_ok=True)

    # ── Resolve target_id and InfluxDB host from node name ───────────────
    # spec.node is the target name (e.g. "smci350-odcdh1-a09-2")
    # but InfluxDB stores metrics tagged with the BMC IP (target.host).
    target = await repository.get_target_by_name(spec.node)
    target_id = target.id if target else None
    influxdb_host = target.host if target else spec.node

    # ── Collect in parallel ───────────────────────────────────────────────

    oob_sensors = [s.name for s in spec.sensors if not _is_dme(s.name)]
    dme_sensors = [s.name for s in spec.sensors if _is_dme(s.name)] if spec.dme_check else []

    oob_csv_path = staging_dir / "telemetry_oob.csv"
    dme_csv_path = staging_dir / "telemetry_dme.csv"

    cper_task      = repository.get_alert_cper(alert_id)
    raw_alert_task = repository.get_alert(alert_id)
    baseline_task  = repository.get_baseline_snapshot(target_id) if target_id else asyncio.sleep(0)

    async def _no_target():
        return {"success": False, "error": "target not found"}

    async def _run_log_collection():
        """Collect once, then retry when the collector had to queue the
        request behind a different in-flight collection for the same node.

        A queued response (`queued: True`) means the BMC was busy on a
        different evidence request when this bundle fired — the log
        download failed for this bundle, but requesting it again after
        the queue drained usually succeeds.
        """
        result = await log_collector.collect_single(target_id, trigger="policy")
        if not isinstance(result, dict):
            return result
        # A queued response (success=False + queued=True) means the BMC was
        # busy on a *different* evidence request when this bundle fired —
        # retry after the queue drains instead of failing this bundle. Note
        # the queued check must precede the success check: the collector's
        # queue responses are failures with the queued flag set.
        if not result.get("queued"):
            return result
        # The collector queued this behind a *different* in-flight request
        # for the same node and will run it when the slot frees. Give the
        # drain a moment, then try to attach this bundle's own tar.gz; if we
        # still hit a full queue, surface that distinctly in the manifest.
        try:
            await asyncio.sleep(log_retry_delay)
            retry = await log_collector.collect_single(target_id, trigger="policy")
            if isinstance(retry, dict):
                retry["retried_after_queue"] = True
                return retry
            return retry
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Log-collection retry failed for bundle %d: %s", bundle_id, e)
            return {"success": False, "error": type(e).__name__}

    log_task = (
        _run_log_collection()
        if target_id
        else _no_target()
    )

    oob_csv_task = export_metric_csv(
        url          = influxdb_url,
        token        = influxdb_token,
        org          = influxdb_org,
        bucket       = influxdb_bucket,
        node         = influxdb_host,
        sensor_names = oob_sensors,
        window_start = spec.window_start,
        window_end   = spec.window_end,
        output_path  = oob_csv_path,
        gpu_index    = spec.gpu_index,
    ) if oob_sensors else asyncio.sleep(0)

    dme_csv_task = export_metric_csv(
        url          = influxdb_url,
        token        = influxdb_token,
        org          = influxdb_org,
        bucket       = influxdb_bucket,
        node         = influxdb_host,
        sensor_names = dme_sensors,
        window_start = spec.window_start,
        window_end   = spec.window_end,
        output_path  = dme_csv_path,
    ) if dme_sensors else asyncio.sleep(0)

    results = await asyncio.gather(
        cper_task,
        raw_alert_task,
        baseline_task,
        log_task,
        oob_csv_task,
        dme_csv_task,
        return_exceptions=True,
    )

    cper, raw_alert, baseline, log_result, oob_rows, dme_rows = results

    # Treat exceptions as failures — log them, continue with partial bundle
    if isinstance(cper, Exception):
        logger.warning("CPER fetch failed for alert %d: %s", alert_id, cper)
        cper = None
    if isinstance(raw_alert, Exception):
        logger.warning("Alert fetch failed for alert %d: %s", alert_id, raw_alert)
        raw_alert = None
    if isinstance(baseline, Exception) or baseline is None:
        baseline = []
    if isinstance(log_result, Exception):
        logger.warning("Log collection failed for bundle %d: %s", bundle_id, log_result)
        log_result = {"success": False, "error": str(log_result)}
    if isinstance(oob_rows, Exception):
        logger.warning("OOB CSV export failed for bundle %d: %s", bundle_id, oob_rows)
        oob_rows = 0
    if isinstance(dme_rows, Exception):
        logger.warning("DME CSV export failed for bundle %d: %s", bundle_id, dme_rows)
        dme_rows = 0

    # ── Write fault-tier files to staging dir ─────────────────────────────

    if cper is not None:
        (staging_dir / "cper_decoded.json").write_text(
            json.dumps(cper, indent=2, default=str)
        )

    if raw_alert is not None:
        alert_data = {
            "alert_id":            raw_alert.id,
            "target_name":         raw_alert.target_name,
            "severity":            raw_alert.severity,
            "message_id":          raw_alert.message_id,
            "origin_of_condition": raw_alert.origin_of_condition,
            "occurred_at":         raw_alert.occurred_at.isoformat() if raw_alert.occurred_at else None,
            "raw_data":            raw_alert.raw_data,
        }
        (staging_dir / "bmc_alert.json").write_text(
            json.dumps(alert_data, indent=2, default=str)
        )

    if baseline:
        (staging_dir / "baseline_snapshot.json").write_text(
            json.dumps(baseline, indent=2)
        )

    # ── Build manifest ────────────────────────────────────────────────────

    manifest = build_manifest(
        bundle_id         = bundle_id,
        spec              = spec,
        cper              = cper,
        raw_alert         = raw_alert,
        log_result        = log_result if isinstance(log_result, dict) else {"success": False, "error": "exception"},
        baseline          = baseline if isinstance(baseline, list) else [],
        oob_csv_rows      = oob_rows if isinstance(oob_rows, int) else 0,
        dme_csv_rows      = dme_rows if isinstance(dme_rows, int) else 0,
        oob_csv_path      = "telemetry_oob.csv" if isinstance(oob_rows, int) and oob_rows > 0 else None,
        dme_csv_path      = "telemetry_dme.csv" if isinstance(dme_rows, int) and dme_rows > 0 else None,
        generated_at      = datetime.now(UTC),
    )

    (staging_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, default=str)
    )

    # ── Package into bundle.tar.gz ────────────────────────────────────────

    bundle_path = Path(bundle_output_dir) / f"bundle_{bundle_id}.tar.gz"
    _package_bundle(staging_dir, bundle_path)

    # ── Update bundle_store ───────────────────────────────────────────────

    status = manifest["collection_summary"]   # complete | partial | failed
    await repository.update_bundle(
        bundle_id,
        status                   = status,
        bundle_path              = str(bundle_path),
        size_bytes               = bundle_path.stat().st_size,
        window_start             = spec.window_start,
        window_end               = spec.window_end,
        agent_confidence_tier    = spec._confidence_tier,
        dme_enrichment_available = manifest["dme_enrichment_available"],
        manifest                 = manifest,
    )

    logger.info(
        "Bundle %d assembled: status=%s, size=%d bytes, path=%s",
        bundle_id, status, bundle_path.stat().st_size, bundle_path,
    )
    return bundle_path


def _package_bundle(staging_dir: Path, output_path: Path) -> None:
    """Create a tar.gz from all files in staging_dir."""
    with tarfile.open(output_path, "w:gz") as tar:
        for file in sorted(staging_dir.iterdir()):
            if file.is_file():
                tar.add(file, arcname=file.name)
