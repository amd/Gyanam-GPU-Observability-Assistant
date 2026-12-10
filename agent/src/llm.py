# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""LiteLLM bring-your-own-model client for the bundling agent.

Supports any LiteLLM-compatible provider — the provider is encoded in the
model string, no backend selector needed:

    openai/meta-llama/Llama-3-70b   → vLLM on ROCm (recommended, on-prem)
    ollama/llama3                   → Ollama (local, no GPU required)
    gpt-4o                          → OpenAI
    claude-3-5-sonnet-20241022      → Anthropic
    azure/gpt-4o                    → Azure OpenAI (set LLM_URL)

Customer configures via environment variables. Zero code changes needed to
switch providers.

The client exposes two methods:
    complete_with_tools(messages, tool_schemas)
        Used by the agent investigation loop. Returns a ToolCall when the
        model wants to call a tool, or a FinalResponse when it has produced
        the BundleSpec JSON.

    complete(messages)
        Used for single-call generation (e.g. customer_summary.txt).
        Returns the response text directly.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import litellm

litellm.ssl_verify = False
# Drop unsupported parameters (e.g. temperature=0 on reasoning models like
# gpt-5-mini / o3-mini that require temperature=1) rather than raising.
litellm.drop_params = True

logger = logging.getLogger(__name__)


def _parts_to_text(value: object, _depth: int = 0) -> str:
    """Collapse a reasoning carrier of any shape into plain text.

    Reasoning content comes back in many forms depending on provider/gateway:
    a plain string, a dict ({"type":"reasoning","text":...,"summary":...}),
    a list of such parts, or a pydantic object. Returns '' when nothing
    readable is found. _depth guards against mock/recursive structures.
    """
    if value is None or _depth > 6:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        bits = [_parts_to_text(v, _depth + 1) for v in value]
        return "\n".join(b for b in bits if b).strip()
    if isinstance(value, dict):
        for key in ("text", "summary", "content", "description"):
            if key in value:
                text = _parts_to_text(value[key], _depth + 1)
                if text:
                    return text
        return ""
    # pydantic-style object with text-ish attributes
    for key in ("text", "summary", "content", "description"):
        try:
            text = _parts_to_text(getattr(value, key, None), _depth + 1)
        except Exception:
            continue
        if text:
            return text
    return ""


@dataclass
class ToolCall:
    """The model wants to call a tool.

    reasoning: optional natural-language rationale emitted alongside the tool
    call (message.content). Many tool-calling models produce this text before
    the function call; it is surfaced in the demo's live trace so the audience
    sees why this tool was chosen. Empty when the provider returns none.
    """
    tool_name: str
    tool_args: dict
    is_final:  bool = False
    reasoning: str = ""
    # The underlying LiteLLM response message, retained for debugging/demo
    # inspection (the exact attr that carries reasoning varies by provider).
    raw_message: object = None


@dataclass
class FinalResponse:
    """The model has produced its final output."""
    content:  str
    is_final: bool = True
    raw_message: object = None


class LLMClient:
    """Unified LLM client backed by LiteLLM.

    Customer switches providers by changing LLM_MODEL + LLM_URL env vars.
    Zero code changes needed for any LiteLLM-supported provider.

    Args:
        model:         LiteLLM model string (encodes provider).
        url:           Optional base URL for OpenAI-compatible endpoints.
        api_key:       Optional API key / token.
        verify_ssl:    Whether to verify SSL certificates (False for self-signed).
        extra_headers: Additional HTTP headers (e.g. Ocp-Apim-Subscription-Key).
    """

    def __init__(
        self,
        model:         str,
        url:           str         = "",
        api_key:       str         = "",
        verify_ssl:    bool        = False,
        extra_headers: dict | None = None,
    ) -> None:
        self.model         = model
        self.url           = url.rstrip("/") if url else ""
        self.api_key       = api_key
        self.verify_ssl    = verify_ssl
        self.extra_headers = extra_headers if extra_headers else {}

    @property
    def is_configured(self) -> bool:
        """True when a model string has been provided."""
        return bool(self.model)

    # Header names that indicate the caller is using gateway auth via
    # extra_headers rather than a standard Bearer token. When any of these
    # are present and api_key is empty, we omit api_key from kwargs entirely
    # so LiteLLM does not construct an "Authorization: Bearer " header that
    # conflicts with the gateway's own auth scheme.
    _GATEWAY_AUTH_HEADERS = frozenset({
        "ocp-apim-subscription-key",   # Azure API Management / AMD Nabu
        "x-api-key",                   # generic API key header
        "authorization",               # caller providing their own auth header
        "x-auth-token",
    })

    def _gateway_auth_in_headers(self) -> bool:
        """True when extra_headers contains a gateway auth header."""
        return bool(
            self.extra_headers and
            any(k.lower() in self._GATEWAY_AUTH_HEADERS for k in self.extra_headers)
        )

    def _base_kwargs(self, messages: list[dict]) -> dict:
        kwargs: dict = {
            "model":       self.model,
            "messages":    messages,
            "temperature": 0,
        }
        # Always pass api_key to LiteLLM — the OpenAI client raises MissingCredentials
        # if api_key is absent entirely, even when gateway auth is provided via
        # extra_headers. When a gateway auth header is present (Ocp-Apim-Subscription-Key,
        # X-API-Key, etc.) we pass a placeholder so the OpenAI client constructs
        # successfully, then rely on the gateway to authenticate via the subscription
        # key and ignore the Bearer token value. AMD's gateway (and most APIM configs)
        # authenticate on Ocp-Apim-Subscription-Key and accept any Bearer value.
        if self.api_key:
            kwargs["api_key"] = self.api_key
        elif self._gateway_auth_in_headers():
            # No api_key set but gateway auth present — pass a placeholder so the
            # OpenAI client does not raise MissingCredentials.
            kwargs["api_key"] = "placeholder"
        if self.url:
            kwargs["api_base"] = self.url
        if self.extra_headers:
            kwargs["extra_headers"] = self.extra_headers
        if not self.verify_ssl:
            kwargs["ssl_verify"] = False
        return kwargs

    @staticmethod
    def _extract_message_reasoning(message: object) -> str:
        """Best-effort extraction of a model's visible rationale from any
        LiteLLM message shape (reasoning_content/thinking/analysis attrs,
        OpenAI-style content-part lists, or plain text content)."""
        if message is None:
            return ""
        content = None
        # 1) Direct reasoning carriers. On real messages these are usually
        #    strings, but gpt-5-family/gateways hand back a list of reasoning
        #    parts ({"type":"reasoning","text"/"summary"/"content"}), so we
        #    collapse any shape to text via _parts_to_text. AttributeError =
        #    absent on real (pydantic-style) messages.
        for attr in ("reasoning_content", "reasoning_summary", "thinking_content",
                     "reasoning", "thinking", "analysis", "reasoning_detail",
                     "chain_of_thought"):
            try:
                val = getattr(message, attr)
            except AttributeError:
                continue
            if val is None:
                continue
            text = _parts_to_text(val)
            if text:
                return text
        # 2) Content-part lists (OpenAI/Anthropic style). gpt-5 exposes its
        #    rationale as parts of type "reasoning" here when it doesn't set a
        #    dedicated reasoning attr.
        content = getattr(message, "content", None)
        if isinstance(content, (list, tuple)):
            text = _parts_to_text(content)
            if text:
                return text
        # 3) Plain string content as last resort
        if isinstance(content, str):
            return content.strip()
        return ""

    def complete_with_tools(
        self,
        messages:     list[dict],
        tool_schemas: list[dict],
    ) -> ToolCall | FinalResponse:
        """Single LLM call in the tool-calling loop.

        Returns ToolCall if the model chose to call a tool, or FinalResponse
        if it produced its final BundleSpec JSON output.

        The caller (agent.py) appends the result to the message history and
        calls this again until is_final=True or MAX_STEPS is reached.
        """
        kwargs = self._base_kwargs(messages)
        kwargs["tools"] = [
            {"type": "function", "function": schema}
            for schema in tool_schemas
        ]
        kwargs["tool_choice"] = "auto"

        try:
            response = litellm.completion(**kwargs)
        except Exception as e:
            logger.error("LLM call failed: %s: %s", type(e).__name__, e)
            raise

        choice = response.choices[0]
        message = choice.message
        raw_message = message  # retained for demo/debug inspection

        # Model chose to call a tool
        if choice.finish_reason == "tool_calls" and message.tool_calls:
            tc = message.tool_calls[0]
            try:
                args = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                args = {}
            # The model's natural-language rationale before this tool call.
            # Reasoning models (gpt-5.x, muse, o-series, ...) put it in
            # message.reasoning_content / thinking / analysis or a richer
            # content-part list rather than plain message.content, and the
            # exact attr name varies by provider/gateway, so we scan for the
            # common carriers. Empty when the provider returns none — the
            # demo prints the line only when present.
            reasoning = self._extract_message_reasoning(message)
            return ToolCall(
                tool_name=tc.function.name,
                tool_args=args,
                reasoning=str(reasoning).strip(),
                raw_message=raw_message,
            )

        # Model produced final content
        content = message.content or ""
        return FinalResponse(content=content, raw_message=raw_message)

    def complete(self, messages: list[dict]) -> str:
        """Single-call generation — returns response text directly.

        Used for the optional customer_summary.txt generation at the end
        of bundle assembly. No tool schemas, no iteration.
        """
        kwargs = self._base_kwargs(messages)
        kwargs["response_format"] = {"type": "json_object"}

        try:
            response = litellm.completion(**kwargs)
        except Exception as e:
            logger.error("LLM complete() failed: %s: %s", type(e).__name__, e)
            raise

        content = response.choices[0].message.content or ""

        # Strip markdown code fences if the model wrapped the JSON
        clean = content.strip()
        if clean.startswith("```"):
            clean = clean.split("```")[1]
            if clean.startswith("json"):
                clean = clean[4:]
            clean = clean.strip()

        return clean


def llm_from_env() -> LLMClient | None:
    """Construct an LLMClient from environment variables.

    Returns None when LLM_MODEL is not set — the agent gracefully degrades
    to grounded fallback mode when no LLM is configured.

    Environment variables:
        LLM_MODEL      — required; encodes provider (e.g. openai/llama3)
        LLM_URL        — optional; base URL for OpenAI-compatible endpoints
        LLM_API_KEY    — optional; API key or token
        LLM_VERIFY_SSL — optional; "true" to verify SSL (default: false)
    """
    import os
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model:
        return None

    return LLMClient(
        model      = model,
        url        = os.environ.get("LLM_URL", ""),
        api_key    = os.environ.get("LLM_API_KEY", ""),
        verify_ssl = os.environ.get("LLM_VERIFY_SSL", "false").lower() == "true",
    )
