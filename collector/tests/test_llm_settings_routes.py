# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for the customer-facing LLM settings UI routes.

Covers the JSON API, HTML page, connectivity test endpoint (litellm mocked),
and save-with-key-lifecycle (save new key / clear key / retain existing).
"""

import json
import sys
from unittest.mock import MagicMock, patch

from src.api.csrf import generate_csrf_token


async def _set_agent_settings(repo, **overrides):
    kwargs = {
        "model": "gpt-5-mini",
        "base_url": "https://llm.example.com",
        "encrypted_api_key": repo.encryption.encrypt("secret"),
        "verify_ssl": False,
        "max_steps": 10,
        "extra_headers_json": json.dumps({"Ocp-Apim-Subscription-Key": "abc"}),
    }
    kwargs.update(overrides)
    await repo.set_agent_settings(**kwargs)


def _litellm_module(completion_result=None, completion_side_effect=None):
    """A fake litellm module. Real code does `import litellm` inside the
    function, so patch it into sys.modules (no module-level attribute)."""
    fake = MagicMock()
    if completion_side_effect is not None:
        fake.completion = MagicMock(side_effect=completion_side_effect)
    else:
        fake.completion = MagicMock(return_value=completion_result if completion_result is not None else MagicMock())
    return fake


# ── GET /settings/llm/api ─────────────────────────────────────────────────

async def test_get_llm_settings_configured(client, repo):
    await _set_agent_settings(repo)
    r = await client.get("/settings/llm/api")
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is True
    assert body["model"] == "gpt-5-mini"
    assert body["api_key_set"] is True
    assert body["extra_headers"] == {"Ocp-Apim-Subscription-Key": "abc"}


async def test_get_llm_settings_unconfigured(client, repo):
    r = await client.get("/settings/llm/api")
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is False
    assert body["model"] == ""


async def test_get_llm_settings_bad_extra_headers_json(client, repo):
    await _set_agent_settings(repo, extra_headers_json="{not json")
    r = await client.get("/settings/llm/api")
    assert r.status_code == 200
    assert r.json()["extra_headers"] == {}


# ── GET /settings/llm (HTML page) ─────────────────────────────────────────

async def test_llm_settings_page_renders(client, repo):
    await _set_agent_settings(repo)
    r = await client.get("/settings/llm")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


# ── POST /settings/llm/api/test ───────────────────────────────────────────

async def test_test_llm_connection_success(client, repo):
    fake = _litellm_module()
    with patch.dict(sys.modules, {"litellm": fake}):
        r = await client.post(
            "/settings/llm/api/test",
            data={
                "model": "gpt-5-mini",
                "base_url": "https://llm.example.com",
                "verify_ssl": "false",
            },
        )
    assert r.status_code == 200
    assert r.json()["ok"] is True


async def test_test_llm_connection_bad_scheme(client, repo):
    r = await client.post(
        "/settings/llm/api/test",
        data={"model": "m", "base_url": "ftp://bad"},
    )
    assert r.status_code == 400
    assert "http" in r.json()["detail"]


async def test_test_llm_connection_bad_headers(client, repo):
    r = await client.post(
        "/settings/llm/api/test",
        data={"model": "m", "extra_headers": "[1,2,3]"},
    )
    assert r.status_code == 400
    assert "JSON object" in r.json()["detail"]


async def test_test_llm_connection_uses_saved_key_when_blank(client, repo):
    await _set_agent_settings(repo)  # saved encrypted key
    fake = _litellm_module()
    with patch.dict(sys.modules, {"litellm": fake}):
        r = await client.post(
            "/settings/llm/api/test",
            data={"model": "gpt-5-mini", "api_key": ""},
        )
    assert r.status_code == 200
    assert fake.completion.call_args.kwargs["api_key"] == "secret"


async def test_test_llm_connection_failure(client, repo):
    fake = _litellm_module(completion_side_effect=ConnectionError("refused"))
    with patch.dict(sys.modules, {"litellm": fake}):
        r = await client.post(
            "/settings/llm/api/test",
            data={"model": "m"},
        )
    assert r.status_code == 400
    assert "ConnectionError" in r.json()["detail"]


# ── POST /settings/llm (save) ─────────────────────────────────────────────

async def test_save_llm_settings_new_key(client, repo):
    r = await client.post(
        "/settings/llm",
        data={
            "csrf_token": generate_csrf_token(),
            "model": "gpt-5-mini",
            "base_url": "https://llm.example.com",
            "api_key": "new-secret",
            "verify_ssl": "true",
            "max_steps": "12",
            "extra_headers": '{"X-Api-Key": "kv"}',
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/llm?saved=1"

    settings = await repo.get_agent_settings()
    assert settings.model == "gpt-5-mini"
    assert repo.encryption.decrypt(settings.encrypted_api_key) == "new-secret"
    assert settings.verify_ssl is True
    assert settings.max_steps == 12
    assert json.loads(settings.extra_headers_json) == {"X-Api-Key": "kv"}


async def test_save_llm_settings_clear_key(client, repo):
    await _set_agent_settings(repo)  # existing encrypted key
    r = await client.post(
        "/settings/llm",
        data={
            "csrf_token": generate_csrf_token(),
            "model": "m2",
            "clear_api_key": "true",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    settings = await repo.get_agent_settings()
    assert repo.encryption.decrypt(settings.encrypted_api_key) == ""


async def test_save_llm_settings_retain_existing_key(client, repo):
    await _set_agent_settings(repo)  # existing key "secret"
    r = await client.post(
        "/settings/llm",
        data={
            "csrf_token": generate_csrf_token(),
            "model": "m3",
            "api_key": "",
            "clear_api_key": "",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    settings = await repo.get_agent_settings()
    assert repo.encryption.decrypt(settings.encrypted_api_key) == "secret"
    assert settings.model == "m3"


async def test_save_llm_settings_requires_csrf(client, repo):
    r = await client.post(
        "/settings/llm",
        data={"model": "m", "csrf_token": "not-a-valid-token"},
    )
    assert r.status_code == 403


async def test_save_llm_settings_validation_errors(client, repo):
    # empty model
    r = await client.post(
        "/settings/llm",
        data={"csrf_token": generate_csrf_token(), "model": "  "},
    )
    assert r.status_code == 400 and "Model" in r.json()["detail"]

    # bad scheme
    r = await client.post(
        "/settings/llm",
        data={"csrf_token": generate_csrf_token(), "model": "m", "base_url": "ftp://x"},
    )
    assert r.status_code == 400

    # max_steps out of range
    r = await client.post(
        "/settings/llm",
        data={"csrf_token": generate_csrf_token(), "model": "m", "max_steps": "99"},
    )
    assert r.status_code == 400 and "Max steps" in r.json()["detail"]

    # bad headers JSON
    r = await client.post(
        "/settings/llm",
        data={
            "csrf_token": generate_csrf_token(),
            "model": "m",
            "extra_headers": '{"a": 1}',
        },
    )
    assert r.status_code == 400 and "string" in r.json()["detail"]


async def test_save_llm_settings_reload_failure_still_saves(client, repo):
    with patch("src.api.routes.llm_settings.get_config") as gc:
        cfg = MagicMock()
        cfg.agent.url = "http://agent:8082"
        gc.return_value = cfg
        r = await client.post(
            "/settings/llm",
            data={
                "csrf_token": generate_csrf_token(),
                "model": "m4",
                "api_key": "k4",
            },
            follow_redirects=False,
        )
    assert r.status_code == 303
    settings = await repo.get_agent_settings()
    assert settings.model == "m4"
