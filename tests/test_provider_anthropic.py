"""Unit tests for Anthropic Claude provider (Phase 2.8b)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from nahida_bot.agent.context import ContextMessage, ContextPart
from nahida_bot.agent.providers.anthropic import AnthropicProvider
from nahida_bot.agent.providers.minimax import MinimaxProvider
from nahida_bot.core.runtime_settings import (
    ReasoningRuntimeSettings,
    RuntimeSettings,
    current_runtime_settings,
)


def _build_transport(handler):  # noqa: ANN001
    return httpx.MockTransport(handler)


def _mock_anthropic_provider(monkeypatch, handler) -> AnthropicProvider:
    """Create an AnthropicProvider with mocked HTTP transport."""
    transport = _build_transport(handler)

    class _MockClient(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, transport=transport, **kwargs)

    monkeypatch.setattr(
        "nahida_bot.agent.providers.anthropic.httpx.AsyncClient", _MockClient
    )

    return AnthropicProvider(
        base_url="https://api.anthropic.com",
        api_key="test-key",
        model="claude-sonnet-4-20250514",
    )


def _mock_minimax_provider(monkeypatch, handler) -> MinimaxProvider:  # noqa: ANN001
    """Create a MinimaxProvider with mocked HTTP transport.

    Shares the same monkeypatch target as the Anthropic provider because
    ``MinimaxProvider`` inherits ``_chat_impl`` (and thus the ``httpx``
    reference) from ``AnthropicProvider``.
    """
    transport = _build_transport(handler)

    class _MockClient(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, transport=transport, **kwargs)

    monkeypatch.setattr(
        "nahida_bot.agent.providers.anthropic.httpx.AsyncClient", _MockClient
    )

    return MinimaxProvider(
        base_url="https://api.minimaxi.com/anthropic",
        api_key="test-key",
        model="MiniMax-M3",
    )


def test_anthropic_serializes_multimodal_user_parts() -> None:
    provider = AnthropicProvider(
        base_url="https://api.anthropic.com",
        api_key="test-key",
        model="claude-sonnet-4-20250514",
    )

    system, messages = provider._serialize_messages_anthropic(
        [
            ContextMessage(
                role="user",
                source="u",
                content="[image]",
                parts=[
                    ContextPart(type="text", text="describe this"),
                    ContextPart(
                        type="image_url",
                        url="https://example.com/img.jpg",
                    ),
                    ContextPart(
                        type="image_base64",
                        data="abc123",
                        mime_type="image/png",
                    ),
                ],
            )
        ]
    )

    assert system is None
    assert messages == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "describe this"},
                {
                    "type": "image",
                    "source": {
                        "type": "url",
                        "url": "https://example.com/img.jpg",
                    },
                },
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": "abc123",
                    },
                },
            ],
        }
    ]


# ── Text-only response ──


@pytest.mark.asyncio
async def test_anthropic_extracts_text_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should extract text from content blocks."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Hello! How can I help you?"}],
            "model": "claude-sonnet-4-20250514",
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 25, "output_tokens": 20},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert result.content == "Hello! How can I help you?"
    assert result.finish_reason == "stop"  # end_turn → stop
    assert result.reasoning_content is None
    assert result.reasoning_signature is None
    assert result.has_redacted_thinking is False


# ── Extended Thinking response ──


@pytest.mark.asyncio
async def test_anthropic_extracts_thinking_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should extract thinking content and signature."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "thinking",
                    "thinking": "Let me analyze this step by step...",
                    "signature": "ErUB6pWIDo9Bkx_test",
                },
                {"type": "text", "text": "The answer is 42."},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 50, "output_tokens": 800},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="test")]
    )

    assert result.content == "The answer is 42."
    assert result.reasoning_content == "Let me analyze this step by step..."
    assert result.reasoning_signature == "ErUB6pWIDo9Bkx_test"
    assert result.has_redacted_thinking is False


# ── Inline <think> tag stripping (hybrid reasoning models, e.g. MiniMax-M3) ──


@pytest.mark.asyncio
async def test_anthropic_strips_inline_think_tags_from_text_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inline <think> tags in a text block must not leak into ``content``.

    Hybrid reasoning models (e.g. MiniMax-M3) sometimes emit their chain of
    thought as ``<think>...</think>`` inside a ``text`` block rather than as a
    native ``thinking`` block. The provider must route that reasoning into
    ``reasoning_content`` and keep ``content`` clean.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "<think>\nLet me reason step by step...\n</think>\n"
                        "The answer is 42."
                    ),
                }
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 40},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="test")]
    )

    assert result.content == "The answer is 42."
    assert result.reasoning_content == "Let me reason step by step..."
    assert "<think>" not in (result.content or "")


@pytest.mark.asyncio
async def test_anthropic_streaming_strips_think_tag_split_across_deltas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A <think> tag split across streaming text deltas must still be stripped.

    Streaming accumulates all text deltas into one block before parsing, so
    the tag stripper must see the fully-assembled text even when the tag is
    fragmented across many ``text_delta`` events.
    """
    stream_body = "\n".join(
        [
            (
                'data: {"type":"message_start","message":{"id":"msg_stream",'
                '"type":"message","role":"assistant","model":"MiniMax-M3",'
                '"content":[],"usage":{"input_tokens":10}}}'
            ),
            (
                'data: {"type":"content_block_start","index":0,'
                '"content_block":{"type":"text","text":""}}'
            ),
            'data: {"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":"<thin"}}',
            'data: {"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":"k>\\nMy secret CoT\\n</think>\\n"}}',
            'data: {"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":"Final reply."}}',
            (
                'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
                '"usage":{"output_tokens":15}}'
            ),
            'data: {"type":"message_stop"}',
        ]
    )

    class DelayedEOF(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (stream_body + "\n\n").encode()
            pytest.fail("read past message_stop")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=DelayedEOF())

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.stream_responses = True
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="test")]
    )

    assert result.content == "Final reply."
    assert result.reasoning_content == "My secret CoT"
    assert "<think>" not in (result.content or "")


@pytest.mark.asyncio
async def test_anthropic_text_block_without_think_tags_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plain text without think tags must pass through untouched."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Just a normal reply."}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 5},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert result.content == "Just a normal reply."
    assert result.reasoning_content is None


@pytest.mark.asyncio
async def test_minimax_strips_inline_think_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MinimaxProvider (MiniMax-M3) must inherit the think-tag stripping."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_m3",
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "<thinking>\nM3 reasoning here.\n</thinking>\nVisible answer."
                    ),
                }
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 40},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_minimax_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="test")]
    )

    assert result.content == "Visible answer."
    assert result.reasoning_content == "M3 reasoning here."
    assert "<thinking>" not in (result.content or "")


# ── thinking_enabled: inject ``thinking: {type: enabled}`` payload param ──


@pytest.mark.asyncio
async def test_anthropic_thinking_enabled_injects_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``thinking_enabled=True`` the payload must include the
    ``thinking`` param and NOT include ``output_config``."""
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured
        captured = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 5},
            },
        )

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.thinking_enabled = True
    provider.reasoning_effort = None
    await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert captured.get("thinking") == {"type": "enabled"}
    assert "output_config" not in captured


@pytest.mark.asyncio
async def test_anthropic_thinking_enabled_supersedes_reasoning_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``thinking_enabled=True`` it must supersede ``reasoning_effort``
    so that ``output_config`` is NOT sent alongside ``thinking``."""
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured
        captured = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 5},
            },
        )

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.thinking_enabled = True
    provider.reasoning_effort = "high"
    await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert captured.get("thinking") == {"type": "enabled"}
    assert "output_config" not in captured


def test_minimax_provider_defaults_thinking_enabled() -> None:
    """MinimaxProvider must default ``thinking_enabled=True`` so that
    MiniMax-M3 (and similar reasoning models) emit native thinking blocks."""
    provider = MinimaxProvider(
        base_url="https://api.minimaxi.com/anthropic",
        api_key="test-key",
        model="MiniMax-M3",
    )
    assert provider.thinking_enabled is True


# ── Redacted Thinking response ──


@pytest.mark.asyncio
async def test_anthropic_handles_redacted_thinking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should flag redacted_thinking presence."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "thinking",
                    "thinking": "Normal thinking...",
                    "signature": "sig_normal",
                },
                {
                    "type": "redacted_thinking",
                    "signature": "sig_redacted",
                },
                {"type": "text", "text": "Based on my analysis..."},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 50, "output_tokens": 800},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="test")]
    )

    assert result.content == "Based on my analysis..."
    assert result.reasoning_content == "Normal thinking..."
    assert result.has_redacted_thinking is True
    # Signature should be the last one seen (redacted_thinking comes last)
    assert result.reasoning_signature == "sig_redacted"


# ── Tool Use response ──


@pytest.mark.asyncio
async def test_anthropic_extracts_tool_use_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should extract tool calls from tool_use blocks."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Let me look that up."},
                {
                    "type": "tool_use",
                    "id": "toolu_01A09q90qw90lq917635",
                    "name": "get_weather",
                    "input": {"location": "San Francisco, CA"},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 50, "output_tokens": 100},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="weather?")]
    )

    assert result.content == "Let me look that up."
    assert result.finish_reason == "tool_calls"  # tool_use → tool_calls
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].call_id == "toolu_01A09q90qw90lq917635"
    assert result.tool_calls[0].name == "get_weather"
    assert result.tool_calls[0].arguments == {"location": "San Francisco, CA"}


@pytest.mark.asyncio
async def test_anthropic_streaming_collects_content_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streaming mode should aggregate Anthropic events into content blocks."""
    captured_payload: dict[str, Any] = {}
    captured_accept = ""
    stream_body = "\n".join(
        [
            (
                'data: {"type":"message_start","message":{"id":"msg_stream",'
                '"type":"message","role":"assistant","model":"claude-test",'
                '"content":[],"usage":{"input_tokens":10}}}'
            ),
            (
                'data: {"type":"content_block_start","index":0,'
                '"content_block":{"type":"thinking","thinking":""}}'
            ),
            (
                'data: {"type":"content_block_delta","index":0,'
                '"delta":{"type":"thinking_delta","thinking":"Thinking..."}}'
            ),
            (
                'data: {"type":"content_block_delta","index":0,'
                '"delta":{"type":"signature_delta","signature":"sig_stream"}}'
            ),
            (
                'data: {"type":"content_block_start","index":1,'
                '"content_block":{"type":"text","text":""}}'
            ),
            (
                'data: {"type":"content_block_delta","index":1,'
                '"delta":{"type":"text_delta","text":"Let me check."}}'
            ),
            (
                'data: {"type":"content_block_start","index":2,'
                '"content_block":{"type":"tool_use","id":"toolu_1",'
                '"name":"search","input":{}}}'
            ),
            (
                'data: {"type":"content_block_delta","index":2,'
                '"delta":{"type":"input_json_delta",'
                '"partial_json":"{\\"q\\":\\"nahida\\"}"}}'
            ),
            (
                'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},'
                '"usage":{"output_tokens":25}}'
            ),
            'data: {"type":"message_stop"}',
        ]
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_payload, captured_accept
        captured_payload = json.loads(request.content.decode("utf-8"))
        captured_accept = request.headers["Accept"]
        return httpx.Response(200, text=stream_body)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.stream_responses = True
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="weather?")]
    )

    assert captured_payload["stream"] is True
    assert captured_accept == "text/event-stream"
    assert result.content == "Let me check."
    assert result.reasoning_content == "Thinking..."
    assert result.reasoning_signature == "sig_stream"
    assert result.finish_reason == "tool_calls"
    assert result.usage is not None
    assert result.usage.input_tokens == 10
    assert result.usage.output_tokens == 25
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].call_id == "toolu_1"
    assert result.tool_calls[0].name == "search"
    assert result.tool_calls[0].arguments == {"q": "nahida"}


# ── Interleaved Thinking ──


@pytest.mark.asyncio
async def test_anthropic_handles_interleaved_thinking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should merge interleaved thinking blocks."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "thinking",
                    "thinking": "User wants weather...",
                    "signature": "sig1",
                },
                {"type": "text", "text": "Let me check the weather."},
                {
                    "type": "tool_use",
                    "id": "toolu_01",
                    "name": "get_weather",
                    "input": {"city": "SF"},
                },
                {
                    "type": "thinking",
                    "thinking": "Now I have the data...",
                    "signature": "sig2",
                },
                {"type": "text", "text": "The weather in SF is sunny."},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 500},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="weather?")]
    )

    # Text blocks merged
    assert "Let me check the weather." in result.content  # type: ignore[operator]
    assert "The weather in SF is sunny." in result.content  # type: ignore[operator]
    # Thinking blocks merged
    assert "User wants weather..." in result.reasoning_content  # type: ignore[operator]
    assert "Now I have the data..." in result.reasoning_content  # type: ignore[operator]
    # Last signature preserved
    assert result.reasoning_signature == "sig2"
    # Tool call present
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].name == "get_weather"


# ── Serialization: system prompt extraction ──


@pytest.mark.asyncio
async def test_anthropic_extracts_system_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should pass system messages as a separate 'system' parameter."""
    captured_payload: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_payload
        captured_payload = json.loads(request.content.decode("utf-8"))
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "done"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    await provider.chat(
        messages=[
            ContextMessage(role="system", source="s", content="You are helpful."),
            ContextMessage(role="user", source="u", content="hi"),
        ]
    )

    assert captured_payload["system"] == "You are helpful."
    # System message should NOT appear in messages array
    assert all(msg["role"] != "system" for msg in captured_payload["messages"])


# ── Serialization: thinking replay ──


@pytest.mark.asyncio
async def test_anthropic_serializes_thinking_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should inject thinking blocks when replaying assistant history."""
    captured_payload: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_payload
        captured_payload = json.loads(request.content.decode("utf-8"))
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "done"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    await provider.chat(
        messages=[
            ContextMessage(role="user", source="u", content="hi"),
            ContextMessage(
                role="assistant",
                source="provider_response",
                content="The answer is 42.",
                reasoning="Step by step...",
                reasoning_signature="sig_original",
                has_redacted_thinking=True,
            ),
            ContextMessage(role="user", source="u", content="why?"),
        ]
    )

    # Check the assistant message in the serialized payload
    assistant_msg = captured_payload["messages"][1]
    assert assistant_msg["role"] == "assistant"

    blocks = assistant_msg["content"]
    # First block should be thinking with signature
    assert blocks[0]["type"] == "thinking"
    assert blocks[0]["thinking"] == "Step by step..."
    assert blocks[0]["signature"] == "sig_original"
    # Second block should be redacted_thinking
    assert blocks[1]["type"] == "redacted_thinking"
    assert blocks[1]["signature"] == "sig_original"
    # Third block should be text
    assert blocks[2]["type"] == "text"
    assert blocks[2]["text"] == "The answer is 42."


# ── Reasoning effort + 1M context ──


def _anthropic_text_response() -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "done"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


@pytest.mark.asyncio
async def test_anthropic_effort_from_config_emits_output_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Config reasoning_effort is emitted as Claude-native output_config.effort."""
    captured_payload: dict[str, Any] = {}
    captured_headers: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_payload.update(json.loads(request.content.decode("utf-8")))
        captured_headers.update(request.headers)
        return httpx.Response(200, json=_anthropic_text_response())

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.reasoning_effort = "low"
    await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert captured_payload["output_config"] == {"effort": "low"}
    # effort alone should not trigger the beta header
    assert "anthropic-beta" not in captured_headers


@pytest.mark.asyncio
async def test_anthropic_runtime_effort_overrides_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime /reasoning override takes precedence over the config value."""
    captured_payload: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_payload.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_anthropic_text_response())

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.reasoning_effort = "low"

    token = current_runtime_settings.set(
        RuntimeSettings(reasoning=ReasoningRuntimeSettings(effort="max"))
    )
    try:
        await provider.chat(
            messages=[ContextMessage(role="user", source="u", content="hi")]
        )
    finally:
        current_runtime_settings.reset(token)

    assert captured_payload["output_config"] == {"effort": "max"}


@pytest.mark.asyncio
async def test_anthropic_context_1m_does_not_send_retired_beta_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """context_1m=True no longer sends the retired context-1m beta header."""
    captured_payload: dict[str, Any] = {}
    captured_headers: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_payload.update(json.loads(request.content.decode("utf-8")))
        captured_headers.update(request.headers)
        return httpx.Response(200, json=_anthropic_text_response())

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.context_1m = True
    await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert "anthropic-beta" not in captured_headers
    # 1M context alone should not inject output_config
    assert "output_config" not in captured_payload


@pytest.mark.asyncio
async def test_anthropic_explicit_beta_headers_are_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relays can opt into Anthropic beta headers explicitly."""
    captured_headers: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(request.headers)
        return httpx.Response(200, json=_anthropic_text_response())

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.anthropic_beta_headers = [
        "context-1m-2025-08-07",
        "prompt-caching-2024-07-31",
    ]
    await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert (
        captured_headers["anthropic-beta"]
        == "context-1m-2025-08-07,prompt-caching-2024-07-31"
    )


@pytest.mark.asyncio
async def test_anthropic_explicit_beta_header_string_is_split(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """String config is accepted for one or more comma-separated betas."""
    captured_headers: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(request.headers)
        return httpx.Response(200, json=_anthropic_text_response())

    provider = _mock_anthropic_provider(monkeypatch, handler)
    provider.anthropic_beta_headers = "context-1m-2025-08-07, prompt-caching-2024-07-31"
    await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert (
        captured_headers["anthropic-beta"]
        == "context-1m-2025-08-07,prompt-caching-2024-07-31"
    )


@pytest.mark.asyncio
async def test_anthropic_default_sends_no_beta_and_no_output_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default provider sends no beta header and no output_config (Minimax-safe)."""
    captured_payload: dict[str, Any] = {}
    captured_headers: dict[str, str] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_payload.update(json.loads(request.content.decode("utf-8")))
        captured_headers.update(request.headers)
        return httpx.Response(200, json=_anthropic_text_response())

    provider = _mock_anthropic_provider(monkeypatch, handler)
    await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert "anthropic-beta" not in captured_headers
    assert "output_config" not in captured_payload
    assert captured_headers["x-api-key"] == "test-key"
    assert captured_headers["anthropic-version"] == "2023-06-01"


# ── format_tools ──


class TestAnthropicFormatTools:
    def test_uses_input_schema(self) -> None:
        from nahida_bot.agent.providers.base import ToolDefinition

        provider = AnthropicProvider(
            base_url="https://api.anthropic.com",
            api_key="x",
            model="test",
        )
        tools = provider.format_tools(
            [
                ToolDefinition(
                    name="test_tool",
                    description="A test tool",
                    parameters={
                        "type": "object",
                        "properties": {"q": {"type": "string"}},
                    },
                )
            ]
        )

        assert len(tools) == 1
        tool = tools[0]
        assert isinstance(tool, dict)
        assert tool["name"] == "test_tool"
        assert "input_schema" in tool
        assert "parameters" not in tool


# ── Usage parsing ──


@pytest.mark.asyncio
async def test_anthropic_parses_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should extract usage statistics."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_input_tokens": 20,
            },
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="hi")]
    )

    assert result.usage is not None
    assert result.usage.input_tokens == 100
    assert result.usage.output_tokens == 50
    assert result.usage.cached_tokens == 20


# ── Error mapping ──


@pytest.mark.asyncio
async def test_anthropic_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nahida_bot.agent.providers.errors import ProviderAuthError

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    provider = _mock_anthropic_provider(monkeypatch, handler)
    with pytest.raises(ProviderAuthError):
        await provider.chat(
            messages=[ContextMessage(role="user", source="u", content="hi")]
        )


@pytest.mark.asyncio
async def test_anthropic_rate_limit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nahida_bot.agent.providers.errors import ProviderRateLimitError

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limit"})

    provider = _mock_anthropic_provider(monkeypatch, handler)
    with pytest.raises(ProviderRateLimitError):
        await provider.chat(
            messages=[ContextMessage(role="user", source="u", content="hi")]
        )


# ── Refusal handling ──


@pytest.mark.asyncio
async def test_anthropic_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider should set refusal when stop_reason is 'refusal'."""

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "I cannot help with that."}],
            "stop_reason": "refusal",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        return httpx.Response(200, json=payload)

    provider = _mock_anthropic_provider(monkeypatch, handler)
    result = await provider.chat(
        messages=[ContextMessage(role="user", source="u", content="bad request")]
    )

    assert result.refusal is not None
    assert result.finish_reason == "content_filter"


# ── Provider registration ──


class TestAnthropicProviderRegistration:
    def test_registered_in_registry(self) -> None:
        from nahida_bot.agent.providers.registry import get_provider_class

        cls = get_provider_class("anthropic")
        assert cls is AnthropicProvider

    def test_api_family(self) -> None:
        provider = AnthropicProvider(
            base_url="https://api.anthropic.com",
            api_key="x",
            model="test",
        )
        assert provider.api_family == "anthropic-messages"
