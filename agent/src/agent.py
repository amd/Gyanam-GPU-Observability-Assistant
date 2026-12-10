# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Bundling agent investigation loop.

Receives an alert_id, iteratively calls Gyanam tools to investigate the fault,
and produces a validated BundleSpec. Three-tier degradation:

    full     — agent produced a schema-valid, contradiction-free BundleSpec
    partial  — contradictions corrected with safe defaults
    grounded — agent failed or LLM not configured; deterministic fallback used

The bundler (Phase 5) executes the BundleSpec regardless of tier.

Transient LLM failures (transport errors, gateway 5xx, bad-replica blips)
are retried with bounded exponential backoff before falling back — the
grounded tier is for *persistent* unavailability, not a single dropped
call. Non-transient failures (e.g. request rejected as invalid) fall back
immediately.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import ValidationError

from .llm import FinalResponse, LLMClient, ToolCall
from .schemas import BundleSpec, InvestigationStep, SensorEntry
from .system_prompt import SYSTEM_PROMPT, TOOL_SCHEMAS, build_system_prompt
from .tools import Tools
from .validator import apply_safe_defaults, check_contradictions

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

MAX_STEPS = 10  # maximum tool-calling iterations per investigation

# Transient-LLM-failure retry policy: bounded exponential backoff before a
# call is treated as a hard failure. Defaults size the retry budget to well
# under the agent's HTTP timeout so a degraded gateway replica does not turn
# every investigation into a grounded fallback (see investigate()).
LLM_RETRY_ATTEMPTS = int(os.environ.get("AGENT_LLM_RETRY_ATTEMPTS", "2"))
_LLM_RETRY_BACKOFF_BASE_MS = 500
_LLM_RETRY_BACKOFF_MAX_MS = 4000

# Substrings (lowercased) that describe a *non-transient* failure — the
# request itself is invalid/unauthorized and no retry will help.
_NON_TRANSIENT_LLM_MARKERS = (
    "invalid api key",
    "unauthorized",
    "authentication",
    "permission",
    "404",
    "not found",
    "model not found",
    "does not exist",
    "bad request",
)

# The "will be expire on" blip observed from the AMD gateway is a transient
# bad-replica response — the catalog is healthy and requests to other
# replicas succeed. Treat it as retryable and let the backoff find a healthy
# replica.
_RETRYABLE_LLM_MARKERS = ("will be expire", "currently unavailable", "temporarily")


def _llm_error_is_transient(exc: BaseException) -> bool:
    """True when the exception is worth a bounded retry.

    Transport/gateway failures (connection, timeout, 5xx, bad-replica
    messages) are retryable. Invalid-key / auth / model-not-found /
    malformed-request failures are not — they would fail identically on
    every attempt, so retrying only adds latency before the grounded fallback.
    """
    text = f"{type(exc).__name__} {exc}".lower()
    if any(m in text for m in _RETRYABLE_LLM_MARKERS):
        return True
    if any(m in text for m in _NON_TRANSIENT_LLM_MARKERS):
        return False
    # Default: transport-level and gateway failures are transient.
    return True


# ── Grounded fallback: metric family by alert MessageId prefix ────────────────
# Sensor names match metrics_schema.yaml exactly.

_METRICS_FOR_ALERT_TYPE: dict[str, list[str]] = {
    "Thermal": [
        "gpu_die_temp_celsius",
        "gpu_memory_temp_celsius",
        "gpu_power_watts",
        "hbm_vr_temp_celsius",
        "vr_temp_celsius",
        "gpu_warmest_temp_celsius",
        "consolidated_temp_celsius",
    ],
    "Power": [
        "gpu_power_watts",
        "gpu_total_power_watts",
        "board_power_watts",
        "hsc_current_amps",
        "hsc_voltage_volts",
        "gpu_die_temp_celsius",
    ],
    "PCIe": [
        "retimer_metric",
        "gpu_die_temp_celsius",
    ],
    "Voltage": [
        "hbm_voltage_volts",
        "vdd_voltage_volts",
        "gpuio_voltage_volts",
        "ibc_voltage_volts",
        "vr_temp_celsius",
        "vr_status",
    ],
    "Memory": [
        "gpu_memory_temp_celsius",
        "hbm_vr_temp_celsius",
        "gpu_bandwidth_percent",
    ],
    "Resource": [
        "system_health",
        "vr_status",
        "gpu_die_temp_celsius",
        "gpu_power_watts",
    ],
}

_DEFAULT_SENSORS = [
    "gpu_die_temp_celsius",
    "gpu_memory_temp_celsius",
    "gpu_power_watts",
    "vr_status",
    "system_health",
]

_OAM_RE = re.compile(r"OAM_(\d+)")


def _default_sensors_for(message_id: str | None) -> list[str]:
    """Map alert MessageId prefix to a conservative sensor family."""
    if not message_id:
        return _DEFAULT_SENSORS
    for prefix, sensors in _METRICS_FOR_ALERT_TYPE.items():
        if prefix.lower() in message_id.lower():
            return sensors
    return _DEFAULT_SENSORS


def _parse_oam(origin: str | None) -> int | None:
    if not origin:
        return None
    m = _OAM_RE.search(origin)
    return int(m.group(1)) if m else None


# ── Grounded fallback ─────────────────────────────────────────────────────────

def grounded_fallback(alert_ctx: dict) -> BundleSpec:
    """Produce a BundleSpec from the alert alone — no LLM, no tools.

    Uses the alert's MessageId to select a metric family and OAM_N in
    origin_of_condition for gpu_index. Window is 1 hour before occurred_at.
    """
    occurred_at = alert_ctx.get("occurred_at")
    if isinstance(occurred_at, str):
        try:
            occurred_at = datetime.fromisoformat(occurred_at)
        except ValueError:
            occurred_at = None
    if occurred_at is None:
        occurred_at = datetime.now(UTC)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=UTC)

    window_end   = occurred_at + timedelta(minutes=5)
    window_start = occurred_at - timedelta(hours=1)

    message_id = alert_ctx.get("message_id")
    origin     = alert_ctx.get("origin_of_condition")
    gpu_index  = _parse_oam(origin)
    sensors    = _default_sensors_for(message_id)

    spec = BundleSpec(
        window_start     = window_start,
        window_end       = window_end,
        node             = alert_ctx.get("node", "unknown"),
        gpu_index        = gpu_index,
        sensors          = [
            SensorEntry(name=s, rationale="default sensor family for this alert type")
            for s in sensors
        ],
        evidence_types   = ["cper", "telemetry_csv", "diagnostic_tar", "baseline"],
        dme_check        = False,
        scope_rationale  = (
            f"Deterministic fallback scope — LLM investigation was not available. "
            f"Sensors selected by MessageId prefix ({message_id!r}). "
            f"GPU index derived from origin_of_condition ({origin!r})."
        ),
        hypothesis       = "probable hardware fault — scope derived from alert metadata only",
    )
    spec._confidence_tier = "grounded"
    return spec


# ── Tool-result summarizers (for the lightweight investigation trace) ─────────
# Each returns a one-line digest suitable for the manifest. Full payloads stay
# out of the manifest — they can be large (e.g. a decoded CPER) and the MCP
# consumer only needs the gist of what the agent saw at each step.

def _summarize_cper(result: dict) -> str:
    if not result.get("cper_available"):
        return "CPER unavailable for alert"
    decoded = result.get("cper_decoded") or {}
    section = decoded.get("section") or decoded.get("type") or "unknown"
    sev = decoded.get("severity") or decoded.get("message_severity") or "n/a"
    return f"CPER available · section={section} · severity={sev}"


def _summarize_alert_history(result: list) -> str:
    if not result:
        return "no alerts in window"
    message_ids = {}
    ids: list[int] = []
    for row in result:
        message_ids[row.get("message_id")] = message_ids.get(row.get("message_id"), 0) + 1
        ids.append(row.get("alert_id"))
    top = sorted(message_ids.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)[:3]
    top_s = ", ".join(f"{mid}×{n}" for mid, n in top if mid) or "n/a"
    return f"{len(result)} alerts in window · ids {min(ids)}–{max(ids)} · top: {top_s}"


def _summarize_availability(result: dict) -> str:
    avail = result.get("available") or []
    unavail = result.get("unavailable") or []
    dme_avail = result.get("dme_available") or []
    return (
        f"available={len(avail)} unavailable={len(unavail)} "
        f"dme_available={len(dme_avail)}"
    )


def _summarize_metric_history(result: dict) -> str:
    parts = []
    for name, s in (result or {}).items():
        parts.append(
            f"{name}: avg={s.get('avg')} max={s.get('max')} trend={s.get('trend')} n={s.get('point_count')}"
        )
    return "; ".join(parts) or "no metrics returned"


def _summarize_fleet_snapshot(result: list) -> str:
    nodes = {e.get("node_name") for e in result if e.get("node_name")}
    gpus = [e for e in result if e.get("gpu_index") is not None]
    return f"{len(result)} readings across {len(nodes)} node(s), {len(gpus)} GPU rows"


def summarize_tool_result(tool_name: str, result) -> str:
    """One-line digest of a tool result, keyed off the real result shapes in
    tools.py. Unknown shapes degrade to a JSON size hint so the trace never
    crashes on a new tool."""
    if tool_name == "get_cper_status":
        return _summarize_cper(result)
    if tool_name == "get_alert_history":
        return _summarize_alert_history(result)
    if tool_name == "check_availability":
        return _summarize_availability(result)
    if tool_name == "get_metric_history":
        return _summarize_metric_history(result)
    if tool_name == "get_fleet_metric_snapshot":
        return _summarize_fleet_snapshot(result)
    if isinstance(result, dict) and "error" in result:
        return f"tool error: {result['error']}"
    return f"{type(result).__name__} result ({len(str(result))} chars)"


# ── Initial prompt builder ────────────────────────────────────────────────────

def _build_initial_prompt(alert_ctx: dict) -> str:
    influxdb_host = alert_ctx.get("influxdb_host") or alert_ctx.get("node")
    return (
        f"Alert to investigate:\n"
        f"  alert_id:            {alert_ctx.get('alert_id')}\n"
        f"  node:                {alert_ctx.get('node')}\n"
        f"  influxdb_host:       {influxdb_host}\n"
        f"  severity:            {alert_ctx.get('severity')}\n"
        f"  message_id:          {alert_ctx.get('message_id')}\n"
        f"  origin_of_condition: {alert_ctx.get('origin_of_condition')}\n"
        f"  occurred_at:         {alert_ctx.get('occurred_at')}\n"
        f"  cper_available:      {alert_ctx.get('cper_available')}\n\n"
        f"Use influxdb_host (not node) when calling check_availability and get_metric_history.\n"
        f"Investigate using the available tools, then produce a BundleSpec JSON."
    )


# ── BundleSpec parser ─────────────────────────────────────────────────────────

def _parse_bundle_spec(content: str) -> BundleSpec | None:
    """Parse and validate a BundleSpec from the LLM's final response text."""
    clean = content.strip()
    if clean.startswith("```"):
        clean = clean.split("```")[1]
        if clean.startswith("json"):
            clean = clean[4:]
        clean = clean.strip()
    try:
        data = json.loads(clean)
        return BundleSpec.model_validate(data)
    except (json.JSONDecodeError, ValidationError) as e:
        logger.debug("BundleSpec parse failed: %s", e)
        return None


# ── Main investigation loop ───────────────────────────────────────────────────

async def _llm_complete_with_retry(
    llm: "LLMClient",
    messages: list[dict],
    tool_schemas: list[dict],
    *,
    alert_id: int,
    step: int,
) -> "ToolCall | FinalResponse":
    """Complete-with-tools with bounded exponential backoff on transient
    failures. Raises the last exception when all attempts are exhausted or
    the failure is non-transient — investigate() decides the fallback."""
    attempts = 1 + LLM_RETRY_ATTEMPTS
    delay_ms = _LLM_RETRY_BACKOFF_BASE_MS
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return llm.complete_with_tools(messages, tool_schemas)
        except Exception as exc:  # noqa: BLE001 - transport layer raises broadly
            last_exc = exc
            if not _llm_error_is_transient(exc):
                logger.error(
                    "LLM call failed (non-transient) at step %d for alert %d: %s",
                    step, alert_id, exc,
                )
                raise
            if attempt < attempts:
                logger.warning(
                    "LLM call failed (transient, attempt %d/%d) at step %d for alert %d: %s",
                    attempt, attempts, step, alert_id, exc,
                )
                await asyncio.sleep(delay_ms / 1000.0)
                delay_ms = min(delay_ms * 2, _LLM_RETRY_BACKOFF_MAX_MS)
            else:
                logger.error(
                    "LLM call failed after %d attempts at step %d for alert %d: %s",
                    attempts, step, alert_id, exc,
                )
    assert last_exc is not None  # unreachable: attempts >= 1
    raise last_exc


async def investigate(
    alert_id:         int,
    severity:         str,
    tools:            Tools,
    llm:              LLMClient,
    include_examples: bool = False,
) -> BundleSpec:
    """Run the agentic investigation loop for one alert.

    Args:
        alert_id:         DB-assigned alert ID.
        severity:         "Critical" or "Warning".
        tools:            Injected tool wrappers (direct Python imports).
        llm:              Injected LLM client.
        include_examples: Whether to include worked examples in system prompt.

    Returns:
        A validated BundleSpec with _confidence_tier set to full/partial/grounded.
    """
    # ── Grounded path: no LLM configured ──
    if not llm.is_configured:
        logger.info("LLM not configured for alert %d — using grounded fallback", alert_id)
        alert_ctx = await tools.get_alert_context(alert_id)
        return grounded_fallback(alert_ctx)

    # ── Fetch initial alert context ──
    alert_ctx = await tools.get_alert_context(alert_id)
    if not alert_ctx.get("found"):
        logger.warning("Alert %d not found — using grounded fallback", alert_id)
        return grounded_fallback(alert_ctx)

    system_prompt = build_system_prompt(include_examples=include_examples)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user",   "content": _build_initial_prompt(alert_ctx)},
    ]

    # ── Iterative tool-calling loop ──
    steps: list[InvestigationStep] = []   # harness-recorded decision trail
    for step in range(MAX_STEPS):
        try:
            response = await _llm_complete_with_retry(
                llm, messages, TOOL_SCHEMAS, alert_id=alert_id, step=step
            )
        except Exception as e:
            logger.error(
                "LLM call failed at step %d for alert %d after retries: %s",
                step, alert_id, e,
            )
            return grounded_fallback(alert_ctx)

        if isinstance(response, FinalResponse):
            # Model produced its BundleSpec — attempt to parse and validate
            spec = _parse_bundle_spec(response.content)

            if spec is None:
                # Layer 1 failed — retry once with the error
                logger.debug("BundleSpec parse failed for alert %d — retrying", alert_id)
                messages.append({"role": "assistant", "content": response.content})
                messages.append({
                    "role": "user",
                    "content": (
                        "Your response was not valid JSON or did not match the "
                        "BundleSpec schema. Please produce a valid BundleSpec JSON."
                    ),
                })
                try:
                    retry = await _llm_complete_with_retry(
                        llm, messages, TOOL_SCHEMAS, alert_id=alert_id, step=step
                    )
                except Exception as e:
                    logger.error("LLM retry failed for alert %d: %s", alert_id, e)
                    return grounded_fallback(alert_ctx)

                if isinstance(retry, FinalResponse):
                    spec = _parse_bundle_spec(retry.content)
                if spec is None:
                    logger.warning("BundleSpec validation failed after retry for alert %d", alert_id)
                    return grounded_fallback(alert_ctx)

            # Layer 2 — contradiction check
            violations = check_contradictions(spec, alert_ctx)
            if violations:
                logger.debug(
                    "Contradictions for alert %d: %s — retrying", alert_id, violations
                )
                retry_msg = (
                    "Your BundleSpec contradicts the following ground-truth facts. "
                    "Correct only these fields and reproduce the full BundleSpec:\n"
                    + "\n".join(f"  - {v}" for v in violations)
                )
                messages.append({"role": "assistant", "content": response.content})
                messages.append({"role": "user", "content": retry_msg})
                try:
                    retry = await _llm_complete_with_retry(
                        llm, messages, TOOL_SCHEMAS, alert_id=alert_id, step=step
                    )
                except Exception as e:
                    logger.error("Contradiction retry failed for alert %d: %s", alert_id, e)
                    return apply_safe_defaults(spec, violations, alert_ctx,
                                               investigation_steps=steps)

                if isinstance(retry, FinalResponse):
                    corrected = _parse_bundle_spec(retry.content)
                    if corrected is not None:
                        remaining = check_contradictions(corrected, alert_ctx)
                        if not remaining:
                            corrected._confidence_tier = "full"
                            corrected.investigation_steps = steps
                            return corrected
                        # Still contradicted — apply safe defaults
                        return apply_safe_defaults(corrected, remaining, alert_ctx,
                                                   investigation_steps=steps)

                # Retry produced another tool call or failed — apply safe defaults
                return apply_safe_defaults(spec, violations, alert_ctx,
                                           investigation_steps=steps)

            spec._confidence_tier = "full"
            spec.investigation_steps = steps
            return spec

        elif isinstance(response, ToolCall):
            # Model wants to call a tool
            messages.append({
                "role": "assistant",
                # Keep the model's own rationale in context for the next step.
                "content": response.reasoning or None,
                "tool_calls": [{
                    "id":       f"call_{step}",
                    "type":     "function",
                    "function": {
                        "name":      response.tool_name,
                        "arguments": json.dumps(response.tool_args),
                    },
                }],
            })
            try:
                result = await tools.call(response.tool_name, response.tool_args)
            except ValueError as e:
                result = {"error": str(e)}
            except Exception as e:
                logger.warning(
                    "Tool %s failed for alert %d: %s", response.tool_name, alert_id, e
                )
                result = {"error": f"tool call failed: {type(e).__name__}"}

            messages.append({
                "role":         "tool",
                "tool_call_id": f"call_{step}",
                "content":      json.dumps(result),
            })

            steps.append(InvestigationStep(
                step           = step,
                tool           = response.tool_name,
                args           = response.tool_args,
                result_summary = summarize_tool_result(response.tool_name, result),
                reasoning      = response.reasoning,
            ))

    # MAX_STEPS exceeded
    logger.warning("MAX_STEPS (%d) exceeded for alert %d — grounded fallback", MAX_STEPS, alert_id)
    return grounded_fallback(alert_ctx)
