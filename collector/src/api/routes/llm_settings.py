# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Customer-facing LLM configuration UI for the evidence-bundling agent."""

import json
import logging
import re
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from ...config import get_config
from ..auth import get_current_user
from ..csrf import generate_csrf_token, validate_csrf_token
from ..dependencies import get_repository

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/api", summary="Get LLM settings")
async def get_llm_settings_api(user: str = Depends(get_current_user)):
    """Return current LLM settings (API key masked)."""
    repository = get_repository()
    settings = await repository.get_agent_settings()
    if settings is None:
        return {
            "configured": False, "model": "", "base_url": "",
            "verify_ssl": False, "max_steps": 10, "extra_headers": {},
        }
    extra = {}
    if settings.extra_headers_json:
        try:
            extra = json.loads(settings.extra_headers_json)
        except (json.JSONDecodeError, TypeError):
            extra = {}
    return {
        "configured": True,
        "model": settings.model,
        "base_url": settings.base_url or "",
        "api_key_set": bool(settings.encrypted_api_key),
        "verify_ssl": settings.verify_ssl,
        "max_steps": settings.max_steps,
        "extra_headers": extra,
    }


@router.get("", response_class=HTMLResponse)
async def llm_settings_page(request: Request, user: str = Depends(get_current_user)):
    """Render the LLM settings page."""
    repository = get_repository()
    settings = await repository.get_agent_settings()
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="llm_settings.html",
        context={
            "settings": settings,
            "user": user,
            "csrf_token": generate_csrf_token(),
            "saved": request.query_params.get("saved") == "1",
        },
    )


@router.post("/api/test", summary="Test LLM endpoint connectivity")
async def test_llm_connection(
    user: str = Depends(get_current_user),
    model: str = Form(...),
    base_url: str = Form(""),
    api_key: str = Form(""),
    verify_ssl: str = Form("false"),
    extra_headers: str = Form(""),
):
    """Attempt a minimal completion to verify the customer's endpoint works."""
    repository = get_repository()

    if base_url:
        parsed = urlparse(base_url.strip())
        if parsed.scheme not in ("http", "https"):
            raise HTTPException(status_code=400, detail="Base URL must be http:// or https://.")

    parsed_headers: dict = {}
    if extra_headers.strip():
        try:
            parsed_headers = json.loads(extra_headers.strip())
            if not isinstance(parsed_headers, dict):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail="Extra headers must be valid JSON object, e.g. {\"Header-Name\": \"value\"}",
            )

    # If the form's key field is blank, fall back to the saved (encrypted) key.
    if not api_key:
        saved = await repository.get_agent_settings()
        if saved and saved.encrypted_api_key:
            try:
                api_key = repository.encryption.decrypt(saved.encrypted_api_key)
            except Exception as exc:
                logger.error("Could not decrypt saved LLM API key: %s", exc, exc_info=True)

    try:
        import litellm
    except ImportError:
        raise HTTPException(
            status_code=503,
            detail="LLM support is not installed in this image (litellm missing). Contact your administrator.",
        )

    kwargs: dict = {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]}
    if base_url:
        kwargs["api_base"] = base_url
    if api_key:
        kwargs["api_key"] = api_key
    if parsed_headers:
        kwargs["extra_headers"] = parsed_headers
    litellm.ssl_verify = verify_ssl.lower() == "true"

    try:
        litellm.completion(**kwargs)
        return {"ok": True, "detail": "Endpoint responded successfully."}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("LLM test failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=400, detail=f"LLM test failed: {type(exc).__name__}")


@router.post("", status_code=303)
async def save_llm_settings(
    request: Request,
    user: str = Depends(get_current_user),
    csrf_token: str = Form(...),
    model: str = Form(...),
    base_url: str = Form(""),
    api_key: str = Form(""),
    clear_api_key: str = Form(""),
    verify_ssl: str = Form("false"),
    max_steps: int = Form(10),
    extra_headers: str = Form(""),
):
    """Validate and persist LLM settings."""
    validate_csrf_token(csrf_token)
    repository = get_repository()

    if not model.strip():
        raise HTTPException(status_code=400, detail="Model is required.")
    model = model.strip()

    parsed = urlparse(base_url.strip()) if base_url.strip() else None
    if base_url.strip() and parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Base URL must be http:// or https://.")

    if max_steps < 1 or max_steps > 50:
        raise HTTPException(status_code=400, detail="Max steps must be between 1 and 50.")

    # Validate extra_headers JSON — must be a flat string→string object.
    extra_headers_json: str | None = None
    if extra_headers.strip():
        try:
            parsed_headers = json.loads(extra_headers.strip())
            if not isinstance(parsed_headers, dict):
                raise ValueError
            if not all(isinstance(k, str) and isinstance(v, str) for k, v in parsed_headers.items()):
                raise ValueError("All header names and values must be strings.")
            extra_headers_json = json.dumps(parsed_headers)
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Extra headers must be a JSON object with string keys and values: {exc}",
            )

    # Key resolution priority:
    #   1. New key typed into the field → encrypt and save
    #   2. "Clear saved API key" checked → store empty string (gateway endpoints
    #      use Ocp-Apim-Subscription-Key; placeholder injected automatically)
    #   3. Field left blank, checkbox unchecked → retain existing encrypted key
    #   4. No existing key → store empty string
    existing = await repository.get_agent_settings()
    if api_key.strip():
        encrypted_api_key = repository.encryption.encrypt(api_key.strip())
    elif clear_api_key == "true":
        encrypted_api_key = repository.encryption.encrypt("")
    elif existing and existing.encrypted_api_key:
        encrypted_api_key = existing.encrypted_api_key
    else:
        encrypted_api_key = repository.encryption.encrypt("")

    await repository.set_agent_settings(
        model=model,
        base_url=base_url.strip() or None,
        encrypted_api_key=encrypted_api_key,
        verify_ssl=verify_ssl.lower() == "true",
        max_steps=max_steps,
        extra_headers_json=extra_headers_json,
    )

    # Notify the agent sidecar to reload its LLM client from the DB.
    # Fire-and-forget — a reload failure does not block the UI save response;
    # the operator can restart the agent container as a fallback.
    try:
        import httpx as _httpx
        config = get_config()
        agent_url = config.agent.url.rstrip("/")
        async with _httpx.AsyncClient(timeout=5) as client:
            resp = await client.post(f"{agent_url}/reload-llm")
            if resp.status_code == 200:
                logger.info("Agent LLM reloaded successfully: %s", model)
            else:
                logger.warning(
                    "Agent reload returned %d — settings saved but agent may need restart",
                    resp.status_code,
                )
    except Exception as exc:
        logger.warning(
            "Could not reach agent sidecar to reload LLM (%s) — "
            "settings saved to DB; agent will pick them up on next restart",
            exc,
        )

    return HTMLResponse(
        content=None, status_code=303, headers={"Location": "/settings/llm?saved=1"}
    )
