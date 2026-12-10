# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for the LLM settings routes, incl. blank-key fallback to the saved key."""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# The route does ``import litellm`` lazily inside the handler. In the collector
# test venv litellm may not be installed, so provide a module-level mock and
# patch sys.modules so the handler can import it and we can assert the call.
_mock_litellm = SimpleNamespace(
    completion=MagicMock(return_value=SimpleNamespace(choices=[SimpleNamespace()])),
    ssl_verify=False,
)


@pytest.fixture(autouse=True)
def _patch_litellm(monkeypatch):
    monkeypatch.setitem(sys.modules, "litellm", _mock_litellm)
    _mock_litellm.completion.reset_mock()


async def test_test_endpoint_uses_explicit_api_key(client):
    """The exact api_key typed into the form is passed to litellm."""
    r = await client.post(
        "/settings/llm/api/test",
        data={
            "model": "openai/DeepSeek-V4-Flash",
            "base_url": "https://llm-api.amd.com/Unified/v1",
            "api_key": "explicit-key",
            "verify_ssl": "false",
            "extra_headers": "",
        },
    )
    assert r.status_code == 200, r.text
    kwargs = _mock_litellm.completion.call_args.kwargs
    assert kwargs["api_key"] == "explicit-key"


async def test_test_endpoint_falls_back_to_saved_key(client, repo):
    """When the form key is blank, the saved (decrypted) key is used."""
    await repo.set_agent_settings(
        model="openai/DeepSeek-V4-Flash",
        base_url="https://llm-api.amd.com/Unified/v1",
        encrypted_api_key=repo.encryption.encrypt("saved-secret"),
        verify_ssl=False,
        max_steps=10,
    )
    r = await client.post(
        "/settings/llm/api/test",
        data={
            "model": "openai/DeepSeek-V4-Flash",
            "base_url": "https://llm-api.amd.com/Unified/v1",
            "api_key": "",
            "verify_ssl": "false",
            "extra_headers": "",
        },
    )
    assert r.status_code == 200, r.text
    kwargs = _mock_litellm.completion.call_args.kwargs
    assert kwargs["api_key"] == "saved-secret"


async def test_test_endpoint_reports_400_without_key(client):
    """With no form key and no saved key, litellm's error surfaces as a 400."""
    _mock_litellm.completion.side_effect = Exception("Missing credentials.")
    r = await client.post(
        "/settings/llm/api/test",
        data={
            "model": "openai/DeepSeek-V4-Flash",
            "api_key": "",
            "verify_ssl": "false",
            "extra_headers": "",
        },
    )
    assert r.status_code == 400
    assert "LLM test failed" in r.json()["detail"]
