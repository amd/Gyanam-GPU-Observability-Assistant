# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Extra route coverage for logs.py: paginated listing, HTML page, download
(found + 404 variants), collect single / collect-all, and the delete form.
"""

from unittest.mock import AsyncMock, MagicMock

from src.api import dependencies
from src.api.csrf import generate_csrf_token


def _install_collector(**methods):
    """Swap in a log collector whose async methods are controllable."""
    lc = MagicMock()
    for name, value in methods.items():
        setattr(lc, name, value)
    dependencies.app_state["log_collector"] = lc
    return lc


async def _make_log(repo, **overrides):
    kwargs = {
        "target_id": 1,
        "target_name": "node-1",
        "target_host": "10.0.0.5",
        "filename": "bundle.gz",
        "file_path": "/data/bundle.gz",
        "status": "completed",
    }
    kwargs.update(overrides)
    return await repo.create_collected_log(**kwargs)


# ---------------------------------------------------------------------------
# Paginated JSON listing
# ---------------------------------------------------------------------------


async def test_list_logs_api_pagination_shape(client, repo):
    await _make_log(repo, filename="a.gz")
    await _make_log(repo, filename="b.gz")
    r = await client.get("/logs/api?limit=1&offset=0")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 2
    assert body["limit"] == 1
    assert body["offset"] == 0
    assert len(body["logs"]) == 1


# ---------------------------------------------------------------------------
# HTML page with pagination context
# ---------------------------------------------------------------------------


async def test_logs_page_renders(client, repo):
    await _make_log(repo, filename="p.gz")
    r = await client.get("/logs")
    assert r.status_code == 200


async def test_logs_page_with_offset(client, repo):
    await _make_log(repo, filename="q.gz")
    r = await client.get("/logs?offset=0")
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# collect single / collect-all
# ---------------------------------------------------------------------------


async def test_collect_single_success(client):
    _install_collector(
        collect_single=AsyncMock(
            return_value={"success": True, "target_id": 1, "log_id": 7, "filename": "x.gz"}
        )
    )
    r = await client.post("/logs/api/1/collect")
    assert r.status_code == 200
    assert r.json()["log_id"] == 7


async def test_collect_single_failure(client):
    _install_collector(
        collect_single=AsyncMock(return_value={"success": False, "error": "RedfishError"})
    )
    r = await client.post("/logs/api/1/collect")
    assert r.status_code == 400
    assert r.json()["detail"] == "RedfishError"


async def test_collect_all_success(client):
    _install_collector(collect_all=AsyncMock(return_value={"success": True, "collected": 3}))
    r = await client.post("/logs/api/collect-all")
    assert r.status_code == 200
    assert r.json()["collected"] == 3


async def test_collect_all_failure(client):
    _install_collector(collect_all=AsyncMock(return_value={"success": False, "error": "nope"}))
    r = await client.post("/logs/api/collect-all")
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Download endpoint
# ---------------------------------------------------------------------------


async def test_download_log_success(client, repo, tmp_path):
    f = tmp_path / "bundle.gz"
    f.write_bytes(b"gzipped-bytes")
    log = await _make_log(repo, file_path=str(f), status="completed", file_size_bytes=13)
    r = await client.get(f"/logs/api/{log.id}/download")
    assert r.status_code == 200
    assert r.content == b"gzipped-bytes"


async def test_download_log_not_found(client, repo):
    r = await client.get("/logs/api/999999/download")
    assert r.status_code == 404


async def test_download_log_not_ready(client, repo):
    log = await _make_log(repo, status="pending")
    r = await client.get(f"/logs/api/{log.id}/download")
    assert r.status_code == 400


async def test_download_log_file_missing_on_disk(client, repo):
    log = await _make_log(repo, file_path="/data/does-not-exist.gz", status="completed")
    r = await client.get(f"/logs/api/{log.id}/download")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Delete (JSON 404 + HTML form)
# ---------------------------------------------------------------------------


async def test_delete_log_api_success(client, repo):
    _install_collector(delete_file=MagicMock())
    log = await _make_log(repo, filename="rm.gz")
    r = await client.delete(f"/logs/api/{log.id}")
    assert r.status_code == 200
    assert r.json()["message"] == "Log deleted successfully"


async def test_delete_log_api_not_found(client):
    _install_collector(delete_file=MagicMock())
    r = await client.delete("/logs/api/999999")
    assert r.status_code == 404


async def test_delete_log_form_success(client, repo):
    _install_collector(delete_file=MagicMock())
    log = await _make_log(repo, filename="del.gz")
    r = await client.post(
        f"/logs/{log.id}/delete",
        data={"csrf_token": generate_csrf_token()},
        follow_redirects=False,
    )
    assert r.status_code == 303


async def test_delete_log_form_not_found(client):
    _install_collector(delete_file=MagicMock())
    r = await client.post(
        "/logs/999999/delete",
        data={"csrf_token": generate_csrf_token()},
        follow_redirects=False,
    )
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Manual evidence-bundle trigger (POST /logs/api/alerts/{id}/bundle)
# ---------------------------------------------------------------------------


async def _make_alert(repo, sev="Critical"):
    from datetime import UTC, datetime
    from src.redfish.alert_subscriber import AlertEvent

    ev = AlertEvent(
        target_id=1,
        target_name="n1",
        target_bmc="10.0.0.1",
        severity=sev,
        message="boom",
        message_id="T.1",
        event_type="Alert",
        origin_of_condition=None,
        event_timestamp=datetime.now(UTC),
        received_at=datetime.now(UTC),
        source_id="/e/bundle-test",
        raw={"Message": "boom"},
    )
    ids = await repo.create_alerts_batch([ev])
    return ids[0]


async def test_trigger_bundle_success(client, repo, monkeypatch):
    from src.api.routes import logs as routes_logs

    alert_id = await _make_alert(repo)

    class _FakeResponse:
        status_code = 200

        def json(self):
            return {"bundle_id": 42, "status": "pending"}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json):
            assert url.endswith("/investigate")
            assert json["alert_id"] == alert_id
            return _FakeResponse()

    monkeypatch.setattr(routes_logs.httpx, "AsyncClient", _FakeClient)

    r = await client.post(f"/logs/api/alerts/{alert_id}/bundle")
    assert r.status_code == 200
    body = r.json()
    assert body["bundle_id"] == 42
    assert body["status"] == "pending"


async def test_trigger_bundle_alert_not_found(client, repo):
    r = await client.post("/logs/api/alerts/999999/bundle")
    assert r.status_code == 404


async def test_trigger_bundle_agent_error(client, repo, monkeypatch):
    from src.api.routes import logs as routes_logs

    alert_id = await _make_alert(repo)

    class _FakeResponse:
        status_code = 500

        def json(self):
            return {"detail": "boom"}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json):
            return _FakeResponse()

    monkeypatch.setattr(routes_logs.httpx, "AsyncClient", _FakeClient)

    r = await client.post(f"/logs/api/alerts/{alert_id}/bundle")
    assert r.status_code == 502


async def test_trigger_bundle_agent_unreachable(client, repo, monkeypatch):
    import httpx as _httpx
    from src.api.routes import logs as routes_logs

    alert_id = await _make_alert(repo)

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json):
            raise _httpx.ConnectError("boom")

    monkeypatch.setattr(routes_logs.httpx, "AsyncClient", _FakeClient)

    r = await client.post(f"/logs/api/alerts/{alert_id}/bundle")
    assert r.status_code == 502


# ---------------------------------------------------------------------------
# Evidence-bundle listing / manifest / download routes
# ---------------------------------------------------------------------------


async def test_bundles_api_listing(client, repo):
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete")
    r = await client.get("/logs/api/bundles")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 1
    assert any(x["id"] == b.id for x in body["bundles"])


async def test_bundle_manifest_api(client, repo):
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    manifest = {"hypothesis": "VR fault", "collection_summary": "partial"}
    await repo.update_bundle(b.id, status="complete", manifest=manifest)
    r = await client.get(f"/logs/api/bundles/{b.id}/manifest")
    assert r.status_code == 200
    assert r.json()["hypothesis"] == "VR fault"


async def test_bundle_manifest_api_missing(client, repo):
    r = await client.get("/logs/api/bundles/999999/manifest")
    assert r.status_code == 404


async def test_bundle_manifest_api_no_manifest(client, repo):
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="pending")
    r = await client.get(f"/logs/api/bundles/{b.id}/manifest")
    assert r.status_code == 404


async def test_bundle_download_api(client, repo, tmp_path):
    from datetime import UTC, datetime
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    f = tmp_path / "bundle.tar.gz"
    f.write_bytes(b"tar-data")
    await repo.update_bundle(
        b.id, status="complete", bundle_path=str(f), size_bytes=8,
    )
    r = await client.get(f"/logs/api/bundles/{b.id}/download")
    assert r.status_code == 200
    assert r.content == b"tar-data"
    assert r.headers["content-type"] == "application/gzip"


async def test_bundle_download_api_not_ready(client, repo):
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")  # status pending
    r = await client.get(f"/logs/api/bundles/{b.id}/download")
    assert r.status_code == 400


async def test_bundle_download_api_missing_file(client, repo):
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(
        b.id, status="complete", bundle_path="/nonexistent/bundle.tar.gz",
    )
    r = await client.get(f"/logs/api/bundles/{b.id}/download")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Pre-signed bundle download endpoint (HMAC token)
# ---------------------------------------------------------------------------


async def test_token_download_success(client, repo, tmp_path):
    from src.api.auth import mint_bundle_download_token

    f = tmp_path / "bundle_42.tar.gz"
    f.write_bytes(b"gzipped-bytes")
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(
        b.id,
        status="complete",
        bundle_path=str(f),
        size_bytes=13,
    )
    token = mint_bundle_download_token(b.id, ttl_seconds=300)
    r = await client.get(
        f"/logs/api/bundles/{b.id}/download/token?token={token}"
    )
    assert r.status_code == 200
    assert r.content == b"gzipped-bytes"


async def test_token_download_bad_token(client, repo, tmp_path):
    from src.api.auth import mint_bundle_download_token

    f = tmp_path / "bundle_43.tar.gz"
    f.write_bytes(b"gzipped-bytes")
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(
        b.id,
        status="complete",
        bundle_path=str(f),
        size_bytes=13,
    )
    good = mint_bundle_download_token(b.id, ttl_seconds=300)
    bad = good[:-2] + "00"  # corrupt the signature
    r = await client.get(
        f"/logs/api/bundles/{b.id}/download/token?token={bad}"
    )
    assert r.status_code == 401


async def test_token_download_wrong_bundle(client, repo, tmp_path):
    from src.api.auth import mint_bundle_download_token

    f1 = tmp_path / "bundle_44.tar.gz"
    f1.write_bytes(b"one")
    b1 = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b1.id, status="complete", bundle_path=str(f1), size_bytes=3)

    f2 = tmp_path / "bundle_45.tar.gz"
    f2.write_bytes(b"two-bytes")
    b2 = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b2.id, status="complete", bundle_path=str(f2), size_bytes=9)

    # Token minted for bundle 1 cannot download bundle 2
    token = mint_bundle_download_token(b1.id, ttl_seconds=300)
    r = await client.get(
        f"/logs/api/bundles/{b2.id}/download/token?token={token}"
    )
    assert r.status_code == 401


async def test_token_download_expired(client, repo, tmp_path, monkeypatch):
    from src.api import auth as auth_mod

    f = tmp_path / "bundle_46.tar.gz"
    f.write_bytes(b"gzipped-bytes")
    b = await repo.create_bundle(alert_id=1, node="ARQ-1027")
    await repo.update_bundle(b.id, status="complete", bundle_path=str(f), size_bytes=13)

    # Mint a token with a tiny TTL, then push the clock past expiry
    with monkeypatch.context() as m:
        m.setattr(auth_mod.time, "time", lambda: 1_000_000)  # t0
        token = auth_mod.mint_bundle_download_token(b.id, ttl_seconds=60)
        m.setattr(auth_mod.time, "time", lambda: 1_000_100)  # t0 + 100s (> TTL)
        r = await client.get(f"/logs/api/bundles/{b.id}/download/token?token={token}")
    assert r.status_code == 401
