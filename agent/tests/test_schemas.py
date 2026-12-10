# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for BundleSpec and SensorEntry validators."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from agent.src.schemas import BundleSpec, InvestigationStep, SensorEntry

NOW = datetime.now(UTC)
WS = NOW - timedelta(hours=1)


def _valid_spec(**overrides) -> BundleSpec:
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


# ---- SensorEntry ----

def test_sensor_valid_oob():
    s = SensorEntry(name="gpu_die_temp_celsius", rationale="primary thermal sensor")
    assert s.name == "gpu_die_temp_celsius"


def test_sensor_valid_dme():
    s = SensorEntry(name="GPU_AFID_ERRORS", rationale="AFID counter accumulation")
    assert s.name == "GPU_AFID_ERRORS"


def test_sensor_invalid_name():
    with pytest.raises(ValidationError, match="not in metrics_schema"):
        SensorEntry(name="nonexistent_sensor", rationale="x")


def test_sensor_empty_rationale():
    with pytest.raises(ValidationError, match="must not be empty"):
        SensorEntry(name="hbm_voltage_volts", rationale="")


def test_sensor_confirmed_language_rejected():
    with pytest.raises(ValidationError, match="confirmed"):
        SensorEntry(name="hbm_voltage_volts", rationale="confirmed VR fault")


# ---- BundleSpec — window validation ----

def test_valid_bundle_spec():
    spec = _valid_spec()
    assert spec.node == "ARQ-1027"
    assert spec.gpu_index == 3


def test_window_start_must_precede_end():
    with pytest.raises(ValidationError, match="window_start must precede"):
        _valid_spec(window_start=NOW, window_end=WS)


def test_equal_window_rejected():
    with pytest.raises(ValidationError, match="window_start must precede"):
        _valid_spec(window_start=NOW, window_end=NOW)


# ---- BundleSpec — gpu_index ----

def test_gpu_index_none_allowed():
    spec = _valid_spec(gpu_index=None)
    assert spec.gpu_index is None


def test_gpu_index_zero_allowed():
    spec = _valid_spec(gpu_index=0)
    assert spec.gpu_index == 0


def test_gpu_index_seven_allowed():
    spec = _valid_spec(gpu_index=7)
    assert spec.gpu_index == 7


def test_gpu_index_out_of_range():
    with pytest.raises(ValidationError, match="0–7"):
        _valid_spec(gpu_index=8)


def test_gpu_index_negative():
    with pytest.raises(ValidationError, match="0–7"):
        _valid_spec(gpu_index=-1)


# ---- BundleSpec — sensors ----

def test_empty_sensors_rejected():
    with pytest.raises(ValidationError, match="at least one"):
        _valid_spec(sensors=[])


# ---- BundleSpec — hypothesis / scope_rationale ----

def test_confirmed_in_hypothesis_rejected():
    with pytest.raises(ValidationError, match="confirmed"):
        _valid_spec(hypothesis="confirmed VR fault on OAM_3")


def test_confirmed_in_scope_rationale_rejected():
    with pytest.raises(ValidationError, match="confirmed"):
        _valid_spec(scope_rationale="confirmed undervoltage event")


def test_empty_hypothesis_rejected():
    with pytest.raises(ValidationError, match="must not be empty"):
        _valid_spec(hypothesis="")


def test_empty_scope_rationale_rejected():
    with pytest.raises(ValidationError, match="must not be empty"):
        _valid_spec(scope_rationale="   ")


# ---- BundleSpec — trajectory ----

def test_trajectory_none_allowed():
    spec = _valid_spec(trajectory=None)
    assert spec.trajectory is None


def test_trajectory_sudden_no_data_points_needed():
    spec = _valid_spec(trajectory="sudden")
    assert spec.trajectory == "sudden"


def test_trajectory_insufficient_data_allowed():
    spec = _valid_spec(trajectory="insufficient_data")
    assert spec.trajectory == "insufficient_data"


def test_trajectory_gradual_requires_six_points():
    with pytest.raises(ValidationError, match="trajectory_data_points >= 6"):
        _valid_spec(trajectory="gradual", trajectory_data_points=5)


def test_trajectory_gradual_requires_data_points_set():
    with pytest.raises(ValidationError, match="trajectory_data_points >= 6"):
        _valid_spec(trajectory="gradual", trajectory_data_points=None)


def test_trajectory_gradual_valid_with_six_points():
    spec = _valid_spec(trajectory="gradual", trajectory_data_points=6)
    assert spec.trajectory == "gradual"
    assert spec.trajectory_data_points == 6


def test_trajectory_gradual_valid_above_threshold():
    spec = _valid_spec(trajectory="gradual", trajectory_data_points=10)
    assert spec.trajectory_data_points == 10


# ---- BundleSpec — node ----

def test_empty_node_rejected():
    with pytest.raises(ValidationError, match="must not be empty"):
        _valid_spec(node="")


def test_whitespace_node_rejected():
    with pytest.raises(ValidationError, match="must not be empty"):
        _valid_spec(node="   ")


# ---- InvestigationStep ----

def test_investigation_step_minimal():
    step = InvestigationStep(
        step=0, tool="get_cper_status", args={"alert_id": 1},
        result_summary="CPER available",
    )
    assert step.reasoning == ""


def test_investigation_step_carries_reasoning():
    step = InvestigationStep(
        step=1, tool="check_availability",
        args={"node": "ARQ-1027"},
        result_summary="available=0",
        reasoning="Telemetry may be stale — verify window before collecting.",
    )
    assert step.reasoning.startswith("Telemetry")
    d = step.model_dump(mode="json")
    assert d["reasoning"].startswith("Telemetry")
