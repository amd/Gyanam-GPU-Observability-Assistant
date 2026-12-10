# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for the contradiction checker."""

from datetime import UTC, datetime, timedelta

import pytest

from agent.src.schemas import BundleSpec, SensorEntry
from agent.src.validator import apply_safe_defaults, check_contradictions, _parse_oam

NOW = datetime.now(UTC)
WS  = NOW - timedelta(hours=1)


def _spec(**overrides) -> BundleSpec:
    defaults = dict(
        window_start=WS,
        window_end=NOW,
        node="ARQ-1027",
        gpu_index=3,
        sensors=[SensorEntry(name="hbm_voltage_volts", rationale="probable VR fault")],
        evidence_types=["cper", "telemetry_csv"],
        scope_rationale="HBM_B VR fault on OAM_3",
        hypothesis="probable VR undervoltage on OAM_3",
    )
    defaults.update(overrides)
    return BundleSpec(**defaults)


def _alert(**overrides) -> dict:
    defaults = dict(
        origin_of_condition="/redfish/v1/Chassis/OAM_3/Sensors/HBM_B_VR_STATUS",
        occurred_at=(NOW - timedelta(minutes=10)).isoformat(),
    )
    defaults.update(overrides)
    return defaults


# ---- _parse_oam ----

def test_parse_oam_extracts_index():
    assert _parse_oam("/Chassis/OAM_3/Sensors/HBM") == 3


def test_parse_oam_returns_none_for_board_level():
    assert _parse_oam("/Chassis/UBB/Sensors/SYSTEM_HEALTH") is None


def test_parse_oam_returns_none_for_none():
    assert _parse_oam(None) is None


def test_parse_oam_returns_none_empty():
    assert _parse_oam("") is None


# ---- check_contradictions — clean cases ----

def test_no_violations_when_correct():
    spec = _spec(gpu_index=3)
    alert = _alert(origin_of_condition="/Chassis/OAM_3/Sensors/HBM_B_VR_STATUS")
    assert check_contradictions(spec, alert) == []


def test_no_violation_when_gpu_index_none_and_board_level():
    spec = _spec(gpu_index=None)
    alert = _alert(origin_of_condition="/Chassis/UBB/Sensors/SYSTEM_HEALTH")
    assert check_contradictions(spec, alert) == []


def test_no_violation_when_gpu_index_none_and_oam_present():
    # Agent chose None (board-level scope) even though alert is OAM-scoped.
    # This is valid — agent may intentionally collect all GPUs.
    spec = _spec(gpu_index=None)
    alert = _alert(origin_of_condition="/Chassis/OAM_3/Sensors/HBM_B_VR_STATUS")
    assert check_contradictions(spec, alert) == []


# ---- check_contradictions — gpu_index violation ----

def test_gpu_index_mismatch_is_violation():
    spec = _spec(gpu_index=7)  # alert is OAM_3
    alert = _alert(origin_of_condition="/Chassis/OAM_3/Sensors/HBM_B_VR_STATUS")
    violations = check_contradictions(spec, alert)
    assert len(violations) == 1
    assert "gpu_index 7" in violations[0]
    assert "OAM_3" in violations[0]


# ---- check_contradictions — window_start violation ----

def test_window_start_after_occurred_at_is_violation():
    # window_start is AFTER occurred_at
    occurred = NOW - timedelta(minutes=10)
    spec = _spec(window_start=NOW - timedelta(minutes=5), window_end=NOW)
    alert = _alert(occurred_at=occurred.isoformat())
    violations = check_contradictions(spec, alert)
    assert len(violations) == 1
    assert "window_start" in violations[0]
    assert "occurred_at" in violations[0]


def test_window_start_equal_to_occurred_at_is_violation():
    occurred = NOW - timedelta(minutes=30)
    spec = _spec(window_start=occurred, window_end=NOW)
    alert = _alert(occurred_at=occurred.isoformat())
    violations = check_contradictions(spec, alert)
    assert any("window_start" in v for v in violations)


def test_window_start_before_occurred_at_is_clean():
    occurred = NOW - timedelta(minutes=10)
    spec = _spec(window_start=NOW - timedelta(hours=1), window_end=NOW)
    alert = _alert(occurred_at=occurred.isoformat())
    assert check_contradictions(spec, alert) == []


# ---- check_contradictions — both violations ----

def test_both_violations_detected():
    occurred = NOW - timedelta(minutes=10)
    spec = _spec(
        gpu_index=7,
        window_start=NOW - timedelta(minutes=5),
        window_end=NOW,
    )
    alert = _alert(
        origin_of_condition="/Chassis/OAM_3/Sensors/HBM_B_VR_STATUS",
        occurred_at=occurred.isoformat(),
    )
    violations = check_contradictions(spec, alert)
    assert len(violations) == 2


# ---- check_contradictions — missing alert fields ----

def test_no_origin_skips_gpu_check():
    spec = _spec(gpu_index=7)
    alert = _alert(origin_of_condition=None)
    # No OAM in origin → no contradiction possible
    violations = [v for v in check_contradictions(spec, alert) if "gpu_index" in v]
    assert violations == []


def test_no_occurred_at_skips_window_check():
    spec = _spec(window_start=NOW, window_end=NOW + timedelta(hours=1))
    alert = {"origin_of_condition": "/Chassis/OAM_3/Sensors/HBM"}
    # No occurred_at → no window contradiction possible
    violations = [v for v in check_contradictions(spec, alert) if "window_start" in v]
    assert violations == []


# ---- apply_safe_defaults ----

def test_apply_safe_defaults_fixes_gpu_index():
    spec = _spec(gpu_index=7)
    alert = _alert(origin_of_condition="/Chassis/OAM_3/Sensors/HBM_B_VR_STATUS")
    violations = check_contradictions(spec, alert)
    corrected = apply_safe_defaults(spec, violations, alert)
    assert corrected.gpu_index == 3
    assert corrected._confidence_tier == "partial"


def test_apply_safe_defaults_fixes_window_start():
    occurred = NOW - timedelta(minutes=10)
    spec = _spec(window_start=NOW - timedelta(minutes=5), window_end=NOW)
    alert = _alert(occurred_at=occurred.isoformat())
    violations = check_contradictions(spec, alert)
    corrected = apply_safe_defaults(spec, violations, alert)
    # Corrected windows are normalised to naive UTC, so compare in that frame.
    occurred_naive = occurred.replace(tzinfo=None)
    assert corrected.window_start < occurred_naive
    assert corrected.window_start.tzinfo is None
    assert corrected.window_end.tzinfo is None
    assert corrected._confidence_tier == "partial"


def test_apply_safe_defaults_preserves_valid_fields():
    spec = _spec(gpu_index=7)
    alert = _alert(origin_of_condition="/Chassis/OAM_3/Sensors/HBM_B_VR_STATUS")
    violations = check_contradictions(spec, alert)
    corrected = apply_safe_defaults(spec, violations, alert)
    # Only gpu_index changed — everything else preserved
    assert corrected.node == spec.node
    assert corrected.hypothesis == spec.hypothesis
    assert corrected.scope_rationale == spec.scope_rationale
    assert corrected.sensors == spec.sensors


def test_mixed_awareness_aware_occurred_at_naive_spec_is_clean():
    """Postgres returns tz-aware occurred_at; LLM BundleSpec windows are naive.

    Regression: validator previously compared offset-naive window_start
    against offset-aware occurred_at and raised TypeError, which aborted the
    investigation and forced the grounded fallback.
    """
    occurred = NOW - timedelta(minutes=10)
    naive_now = NOW.replace(tzinfo=None)
    spec = _spec(window_start=naive_now - timedelta(hours=1), window_end=naive_now)
    alert = _alert(occurred_at=occurred.isoformat())  # tz-aware (+00:00)
    violations = check_contradictions(spec, alert)
    assert violations == []
