# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""Collected diagnostic logs endpoints."""

import logging
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from ..auth import get_current_user, validate_bundle_download_token
from ..csrf import generate_csrf_token, validate_csrf_token
from ..dependencies import get_log_collector, get_repository

logger = logging.getLogger(__name__)

router = APIRouter()


# ---- JSON API ----


# Default page size for the collected-logs listing. Sized to show a full fleet
# at a glance (the app targets up to ~500 nodes and keeps one latest bundle per
# node), while the repository still caps any single page at MAX_LOG_PAGE_SIZE.
_LOGS_PAGE_SIZE = 500


@router.get("/api", summary="List collected logs (paginated)")
async def list_logs_api(
    user: str = Depends(get_current_user),
    limit: int = Query(_LOGS_PAGE_SIZE, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """Get a page of collected log records, newest first."""
    repository = get_repository()
    total = await repository.count_collected_logs()
    logs = await repository.get_all_collected_logs(limit=limit, offset=offset)
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "logs": [
            {
                "id": log.id,
                "target_id": log.target_id,
                "target_name": log.target_name,
                "target_host": log.target_host,
                "filename": log.filename,
                "file_size_bytes": log.file_size_bytes,
                "status": log.status,
                "error_message": log.error_message,
                "duration_ms": log.duration_ms,
                "collected_at": log.collected_at.isoformat() if log.collected_at else None,
            }
            for log in logs
        ],
    }


@router.get("/api/bundles", summary="List evidence bundles (paginated)")
async def list_bundles_api(
    user: str = Depends(get_current_user),
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Get evidence bundle records, newest first."""
    repository = get_repository()
    total = await repository.count_bundles()
    bundles = await repository.get_all_bundles(limit=limit, offset=offset)
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "bundles": [
            {
                "id": b.id,
                "alert_id": b.alert_id,
                "node": b.node,
                "status": b.status,
                "size_bytes": b.size_bytes,
                "window_start": b.window_start.isoformat() if b.window_start else None,
                "window_end": b.window_end.isoformat() if b.window_end else None,
                "agent_confidence_tier": b.agent_confidence_tier,
                "dme_enrichment_available": b.dme_enrichment_available,
                "created_at": b.created_at.isoformat() if b.created_at else None,
            }
            for b in bundles
        ],
    }


@router.post("/api/{target_id}/collect", summary="Collect logs from a target")
async def collect_logs_api(
    target_id: int,
    user: str = Depends(get_current_user),
):
    """Trigger diagnostic log collection from a single target."""
    collector = get_log_collector()
    result = await collector.collect_single(target_id)
    if not result.get("success"):
        # collect_single() now returns only the exception-type name in
        # `result["error"]` (raw `str(e)` is logged server-side only —
        # see log_collector.py). Safe to surface, no stack trace leakage.
        logger.warning(
            "Log collection failed for target %d: %s",
            int(target_id),
            result.get("error", "Collection failed"),
        )
        raise HTTPException(
            status_code=400,
            detail=result.get("error", "Collection failed"),
        )
    # result is the dict from log_collector._collect_from_target which is
    # known-clean (no raw exception text in either branch — sanitised at the
    # source). Return it verbatim so API consumers see target_id, log_id,
    # filename, file_size_bytes, duration_ms as documented.
    return result


@router.get("/api/bundles/{bundle_id}/manifest", summary="Get bundle manifest JSON")
async def get_bundle_manifest_api(
    bundle_id: int,
    user: str = Depends(get_current_user),
):
    """Return the manifest.json contents for a bundle."""
    repository = get_repository()
    bundle = await repository.get_bundle(bundle_id)
    if not bundle:
        raise HTTPException(status_code=404, detail="Bundle not found")
    if not bundle.manifest:
        raise HTTPException(status_code=404, detail="Manifest not available yet")
    return bundle.manifest


@router.get("/api/bundles/{bundle_id}/download", summary="Download bundle tar.gz")
async def download_bundle_api(
    bundle_id: int,
    user: str = Depends(get_current_user),
):
    """Download a completed evidence bundle tar.gz."""
    from pathlib import Path as _Path
    repository = get_repository()
    bundle = await repository.get_bundle(bundle_id)
    if not bundle:
        raise HTTPException(status_code=404, detail="Bundle not found")
    if bundle.status not in ("complete", "partial"):
        raise HTTPException(status_code=400, detail=f"Bundle not ready (status: {bundle.status})")
    if not bundle.bundle_path:
        raise HTTPException(status_code=404, detail="Bundle file path not set")

    file_path = _Path(bundle.bundle_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Bundle file not found on disk")

    return FileResponse(
        path=str(file_path),
        filename=file_path.name,
        media_type="application/gzip",
    )


@router.get("/api/bundles/{bundle_id}/download/token", summary="Download bundle tar.gz via pre-signed token")
async def download_bundle_by_token_api(
    bundle_id: int,
    token: str = Query(..., description="Short-lived HMAC token from get_bundle_path"),
):
    """Download a completed evidence bundle using a signed one-bundle token.

    Used by remote MCP agents that cannot share the bundle filesystem. The
    token is minted by get_bundle_path (HMAC over bundle_id+expiry), is bound
    to this bundle, and expires in minutes. Deliberately NOT gated by Basic
    Auth: the token is the credential.
    """
    from pathlib import Path as _Path
    if not validate_bundle_download_token(token, bundle_id):
        raise HTTPException(status_code=401, detail="Invalid or expired download token")

    repository = get_repository()
    bundle = await repository.get_bundle(bundle_id)
    if not bundle:
        raise HTTPException(status_code=404, detail="Bundle not found")
    if bundle.status not in ("complete", "partial"):
        raise HTTPException(status_code=400, detail=f"Bundle not ready (status: {bundle.status})")
    if not bundle.bundle_path:
        raise HTTPException(status_code=404, detail="Bundle file path not set")

    file_path = _Path(bundle.bundle_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Bundle file not found on disk")

    return FileResponse(
        path=str(file_path),
        filename=file_path.name,
        media_type="application/gzip",
    )


@router.post("/api/alerts/{alert_id}/bundle", summary="Trigger an evidence bundle for an alert")
async def trigger_bundle_api(
    alert_id: int,
    user: str = Depends(get_current_user),
):
    """Manually kick off evidence-bundle assembly for an existing alert.

    Proxies to the agent sidecar's ``/investigate`` endpoint, which creates a
    pending bundle row and runs the investigation asynchronously. The caller
    gets back the new bundle's id immediately.
    """
    from ...config import get_config

    repository = get_repository()
    alert = await repository.get_alert(alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")

    agent_url = get_config().agent.url.rstrip("/")
    timeout = get_config().agent.timeout_seconds
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{agent_url}/investigate",
                json={
                    "alert_id": alert_id,
                    "severity": alert.severity,
                    "node": alert.target_name,
                },
            )
    except httpx.HTTPError as exc:
        logger.warning("Bundle trigger for alert %d failed: %s", alert_id, type(exc).__name__)
        raise HTTPException(status_code=502, detail="Agent sidecar unreachable") from exc

    if response.status_code != 200:
        logger.warning(
            "Bundle trigger for alert %d returned HTTP %d", alert_id, response.status_code
        )
        raise HTTPException(status_code=502, detail="Agent rejected bundle request")

    try:
        body = response.json()
    except ValueError:
        body = {}
    return {"bundle_id": body.get("bundle_id"), "status": body.get("status", "pending")}


@router.post("/api/collect-all", summary="Collect logs from all targets")
async def collect_all_logs_api(user: str = Depends(get_current_user)):
    """Trigger diagnostic log collection from all enabled targets."""
    collector = get_log_collector()
    result = await collector.collect_all()
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Bulk collection failed"))
    return result


@router.get("/api/{log_id}/download", summary="Download a collected log file")
async def download_log_api(
    log_id: int,
    user: str = Depends(get_current_user),
):
    """Download a collected log file."""
    repository = get_repository()
    log = await repository.get_collected_log(log_id)
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
    if log.status != "completed":
        raise HTTPException(status_code=400, detail=f"Log is not ready (status: {log.status})")

    file_path = Path(log.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Log file not found on disk")

    return FileResponse(
        path=str(file_path),
        filename=log.filename,
        media_type="application/gzip",
    )


@router.delete("/api/{log_id}", summary="Delete a collected log")
async def delete_log_api(
    log_id: int,
    user: str = Depends(get_current_user),
):
    """Delete a collected log record and its file."""
    repository = get_repository()
    collector = get_log_collector()

    log = await repository.delete_collected_log(log_id)
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")

    collector.delete_file(log.file_path)
    return {"message": "Log deleted successfully"}


# ---- HTML UI ----


@router.get("", response_class=HTMLResponse)
async def logs_page(
    request: Request,
    user: str = Depends(get_current_user),
    tab: str = Query("logs"),
    offset: int = Query(0, ge=0),
):
    """Render the logs page — diagnostic logs and evidence bundles tabs."""
    repository = get_repository()
    templates = request.app.state.templates

    if tab == "bundles":
        total = await repository.count_bundles()
        bundles = await repository.get_all_bundles(limit=_LOGS_PAGE_SIZE, offset=offset)
        return templates.TemplateResponse(
            request=request,
            name="collected_logs.html",
            context={
                "tab": "bundles",
                "bundles": bundles,
                "logs": [],
                "user": user,
                "csrf_token": generate_csrf_token(),
                "total": total,
                "offset": offset,
                "page_size": _LOGS_PAGE_SIZE,
                "has_prev": offset > 0,
                "has_next": offset + _LOGS_PAGE_SIZE < total,
                "prev_offset": max(0, offset - _LOGS_PAGE_SIZE),
                "next_offset": offset + _LOGS_PAGE_SIZE,
            },
        )

    total = await repository.count_collected_logs()
    logs = await repository.get_all_collected_logs(limit=_LOGS_PAGE_SIZE, offset=offset)
    return templates.TemplateResponse(
        request=request,
        name="collected_logs.html",
        context={
            "tab": "logs",
            "logs": logs,
            "user": user,
            "csrf_token": generate_csrf_token(),
            "total": total,
            "offset": offset,
            "page_size": _LOGS_PAGE_SIZE,
            "has_prev": offset > 0,
            "has_next": offset + _LOGS_PAGE_SIZE < total,
            "prev_offset": max(0, offset - _LOGS_PAGE_SIZE),
            "next_offset": offset + _LOGS_PAGE_SIZE,
        },
    )


@router.post("/{log_id}/delete")
async def delete_log_form(
    log_id: int,
    csrf_token: str = Form(...),
    user: str = Depends(get_current_user),
):
    """Handle delete log form submission."""
    validate_csrf_token(csrf_token)
    repository = get_repository()
    collector = get_log_collector()

    log = await repository.delete_collected_log(log_id)
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")

    collector.delete_file(log.file_path)
    return RedirectResponse(url="/logs", status_code=303)
