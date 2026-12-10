# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for the agent investigation loop."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.src.agent import (
    LLM_RETRY_ATTEMPTS,
    MAX_STEPS,
    _build_initial_prompt,
    _default_sensors_for,
    _llm_complete_with_retry,
    _llm_error_is_transient,
    _parse_bundle_spec,
    grounded_fallback,
    investigate,
)
from agent.src.llm import FinalResponse, LLMClient, ToolCall
from agent.src.system_prompt import TOOL_SCHEMAS
from agent.src.schemas import BundleSpec, SensorEntry
from agent.src.tools import InfluxDBConfig, Tools

NOW = datetime.now(UTC)
OCC = NOW - timedelta(minutes=10)

ALERT_CTX = {
    "alert_id":            1,
    "found":               True,
    "node":                "ARQ-1027",
    "severity":            "Critical",
    "message_id":          "Thermal.1.0.OverTemperature",
    "origin_of_condition": "/Chassis/OAM_3/Sensors/GPU_3_DIE_TEMP",
    "occurred_at":         OCC.isoformat(),
    "cper_available":      False,
    "cper_decoded":        None,
}

VALID_SPEC_DICT = {
    "window_start":    (OCC - timedelta(hours=1)).isoformat(),
    "window_end":      (OCC + timedelta(minutes=5)).isoformat(),
    "node":            "ARQ-1027",
    "gpu_index":       3,
    "sensors":         [{"name": "gpu_die_temp_celsius", "rationale": "primary thermal sensor"}],
    "evidence_types":  ["cper", "telemetry_csv", "diagnostic_tar", "baseline"],
    "dme_check":       False,
    "scope_rationale": "GPU 3 is thermally elevated above server average",
    "hypothesis":      "probable thermal fault on OAM_3",
}


def _mock_tools(alert_ctx=None):
    tools = MagicMock(spec=Tools)
    tools.get_alert_context = AsyncMock(return_value=alert_ctx or ALERT_CTX)
    tools.call = AsyncMock(return_value={"result": "ok"})
    return tools


def _mock_llm(responses: list):
    """Build a mock LLM that returns responses in sequence."""
    llm = MagicMock(spec=LLMClient)
    llm.is_configured = True
    llm.complete_with_tools = MagicMock(side_effect=responses)
    return llm


# ── grounded_fallback ──────────────────────────────────────────────────────

def test_grounded_fallback_produces_valid_spec():
    spec = grounded_fallback(ALERT_CTX)
    assert isinstance(spec, BundleSpec)
    assert spec._confidence_tier == "grounded"
    assert spec.node == "ARQ-1027"
    assert spec.gpu_index == 3
    assert len(spec.sensors) > 0


def test_grounded_fallback_window_precedes_occurred_at():
    spec = grounded_fallback(ALERT_CTX)
    occurred = datetime.fromisoformat(ALERT_CTX["occurred_at"])
    if occurred.tzinfo is None:
        occurred = occurred.replace(tzinfo=UTC)
    if spec.window_start.tzinfo is None:
        ws = spec.window_start.replace(tzinfo=UTC)
    else:
        ws = spec.window_start
    assert ws < occurred


def test_grounded_fallback_selects_thermal_sensors():
    spec = grounded_fallback(ALERT_CTX)
    names = {s.name for s in spec.sensors}
    assert "gpu_die_temp_celsius" in names


def test_grounded_fallback_selects_pcie_sensors():
    ctx = dict(ALERT_CTX, message_id="PCIe.1.0.PCIeLinkDegraded")
    spec = grounded_fallback(ctx)
    names = {s.name for s in spec.sensors}
    assert "retimer_metric" in names


def test_grounded_fallback_no_oam_sets_gpu_index_none():
    ctx = dict(ALERT_CTX, origin_of_condition="/Chassis/UBB/Sensors/SYSTEM_HEALTH")
    spec = grounded_fallback(ctx)
    assert spec.gpu_index is None


def test_grounded_fallback_missing_occurred_at():
    ctx = dict(ALERT_CTX, occurred_at=None)
    spec = grounded_fallback(ctx)
    assert isinstance(spec, BundleSpec)


# ── _default_sensors_for ──────────────────────────────────────────────────

def test_default_sensors_thermal():
    sensors = _default_sensors_for("Thermal.1.0.OverTemperature")
    assert "gpu_die_temp_celsius" in sensors


def test_default_sensors_pcie():
    sensors = _default_sensors_for("PCIe.1.0.PCIeLinkDegraded")
    assert "retimer_metric" in sensors


def test_default_sensors_unknown_returns_defaults():
    sensors = _default_sensors_for("Unknown.MessageId")
    assert "gpu_die_temp_celsius" in sensors


def test_default_sensors_none_returns_defaults():
    sensors = _default_sensors_for(None)
    assert len(sensors) > 0


# ── _parse_bundle_spec ────────────────────────────────────────────────────

def test_parse_bundle_spec_valid():
    spec = _parse_bundle_spec(json.dumps(VALID_SPEC_DICT))
    assert spec is not None
    assert spec.node == "ARQ-1027"


def test_parse_bundle_spec_strips_markdown_fences():
    content = "```json\n" + json.dumps(VALID_SPEC_DICT) + "\n```"
    spec = _parse_bundle_spec(content)
    assert spec is not None


def test_parse_bundle_spec_invalid_json():
    assert _parse_bundle_spec("not json") is None


def test_parse_bundle_spec_schema_violation():
    bad = dict(VALID_SPEC_DICT, gpu_index=99)  # out of range
    assert _parse_bundle_spec(json.dumps(bad)) is None


# ── investigate — grounded (no LLM) ──────────────────────────────────────

async def test_investigate_grounded_when_llm_not_configured():
    tools = _mock_tools()
    llm = MagicMock(spec=LLMClient)
    llm.is_configured = False

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "grounded"
    llm.complete_with_tools.assert_not_called()


async def test_investigate_grounded_when_alert_not_found():
    tools = _mock_tools(alert_ctx={"found": False, "alert_id": 1, "node": "unknown",
                                    "severity": None, "message_id": None,
                                    "origin_of_condition": None, "occurred_at": None,
                                    "cper_available": False, "cper_decoded": None})
    llm = _mock_llm([])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "grounded"


# ── investigate — happy path (tool calls then final) ─────────────────────

async def test_investigate_full_tier_after_tool_calls():
    tool_call  = ToolCall(tool_name="get_cper_status", tool_args={"alert_id": 1})
    final      = FinalResponse(content=json.dumps(VALID_SPEC_DICT))

    tools = _mock_tools()
    llm   = _mock_llm([tool_call, final])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "full"
    assert spec.node == "ARQ-1027"
    assert llm.complete_with_tools.call_count == 2


async def test_investigate_direct_final_response():
    final = FinalResponse(content=json.dumps(VALID_SPEC_DICT))
    tools = _mock_tools()
    llm   = _mock_llm([final])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "full"
    assert llm.complete_with_tools.call_count == 1


# ── investigate — validation failure → retry → grounded ──────────────────

async def test_investigate_retries_on_bad_json_then_grounded():
    bad_final  = FinalResponse(content="not json at all")
    bad_final2 = FinalResponse(content="also not json")

    tools = _mock_tools()
    llm   = _mock_llm([bad_final, bad_final2])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "grounded"
    assert llm.complete_with_tools.call_count == 2


async def test_investigate_retries_on_bad_json_then_succeeds():
    bad_final = FinalResponse(content="not json")
    good_final = FinalResponse(content=json.dumps(VALID_SPEC_DICT))

    tools = _mock_tools()
    llm   = _mock_llm([bad_final, good_final])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "full"


# ── investigate — contradiction → retry → partial ────────────────────────

async def test_investigate_partial_tier_on_persisting_contradiction():
    # gpu_index=7 contradicts OAM_3 in origin_of_condition
    contradicted = dict(VALID_SPEC_DICT, gpu_index=7)
    final1 = FinalResponse(content=json.dumps(contradicted))
    final2 = FinalResponse(content=json.dumps(contradicted))  # still wrong

    tools = _mock_tools()
    llm   = _mock_llm([final1, final2])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "partial"
    assert spec.gpu_index == 3  # safe default applied


# ── investigate — MAX_STEPS exceeded → grounded ───────────────────────────

async def test_investigate_grounded_on_max_steps():
    # Always returns a tool call — never terminates naturally
    tool_call = ToolCall(tool_name="get_cper_status", tool_args={"alert_id": 1})
    tools = _mock_tools()
    llm   = _mock_llm([tool_call] * (MAX_STEPS + 1))

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "grounded"
    assert llm.complete_with_tools.call_count == MAX_STEPS


# ── _llm_error_is_transient ───────────────────────────────────────────────

def test_transient_classifier():
    assert _llm_error_is_transient(Exception("Model [gpt-5-mini] will be expire on 02/05/2027"))
    assert _llm_error_is_transient(ConnectionError("connection refused"))
    assert _llm_error_is_transient(TimeoutError("read timed out"))
    assert _llm_error_is_transient(Exception("gateway temporarily unavailable"))


def test_non_transient_classifier():
    assert not _llm_error_is_transient(Exception("invalid api key"))
    assert not _llm_error_is_transient(Exception("AuthenticationError: unauthorized"))
    assert not _llm_error_is_transient(Exception("ModelNotFoundError: model not found"))
    assert not _llm_error_is_transient(Exception("OpenAIException: 404 resource not found"))


async def test_complete_with_retry_succeeds_after_transient():
    llm   = MagicMock(spec=LLMClient)
    final = FinalResponse(content=json.dumps(VALID_SPEC_DICT))
    llm.complete_with_tools = MagicMock(
        side_effect=[Exception("will be expire on 02/05/2027"), final]
    )
    out = await _llm_complete_with_retry(
        llm, [{"role": "user", "content": "x"}], TOOL_SCHEMAS,
        alert_id=1, step=0,
    )
    assert isinstance(out, FinalResponse)
    assert llm.complete_with_tools.call_count == 2


# ── investigate — transient LLM failure → retry → full ─────────────────────

async def test_investigate_retries_transient_llm_failure_then_full():
    # Bad-replica blip observed from the AMD gateway ("will be expire on")
    # should be retried — the second attempt succeeds, producing a full spec.
    transient = Exception("Model [gpt-5-mini] will be expire on 02/05/2027")
    final     = FinalResponse(content=json.dumps(VALID_SPEC_DICT))

    tools = _mock_tools()
    llm   = _mock_llm([transient, final])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "full"
    assert llm.complete_with_tools.call_count == 2


async def test_investigate_transient_failure_exhausts_then_grounded():
    # Persistent transient failures exhaust the bounded retry budget and
    # fall back to grounded (the old single-shot behavior).
    tools = _mock_tools()
    llm   = MagicMock(spec=LLMClient)
    llm.is_configured = True
    llm.complete_with_tools = MagicMock(side_effect=Exception("connection refused"))

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "grounded"
    # 1 original + LLM_RETRY_ATTEMPTS retries
    assert llm.complete_with_tools.call_count == 1 + LLM_RETRY_ATTEMPTS


async def test_investigate_non_transient_llm_failure_no_retry():
    # An invalid API key won't heal with retries — fall back immediately
    # (single call, no backoff latency).
    tools = _mock_tools()
    llm   = MagicMock(spec=LLMClient)
    llm.is_configured = True
    llm.complete_with_tools = MagicMock(
        side_effect=Exception("invalid api key")
    )

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "grounded"
    assert llm.complete_with_tools.call_count == 1


# ── investigate — LLM exception → grounded ───────────────────────────────

async def test_investigate_grounded_on_llm_exception():
    tools = _mock_tools()
    llm   = MagicMock(spec=LLMClient)
    llm.is_configured = True
    llm.complete_with_tools = MagicMock(side_effect=Exception("connection refused"))

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "grounded"


# ── investigate — tool call error doesn't crash loop ─────────────────────

async def test_investigate_tool_error_continues_loop():
    tool_call = ToolCall(tool_name="get_cper_status", tool_args={"alert_id": 1})
    final     = FinalResponse(content=json.dumps(VALID_SPEC_DICT))

    tools = _mock_tools()
    tools.call = AsyncMock(side_effect=Exception("InfluxDB down"))
    llm   = _mock_llm([tool_call, final])

    # Tool error should be caught and returned as {"error": ...} to the model
    spec = await investigate(1, "Critical", tools, llm)
    # Loop should continue and produce the final spec
    assert isinstance(spec, BundleSpec)


# ── investigation trace (lightweight decision trail) ──────────────────────

async def test_investigate_records_tool_calls_in_steps():
    tool1 = ToolCall(tool_name="get_cper_status", tool_args={"alert_id": 1})
    tool2 = ToolCall(tool_name="get_metric_history",
                     tool_args={"node": "ARQ-1027", "sensor_names": ["gpu_die_temp_celsius"]})
    final = FinalResponse(content=json.dumps(VALID_SPEC_DICT))

    tools = _mock_tools()
    tools.call = AsyncMock(side_effect=[
        {"cper_available": False, "alert_id": 1},
        {
            "gpu_die_temp_celsius": {
                "min": 35.0, "max": 88.0, "avg": 62.0, "last": 88.0,
                "trend": "rising", "point_count": 60,
            }
        },
    ])
    llm = _mock_llm([tool1, tool2, final])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "full"
    assert len(spec.investigation_steps) == 2

    first, second = spec.investigation_steps
    assert first.step == 0
    assert first.tool == "get_cper_status"
    assert first.args == {"alert_id": 1}
    assert "CPER unavailable" in first.result_summary

    assert second.step == 1
    assert second.tool == "get_metric_history"
    assert "gpu_die_temp_celsius" in second.result_summary
    assert "trend=rising" in second.result_summary

    # Manifest-shaped serialization: bundle_spec carries the trace
    data = spec.model_dump(mode="json")
    assert len(data["investigation_steps"]) == 2
    assert data["investigation_steps"][0]["tool"] == "get_cper_status"


async def test_investigate_steps_empty_on_grounded():
    tools = _mock_tools()
    llm = MagicMock(spec=LLMClient)
    llm.is_configured = False

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "grounded"
    assert spec.investigation_steps == []


async def test_investigation_steps_preserved_on_partial():
    # Steps recorded before a contradiction-then-safe-defaults path survive
    tool_call = ToolCall(tool_name="get_cper_status", tool_args={"alert_id": 1})
    contradicted = dict(VALID_SPEC_DICT, gpu_index=7)  # contradicts OAM_3
    final1 = FinalResponse(content=json.dumps(contradicted))
    final2 = FinalResponse(content=json.dumps(contradicted))

    tools = _mock_tools()
    tools.call = AsyncMock(return_value={"cper_available": False, "alert_id": 1})
    llm = _mock_llm([tool_call, final1, final2])

    spec = await investigate(1, "Critical", tools, llm)
    assert spec._confidence_tier == "partial"
    assert len(spec.investigation_steps) == 1
    assert spec.investigation_steps[0].tool == "get_cper_status"
