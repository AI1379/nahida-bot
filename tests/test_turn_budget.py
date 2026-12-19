"""Regression tests for projected tool results, usage anchors and refill loops."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nahida_bot.agent.compaction import SUMMARY_SOURCE, memory_safe_history
from nahida_bot.agent.context import ContextBudget, ContextMessage
from nahida_bot.agent.loop import AgentLoop
from nahida_bot.agent.providers import (
    ProviderResponse,
    TokenUsage,
    ToolCall,
    ToolDefinition,
)
from nahida_bot.agent.tokenization import CharacterEstimateTokenizer, O200kTokenizer
from nahida_bot.agent.tool_output import (
    READ_OUTPUT,
    ToolOutputWindow,
    current_output_window,
)
from nahida_bot.agent.turn_budget import CompactionGuard, InputMeasurement
from nahida_bot.core.config import AgentConfig
from nahida_bot.plugins.builtin.tools.workspace import WorkspaceTools
from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
from nahida_bot.plugins.tool_executor import RegistryToolExecutor
from nahida_bot.plugins.tooling import ToolFailure
from tests.test_model_compaction import LargeTools, Provider, builder


def result(name, output, *, error=None, call_id="a"):
    payload = {
        "status": "error" if error else "ok",
        "error": error,
        "output": output,
        "logs": [],
    }
    return ContextMessage(
        "tool",
        json.dumps(payload, ensure_ascii=False),
        f"tool_result:{name}",
        metadata={"tool_call_id": call_id, "tool_name": name},
    )


@pytest.mark.parametrize(
    "name,limit",
    [
        ("workspace_read", 8000),
        ("exec", 6000),
        ("read_chat_history", 4000),
        ("memory_read", 3000),
        ("search_chat_history", 3000),
        ("server__lookup", 6000),
    ],
)
def test_typed_output_caps_preserve_receipts_and_page_references(name, limit):
    tokenizer = CharacterEstimateTokenizer(1)
    store = ToolOutputWindow(tokenizer, AgentConfig(), pageable=True)
    body = "start" + '引号"和换行\n' * 17001 + "end"
    message = result(name, body)
    preview = store.project(message)
    assert preview.metadata == message.metadata and preview.source == message.source
    assert tokenizer.count_tokens(preview.content) <= limit
    parsed = json.loads(preview.content)
    assert parsed["output"].startswith("start") and parsed["output"].endswith("end")
    assert parsed["preview"]["total_chars"] == len(body)
    ref = parsed["preview"]["ref"]
    assert store.read(ref, 6000, 200).split("\n", 1)[1] == body[6000:6200]
    duplicate = store.project(result(name, body, call_id="b"))
    assert duplicate.metadata["tool_call_id"] == "b"
    again = json.loads(duplicate.content)["preview"]
    assert again["duplicate"] and again["ref"] == ref and len(duplicate.content) < 300
    assert (
        json.loads(store.project(result(name, body + "!")).content)["preview"]["ref"]
        != ref
    )
    assert json.loads(message.content)["output"] == body


def test_output_pages_roundtrip_escaped_text_and_cannot_cross_runs():
    cfg = AgentConfig(
        tool_output_token_limit=300, tool_output_token_overrides={READ_OUTPUT: 256}
    )
    tokenizer = O200kTokenizer()
    store = ToolOutputWindow(tokenizer, cfg, pageable=True)
    body = '测"\\试\n🤣' * 430
    receipt = store.project(result("abc", body))
    assert tokenizer.count_tokens(receipt.content) <= 300
    ref = json.loads(receipt.content)["preview"]["ref"]
    read = ""
    while True:
        page = store.read(ref, len(read), 100000)
        header, chunk = page.split("\n", 1)
        assert (
            chunk and tokenizer.count_tokens(result(READ_OUTPUT, page).content) <= 256
        )
        read += chunk
        if header.endswith("=end"):
            break
        assert header.endswith("=" + str(len(read)))
    assert read == body
    with pytest.raises(ValueError):
        ToolOutputWindow(tokenizer, cfg, pageable=True).read(ref)
    for offset, limit in [(-1, 1), (len(body) + 1, 1), (1, 0), (False, 10)]:
        with pytest.raises(ValueError):
            store.read(ref, offset, limit)
    store.clear()
    with pytest.raises(ValueError):
        store.read(ref)


def test_escaped_error_code_at_minimum_budget_remains_a_failure():
    store = ToolOutputWindow(
        CharacterEstimateTokenizer(1),
        AgentConfig(tool_output_token_limit=256),
        pageable=True,
    )
    for code in ["some_ordinary_failure", "\x00" * 200]:
        failure = result(
            "exec",
            None,
            error={"code": code, "message": "failure" * 800, "retryable": False},
        )
        for _ in range(2):
            message = store.project(failure)
            assert len(message.content) <= 256
            assert json.loads(message.content)["status"] == "error"


def test_large_errors_structured_output_and_filtered_page_tool():
    store = ToolOutputWindow(
        CharacterEstimateTokenizer(1),
        AgentConfig(
            tool_output_token_limit=500, tool_output_token_overrides={"exec": 320}
        ),
        pageable=False,
    )
    small = result("exec", "hello")
    assert store.project(small) is small
    structured = store.project(result("custom", {"nested": ["text" * 1000]}))
    assert len(structured.content) <= 500
    assert "ref" not in json.loads(structured.content)["preview"]
    failed = store.project(
        result(
            "exec",
            None,
            error={"code": "timeout", "message": "err" * 3000, "retryable": False},
        )
    )
    receipt = json.loads(failed.content)
    assert len(failed.content) <= 320
    assert receipt["status"] == "error" and receipt["output"] is None
    assert receipt["error"]["code"] == "timeout" and not receipt["error"]["retryable"]


async def test_real_registry_paging_is_run_local_and_does_not_rerun_command():
    body = "abc\n" * 6500 + "important middle" + "abc\n" * 6500
    api = SimpleNamespace(workspace_read=AsyncMock(return_value=body))
    workspace = WorkspaceTools(api)
    registry = ToolRegistry()
    for d in workspace.definitions():
        registry.register(
            ToolEntry(
                d.name, d.description, d.parameters, d.handler, "builtin-commands"
            )
        )
    executor = RegistryToolExecutor(registry)

    class Script(Provider):
        async def _chat_impl(self, *, messages, **kw):
            self.normal.append(messages)
            if len(self.normal) == 1:
                return ProviderResponse(
                    "", [ToolCall("a", "workspace_read", {"path": "notes.md"})]
                )
            if len(self.normal) == 2:
                payload = json.loads(messages[-1].content)
                assert "important middle" not in payload["output"]
                return ProviderResponse(
                    "",
                    [
                        ToolCall(
                            "b",
                            READ_OUTPUT,
                            {
                                "ref": payload["preview"]["ref"],
                                "offset": 26000,
                                "limit": 16,
                            },
                        )
                    ],
                )
            assert "important middle" in json.loads(messages[-1].content)["output"]
            return ProviderResponse("done")

    provider = Script()
    loop = AgentLoop(
        provider=provider, context_builder=builder(), tool_executor=executor
    )
    done = await loop.run(
        user_message="read", system_prompt="", tools=executor.definitions()
    )
    assert done.final_response == "done" and not provider.compactions
    api.workspace_read.assert_awaited_once_with("notes.md")
    assert body in json.loads(done.tool_messages[0].content)["output"]
    assert (
        "important middle"
        not in memory_safe_history([done.tool_messages[1]])[0].content
    )
    assert current_output_window.get() is None
    assert isinstance(await workspace.read_output("missing"), ToolFailure)
    assert (
        await workspace.read("notes.md", start_line=6501, line_count=1)
        == "important middleabc\n"
    )
    assert isinstance(await workspace.read("notes.md", start_line=0), ToolFailure)


def test_usage_accounts_for_provider_cache_once_and_invalidates_on_prefix_change():
    m = ContextMessage("user", "a", "user_input")
    usage = TokenUsage(
        input_tokens=500,
        output_tokens=60,
        cached_tokens=200,
        cache_creation_tokens=100,
        reasoning_tokens=15,
    )
    for family, actual in [
        ("openai-completions", 500),
        ("openai-responses", 500),
        ("anthropic-messages", 800),
    ]:
        anchor = InputMeasurement.capture([m], 600, usage, family)
        assert anchor.correction([m, result("exec", "new")]) == actual - 600
        assert anchor.correction([replace(m, content="b")]) == 0
        assert anchor.correction([]) == 0
    for missing in (None, TokenUsage(), TokenUsage(input_tokens=-2)):
        assert InputMeasurement.capture([m], 500, missing, "openai-completions") is None


TOOL = ToolDefinition("exec", "test", {"type": "object"})


def call(i, usage=None):
    return ProviderResponse("", [ToolCall(str(i), "exec")], usage=usage)


@pytest.mark.parametrize(
    "actual,expect_compaction", [(500, False), (None, True), (3000, True)]
)
async def test_calibration_controls_both_compaction_and_local_clipping(
    actual, expect_compaction
):
    # The first prompt is about 2300 tokens. A 1750-token result is appended.
    usage = TokenUsage(input_tokens=actual, output_tokens=1500) if actual else None
    provider = Provider(responses=[call(1, usage), ProviderResponse("ok")])
    loop = AgentLoop(
        provider=provider,
        context_builder=builder(max_tokens=4000, reserved_tokens=0),
        tool_executor=LargeTools(),
    )
    history = ContextMessage("user", "old " * 2200, "history")
    done = await loop.run(
        user_message="current",
        system_prompt="sys",
        tools=[TOOL],
        history_messages=[history],
    )
    assert bool(provider.compactions) == expect_compaction
    assert (history in provider.normal[-1]) != expect_compaction
    assert done.final_response == "ok"
    assert loop.context_builder.budget.usage_delta == 0


async def test_provider_underestimate_compacts_early_then_drops_stale_correction():
    provider = Provider(
        responses=[call(1, TokenUsage(input_tokens=3300)), ProviderResponse("ok")]
    )
    loop = AgentLoop(
        provider=provider,
        context_builder=builder(max_tokens=4000, reserved_tokens=0),
        tool_executor=LargeTools(),
    )
    await loop.run(
        user_message="current",
        system_prompt="",
        tools=[TOOL],
        history_messages=[ContextMessage("user", "old " * 550, "history")],
    )
    assert len(provider.compactions) == 1
    assert SUMMARY_SOURCE in [m.source for m in provider.normal[-1]]
    assert len(provider.normal[-1][-1].content) > 7000


@pytest.mark.parametrize("cooldown,maximum,expected", [(2, 3, 1), (0, 2, 2)])
async def test_compaction_stops_on_rapid_refill_or_limit_and_preserves_raw_history(
    cooldown, maximum, expected
):
    provider = Provider(
        responses=[call(i) for i in range(7)] + [ProviderResponse("ok")]
    )
    loop = AgentLoop(
        provider=provider,
        context_builder=builder(
            max_tokens=4000,
            reserved_tokens=0,
            compaction_cooldown_steps=cooldown,
            compaction_max_per_run=maximum,
        ),
        tool_executor=LargeTools(),
    )
    done = await asyncio.wait_for(
        loop.run(user_message="keep me", system_prompt="sys", tools=[TOOL]), 5
    )
    assert len(provider.compactions) == expected and done.final_response == "ok"
    assert len(done.tool_messages) == 7 and all(
        len(m.content) > 7000 for m in done.tool_messages
    )
    for messages in provider.normal:
        assert any(m.content == "keep me" for m in messages)
        assert loop.context_builder._estimate_tokens(messages) <= 4000
        ids = {
            c["id"] for m in messages for c in (m.metadata or {}).get("tool_calls", [])
        }
        assert ids == {m.metadata["tool_call_id"] for m in messages if m.role == "tool"}


@pytest.mark.parametrize(
    "after,accepted,reason",
    [
        (1000, False, "no_token_reduction"),
        (995, True, "still_over_budget"),
        (920, True, "low_savings"),
        (700, True, ""),
    ],
)
def test_guard_measures_total_reduction(after, accepted, reason):
    guard = CompactionGuard()
    budget = ContextBudget(max_tokens=975, reserved_tokens=0)
    assert guard.begin(1, budget)
    assert guard.evaluate(1000, after, budget) is accepted
    assert guard.stopped == reason
    assert guard.begin(6, budget) is (not reason)


async def test_parallel_overflow_preserves_request_and_recent_receipts():
    calls = [ToolCall(str(i), "exec") for i in range(4)]
    provider = Provider(
        responses=[
            call("old"),
            ProviderResponse("", calls),
            ProviderResponse("ok"),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        context_builder=builder(
            max_tokens=4000,
            reserved_tokens=0,
        ),
        tool_executor=LargeTools(),
    )
    await loop.run(user_message="still needed", system_prompt="sys", tools=[TOOL])
    assert not provider.compactions  # summarizing older items cannot fit the batch
    last = provider.normal[-1]
    assert any(m.content == "still needed" for m in last)
    tools = [m for m in last if m.role == "tool"]
    assert [m.metadata["tool_call_id"] for m in tools] == [c.call_id for c in calls]
    assert all(json.loads(m.content)["status"] == "ok" for m in tools)
    assert loop.context_builder._estimate_tokens(last) <= 4000
