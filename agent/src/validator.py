# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Contradiction checker (Layer 2 quality enforcement).

Runs after Pydantic schema validation (Layer 1). Checks whether the agent's
BundleSpec contradicts ground-truth facts derivable from the alert itself —
things Pydantic can't check because it doesn't have the alert context.

Returns a list of violation strings. Empty = no contradictions. Non-empty
triggers a retry in agent.py with the violations listed in the prompt; if
violations persist after retry, only the contradicted fields are replaced with
safe defaults and the tier is marked "partial". The rest of the BundleSpec
is preserved — a contradiction on gpu_index doesn't invalidate the window,
sensors, or rationale.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from .schemas import BundleSpec, SensorEntry

_OAM_RE = re.compile(r"OAM_(\d+)")


def _parse_oam(origin_of_condition: str | None) -> int | None:
    """Extract GPU index from a Redfish origin_of_condition path.

    /redfish/v1/Chassis/OAM_3/Sensors/... → 3
    /redfish/v1/Chassis/UBB/...           → None (board-level, no specific GPU)
    """
    if not origin_of_condition:
        return None
    m = _OAM_RE.search(origin_of_condition)
    return int(m.group(1)) if m else None


def _naive_utc(dt: datetime | None) -> datetime | None:
    """Return dt in naive-UTC frame (strip tzinfo, convert to UTC first).

    The agent pipeline assumes naive UTC throughout: SQLite returns naive
    datetimes, Postgres returns tz-aware (timestamptz), and LLM-generated
    BundleSpec windows are naive. Normalising both sides of a comparison to
    naive UTC keeps the validator correct across all three sources.
    """
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def check_contradictions(
    spec: BundleSpec,
    alert: dict,
) -> list[str]:
    """Check spec fields against ground-truth alert facts.

    Args:
        spec:  The BundleSpec produced by the agent.
        alert: Dict with at least origin_of_condition and occurred_at
               (as returned by tools.get_alert_context).

    Returns:
        List of violation strings. Empty = no contradictions.
    """
    violations: list[str] = []

    # Check 1: gpu_index must match OAM_N in origin_of_condition.
    # If the alert is scoped to OAM_3 and the agent said gpu_index=7,
    # the telemetry CSV will be filtered to the wrong GPU entirely.
    origin = alert.get("origin_of_condition")
    oam = _parse_oam(origin)
    if oam is not None and spec.gpu_index is not None and spec.gpu_index != oam:
        violations.append(
            f"gpu_index {spec.gpu_index} contradicts OAM_{oam} in "
            f"origin_of_condition '{origin}' — "
            f"expected gpu_index={oam} or None"
        )

    # Check 2: window_start must precede occurred_at.
    # Pydantic checks window_start < window_end, but only the validator
    # knows occurred_at (it comes from the DB, not from the LLM output).
    occurred_at = alert.get("occurred_at")
    if isinstance(occurred_at, str):
        try:
            occurred_at = datetime.fromisoformat(occurred_at)
        except ValueError:
            occurred_at = None
    occurred_at = _naive_utc(occurred_at)
    window_start = _naive_utc(spec.window_start)
    if occurred_at is not None and window_start >= occurred_at:
            violations.append(
                f"window_start {spec.window_start.isoformat()} does not precede "
                f"occurred_at {occurred_at.isoformat()} — "
                f"the pre-fault window must start before the fault timestamp"
            )

    return violations


def apply_safe_defaults(
    spec: BundleSpec,
    violations: list[str],
    alert: dict,
    investigation_steps: list | None = None,
) -> BundleSpec:
    """Replace contradicted fields with safe defaults derived from the alert.

    Called when contradictions persist after one retry. Preserves all valid
    fields — only the contradicted ones are replaced. Marks the spec as
    partial via _confidence_tier.

    Args:
        spec:       The BundleSpec with persisting contradictions.
        violations: The violation strings from check_contradictions.
        alert:      The alert context dict.

    Returns:
        A new BundleSpec with safe defaults applied and tier set to "partial".
    """
    data = spec.model_dump()

    for v in violations:
        if "gpu_index" in v and "contradicts OAM_" in v:
            # Replace with the OAM-derived index (or None for board-level)
            oam = _parse_oam(alert.get("origin_of_condition"))
            data["gpu_index"] = oam

        if "window_start" in v and "does not precede occurred_at" in v:
            # Push window_start back to 1 hour before occurred_at
            occurred_at = alert.get("occurred_at")
            if isinstance(occurred_at, str):
                try:
                    occurred_at = datetime.fromisoformat(occurred_at)
                except ValueError:
                    occurred_at = None
            occurred_at = _naive_utc(occurred_at)
            if occurred_at is not None:
                data["window_start"] = occurred_at - timedelta(hours=1)
                # Keep window_end in the same naive-UTC frame as window_start
                # so the Pydantic window_start < window_end check holds even
                # when the original spec carried tz-aware datetimes.
                data["window_end"] = _naive_utc(spec.window_end)

    corrected = BundleSpec.model_validate(data)
    corrected._confidence_tier = "partial"
    if investigation_steps is not None:
        corrected.investigation_steps = investigation_steps
    return corrected
