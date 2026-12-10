# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for the LiteLLM client (mocked litellm.completion)."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from agent.src.llm import FinalResponse, LLMClient, ToolCall, llm_from_env

MESSAGES = [{"role": "user", "content": "Investigate this alert."}]
TOOL_SCHEMAS = [
    {
        "name": "get_cper_status",
        "description": "Get decoded CPER",
        "parameters": {
            "type": "object",
            "properties": {"alert_id": {"type": "integer"}},
            "required": ["alert_id"],
        },
    }
]


def _make_tool_call_response(tool_name: str, args: dict) -> MagicMock:
    """Build a mock litellm response that looks like a tool call."""
    tc = MagicMock()
    tc.function.name = tool_name
    tc.function.arguments = json.dumps(args)

    message = MagicMock()
    message.tool_calls = [tc]
    message.content = None

    choice = MagicMock()
    choice.finish_reason = "tool_calls"
    choice.message = message

    response = MagicMock()
    response.choices = [choice]
    return response


def _make_final_response(content: str) -> MagicMock:
    """Build a mock litellm response that looks like a final text output."""
    message = MagicMock()
    message.tool_calls = None
    message.content = content

    choice = MagicMock()
    choice.finish_reason = "stop"
    choice.message = message

    response = MagicMock()
    response.choices = [choice]
    return response


# ---- is_configured ----

def test_is_configured_true_with_model():
    client = LLMClient(model="ollama/llama3")
    assert client.is_configured is True


def test_is_configured_false_without_model():
    client = LLMClient(model="")
    assert client.is_configured is False


# ---- complete_with_tools — tool call path ----

def test_complete_with_tools_returns_tool_call():
    client = LLMClient(model="ollama/llama3")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 42})

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert isinstance(result, ToolCall)
    assert result.is_final is False
    assert result.tool_name == "get_cper_status"
    assert result.tool_args == {"alert_id": 42}


def test_complete_with_tools_captures_reasoning():
    # Model emits natural-language reasoning alongside the tool call.
    client = LLMClient(model="ollama/llama3")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 42})
    mock_response.choices[0].message.content = "VR fault suspected — checking CPER first."

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert isinstance(result, ToolCall)
    assert result.reasoning == "VR fault suspected — checking CPER first."


def test_complete_with_tools_reasoning_from_reasoning_content():
    # gpt-5.x / muse-style model puts reasoning in reasoning_content, not content.
    client = LLMClient(model="gpt-5.4-mini")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 42})
    mock_response.choices[0].message.content = None
    mock_response.choices[0].message.reasoning_content = "Suspect UMC ECC — check CPER first."

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert isinstance(result, ToolCall)
    assert result.reasoning == "Suspect UMC ECC — check CPER first."


def test_complete_with_tools_reasoning_content_parts_list():
    # OpenAI-style content-part list: {type:text,text:...} entries are captured.
    client = LLMClient(model="gpt-5.4-mini")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 42})
    mock_response.choices[0].message.content = [
        {"type": "text", "text": "Memory ECC on OAM6 — verify CPER first."},
        {"type": "text", "text": ""},
    ]
    mock_response.choices[0].message.reasoning_content = None

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert result.reasoning == "Memory ECC on OAM6 — verify CPER first."
def test_complete_with_tools_reasoning_parts_list_in_reasoning_attr():
    # gpt-5-family shape: message.reasoning is a list of reasoning parts
    # (type/reasoning + text|summary|content), not a plain string.
    client = LLMClient(model="gpt-5.4-mini")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 42})
    mock_response.choices[0].message.content = None
    mock_response.choices[0].message.reasoning = [
        {"type": "reasoning", "text": "HBM ECC on OAM6 — check CPER first."},
        {"type": "reasoning", "text": "Then verify telemetry window."},
    ]

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert result.reasoning == (
        "HBM ECC on OAM6 — check CPER first.\nThen verify telemetry window."
    )


def test_complete_with_tools_reasoning_dict_summary():
    # Some gateways collapse reasoning to a single struct with a summary field.
    client = LLMClient(model="gpt-5.4-mini")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 42})
    mock_response.choices[0].message.content = None
    mock_response.choices[0].message.reasoning = {
        "type": "reasoning", "summary": "Suspect VR undervoltage on OAM6."
    }

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert result.reasoning == "Suspect VR undervoltage on OAM6."




def test_complete_with_tools_retains_raw_message():
    # The demo's --dump-message needs the underlying LiteLLM message back.
    client = LLMClient(model="gpt-5.4-mini")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 42})
    mock_response.choices[0].message.reasoning_content = "suspect HBM"

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert isinstance(result, ToolCall)
    assert result.raw_message is mock_response.choices[0].message


def test_final_response_retains_raw_message():
    client = LLMClient(model="gpt-5.4-mini")
    mock_response = _make_final_response('{"hypothesis": "probable fault"}')

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert isinstance(result, FinalResponse)
    assert result.raw_message is mock_response.choices[0].message


def test_complete_with_tools_reasoning_prefers_reasoning_content():
    # When both exist, reasoning_content wins (it is the model's rationale).
    client = LLMClient(model="gpt-5.4-mini")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 42})
    mock_response.choices[0].message.content = "content fill"
    mock_response.choices[0].message.reasoning_content = "reasoning wins"

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert result.reasoning == "reasoning wins"


def test_complete_with_tools_reasoning_empty_when_no_content():
    # Providers that don't emit content alongside a tool call -> empty string.
    client = LLMClient(model="ollama/llama3")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 1})
    mock_response.choices[0].message.content = None

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert isinstance(result, ToolCall)
    assert result.reasoning == ""


def test_complete_with_tools_tool_call_passes_schemas():
    client = LLMClient(model="ollama/llama3")
    mock_response = _make_tool_call_response("get_cper_status", {"alert_id": 1})

    with patch("agent.src.llm.litellm.completion", return_value=mock_response) as mock:
        client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    call_kwargs = mock.call_args[1]
    assert "tools" in call_kwargs
    assert call_kwargs["tools"][0]["function"]["name"] == "get_cper_status"
    assert call_kwargs["tool_choice"] == "auto"


# ---- complete_with_tools — final response path ----

def test_complete_with_tools_returns_final_response():
    client = LLMClient(model="ollama/llama3")
    bundle_spec_json = '{"window_start": "2026-07-20T16:00:00Z", "hypothesis": "probable fault"}'
    mock_response = _make_final_response(bundle_spec_json)

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    assert isinstance(result, FinalResponse)
    assert result.is_final is True
    assert "hypothesis" in result.content


# ---- complete_with_tools — bad JSON in tool args ----

def test_complete_with_tools_handles_bad_tool_args_json():
    tc = MagicMock()
    tc.function.name = "get_cper_status"
    tc.function.arguments = "not valid json"

    message = MagicMock()
    message.tool_calls = [tc]
    message.content = None

    choice = MagicMock()
    choice.finish_reason = "tool_calls"
    choice.message = message

    response = MagicMock()
    response.choices = [choice]

    client = LLMClient(model="ollama/llama3")
    with patch("agent.src.llm.litellm.completion", return_value=response):
        result = client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)

    # Falls back to empty args dict rather than crashing
    assert isinstance(result, ToolCall)
    assert result.tool_args == {}


# ---- complete — single call ----

def test_complete_returns_text():
    client = LLMClient(model="ollama/llama3")
    mock_response = _make_final_response('{"summary": "GPU fault"}')

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete(MESSAGES)

    assert "summary" in result


def test_complete_strips_markdown_fences():
    client = LLMClient(model="ollama/llama3")
    fenced = "```json\n{\"key\": \"value\"}\n```"
    mock_response = _make_final_response(fenced)

    with patch("agent.src.llm.litellm.completion", return_value=mock_response):
        result = client.complete(MESSAGES)

    assert result.startswith("{")
    assert "key" in result


# ---- LLM call failure propagates ----

def test_complete_with_tools_propagates_exception():
    client = LLMClient(model="ollama/llama3")

    with patch("agent.src.llm.litellm.completion", side_effect=Exception("connection refused")):
        with pytest.raises(Exception, match="connection refused"):
            client.complete_with_tools(MESSAGES, TOOL_SCHEMAS)


# ---- connection params passed through ----

def test_api_key_passed_to_litellm():
    client = LLMClient(model="gpt-4o", api_key="sk-test")
    mock_response = _make_final_response("{}")

    with patch("agent.src.llm.litellm.completion", return_value=mock_response) as mock:
        client.complete(MESSAGES)

    assert mock.call_args[1]["api_key"] == "sk-test"


def test_url_passed_to_litellm():
    client = LLMClient(model="openai/llama3", url="http://rocm-server:8000/v1")
    mock_response = _make_final_response("{}")

    with patch("agent.src.llm.litellm.completion", return_value=mock_response) as mock:
        client.complete(MESSAGES)

    assert mock.call_args[1]["api_base"] == "http://rocm-server:8000/v1"


def test_url_trailing_slash_stripped():
    client = LLMClient(model="openai/llama3", url="http://rocm-server:8000/v1/")
    assert client.url == "http://rocm-server:8000/v1"


# ---- Gateway auth / APIM compatibility ----

def test_api_key_passed_through_when_apim_header_present():
    """When both api_key and Ocp-Apim-Subscription-Key are set, api_key is still
    passed to LiteLLM so the OpenAI client does not raise MissingCredentials.
    The AMD gateway authenticates on the subscription key and ignores the Bearer value.
    """
    client = LLMClient(
        model="openai/DeepSeek-V4-Flash",
        api_key="placeholder",
        extra_headers={"Ocp-Apim-Subscription-Key": "my-sub-key"},
    )
    mock_response = _make_final_response("{}")

    with patch("agent.src.llm.litellm.completion", return_value=mock_response) as mock:
        client.complete(MESSAGES)

    kwargs = mock.call_args[1]
    assert kwargs["api_key"] == "placeholder"
    assert kwargs["extra_headers"]["Ocp-Apim-Subscription-Key"] == "my-sub-key"


def test_placeholder_injected_when_no_api_key_but_gateway_header_present():
    """When api_key is empty but a gateway auth header is present, a placeholder
    is injected so the OpenAI client does not raise MissingCredentials."""
    client = LLMClient(
        model="openai/DeepSeek-V4-Flash",
        api_key="",
        extra_headers={"Ocp-Apim-Subscription-Key": "my-sub-key"},
    )
    mock_response = _make_final_response("{}")

    with patch("agent.src.llm.litellm.completion", return_value=mock_response) as mock:
        client.complete(MESSAGES)

    kwargs = mock.call_args[1]
    assert kwargs["api_key"] == "placeholder"


def test_api_key_passed_when_x_api_key_header_present():
    client = LLMClient(
        model="openai/llama3",
        api_key="placeholder",
        extra_headers={"X-API-Key": "gateway-key"},
    )
    mock_response = _make_final_response("{}")

    with patch("agent.src.llm.litellm.completion", return_value=mock_response) as mock:
        client.complete(MESSAGES)

    assert mock.call_args[1]["api_key"] == "placeholder"


def test_api_key_passed_when_no_gateway_headers():
    """Standard endpoints: api_key should still flow through normally."""
    client = LLMClient(
        model="gpt-4o",
        api_key="sk-normal",
        extra_headers={"X-Custom-Trace": "abc"},  # non-auth header
    )
    mock_response = _make_final_response("{}")

    with patch("agent.src.llm.litellm.completion", return_value=mock_response) as mock:
        client.complete(MESSAGES)

    assert mock.call_args[1]["api_key"] == "sk-normal"


def test_no_extra_headers_no_conflict():
    client = LLMClient(model="gpt-4o", api_key="sk-test")
    mock_response = _make_final_response("{}")

    with patch("agent.src.llm.litellm.completion", return_value=mock_response) as mock:
        client.complete(MESSAGES)

    assert mock.call_args[1]["api_key"] == "sk-test"
    assert "extra_headers" not in mock.call_args[1]


# ---- llm_from_env ----

def test_llm_from_env_returns_none_when_no_model(monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert llm_from_env() is None


def test_llm_from_env_constructs_client(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "ollama/llama3")
    monkeypatch.setenv("LLM_URL", "http://localhost:11434")
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("LLM_VERIFY_SSL", "false")

    client = llm_from_env()
    assert client is not None
    assert client.model == "ollama/llama3"
    assert client.url == "http://localhost:11434"
    assert client.is_configured is True


def test_llm_from_env_verify_ssl_true(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "gpt-4o")
    monkeypatch.setenv("LLM_VERIFY_SSL", "true")
    client = llm_from_env()
    assert client.verify_ssl is True
