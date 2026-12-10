# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""manifest.json construction for evidence bundles.

Pure function — no I/O. Takes a BundleSpec and collection results and returns
a dict that is serialised to manifest.json inside the bundle.

collection_summary rules:
    complete — all evidence_types in the BundleSpec collected successfully
    partial  — any structured evidence present (BMC alert, diagnostic tar.gz,
               baseline, telemetry CSV, or CPER) even if other types are missing
               (still useful for FA)
    failed   — no structured evidence at all (nothing captured)
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def build_manifest(
    bundle_id:          int,
    spec,                        # BundleSpec — avoid circular import
    cper:               Any,     # dict | None
    raw_alert:          Any,     # Alert ORM object | None
    log_result:         dict,    # result from log_collector.collect_single
    baseline:           list,    # list of {entries_uri, last_created}
    oob_csv_rows:       int,     # rows written by export_metric_csv (OOB)
    dme_csv_rows:       int,     # rows written by export_metric_csv (DME)
    oob_csv_path:       str | None,
    dme_csv_path:       str | None,
    generated_at:       datetime | None = None,
) -> dict:
    """Build the manifest.json dict from collection results.

    Args:
        bundle_id:     EvidenceBundle DB id.
        spec:          The BundleSpec the bundler executed.
        cper:          Decoded CPER dict or None if unavailable.
        raw_alert:     Alert ORM object or None.
        log_result:    Return value of log_collector.collect_single.
        baseline:      Baseline cursor snapshot list.
        oob_csv_rows:  Number of rows in the OOB telemetry CSV (0 = failed).
        dme_csv_rows:  Number of rows in the DME CSV (0 = no DME data).
        oob_csv_path:  Filename of OOB CSV inside the bundle, or None.
        dme_csv_path:  Filename of DME CSV, or None.
        generated_at:  Timestamp of bundle assembly (default: now UTC).

    Returns:
        Dict ready for json.dumps into manifest.json.
    """
    if generated_at is None:
        generated_at = datetime.now(UTC)

    # ── Evidence present / absent ──────────────────────────────────────────

    evidence_present: list[str] = []
    evidence_absent:  list[str] = []
    files: dict[str, str] = {}

    if cper is not None:
        evidence_present.append("cper")
        files["cper"] = "cper_decoded.json"
    else:
        evidence_absent.append("cper")

    if raw_alert is not None:
        evidence_present.append("bmc_alert")
        files["bmc_alert"] = "bmc_alert.json"
    else:
        evidence_absent.append("bmc_alert")

    if log_result.get("success") and log_result.get("filename"):
        evidence_present.append("diagnostic_tar")
        files["diagnostic_tar"] = log_result["filename"]
    else:
        evidence_absent.append("diagnostic_tar")

    if oob_csv_rows > 0 and oob_csv_path:
        evidence_present.append("telemetry_csv")
        files["telemetry_oob"] = oob_csv_path
    else:
        evidence_absent.append("telemetry_csv")

    dme_enrichment_available = False
    if dme_csv_rows > 0 and dme_csv_path:
        evidence_present.append("dme_counters")
        files["telemetry_dme"] = dme_csv_path
        dme_enrichment_available = True

    if baseline:
        evidence_present.append("baseline")
        files["baseline"] = "baseline_snapshot.json"
    else:
        evidence_absent.append("baseline")

    # ── collection_summary ─────────────────────────────────────────────────

    structured_evidence = {
        "bmc_alert", "diagnostic_tar", "telemetry_csv", "baseline", "cper",
    }

    # complete — everything requested was collected
    # partial  — any structured evidence captured (alert, diagnostic tar.gz,
    #            baseline, telemetry CSV, or CPER) — even an empty telemetry
    #            window is a legitimate finding (node had no data), so a bundle
    #            with the diagnostic tar + baseline is partial, not failed
    # failed   — no structured evidence at all (nothing captured)
    if set(spec.evidence_types) <= set(evidence_present):
        collection_summary = "complete"
    elif structured_evidence & set(evidence_present):
        collection_summary = "partial"
    else:
        collection_summary = "failed"

    # ── Assemble manifest ──────────────────────────────────────────────────

    return {
        "bundle_id":               bundle_id,
        "generated_at":            generated_at.isoformat(),
        "bundle_spec":             spec.model_dump(mode="json"),
        # Harness-recorded tool-call trail (lightweight summaries, not payloads).
        # Empty for grounded bundles. See agent/src/schemas.InvestigationStep.
        "investigation_steps":     [
            s.model_dump(mode="json") for s in getattr(spec, "investigation_steps", [])
        ],
        "scope_rationale":         spec.scope_rationale,
        "hypothesis":              spec.hypothesis,
        "agent_confidence_tier":   spec._confidence_tier,
        "evidence_present":        evidence_present,
        "evidence_absent":         evidence_absent,
        "dme_enrichment_available": dme_enrichment_available,
        "collection_summary":      collection_summary,
        "window_start":            spec.window_start.isoformat(),
        "window_end":              spec.window_end.isoformat(),
        "files":                   files,
        "log_error":               log_result.get("error") if not log_result.get("success") else None,
    }
