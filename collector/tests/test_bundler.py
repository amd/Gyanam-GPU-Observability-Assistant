# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for the bundler pipeline and manifest construction."""

import json
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from src.database.repository import TargetRepository
from src.export.bundler import _package_bundle, execute_bundle
from src.export.manifest import build_manifest

NOW = datetime.now(UTC)
WS  = NOW - timedelta(hours=1)


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _repo(tmp_path):
    repo = TargetRepository(
        database_url        = f"sqlite:///{tmp_path}/targets.db",
        encryption_key      = Fernet.generate_key().decode(),
        alerts_database_url = f"sqlite:///{tmp_path}/alerts.db",
    )
    await repo.init_db()
    return repo


def _spec(node="ARQ-1027", gpu_index=3, dme_check=False):
    class FakeSensor:
        def __init__(self, name):
            self.name = name

    class FakeSpec:
        def __init__(self):
            self.node        = node
            self.gpu_index   = gpu_index
            self.dme_check   = dme_check
            self.window_start = WS
            self.window_end   = NOW
            self.sensors      = [FakeSensor("gpu_die_temperature")]
            self.evidence_types = ["cper", "telemetry_csv", "diagnostic_tar", "baseline"]
            self.scope_rationale = "test scope"
            self.hypothesis      = "probable test fault"
            self._confidence_tier = "full"
            self.investigation_steps = []

        def model_dump(self, mode=None):
            return {
                "node": self.node,
                "gpu_index": self.gpu_index,
                "investigation_steps": [
                    s.model_dump(mode=mode) for s in self.investigation_steps
                ],
            }

    return FakeSpec()


def _mock_alert(id=1, node="ARQ-1027"):
    a = MagicMock()
    a.id = id
    a.target_name = node
    a.severity = "Critical"
    a.message_id = "Thermal.1.0.OverTemperature"
    a.origin_of_condition = "/Chassis/OAM_3/Sensors/GPU_3_DIE_TEMP"
    a.occurred_at = NOW - timedelta(minutes=10)
    a.raw_data = {"Message": "test"}
    return a


def _mock_repo(cper=None, alert=None, baseline=None, bundle=None):
    repo = MagicMock()
    repo.get_alert_cper        = AsyncMock(return_value=cper)
    repo.get_alert             = AsyncMock(return_value=alert)
    repo.get_target_by_name    = AsyncMock(return_value=None)
    repo.get_baseline_snapshot = AsyncMock(return_value=baseline or [])
    repo.update_bundle         = AsyncMock()
    repo.create_bundle         = AsyncMock(return_value=MagicMock(id=1))
    return repo


def _mock_log_collector(success=True, filename="diag.tar.gz"):
    lc = MagicMock()
    result = {"success": success, "filename": filename} if success else {"success": False, "error": "failed"}
    lc.collect_single = AsyncMock(return_value=result)
    return lc


# ── build_manifest ────────────────────────────────────────────────────────────

def test_manifest_complete_all_present():
    spec = _spec()
    manifest = build_manifest(
        bundle_id    = 1,
        spec         = spec,
        cper         = {"ip_block": "UMC"},
        raw_alert    = _mock_alert(),
        log_result   = {"success": True, "filename": "diag.tar.gz"},
        baseline     = [{"entries_uri": "/log", "last_created": NOW.isoformat()}],
        oob_csv_rows = 100,
        dme_csv_rows = 0,
        oob_csv_path = "telemetry_oob.csv",
        dme_csv_path = None,
    )
    assert manifest["collection_summary"] == "complete"
    assert "cper" in manifest["evidence_present"]
    assert "telemetry_csv" in manifest["evidence_present"]
    assert "diagnostic_tar" in manifest["evidence_present"]
    assert "baseline" in manifest["evidence_present"]
    assert manifest["dme_enrichment_available"] is False
    assert manifest["investigation_steps"] == []


def test_manifest_includes_investigation_steps():
    spec = _spec()

    class FakeStep:
        def model_dump(self, mode=None):
            return {"step": 0, "tool": "get_cper_status", "args": {"alert_id": 1},
                    "result_summary": "CPER unavailable for alert"}

    spec.investigation_steps = [FakeStep()]
    manifest = build_manifest(
        bundle_id    = 1,
        spec         = spec,
        cper         = None,
        raw_alert    = _mock_alert(),
        log_result   = {"success": False},
        baseline     = [],
        oob_csv_rows = 0,
        dme_csv_rows = 0,
        oob_csv_path = None,
        dme_csv_path = None,
    )
    steps = manifest["investigation_steps"]
    assert len(steps) == 1
    assert steps[0]["tool"] == "get_cper_status"
    # Also surfaced inside bundle_spec
    assert len(manifest["bundle_spec"]["investigation_steps"]) == 1


def test_manifest_partial_missing_log():
    spec = _spec()
    manifest = build_manifest(
        bundle_id    = 1,
        spec         = spec,
        cper         = {"ip_block": "UMC"},
        raw_alert    = _mock_alert(),
        log_result   = {"success": False, "error": "BMC unreachable"},
        baseline     = [],
        oob_csv_rows = 50,
        dme_csv_rows = 0,
        oob_csv_path = "telemetry_oob.csv",
        dme_csv_path = None,
    )
    assert manifest["collection_summary"] == "partial"
    assert "diagnostic_tar" in manifest["evidence_absent"]
    assert manifest["log_error"] == "BMC unreachable"


def test_manifest_failed_no_cper_no_telemetry():
    spec = _spec()
    manifest = build_manifest(
        bundle_id    = 1,
        spec         = spec,
        cper         = None,
        raw_alert    = None,
        log_result   = {"success": False, "error": "BMC unreachable"},
        baseline     = [],
        oob_csv_rows = 0,
        dme_csv_rows = 0,
        oob_csv_path = None,
        dme_csv_path = None,
    )
    assert manifest["collection_summary"] == "failed"
    assert "cper" in manifest["evidence_absent"]
    assert "telemetry_csv" in manifest["evidence_absent"]


def test_manifest_partial_when_diag_tar_and_baseline_but_no_telemetry():
    """Regression: an empty telemetry window (node outage) with a captured
    diagnostic tar + baseline must be partial, not failed."""
    spec = _spec()
    manifest = build_manifest(
        bundle_id    = 1,
        spec         = spec,
        cper         = None,
        raw_alert    = _mock_alert(),
        log_result   = {"success": True, "filename": "diag.tar.gz"},
        baseline     = [{"entries_uri": "/log", "last_created": NOW.isoformat()}],
        oob_csv_rows = 0,
        dme_csv_rows = 0,
        oob_csv_path = None,
        dme_csv_path = None,
    )
    assert manifest["collection_summary"] == "partial"
    assert "diagnostic_tar" in manifest["evidence_present"]
    assert "baseline" in manifest["evidence_present"]
    assert "bmc_alert" in manifest["evidence_present"]
    assert "telemetry_csv" in manifest["evidence_absent"]
    assert "cper" in manifest["evidence_absent"]
    assert manifest["log_error"] is None


def test_manifest_dme_enrichment_when_dme_present():
    spec = _spec(dme_check=True)
    manifest = build_manifest(
        bundle_id    = 1,
        spec         = spec,
        cper         = {"ip_block": "UMC"},
        raw_alert    = _mock_alert(),
        log_result   = {"success": True, "filename": "diag.tar.gz"},
        baseline     = [],
        oob_csv_rows = 100,
        dme_csv_rows = 50,
        oob_csv_path = "telemetry_oob.csv",
        dme_csv_path = "telemetry_dme.csv",
    )
    assert manifest["dme_enrichment_available"] is True
    assert "dme_counters" in manifest["evidence_present"]
    assert manifest["files"]["telemetry_dme"] == "telemetry_dme.csv"


def test_manifest_records_spec_fields():
    spec = _spec()
    manifest = build_manifest(
        bundle_id=1, spec=spec, cper=None, raw_alert=None,
        log_result={"success": False, "error": "x"}, baseline=[],
        oob_csv_rows=0, dme_csv_rows=0, oob_csv_path=None, dme_csv_path=None,
    )
    assert manifest["scope_rationale"] == "test scope"
    assert manifest["hypothesis"] == "probable test fault"
    assert manifest["agent_confidence_tier"] == "full"
    assert manifest["bundle_spec"]["node"] == "ARQ-1027"


# ── _package_bundle ───────────────────────────────────────────────────────────

def test_package_bundle_creates_tar_gz(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "manifest.json").write_text('{"test": true}')
    (staging / "cper_decoded.json").write_text('{"ip_block": "UMC"}')

    output = tmp_path / "bundle.tar.gz"
    _package_bundle(staging, output)

    assert output.exists()
    with tarfile.open(output, "r:gz") as tar:
        names = tar.getnames()
    assert "manifest.json" in names
    assert "cper_decoded.json" in names


# ── execute_bundle ────────────────────────────────────────────────────────────

async def test_execute_bundle_complete(tmp_path):
    repo = _mock_repo(
        cper    = {"ip_block": "UMC"},
        alert   = _mock_alert(),
        baseline = [{"entries_uri": "/log", "last_created": NOW.isoformat()}],
    )
    log_collector = _mock_log_collector(success=True)
    spec = _spec()

    with patch("src.export.bundler.export_metric_csv", new=AsyncMock(return_value=10)):
        bundle_path = await execute_bundle(
            bundle_id         = 1,
            spec              = spec,
            alert_id          = 1,
            repository        = repo,
            log_collector     = log_collector,
            influxdb_url      = "http://influxdb:8086",
            influxdb_token    = "token",
            influxdb_org      = "org",
            influxdb_bucket   = "bucket",
            bundle_output_dir = str(tmp_path),
        )

    assert bundle_path.exists()
    assert bundle_path.suffix == ".gz"
    # manifest.json should be inside the tar
    with tarfile.open(bundle_path, "r:gz") as tar:
        assert "manifest.json" in tar.getnames()

    # bundle_store should be updated
    repo.update_bundle.assert_called()
    final_call = repo.update_bundle.call_args_list[-1]
    assert final_call.kwargs.get("status") in ("complete", "partial", "failed")


async def test_execute_bundle_partial_when_log_fails(tmp_path):
    repo = _mock_repo(
        cper  = {"ip_block": "UMC"},
        alert = _mock_alert(),
    )
    log_collector = _mock_log_collector(success=False)
    spec = _spec()

    with patch("src.export.bundler.export_metric_csv", new=AsyncMock(return_value=10)):
        bundle_path = await execute_bundle(
            bundle_id=1, spec=spec, alert_id=1,
            repository=repo, log_collector=log_collector,
            influxdb_url="http://influxdb:8086", influxdb_token="t",
            influxdb_org="o", influxdb_bucket="b",
            bundle_output_dir=str(tmp_path),
        )

    final_call = repo.update_bundle.call_args_list[-1]
    assert final_call.kwargs.get("status") == "partial"


async def test_execute_bundle_writes_staging_files(tmp_path):
    repo = _mock_repo(
        cper  = {"ip_block": "UMC"},
        alert = _mock_alert(),
    )
    log_collector = _mock_log_collector(success=False)
    spec = _spec()

    with patch("src.export.bundler.export_metric_csv", new=AsyncMock(return_value=5)):
        await execute_bundle(
            bundle_id=1, spec=spec, alert_id=1,
            repository=repo, log_collector=log_collector,
            influxdb_url="http://influxdb:8086", influxdb_token="t",
            influxdb_org="o", influxdb_bucket="b",
            bundle_output_dir=str(tmp_path),
        )

    staging = tmp_path / "1"
    assert (staging / "cper_decoded.json").exists()
    assert (staging / "bmc_alert.json").exists()
    assert (staging / "manifest.json").exists()
    manifest = json.loads((staging / "manifest.json").read_text())
    assert manifest["bundle_id"] == 1


async def test_execute_bundle_log_queued_then_retried(tmp_path):
    """When collect_single returns queued: True then succeeds on retry, the
    bundler's _run_log_collection must sleep, retry, and mark the retry."""
    repo = _mock_repo(
        cper  = {"ip_block": "UMC"},
        alert = _mock_alert(),
    )
    # Resolve the target so _run_log_collection (not _no_target) executes
    target = MagicMock()
    target.id = 7
    target.host = "10.0.0.7"
    target.name = "ARQ-1027"
    repo.get_target_by_name = AsyncMock(return_value=target)

    lc = MagicMock()
    queued = {"success": False, "queued": True, "error": "queued behind it"}
    ok     = {"success": True, "filename": "diag.tar.gz"}
    lc.collect_single = AsyncMock(side_effect=[queued, ok])

    spec = _spec()
    with patch("src.export.bundler.export_metric_csv", new=AsyncMock(return_value=10)):
        bundle_path = await execute_bundle(
            bundle_id=1, spec=spec, alert_id=1,
            repository=repo, log_collector=lc,
            influxdb_url="http://influxdb:8086", influxdb_token="t",
            influxdb_org="o", influxdb_bucket="b",
            bundle_output_dir=str(tmp_path),
        )
    assert lc.collect_single.await_count == 2

    final_call = repo.update_bundle.call_args_list[-1]
    manifest = final_call.kwargs.get("manifest") or {}
    assert manifest.get("log_error") is None


async def test_execute_bundle_log_queued_then_still_full(tmp_path):
    """If the queue stays full after the retry, the manifest surfaces that
    the diag tarball was not collected this run."""
    repo = _mock_repo(
        cper  = {"ip_block": "UMC"},
        alert = _mock_alert(),
    )
    target = MagicMock()
    target.id = 7
    target.host = "10.0.0.7"
    target.name = "ARQ-1027"
    repo.get_target_by_name = AsyncMock(return_value=target)

    lc = MagicMock()
    queued = {"success": False, "queued": True, "error": "queued behind it"}
    full   = {"success": False, "queued": False, "error": "queue is full"}
    lc.collect_single = AsyncMock(side_effect=[queued, full])

    spec = _spec()
    with patch("src.export.bundler.export_metric_csv", new=AsyncMock(return_value=10)):
        bundle_path = await execute_bundle(
            bundle_id=1, spec=spec, alert_id=1,
            repository=repo, log_collector=lc,
            influxdb_url="http://influxdb:8086", influxdb_token="t",
            influxdb_org="o", influxdb_bucket="b",
            bundle_output_dir=str(tmp_path),
        )
    final_call = repo.update_bundle.call_args_list[-1]
    manifest = final_call.kwargs.get("manifest") or {}
    assert manifest.get("log_error") == "queue is full"
