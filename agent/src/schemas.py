# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""BundleSpec — the agent's output from its investigation.

The BundleSpec is what the bundling agent produces after iterating over
Gyanam's evidence tools. It is a structured, validated collection plan that
the collector executes deterministically. All outputs are hypotheses — the
agent never asserts confirmed findings.

Three confidence tiers record how the investigation went:
    full     — schema-valid, no contradictions, agent scope and rationale used
    partial  — contradictions detected and corrected; affected fields replaced
               with safe defaults, rationale flagged as partially overridden
    grounded — agent failed or LLM not configured; deterministic fallback scope
               used, no agent rationale in manifest
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, field_validator, model_validator

# ---- Valid sensor names ----
# Loaded at import time from metrics_schema.yaml (33 OOB measurements).
# DME metrics identified by prefix — no schema entry needed.
_OOB_SENSORS: set[str] = set()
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


def _load_sensors() -> None:
    """Load valid OOB sensor names from metrics_schema.yaml.

    Uses field.metric_name (the InfluxDB measurement name) not schema.name
    (the logical schema label) — these are different values.
    """
    import yaml
    from pathlib import Path

    schema_path = Path(__file__).parent.parent.parent / "collector" / "config" / "metrics_schema.yaml"
    if not schema_path.exists():
        return
    with schema_path.open() as f:
        data = yaml.safe_load(f)
    for s in data.get("schemas", []):
        for field in s.get("fields", []):
            if "metric_name" in field:
                _OOB_SENSORS.add(field["metric_name"])


_load_sensors()


def _is_valid_sensor(name: str) -> bool:
    return name in _OOB_SENSORS or any(name.startswith(p) for p in _DME_PREFIXES)


# ---- SensorEntry ----

class SensorEntry(BaseModel):
    """One sensor the bundler should collect, with the agent's rationale."""

    name: str
    rationale: str

    @field_validator("name")
    @classmethod
    def name_in_schema(cls, v: str) -> str:
        if not _is_valid_sensor(v):
            raise ValueError(f"sensor '{v}' is not in metrics_schema.yaml and is not a DME metric")
        return v

    @field_validator("rationale")
    @classmethod
    def rationale_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("rationale must not be empty")
        if "confirmed" in v.lower():
            raise ValueError("rationale must not use 'confirmed' — all outputs are hypotheses")
        return v


# ---- InvestigationStep ----

class InvestigationStep(BaseModel):
    """One recorded tool call from the agent's investigation loop.

    Recorded by the harness (investigate()), never by the LLM, so the
    manifest carries an auditable decision trail alongside the BundleSpec
    that the model produced. result_summary is a compact, one-line digest
    of the tool result — the full payload can be large (e.g. a decoded
    CPER) and does not belong in the manifest. Summaries only.
    """

    step:           int
    tool:           str
    args:           dict
    result_summary: str
    # The model's own rationale for picking this tool, when the provider
    # surfaced one alongside the call (empty otherwise).
    reasoning: str = ""


# ---- BundleSpec ----

class BundleSpec(BaseModel):
    """The agent's reasoned collection plan.

    Produced at the end of the investigation loop. Executed deterministically
    by the bundler — no further reasoning happens after this point.
    """

    # Temporal scope — both required, start must precede end
    window_start: datetime
    window_end:   datetime

    # Spatial scope
    node:      str
    gpu_index: int | None = None   # None = board-level or multi-GPU scope

    # Evidence to collect — at least one sensor required
    sensors:        list[SensorEntry]
    evidence_types: list[Literal["cper", "telemetry_csv", "diagnostic_tar",
                                 "baseline", "dme_counters"]]
    dme_check: bool = False   # Whether DME metrics were considered

    # Agent reasoning — recorded verbatim in manifest
    scope_rationale: str
    hypothesis:      str

    # Retimer trajectory — only present for retimer faults
    trajectory:             Literal["sudden", "gradual", "insufficient_data"] | None = None
    trajectory_data_points: int | None = None

    # Harness-recorded tool-call trace (see InvestigationStep). Defaults to
    # empty so grounded fallback (which makes no tool calls) serializes cleanly.
    # Intentionally NOT part of the LLM output schema — the model cannot
    # fabricate its own decision trail.
    investigation_steps: list[InvestigationStep] = []

    # Confidence tier — set by the caller after validation/contradiction checks
    # not by the LLM; excluded from LLM output schema
    _confidence_tier: str = "full"

    # ---- Field validators ----

    @field_validator("node")
    @classmethod
    def node_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("node must not be empty")
        return v

    @field_validator("gpu_index")
    @classmethod
    def gpu_index_in_range(cls, v: int | None) -> int | None:
        if v is not None and not (0 <= v <= 7):
            raise ValueError("gpu_index must be 0–7 (OAM_0 through OAM_7)")
        return v

    @field_validator("sensors")
    @classmethod
    def at_least_one_sensor(cls, v: list[SensorEntry]) -> list[SensorEntry]:
        if not v:
            raise ValueError("sensors must contain at least one entry")
        return v

    @field_validator("hypothesis", "scope_rationale")
    @classmethod
    def no_confirmed_language(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("field must not be empty")
        if "confirmed" in v.lower():
            raise ValueError("must not use 'confirmed' — all outputs are hypotheses")
        return v

    # ---- Model validators ----

    @model_validator(mode="after")
    def window_is_valid(self) -> BundleSpec:
        if self.window_start >= self.window_end:
            raise ValueError("window_start must precede window_end")
        return self

    @model_validator(mode="after")
    def gradual_requires_sufficient_data(self) -> BundleSpec:
        if self.trajectory == "gradual":
            if (
                self.trajectory_data_points is None
                or self.trajectory_data_points < 6
            ):
                raise ValueError(
                    "trajectory='gradual' requires trajectory_data_points >= 6 "
                    "spanning at least 1 hour — use 'insufficient_data' if below threshold"
                )
        return self
