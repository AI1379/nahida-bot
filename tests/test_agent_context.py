"""Tests for agent context building and budget control."""

from __future__ import annotations

from pathlib import Path

import pytest
import tiktoken

from nahida_bot.agent.context import (
    ContextBudget,
    ContextBuilder,
    ContextMessage,
    ContextPart,
    build_context_budget,
    tool_transcript_groups,
    truncate_messages_to_window,
)
from nahida_bot.agent import tokenization
from nahida_bot.agent.prompt_tokens import IMAGE_TOKENS, MESSAGE_FRAMING_TOKENS
from nahida_bot.agent.providers import (
    ChatProvider,
    ModelCapabilities,
    ProviderResponse,
    ToolDefinition,
)
from nahida_bot.agent.providers.openai_responses import OpenAIResponsesProvider
from nahida_bot.agent.tokenization import CharacterEstimateTokenizer
from nahida_bot.core.config import ContextConfig


class _AlwaysOneTokenizer:
    def count_tokens(self, text: str) -> int:
        return 1


class _FailingTokenizer:
    def count_tokens(self, text: str) -> int:
        raise RuntimeError("boom")


class _ProviderWithTokenizer(ChatProvider):
    name = "mock-provider"

    @property
    def tokenizer(self):
        return _AlwaysOneTokenizer()

    async def _chat_impl(
        self, *, messages, tools=None, timeout_seconds=None, model=None
    ):  # noqa: ANN001
        return ProviderResponse(content="ok")


class _ProviderWithoutTokenizer(ChatProvider):
    name = "mock-provider-no-tokenizer"

    @property
    def tokenizer(self):
        return None

    async def _chat_impl(
        self, *, messages, tools=None, timeout_seconds=None, model=None
    ):  # noqa: ANN001
        return ProviderResponse(content="ok")


class TestContextBudgetResolution:
    def test_default_budget_uses_modern_fallback_window(self) -> None:
        budget = build_context_budget(ContextConfig())

        assert budget.max_tokens == 272000
        assert budget.reserved_tokens == 10000
        assert budget.auto_compact_token_limit == 244800
        assert budget.usable_tokens == 262000
        assert budget.soft_token_limit == 244800
        assert budget.summary_max_chars == 2000

    def test_model_context_window_overrides_fallback(self) -> None:
        budget = build_context_budget(
            ContextConfig(max_tokens=16000, reserved_tokens=2000),
            capabilities=ModelCapabilities(context_window=128000),
        )

        assert budget.max_tokens == 128000
        assert budget.reserved_tokens == 6400
        assert budget.auto_compact_token_limit == 115200
        assert budget.usable_tokens == 121600
        assert budget.soft_token_limit == 115200

    def test_model_auto_compact_override_is_clamped_to_hard_budget(self) -> None:
        budget = build_context_budget(
            ContextConfig(),
            capabilities=ModelCapabilities(
                context_window=100000,
                auto_compact_token_limit=98000,
            ),
        )

        assert budget.usable_tokens == 95000
        assert budget.soft_token_limit == 95000


class TestContextBuilder:
    """Context assembly and truncation tests."""

    def test_build_context_uses_required_order(self, temp_dir: Path) -> None:
        """Build context should follow baseline, instruction, history, tool order."""
        # Arrange
        workspace_dir = temp_dir / "ws"
        workspace_dir.mkdir(parents=True)
        (workspace_dir / "AGENTS.md").write_text("agents", encoding="utf-8")
        (workspace_dir / "SOUL.md").write_text("soul", encoding="utf-8")
        (workspace_dir / "USER.md").write_text("user", encoding="utf-8")

        builder = ContextBuilder(
            budget=ContextBudget(max_tokens=4000, reserved_tokens=0)
        )
        history = [
            ContextMessage(role="user", source="history", content="hello"),
            ContextMessage(role="assistant", source="history", content="world"),
        ]
        tools = [ContextMessage(role="tool", source="tool_call", content="done")]

        # Act
        result = builder.build_context(
            system_prompt="baseline",
            workspace_root=workspace_dir,
            history_messages=history,
            tool_messages=tools,
        )

        # Assert
        assert [item.source for item in result] == [
            "system_baseline",
            "workspace_instruction:AGENTS.md",
            "workspace_instruction:SOUL.md",
            "history",
            "history",
            "tool_call",
        ]
        assert result[0].content == "baseline"
        assert result[1].content == "agents"
        assert result[2].content == "soul"
        assert result[3].content == "hello"

    def test_budget_sliding_window_keeps_latest_messages(self, temp_dir: Path) -> None:
        """Sliding window should keep newest dynamic messages first."""
        # Arrange
        builder = ContextBuilder(
            budget=ContextBudget(max_tokens=20, reserved_tokens=0),
            tokenizer=_AlwaysOneTokenizer(),
        )
        history = [
            ContextMessage(role="user", source="history", content="old-1 " * 8),
            ContextMessage(role="assistant", source="history", content="old-2 " * 8),
            ContextMessage(role="user", source="history", content="new-1 " * 8),
            ContextMessage(role="assistant", source="history", content="new-2 " * 8),
        ]

        # Act
        result = builder.build_context(
            system_prompt="baseline", history_messages=history
        )

        # Assert
        retained_history_contents = [
            item.content for item in result if item.source == "history"
        ]
        contents = [item.content for item in result]
        assert any("new-2" in item for item in contents)
        assert not any("old-1" in item for item in retained_history_contents)

    def test_auto_compact_soft_limit_triggers_before_hard_limit(self) -> None:
        """Auto-compaction should reserve headroom before the hard context limit."""
        builder = ContextBuilder(
            budget=ContextBudget(
                max_tokens=50,
                reserved_tokens=0,
                auto_compact_token_limit=25,
            ),
            tokenizer=_AlwaysOneTokenizer(),
        )
        history = [
            ContextMessage(role="user", source="history", content=f"msg-{idx}")
            for idx in range(6)
        ]

        result = builder.build_context(
            system_prompt="baseline",
            history_messages=history,
        )

        retained_history_contents = [
            item.content for item in result if item.source == "history"
        ]
        assert any(item.source == "history_summary" for item in result)
        assert "msg-5" in retained_history_contents
        assert "msg-0" not in retained_history_contents

    def test_budget_keeps_tool_call_transcript_atomic(self) -> None:
        """Sliding window should not split assistant tool_calls from tool results."""
        builder = ContextBuilder(
            budget=ContextBudget(max_tokens=16, reserved_tokens=0),
            tokenizer=_AlwaysOneTokenizer(),
        )
        history = [
            ContextMessage(role="user", source="history", content="older"),
            ContextMessage(
                role="assistant",
                source="provider_response",
                content="",
                metadata={
                    "tool_calls": [{"id": "call_1", "name": "search", "arguments": {}}]
                },
            ),
            ContextMessage(
                role="tool",
                source="tool_result:search",
                content='{"status":"ok"}',
                metadata={"tool_call_id": "call_1", "tool_name": "search"},
            ),
        ]

        result = builder.build_context(
            system_prompt="baseline", history_messages=history
        )

        assert [item.role for item in result] == ["system", "assistant", "tool"]

    def test_budget_drops_tool_call_transcript_atomic_when_group_does_not_fit(
        self,
    ) -> None:
        """A tool result should not be kept after its assistant tool_call is dropped."""
        builder = ContextBuilder(
            budget=ContextBudget(max_tokens=10, reserved_tokens=0),
            tokenizer=_AlwaysOneTokenizer(),
        )
        history = [
            ContextMessage(role="user", source="history", content="older"),
            ContextMessage(
                role="assistant",
                source="provider_response",
                content="",
                metadata={
                    "tool_calls": [{"id": "call_1", "name": "search", "arguments": {}}]
                },
            ),
            ContextMessage(
                role="tool",
                source="tool_result:search",
                content='{"status":"ok"}',
                metadata={"tool_call_id": "call_1", "tool_name": "search"},
            ),
        ]

        result = builder.build_context(
            system_prompt="baseline", history_messages=history
        )

        assert [item.role for item in result] == ["system", "system"]
        assert result[1].source == "history_summary"
        assert "tool" not in [item.role for item in result]

    def test_budget_preserves_protected_active_turn_and_truncates_tool_result(
        self,
    ) -> None:
        """Protected active-turn messages should survive tight context budgets."""
        builder = ContextBuilder(
            budget=ContextBudget(
                max_tokens=40,
                reserved_tokens=0,
                summary_max_chars=80,
            ),
            fallback_tokenizer=CharacterEstimateTokenizer(chars_per_token=10),
        )
        history = [ContextMessage(role="user", source="history", content="old " * 50)]
        protected = [
            ContextMessage(role="user", source="user_input", content="task details"),
            ContextMessage(
                role="assistant",
                source="provider_response",
                content="calling",
                metadata={
                    "tool_calls": [{"id": "call_1", "name": "search", "arguments": {}}]
                },
            ),
            ContextMessage(
                role="tool",
                source="tool_result:search",
                content="x" * 400,
                metadata={"tool_call_id": "call_1", "tool_name": "search"},
            ),
        ]

        result = builder.build_context(
            system_prompt="baseline",
            history_messages=history,
            protected_messages=protected,
        )

        assert [item.source for item in result] == [
            "system_baseline",
            "user_input",
            "provider_response",
            "tool_result:search",
        ]
        tool_message = result[-1]
        assert tool_message.role == "tool"
        assert tool_message.metadata == {
            "tool_call_id": "call_1",
            "tool_name": "search",
        }
        assert 0 <= len(tool_message.content) < 400

    def test_budget_estimate_counts_reasoning_replay_fields(self) -> None:
        """Reasoning replay must count toward context pressure for provider budgets."""
        builder = ContextBuilder(
            fallback_tokenizer=CharacterEstimateTokenizer(chars_per_token=1)
        )
        plain = ContextMessage(
            role="assistant",
            source="provider_response",
            content="answer",
        )
        with_reasoning = ContextMessage(
            role="assistant",
            source="provider_response",
            content="answer",
            reasoning="deepseek thinking replay",
            reasoning_signature="sig",
            has_redacted_thinking=True,
        )

        assert builder._estimate_tokens([with_reasoning]) > builder._estimate_tokens(
            [plain]
        )

    def test_budget_adds_summary_when_messages_are_dropped(self) -> None:
        """Dropped context should be represented by a summary message when possible."""
        # Arrange
        builder = ContextBuilder(
            budget=ContextBudget(
                max_tokens=25, reserved_tokens=0, summary_max_chars=120
            ),
            tokenizer=_AlwaysOneTokenizer(),
        )
        history = [
            ContextMessage(role="user", source="history", content="first " * 10),
            ContextMessage(role="assistant", source="history", content="second " * 10),
            ContextMessage(role="user", source="history", content="third " * 10),
            ContextMessage(role="assistant", source="history", content="forth " * 10),
            ContextMessage(role="user", source="history", content="fifth " * 10),
        ]

        # Act
        result = builder.build_context(
            system_prompt="baseline", history_messages=history
        )

        # Assert
        assert any(item.source == "history_summary" for item in result)

    def test_load_workspace_instructions_skips_missing_and_empty_files(
        self, temp_dir: Path
    ) -> None:
        """Instruction loader should skip absent and empty instruction files."""
        # Arrange
        workspace_dir = temp_dir / "ws"
        workspace_dir.mkdir(parents=True)
        (workspace_dir / "AGENTS.md").write_text("", encoding="utf-8")
        (workspace_dir / "USER.md").write_text("user", encoding="utf-8")
        builder = ContextBuilder()

        # Act
        instructions = builder.load_workspace_instructions(workspace_dir)

        # Assert
        assert instructions == []

    def test_build_context_injects_skills_after_instructions(
        self, temp_dir: Path
    ) -> None:
        """Context order should include skill catalog after workspace instructions."""
        # Arrange
        workspace_dir = temp_dir / "ws"
        skill_dir = workspace_dir / "skills" / "files"
        skill_dir.mkdir(parents=True)
        (workspace_dir / "AGENTS.md").write_text("agents", encoding="utf-8")
        (skill_dir / "SKILL.md").write_text(
            "---\nname: files\ndescription: Work with files.\n---\nskill body",
            encoding="utf-8",
        )
        builder = ContextBuilder()

        # Act
        result = builder.build_context(
            system_prompt="baseline",
            workspace_root=workspace_dir,
        )

        # Assert — skills are now injected as a compact catalog, not full content
        assert [item.source for item in result] == [
            "system_baseline",
            "workspace_instruction:AGENTS.md",
            "skill_catalog",
        ]
        assert result[0].content == "baseline"
        assert result[1].content == "agents"
        # Catalog listing contains skill name and description
        assert "files" in result[2].content
        assert "Work with files" in result[2].content

    def test_build_context_excludes_shared_markdown_memory(
        self, temp_dir: Path
    ) -> None:
        """Shared workspace memory must not bypass conversation-scoped recall."""
        workspace_dir = temp_dir / "ws"
        daily_dir = workspace_dir / "memory"
        daily_dir.mkdir(parents=True)
        (workspace_dir / "MEMORY.md").write_text(
            "# Memory\n\n- User prefers Chinese architecture discussion.",
            encoding="utf-8",
        )
        builder = ContextBuilder()

        result = builder.build_context(
            system_prompt="baseline",
            workspace_root=workspace_dir,
        )

        memory_messages = [
            item for item in result if item.source == "workspace_memory:markdown"
        ]
        assert memory_messages == []
        assert all("User prefers Chinese" not in item.content for item in result)

    def test_build_context_skips_empty_markdown_memory(self, temp_dir: Path) -> None:
        """Default empty memory skeletons should not consume context."""
        workspace_dir = temp_dir / "ws"
        workspace_dir.mkdir(parents=True)
        (workspace_dir / "MEMORY.md").write_text(
            "# Memory\n\n<!-- editable -->\n\n## Preferences\n",
            encoding="utf-8",
        )
        builder = ContextBuilder()

        result = builder.build_context(
            system_prompt="baseline",
            workspace_root=workspace_dir,
        )

        assert "workspace_memory:markdown" not in [item.source for item in result]

    def test_provider_tokenizer_is_used_when_available(self) -> None:
        """Context builder should use provider tokenizer when provider exposes one."""
        # Arrange
        provider = _ProviderWithTokenizer()
        builder = ContextBuilder(
            budget=ContextBudget(max_tokens=20, reserved_tokens=0),
            provider=provider,
        )
        history = [
            ContextMessage(role="user", source="history", content="first " * 10),
            ContextMessage(role="assistant", source="history", content="second " * 10),
            ContextMessage(role="user", source="history", content="third " * 10),
        ]

        # Act
        result = builder.build_context(system_prompt="base", history_messages=history)

        # Assert
        # One token for each text, plus message framing.
        assert len(result) == 4

    def test_fallback_tokenizer_is_used_when_provider_has_no_tokenizer(self) -> None:
        """Builder should use configured fallback tokenizer if provider tokenizer is missing."""
        # Arrange
        provider = _ProviderWithoutTokenizer()
        builder = ContextBuilder(
            budget=ContextBudget(max_tokens=20, reserved_tokens=0),
            provider=provider,
            fallback_tokenizer=CharacterEstimateTokenizer(chars_per_token=100),
        )
        history = [
            ContextMessage(role="user", source="history", content="hello"),
            ContextMessage(role="assistant", source="history", content="world"),
            ContextMessage(role="tool", source="tool", content="done"),
        ]

        # Act
        result = builder.build_context(system_prompt="base", history_messages=history)

        # Assert
        assert len(result) == 4

    def test_runtime_tokenizer_failure_falls_back(self) -> None:
        """Tokenizer runtime failure should fallback to character estimator path."""
        # Arrange
        builder = ContextBuilder(
            budget=ContextBudget(max_tokens=30, reserved_tokens=0),
            tokenizer=_FailingTokenizer(),
            fallback_tokenizer=CharacterEstimateTokenizer(chars_per_token=10),
        )

        # Act
        result = builder.build_context(
            system_prompt="baseline",
            history_messages=[
                ContextMessage(role="user", source="history", content="x" * 40)
            ],
        )

        # Assert
        assert len(result) >= 1


class TestContextPart:
    def test_text_part(self) -> None:
        part = ContextPart(type="text", text="hello")
        assert part.type == "text"
        assert part.text == "hello"
        assert part.url == ""
        assert part.data == ""

    def test_image_url_part(self) -> None:
        part = ContextPart(type="image_url", url="http://example.com/img.jpg")
        assert part.type == "image_url"
        assert part.url == "http://example.com/img.jpg"

    def test_image_base64_part(self) -> None:
        part = ContextPart(
            type="image_base64",
            data="iVBORw0KGgo=",
            mime_type="image/png",
            media_id="img_123",
        )
        assert part.type == "image_base64"
        assert part.data == "iVBORw0KGgo="
        assert part.mime_type == "image/png"

    def test_frozen(self) -> None:
        import dataclasses

        part = ContextPart(type="text", text="hello")
        with pytest.raises(dataclasses.FrozenInstanceError):
            part.text = "changed"  # type: ignore[misc]


class TestContextMessageParts:
    def test_default_empty_parts(self) -> None:
        msg = ContextMessage(role="user", source="test", content="hello")
        assert msg.parts == []

    def test_with_parts(self) -> None:
        parts = [
            ContextPart(type="text", text="describe this"),
            ContextPart(
                type="image_url",
                url="http://example.com/img.jpg",
                media_id="img_123",
            ),
        ]
        msg = ContextMessage(
            role="user",
            source="user_input",
            content="[Image attached]",
            parts=parts,
        )
        assert len(msg.parts) == 2
        assert msg.parts[0].type == "text"
        assert msg.parts[1].type == "image_url"

    def test_backward_compat_no_parts(self) -> None:
        msg = ContextMessage(role="user", source="test", content="hello")
        assert msg.content == "hello"
        assert msg.parts == []
        assert msg.reasoning is None

    def test_token_budget_counts_parts(self) -> None:
        builder = ContextBuilder(
            tokenizer=CharacterEstimateTokenizer(chars_per_token=1)
        )
        without_parts = ContextMessage(role="user", source="test", content="hello")
        with_parts = ContextMessage(
            role="user",
            source="test",
            content="hello",
            parts=[
                ContextPart(type="image_base64", data="x" * 100, mime_type="image/png")
            ],
        )

        assert builder._estimate_tokens([with_parts]) > builder._estimate_tokens(
            [without_parts]
        )

    def test_multimodal_estimate_counts_visible_text_once_and_reserves_vision(
        self,
    ) -> None:
        builder = ContextBuilder()
        text = "请看刚才那张图片。"
        plain = ContextMessage(role="user", source="test", content=text)
        for data in ("A" * 600_000, "A/+" * 200_000):
            multimodal = ContextMessage(
                role="user",
                source="test",
                content=text,
                parts=[
                    ContextPart(type="text", text=text),
                    ContextPart(type="image_base64", data=data, mime_type="image/png"),
                ],
            )
            assert (
                builder._estimate_tokens([multimodal])
                == builder._estimate_tokens([plain]) + IMAGE_TOKENS
            )

    def test_oversized_multimodal_turn_preserves_visible_text(self) -> None:
        builder = ContextBuilder(budget=ContextBudget(max_tokens=80, reserved_tokens=0))
        question = "请回答这一条来访消息。"
        protected = ContextMessage(
            role="user",
            source="user_input",
            content="fallback",
            parts=[
                ContextPart(type="text", text=question),
                ContextPart(type="image_url", url="https://example.test/large.jpeg"),
            ],
        )
        result = builder.build_context(
            system_prompt="system", protected_messages=[protected]
        )
        assert question in result[-1].content
        assert result[-1].role == "user"
        assert not result[-1].parts
        assert builder._estimate_tokens(result) <= builder.budget.usable_tokens


def test_default_budget_counts_chinese_with_o200k() -> None:
    builder = ContextBuilder()
    text = ("群聊时间线和历史工具文本。 " * 100) + "终于找到了！"
    message = ContextMessage(
        role="user", source="test", content=text, metadata={"internal": "hidden" * 1000}
    )
    assert builder._estimate_tokens([message]) == (
        len(tiktoken.get_encoding("o200k_base").encode_ordinary(text))
        + MESSAGE_FRAMING_TOKENS
    )


def test_offline_estimate_and_prefix_agree_for_mixed_group_text(monkeypatch):
    monkeypatch.setattr(tokenization, "_o200k_encoding", lambda: None)
    tokenizer = tokenization.O200kTokenizer()
    text = "群里说晚安了🌱 abcdef, JSON_123中文" * 10
    assert tokenizer.count_tokens("纳西妲" * 1000) == 3000
    assert tokenizer.count_tokens("a" * 3000) == 1000
    for limit in range(tokenizer.count_tokens(text) + 1):
        prefix = tokenizer.prefix_within_tokens(text, limit)
        assert text.startswith(prefix)
        assert tokenizer.count_tokens(prefix) <= limit
        if prefix != text:
            assert tokenizer.count_tokens(text[: len(prefix) + 1]) > limit


def test_o200k_bounds_long_encoding_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks: list[str] = []

    class TestEncoding:
        def encode_ordinary(self, text: str) -> list[int]:
            chunks.append(text)
            return [1] * len(text)

    monkeypatch.setattr(tokenization, "_o200k_encoding", lambda: TestEncoding())
    text = "start " + "中文" * 1000 + " " * 2000 + "end"
    assert tokenization.O200kTokenizer().count_tokens(text) == len(text)
    assert "".join(chunks) == text
    assert max(map(len, chunks)) <= 256


def test_run_caches_actual_text_and_reserves_formatted_tool_definitions() -> None:
    class CountingTokenizer:
        def __init__(self) -> None:
            self.counters: dict[str, int] = {}

        def count_tokens(self, text: str) -> int:
            self.counters[text] = self.counters.get(text, 0) + 1
            return len(text)

    tokenizer = CountingTokenizer()
    base = ContextBuilder(
        budget=ContextBudget(
            max_tokens=500, reserved_tokens=50, auto_compact_token_limit=400
        ),
        tokenizer=tokenizer,
    )
    message = ContextMessage(role="user", source="user_input", content="stable text")
    tool = ToolDefinition(
        name="lookup", description="Read a group message", parameters={"type": "object"}
    )
    provider = _ProviderWithoutTokenizer()
    scoped = base.for_run(provider, [tool])
    assert scoped.budget.tool_tokens > 0
    assert scoped.budget.usable_tokens == 450 - scoped.budget.tool_tokens
    assert scoped.budget.soft_token_limit == 400 - scoped.budget.tool_tokens
    assert scoped._estimate_tokens([message]) == scoped._estimate_tokens([message])
    assert tokenizer.counters[message.content] == 1
    assert base.budget.tool_tokens == 0
    scoped_without_tools = base.for_run(provider, None)
    scoped_without_tools._estimate_tokens([message])
    assert tokenizer.counters[message.content] == 2


def test_budget_reserves_provider_builtin_tools_without_function_tools() -> None:
    provider = OpenAIResponsesProvider(
        base_url="https://example.test",
        api_key="test",
        model="test",
        built_in_tools=["web_search"],
    )
    builder = ContextBuilder().for_run(provider, None)
    assert builder.budget.tool_tokens > 0


def test_o200k_truncation_keeps_a_valid_chinese_prefix() -> None:
    builder = ContextBuilder(budget=ContextBudget(max_tokens=64, reserved_tokens=0))
    text = "聊天记录和图片描述" * 200
    message = ContextMessage(role="user", source="user_input", content=text)
    result = builder.build_context(system_prompt="system", protected_messages=[message])
    assert result[-1].role == "user"
    assert text.startswith(result[-1].content.split("\n", 1)[0])
    assert result[-1].content.split("\n", 1)[0]
    assert builder._estimate_tokens(result) <= builder.budget.usable_tokens


# ── pair-aware window truncation (regression for minimax 400 / orphan tool_result) ─


def _msg(role: str, content: str, source: str = "test") -> ContextMessage:
    return ContextMessage(role=role, source=source, content=content)  # type: ignore[arg-type]


def _asst_with_calls(
    *calls: tuple[str, str], content: str = "calling"
) -> ContextMessage:
    return ContextMessage(
        role="assistant",
        source="provider_response",
        content=content,
        metadata={
            "tool_calls": [
                {"id": cid, "name": name, "arguments": {}} for name, cid in calls
            ]
        },
    )


def _tool_result(call_id: str, content: str = "ok") -> ContextMessage:
    return ContextMessage(
        role="tool",
        source=f"tool_result:{call_id}",
        content=content,
        metadata={"tool_call_id": call_id, "tool_name": "t"},
    )


def _window_tool_call_ids(messages: list[ContextMessage]) -> set[str]:
    """Every tool_call_id declared by an assistant in the window."""
    declared: set[str] = set()
    for m in messages:
        if m.role == "assistant" and isinstance(m.metadata, dict):
            raw = m.metadata.get("tool_calls")
            if not isinstance(raw, list):
                continue
            for tc in raw:
                if isinstance(tc, dict) and isinstance(tc.get("id"), str):
                    declared.add(tc["id"])  # type: ignore[index]
    return declared


class TestTruncateMessagesToWindow:
    def test_no_tools_matches_plain_slice(self) -> None:
        messages = [
            _msg("user", f"u{i}") if i % 2 == 0 else _msg("assistant", f"a{i}")
            for i in range(10)
        ]
        result = truncate_messages_to_window(messages, 4)
        assert result == messages[-4:]

    def test_max_zero_or_empty_returns_empty(self) -> None:
        assert truncate_messages_to_window([_msg("user", "x")], 0) == []
        assert truncate_messages_to_window([], 5) == []

    def test_preserves_parallel_tool_call_atomicity(self) -> None:
        # Mirror the production bug: a long history where a single assistant
        # turn made 6 parallel calls, and a blind [-200:] cut would land between
        # the assistant and its results, orphaning _4/_5/_6.
        messages: list[ContextMessage] = [_msg("user", f"u{i}") for i in range(195)]
        # The multi-call assistant turn sits just inside the boundary.
        messages.append(_asst_with_calls(*(("t", f"call_{n}") for n in range(6))))
        for n in range(6):
            messages.append(_tool_result(f"call_{n}"))
        messages.append(_msg("assistant", "done"))  # 195 + 1 + 6 + 1 = 203

        result = truncate_messages_to_window(messages, 200)

        # Invariant: every tool result in the window must be answerable by an
        # assistant tool_use that is ALSO in the window.
        declared = _window_tool_call_ids(result)
        for m in result:
            if m.role == "tool" and isinstance(m.metadata, dict):
                cid = m.metadata.get("tool_call_id")
                assert cid in declared, f"orphan tool_result {cid} in window"

        # The 6-call turn is atomic: either the assistant AND all its results
        # are present, or none of them are.
        asst_present = any(
            m.role == "assistant"
            and isinstance(m.metadata, dict)
            and {"call_0", "call_5"} <= _window_tool_call_ids([m])
            for m in result
        )
        result_call_ids = {
            m.metadata.get("tool_call_id")
            for m in result
            if m.role == "tool" and isinstance(m.metadata, dict)
        }
        if asst_present:
            assert {"call_0", "call_1", "call_2", "call_3", "call_4", "call_5"} <= set(
                result_call_ids
            )
        else:
            assert not ({"call_0"} & set(result_call_ids))

    def test_single_group_larger_than_max_dropped_not_split(self) -> None:
        # Group of size 4 (assistant + 3 results) with a newer tail message.
        # max=3 → the oversized group can't fit alongside the tail, so it must
        # be dropped whole, never split (no orphan result kept without its call).
        messages = [
            _asst_with_calls(("t", "c1"), ("t", "c2"), ("t", "c3")),
            _tool_result("c1"),
            _tool_result("c2"),
            _tool_result("c3"),
            _msg("user", "newest"),  # newest — always kept
        ]
        result = truncate_messages_to_window(messages, 3)
        declared = _window_tool_call_ids(result)
        result_call_ids = {
            m.metadata.get("tool_call_id")
            for m in result
            if m.role == "tool" and isinstance(m.metadata, dict)
        }
        # No tool result without its assistant in the window.
        assert result_call_ids <= declared

    def test_newest_oversized_group_kept_whole(self) -> None:
        # When the oversized group IS the newest, it is kept intact even though
        # it exceeds max_messages (the active turn is never dropped).
        messages = [
            _msg("user", "old"),
            _asst_with_calls(("t", "c1"), ("t", "c2"), ("t", "c3")),
            _tool_result("c1"),
            _tool_result("c2"),
            _tool_result("c3"),
        ]
        result = truncate_messages_to_window(messages, 3)
        roles = [m.role for m in result]
        # The whole 4-message group is retained (newest), the old user dropped.
        assert roles == ["assistant", "tool", "tool", "tool"]

    def test_drops_malformed_orphan_tool_result(self) -> None:
        # Even without truncation (len < max), an orphan tool result whose call
        # is absent must be dropped by the belt-and-suspenders sweep.
        messages = [
            _msg("user", "hi"),
            _tool_result("orphan"),
            _msg("assistant", "bye"),
        ]
        result = truncate_messages_to_window(messages, 10)
        assert [m.role for m in result] == ["user", "assistant"]
        assert all(m.role != "tool" for m in result)


class TestToolTranscriptGroupsModuleLevel:
    def test_groups_assistant_with_following_tools(self) -> None:
        messages = [
            _msg("user", "go"),
            _asst_with_calls(("t", "c1"), ("t", "c2")),
            _tool_result("c1"),
            _tool_result("c2"),
            _msg("assistant", "done"),
        ]
        groups = tool_transcript_groups(messages)
        sizes = [len(g) for g in groups]
        assert sizes == [1, 3, 1]  # user | assistant+2tools | assistant

    def test_orphan_tool_is_own_singleton_group(self) -> None:
        messages = [_tool_result("orphan"), _msg("assistant", "hi")]
        groups = tool_transcript_groups(messages)
        assert [len(g) for g in groups] == [1, 1]
