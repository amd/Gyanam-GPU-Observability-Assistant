# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Pydantic models for MCP tool inputs and outputs."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, field_validator


# ---- Tool input models ----

class GetCperStatusInput(BaseModel):
    alert_id: int


class GetAlertHistoryInput(BaseModel):
    node: str
    hours: float = 1.0
    severity: str | None = None
    limit: int = 100

    @field_validator("hours")
    @classmethod
    def hours_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("hours must be positive")
        return v

    @field_validator("limit")
    @classmethod
    def limit_range(cls, v: int) -> int:
        if not (1 <= v <= 1000):
            raise ValueError("limit must be between 1 and 1000")
        return v


class CheckAvailabilityInput(BaseModel):
    node: str
    sensor_names: list[str]
    window_start: str   # ISO8601
    window_end: str     # ISO8601


class GetMetricHistoryInput(BaseModel):
    node: str
    sensor_names: list[str]
    hours: float = 1.0
    gpu_index: int | None = None

    @field_validator("gpu_index")
    @classmethod
    def gpu_index_range(cls, v: int | None) -> int | None:
        if v is not None and not (0 <= v <= 7):
            raise ValueError("gpu_index must be 0-7")
        return v


class GetFleetMetricSnapshotInput(BaseModel):
    sensor_name: str
    hours: float = 1.0


class ListReadyBundlesInput(BaseModel):
    node: str
    window_start: str   # ISO8601
    window_end: str     # ISO8601


class GetBundlePathInput(BaseModel):
    bundle_id: int


class GetBundleManifestInput(BaseModel):
    bundle_id: int


# ---- Tool output models ----

class AlertHistoryEntry(BaseModel):
    alert_id: int
    severity: str
    message_id: str | None
    origin_of_condition: str | None
    occurred_at: str


class BundleListEntry(BaseModel):
    bundle_id: int
    alert_id: int
    node: str
    status: str
    size_bytes: int | None
    window_start: str | None
    window_end: str | None
    agent_confidence_tier: str | None
    dme_enrichment_available: bool
    created_at: str


# ---- MCP protocol models ----

class MCPToolSchema(BaseModel):
    name: str
    description: str
    inputSchema: dict[str, Any]


class MCPToolsListResponse(BaseModel):
    tools: list[MCPToolSchema]


class MCPCallRequest(BaseModel):
    name: str
    arguments: dict[str, Any] = {}


class MCPContent(BaseModel):
    type: str = "text"
    text: str


class MCPCallResponse(BaseModel):
    content: list[MCPContent]
    isError: bool = False
