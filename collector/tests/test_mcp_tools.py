# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for MCP server — tool catalogue, dispatch, auth, and path traversal guard."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from src.api.dependencies import app_state
from src.api_main import create_app
from src.database.repository import TargetRepository
from src.mcp.tools import tool_get_bundle_path


# ---- Helpers ----

async def _repo(tmp_path):
    repo = TargetRepository(
        database_url=f"sqlite:///{tmp_path}/targets.db",
        encryption_key=Fernet.generate_key().decode(),
        alerts_database_url=f"sqlite:///{tmp_path}/alerts.db",
    )
    await repo.init_db()
    return repo


def _authed_client(repo, bundle_dir="/data/bundles"):
    """Build a TestClient with auth bypassed and MCP enabled."""
    from src.config import get_config
    config = get_config()
    config.mcp.enabled = True
    config.mcp.bundle_output_dir = bundle_dir

    app = create_app()

    from src.api.auth import get_current_user
    from src.api.dependencies import get_repository
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    app.dependency_overrides[get_repository] = lambda: repo

    return TestClient(app, raise_server_exceptions=True)


# ---- tools/list ----

async def test_tools_list_returns_all_tools(tmp_path):
    repo = await _repo(tmp_path)
    client = _authed_client(repo)
    resp = client.post("/mcp", json={"method": "tools/list"})
    assert resp.status_code == 200
    data = resp.json()
    names = {t["name"] for t in data["tools"]}
    assert names == {
        "get_cper_status", "get_alert_history", "check_availability",
        "get_metric_history", "get_fleet_metric_snapshot",
        "list_ready_bundles", "get_bundle_path", "get_bundle_manifest",
    }


# ---- tools/call — get_cper_status ----

async def test_get_cper_status_no_cper(tmp_path):
    repo = await _repo(tmp_path)
    client = _authed_client(repo)
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {"name": "get_cper_status", "arguments": {"alert_id": 9999}},
    })
    assert resp.status_code == 200
    result = json.loads(resp.json()["content"][0]["text"])
    assert result["cper_available"] is False


# ---- tools/call — list_ready_bundles ----

async def test_list_ready_bundles_returns_complete(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws, we = now - timedelta(hours=1), now
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete", window_start=ws, window_end=we)

    client = _authed_client(repo)
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {
            "name": "list_ready_bundles",
            "arguments": {
                "node": "ARQ-1027",
                "window_start": ws.isoformat(),
                "window_end": we.isoformat(),
            },
        },
    })
    assert resp.status_code == 200
    bundles = json.loads(resp.json()["content"][0]["text"])
    assert len(bundles) == 1
    assert bundles[0]["status"] == "complete"


async def test_list_ready_bundles_excludes_failed(tmp_path):
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    ws, we = now - timedelta(hours=1), now
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="failed", window_start=ws, window_end=we)

    client = _authed_client(repo)
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {
            "name": "list_ready_bundles",
            "arguments": {
                "node": "ARQ-1027",
                "window_start": ws.isoformat(),
                "window_end": we.isoformat(),
            },
        },
    })
    bundles = json.loads(resp.json()["content"][0]["text"])
    assert bundles == []


async def test_list_ready_bundles_defaults_to_last_24h(tmp_path):
    """window_start/window_end omitted -> default window covers last 24h."""
    repo = await _repo(tmp_path)
    now = datetime.now(UTC)
    # bundle created 2h ago (inside default 24h window)
    recent = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(recent.id, status="complete",
                             window_start=now - timedelta(hours=2), window_end=now)
    # bundle from 3 days ago (outside default 24h window)
    old = await repo.create_bundle(alert_id=2, node="ARQ-1027")
    await repo.update_bundle(old.id, status="complete",
                             window_start=now - timedelta(days=3), window_end=now - timedelta(days=3) + timedelta(hours=1))

    client = _authed_client(repo)
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {
            "name": "list_ready_bundles",
            "arguments": {"node": "ARQ-1027"},
        },
    })
    assert resp.status_code == 200
    bundles = json.loads(resp.json()["content"][0]["text"])
    assert [b["bundle_id"] for b in bundles] == [recent.id]


# ---- tools/call — get_bundle_manifest ----

async def test_get_bundle_manifest_returns_manifest(tmp_path):
    repo = await _repo(tmp_path)
    manifest = {"hypothesis": "probable VR fault", "scope_rationale": "test"}
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete", manifest=manifest)

    client = _authed_client(repo)
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {"name": "get_bundle_manifest", "arguments": {"bundle_id": b.id}},
    })
    result = json.loads(resp.json()["content"][0]["text"])
    assert result["hypothesis"] == "probable VR fault"


async def test_get_bundle_manifest_missing(tmp_path):
    repo = await _repo(tmp_path)
    client = _authed_client(repo)
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {"name": "get_bundle_manifest", "arguments": {"bundle_id": 9999}},
    })
    result = json.loads(resp.json()["content"][0]["text"])
    assert "error" in result


# ---- Path traversal guard ----

async def test_get_bundle_path_traversal_rejected(tmp_path):
    repo = await _repo(tmp_path)
    bundle_dir = str(tmp_path / "bundles")
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    # Set a path outside the allowed bundle dir
    await repo.update_bundle(
        b.id,
        status="complete",
        bundle_path="/etc/passwd",
    )
    result = await tool_get_bundle_path(b.id, repo, bundle_dir)
    assert "error" in result
    assert "outside" in result["error"]


async def test_get_bundle_path_missing_file(tmp_path):
    repo = await _repo(tmp_path)
    bundle_dir = str(tmp_path / "bundles")
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(
        b.id,
        status="complete",
        bundle_path=str(tmp_path / "bundles" / "missing.tar.gz"),
    )
    result = await tool_get_bundle_path(b.id, repo, bundle_dir)
    assert "error" in result
    assert "not found" in result["error"]


async def test_get_bundle_path_valid(tmp_path):
    repo = await _repo(tmp_path)
    bundle_dir = tmp_path / "bundles"
    bundle_dir.mkdir()
    bundle_file = bundle_dir / "bundle.tar.gz"
    bundle_file.write_bytes(b"fake")

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(
        b.id,
        status="complete",
        bundle_path=str(bundle_file),
        size_bytes=4,
    )
    result = await tool_get_bundle_path(b.id, repo, str(bundle_dir))
    assert "error" not in result
    assert result["path"] == str(bundle_file)
    assert result["filename"] == "bundle.tar.gz"


# ---- Unknown method / unknown tool ----

async def test_unknown_method_returns_400(tmp_path):
    repo = await _repo(tmp_path)
    client = _authed_client(repo)
    resp = client.post("/mcp", json={"method": "unknown/method"})
    assert resp.status_code == 400


async def test_unknown_tool_returns_error(tmp_path):
    repo = await _repo(tmp_path)
    client = _authed_client(repo)
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {"name": "nonexistent_tool", "arguments": {}},
    })
    assert resp.status_code == 400
    assert resp.json()["isError"] is True


# ---- Auth enforcement ----

async def test_unauthenticated_request_rejected(tmp_path):
    repo = await _repo(tmp_path)
    from src.config import get_config
    config = get_config()
    config.mcp.enabled = True

    app = create_app()
    from src.api.dependencies import get_repository
    app.dependency_overrides[get_repository] = lambda: repo
    # No get_current_user override — real auth applies
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/mcp", json={"method": "tools/list"})
    assert resp.status_code in (401, 403)


# ---- tools/call — influx-backed tools (influxdb_query mocked) ----

async def test_check_availability_tool(tmp_path):
    from datetime import datetime
    from src.influxdb_query import AvailabilityResult
    from src.mcp import tools as mcp_tools

    with patch.object(mcp_tools, "check_availability", new=AsyncMock(return_value=AvailabilityResult(
        available=["gpu_temp_celsius"],
        unavailable=["gpu_power_watts"],
        dme_available=["GPU_USED_VRAM"],
        dme_unavailable=[],
        coverage={"gpu_temp_celsius": datetime(2026, 1, 1, tzinfo=UTC)},
    ))) as mock_ca:
        result = await mcp_tools.tool_check_availability(
            node="ARQ", sensor_names=["gpu_temp_celsius", "gpu_power_watts"],
            window_start="2026-01-01T00:00:00Z", window_end="2026-01-01T01:00:00Z",
            influxdb_url="u", influxdb_token="t", influxdb_org="o", influxdb_bucket="b",
        )
    assert result["available"] == ["gpu_temp_celsius"]
    assert result["unavailable"] == ["gpu_power_watts"]
    assert result["dme_available"] == ["GPU_USED_VRAM"]
    assert result["coverage"]["gpu_temp_celsius"] == "2026-01-01T00:00:00+00:00"


async def test_get_metric_history_tool(tmp_path):
    from src.influxdb_query import MetricSummary
    from src.mcp import tools as mcp_tools

    with patch.object(mcp_tools, "get_metric_history", new=AsyncMock(return_value={
        "gpu_temp_celsius": MetricSummary(
            sensor_name="gpu_temp_celsius", min=30.0, max=90.0, avg=60.0,
            last=85.0, trend="rising", point_count=42,
        ),
    })) as mock_gh:
        result = await mcp_tools.tool_get_metric_history(
            node="ARQ", sensor_names=["gpu_temp_celsius"], hours=1.0, gpu_index=3,
            influxdb_url="u", influxdb_token="t", influxdb_org="o", influxdb_bucket="b",
        )
    assert result["gpu_temp_celsius"]["trend"] == "rising"
    assert result["gpu_temp_celsius"]["point_count"] == 42


async def test_get_fleet_metric_snapshot_tool(tmp_path):
    from datetime import datetime
    from src.influxdb_query import FleetEntry
    from src.mcp import tools as mcp_tools

    with patch.object(mcp_tools, "get_fleet_metric_snapshot", new=AsyncMock(return_value=[
        FleetEntry(node_name="n1", gpu_index=2, latest_value=99.5, timestamp=datetime(2026, 1, 1, tzinfo=UTC)),
    ])):
        result = await mcp_tools.tool_get_fleet_metric_snapshot(
            sensor_name="gpu_temp_celsius", hours=1.0,
            influxdb_url="u", influxdb_token="t", influxdb_org="o", influxdb_bucket="b",
        )
    assert result[0]["node_name"] == "n1"
    assert result[0]["gpu_index"] == 2
    assert result[0]["latest_value"] == 99.5
    assert result[0]["timestamp"] == "2026-01-01T00:00:00+00:00"


async def test_get_alert_history_severity_filter(tmp_path):
    repo = await _repo(tmp_path)
    from src.mcp import tools as mcp_tools
    from src.redfish.alert_subscriber import AlertEvent

    def _ev(sev, mid):
        return AlertEvent(
            target_id=1, target_name="ARQ-1027", target_bmc="10.0.0.1",
            severity=sev, message=f"m-{mid}", message_id=mid,
            event_type="Alert", origin_of_condition=None,
            event_timestamp=datetime.now(UTC), received_at=datetime.now(UTC),
        )

    await repo.create_alerts_batch([_ev("Critical", "M.1"), _ev("Warning", "M.2")])
    rows = await mcp_tools.tool_get_alert_history(
        node="ARQ", hours=2.0, severity="Critical", limit=10, repository=repo,
    )
    assert len(rows) == 1
    assert rows[0]["severity"] == "Critical"


async def test_mcp_invalid_json_body_400(tmp_path):
    repo = await _repo(tmp_path)
    client = _authed_client(repo)
    resp = client.post("/mcp", content=b"{not json", headers={"Content-Type": "application/json"})
    assert resp.status_code == 400


# ---- MCP dispatch error paths ----

async def test_mcp_tool_returns_error_response(tmp_path):
    """A tool raising a generic Exception must produce isError with the
    exception class name, not a crash."""
    repo = await _repo(tmp_path)
    # _dispatch calls the tool functions imported into server's namespace
    from src.mcp import server as mcp_server
    with patch.object(mcp_server, "tool_get_bundle_manifest", new=AsyncMock(side_effect=RuntimeError("boom"))):
        from src import api_main
        # rebuild the app so the patched tools module is used by the router
        from src.config import get_config
        config = get_config()
        config.mcp.enabled = True
        config.mcp.bundle_output_dir = "/data/bundles"
        app = api_main.create_app()
        from src.api.auth import get_current_user
        from src.api.dependencies import get_repository
        app.dependency_overrides[get_current_user] = lambda: "test-user"
        app.dependency_overrides[get_repository] = lambda: repo
        from fastapi.testclient import TestClient
        client = TestClient(app, raise_server_exceptions=True)
        resp = client.post("/mcp", json={
            "method": "tools/call",
            "params": {"name": "get_bundle_manifest", "arguments": {"bundle_id": 1}},
        })
    assert resp.status_code == 500
    assert resp.json()["isError"] is True
    assert "RuntimeError" in resp.json()["content"][0]["text"]


async def test_mcp_calls_influx_tool_with_cfg(tmp_path):
    """get_fleet_metric_snapshot via the endpoint must pass influxdb config
    through (settings + config fallback) to the tool."""
    repo = await _repo(tmp_path)
    from src import api_main
    from src.config import get_config
    config = get_config()
    config.mcp.enabled = True
    config.mcp.bundle_output_dir = "/data/bundles"

    app = api_main.create_app()
    from src.api.auth import get_current_user
    from src.api.dependencies import get_repository
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    app.dependency_overrides[get_repository] = lambda: repo

    from src.mcp import tools as mcp_tools
    with patch.object(mcp_tools, "get_fleet_metric_snapshot", new=AsyncMock(return_value=[])):
        from fastapi.testclient import TestClient
        client = TestClient(app, raise_server_exceptions=True)
        resp = client.post("/mcp", json={
            "method": "tools/call",
            "params": {
                "name": "get_fleet_metric_snapshot",
                "arguments": {"sensor_name": "gpu_temp_celsius", "hours": 1.0},
            },
        })
    assert resp.status_code == 200
    assert "content" in resp.json()


# ---- MCP input schema validators ----

async def test_mcp_schema_validators():
    from src.mcp.schemas import GetAlertHistoryInput, GetMetricHistoryInput

    # valid
    ah = GetAlertHistoryInput(node="ARQ", hours=1.0, limit=100)
    assert ah.hours == 1.0

    # invalid hours
    try:
        GetAlertHistoryInput(node="ARQ", hours=0)
        assert False, "should raise"
    except Exception:
        pass

    # invalid limit
    try:
        GetAlertHistoryInput(node="ARQ", limit=0)
        assert False, "should raise"
    except Exception:
        pass

    # valid gpu_index
    gm = GetMetricHistoryInput(node="ARQ", sensor_names=["x"], gpu_index=3)
    assert gm.gpu_index == 3

    # invalid gpu_index
    try:
        GetMetricHistoryInput(node="ARQ", sensor_names=["x"], gpu_index=9)
        assert False, "should raise"
    except Exception:
        pass


# ---- tools/call — remaining dispatch branches ----

async def test_mcp_get_alert_history_dispatch(tmp_path):
    """Endpoint calls get_alert_history through _dispatch with defaults."""
    repo = await _repo(tmp_path)
    from src import api_main
    from src.config import get_config
    config = get_config()
    config.mcp.enabled = True
    config.mcp.bundle_output_dir = "/data/bundles"
    app = api_main.create_app()
    from src.api.auth import get_current_user
    from src.api.dependencies import get_repository
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    app.dependency_overrides[get_repository] = lambda: repo
    from fastapi.testclient import TestClient
    client = TestClient(app, raise_server_exceptions=True)

    from src.mcp import server as mcp_server
    with patch.object(mcp_server, "tool_get_alert_history", new=AsyncMock(return_value=[])):
        resp = client.post("/mcp", json={
            "method": "tools/call",
            "params": {"name": "get_alert_history", "arguments": {"node": "ARQ"}},
        })
    assert resp.status_code == 200
    assert json.loads(resp.json()["content"][0]["text"]) == []


async def test_mcp_check_availability_dispatch(tmp_path):
    repo = await _repo(tmp_path)
    from src import api_main
    from src.config import get_config
    config = get_config()
    config.mcp.enabled = True
    config.mcp.bundle_output_dir = "/data/bundles"
    app = api_main.create_app()
    from src.api.auth import get_current_user
    from src.api.dependencies import get_repository
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    app.dependency_overrides[get_repository] = lambda: repo
    from fastapi.testclient import TestClient
    client = TestClient(app, raise_server_exceptions=True)

    from src.mcp import server as mcp_server
    with patch.object(mcp_server, "tool_check_availability", new=AsyncMock(
        return_value={"available": [], "unavailable": [], "dme_available": [],
                      "dme_unavailable": [], "coverage": {}}
    )):
        resp = client.post("/mcp", json={
            "method": "tools/call",
            "params": {
                "name": "check_availability",
                "arguments": {
                    "node": "ARQ", "sensor_names": ["x"],
                    "window_start": "2026-01-01T00:00:00Z",
                    "window_end": "2026-01-01T01:00:00Z",
                },
            },
        })
    assert resp.status_code == 200


async def test_mcp_get_metric_history_dispatch(tmp_path):
    repo = await _repo(tmp_path)
    from src import api_main
    from src.config import get_config
    config = get_config()
    config.mcp.enabled = True
    config.mcp.bundle_output_dir = "/data/bundles"
    app = api_main.create_app()
    from src.api.auth import get_current_user
    from src.api.dependencies import get_repository
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    app.dependency_overrides[get_repository] = lambda: repo
    from fastapi.testclient import TestClient
    client = TestClient(app, raise_server_exceptions=True)

    from src.mcp import server as mcp_server
    with patch.object(mcp_server, "tool_get_metric_history", new=AsyncMock(return_value={})):
        resp = client.post("/mcp", json={
            "method": "tools/call",
            "params": {
                "name": "get_metric_history",
                "arguments": {"node": "ARQ", "sensor_names": ["x"], "gpu_index": 2},
            },
        })
    assert resp.status_code == 200


async def test_mcp_get_bundle_path_dispatch(tmp_path):
    repo = await _repo(tmp_path)
    bundle_dir = str(tmp_path / "bundles")
    from src import api_main
    from src.config import get_config
    config = get_config()
    config.mcp.enabled = True
    config.mcp.bundle_output_dir = bundle_dir
    app = api_main.create_app()
    from src.api.auth import get_current_user
    from src.api.dependencies import get_repository
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    app.dependency_overrides[get_repository] = lambda: repo
    from fastapi.testclient import TestClient
    client = TestClient(app, raise_server_exceptions=True)

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {"name": "get_bundle_path", "arguments": {"bundle_id": b.id}},
    })
    assert resp.status_code == 200
    result = json.loads(resp.json()["content"][0]["text"])
    assert "error" in result  # created without a path


async def test_mcp_missing_name_400(tmp_path):
    repo = await _repo(tmp_path)
    client = _authed_client(repo)
    resp = client.post("/mcp", json={
        "method": "tools/call",
        "params": {"arguments": {}},
    })
    assert resp.status_code == 400
    assert "params.name is required" in resp.json()["detail"]


async def test_mcp_disabled_404(tmp_path):
    repo = await _repo(tmp_path)
    from src import api_main
    from src.config import get_config
    config = get_config()
    config.mcp.enabled = False
    config.mcp.bundle_output_dir = "/data/bundles"
    app = api_main.create_app()
    from src.api.auth import get_current_user
    from src.api.dependencies import get_repository
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    app.dependency_overrides[get_repository] = lambda: repo
    from fastapi.testclient import TestClient
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/mcp", json={"method": "tools/list"})
    assert resp.status_code == 404


# ---- get_bundle_path — presigned download_url (env-gated) ----

async def test_get_bundle_path_download_url_when_base_set(tmp_path):
    repo = await _repo(tmp_path)
    bundle_dir = tmp_path / "bundles"
    bundle_dir.mkdir()
    bundle_file = bundle_dir / "bundle_9.tar.gz"
    bundle_file.write_bytes(b"fake-tar-bytes")

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(
        b.id,
        status="complete",
        bundle_path=str(bundle_file),
        size_bytes=4,
    )
    result = await tool_get_bundle_path(
        b.id, repo, str(bundle_dir),
        bundle_url_base="https://gyanam.example.com",
        bundle_url_ttl_seconds=300,
    )
    assert "error" not in result
    assert result["path"] == str(bundle_file)
    assert result["download_url"].startswith(
        f"https://gyanam.example.com/logs/api/bundles/{b.id}/download/token?token="
    )
    assert "download_url_expires_at" in result
    # The URL contains three colon-separated parts (bundle:expiry:hmac)
    token = result["download_url"].split("token=")[1]
    assert token.count(":") == 2


async def test_get_bundle_path_no_url_when_base_unset(tmp_path):
    """Same-host default: only the filesystem path, no download_url."""
    repo = await _repo(tmp_path)
    bundle_dir = tmp_path / "bundles"
    bundle_dir.mkdir()
    bundle_file = bundle_dir / "bundle_10.tar.gz"
    bundle_file.write_bytes(b"fake")

    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(
        b.id,
        status="complete",
        bundle_path=str(bundle_file),
        size_bytes=4,
    )
    result = await tool_get_bundle_path(b.id, repo, str(bundle_dir))
    assert "download_url" not in result
    assert result["path"] == str(bundle_file)
