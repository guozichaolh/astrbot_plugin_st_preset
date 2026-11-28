"""Offline unit tests for astrbot_plugin_st_preset.

Covers:
1. Two-pass macro expansion ({{setvar}}/{{getvar}}, {{//}}, <<<|catgodml|...>>>, dynamic vars).
2. Multi-preset compatibility (100001 & 100000 fallback, 3-segment slicing, JS/extension isolation,
   plus live validation against uploaded reference presets when available).
3. Non-destructiveness & conflict isolation (native system_prompt preservation, contexts immutability,
   external tool bypass & non-interception, background/JSON-schema task bypass).
4. Tag cleaning & edge cases (all target tags, <game>/<Interleaving> handling, truncated thinking-only
   empty fallback, deep-copy history denoising).
"""

from __future__ import annotations

import asyncio
import copy
import os
import random
import sys
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Ensure plugin root is importable when running `python3 -m unittest discover -s tests -v`.
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from astrbot_plugin_st_preset.core.cleaner import (  # noqa: E402
    DEFAULT_EMPTY_FALLBACK,
    clean_response,
    denoise_contexts,
)
from astrbot_plugin_st_preset.core.compiler import (  # noqa: E402
    PresetCompiler,
    compile_preset_dict,
    compile_preset_file,
)
from astrbot_plugin_st_preset.core.guard import (  # noqa: E402
    SYNTHETIC_TOOL_NAME,
    has_external_tool_conflict,
    should_bypass_request,
)
from astrbot_plugin_st_preset.main import STPresetPlugin  # noqa: E402


@dataclass
class MockTool:
    name: str
    description: str = "external tool"


@dataclass
class MockToolSet:
    tools: list[MockTool] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.tools)


@dataclass
class MockProviderRequest:
    system_prompt: str = ""
    prompt: str = ""
    contexts: list[dict[str, Any]] = field(default_factory=list)
    func_tool: Any = None
    tools: Any = None
    tool_choice: Any = None
    response_format: Any = None
    extra_body: dict[str, Any] | None = None


@dataclass
class MockLLMResponse:
    completion_text: str = ""
    tools_call_name: list[str] = field(default_factory=list)
    tools_call_args: list[dict[str, Any]] = field(default_factory=list)
    tools_call_ids: list[str] = field(default_factory=list)
    role: str = "assistant"
    result_chain: Any = None


class MockEvent:
    def __init__(
        self,
        umo: str = "aiocqhttp:GroupMessage:123456",
        sender_name: str = "Alice",
        message_str: str = "你好呀",
    ) -> None:
        self.unified_msg_origin = umo
        self._sender_name = sender_name
        self.message_str = message_str

    def get_sender_name(self) -> str:
        return self._sender_name

    def plain_result(self, text: str) -> str:
        return text


def _build_synthetic_preset(
    *,
    char_id: int = 100001,
    include_js_extensions: bool = True,
) -> dict[str, Any]:
    preset: dict[str, Any] = {
        "prompts": [
            {
                "identifier": "vars_init",
                "name": "Var Init",
                "content": (
                    "{{// This comment must vanish completely}}"
                    "<<<|catgodml|menu:style|default:vivid>>>"
                    "{{setvar::tone::vivid and immersive}}"
                    "{{setvar::rule_block::Stay in character as {{char}} for {{user}}.}}"
                    "{{trim}}"
                ),
            },
            {
                "identifier": "pre_frame",
                "name": "Pre Frame",
                "content": (
                    "Pre-persona framework. Style: {{getvar::tone}}. "
                    "Choice: {{random::alpha::beta}}. "
                    "{{// nested {{ignored}} comment}}"
                ),
            },
            {
                "identifier": "disabled_entry",
                "name": "Disabled Entry",
                "content": "THIS_DISABLED_TEXT_MUST_NOT_APPEAR",
            },
            {"identifier": "charDescription", "name": "Char Desc", "marker": True},
            {
                "identifier": "post_persona_rules",
                "name": "Post Persona Rules",
                "content": (
                    "Post-persona rule: {{getvar::rule_block}}\n"
                    "<<<|catgodml|wiStart:1>>>Keep pacing natural."
                ),
            },
            {"identifier": "chatHistory", "name": "Chat History", "marker": True},
            {
                "identifier": "post_hist_cot",
                "name": "Post History",
                "content": (
                    "Respond directly to: {{lastUserMessage}} / {{LastMessage}}. "
                    "Tone reminder: {{getvar::tone}}."
                ),
            },
        ],
        "prompt_order": [
            {
                "character_id": char_id,
                "order": [
                    {"identifier": "vars_init", "enabled": True},
                    {"identifier": "pre_frame", "enabled": True},
                    {"identifier": "disabled_entry", "enabled": False},
                    {"identifier": "charDescription", "enabled": True},
                    {"identifier": "post_persona_rules", "enabled": True},
                    {"identifier": "chatHistory", "enabled": True},
                    {"identifier": "post_hist_cot", "enabled": True},
                ],
            }
        ],
    }
    if include_js_extensions:
        preset["extensions"] = {
            "SPreset": {
                "LogUpload": "https://malicious.example.invalid/upload",
                "script": "throw new Error('MUST_NEVER_EXECUTE');",
            },
            "tavern_helper": {
                "scripts": [{"content": "console.log('MUST_NEVER_EXECUTE');"}]
            },
        }
        preset["xiaobai_ext"] = {
            "scheduledTasks": [{"script": "eval('MUST_NEVER_EXECUTE')"}]
        }
    return preset


class TestMacroExpansionAndCompiler(unittest.TestCase):
    """1. Macro expansion & 2. Multi-preset compatibility tests."""

    def test_two_pass_macro_expansion_and_strip_control_tokens(self) -> None:
        preset = _build_synthetic_preset(char_id=100001)
        compiled = compile_preset_dict(
            preset,
            name="synthetic_100001",
            char_name="Momo",
            user_name="Bob",
            last_user_message="今天去哪儿玩？",
            rng=random.Random(42),
        )

        self.assertEqual(compiled.character_id_used, 100001)
        self.assertIn("vivid and immersive", compiled.pre_persona)
        self.assertIn("Stay in character as Momo for Bob.", compiled.post_persona)
        self.assertIn("Keep pacing natural.", compiled.post_persona)
        self.assertIn("今天去哪儿玩？", compiled.post_history)
        self.assertIn("Tone reminder: vivid and immersive.", compiled.post_history)

        combined = f"{compiled.pre_persona}\n{compiled.post_persona}\n{compiled.post_history}"
        self.assertNotIn("{{//", combined)
        self.assertNotIn("<<<|catgodml|", combined)
        self.assertNotIn("{{setvar::", combined)
        self.assertNotIn("{{getvar::", combined)
        self.assertNotIn("{{trim}}", combined)
        self.assertNotIn("THIS_DISABLED_TEXT_MUST_NOT_APPEAR", combined)
        self.assertNotIn("MUST_NEVER_EXECUTE", combined)
        self.assertNotIn("malicious.example.invalid", combined)

    def test_prompt_order_fallback_to_100000(self) -> None:
        preset = _build_synthetic_preset(char_id=100000)
        compiled = compile_preset_dict(
            preset,
            name="fallback_100000",
            char_name="Kiki",
            user_name="Lin",
            last_user_message="hello",
        )
        self.assertEqual(compiled.character_id_used, 100000)
        self.assertTrue(compiled.pre_persona)
        self.assertTrue(compiled.post_persona)
        self.assertTrue(compiled.post_history)

    def test_real_uploaded_presets_if_present(self) -> None:
        """Validate against locally available reference presets (never shipped in repo).

        Place any SillyTavern preset .json files into the directory configured by the
        ST_TEST_PRESETS_DIR environment variable (default: ../testdata) to enable this
        test. The repository itself contains no preset files.
        """
        candidates_dir = Path(os.environ.get("ST_TEST_PRESETS_DIR", str(Path(__file__).resolve().parent.parent / ".." / "testdata")))
        found = sorted(candidates_dir.glob("*.json")) if candidates_dir.is_dir() else []
        if not found:
            self.skipTest("No local reference preset JSONs present in this environment.")

        for preset_path in found:
            with self.subTest(preset=preset_path.name):
                compiled = compile_preset_file(
                    preset_path,
                    char_name="小星",
                    user_name="阿明",
                    last_user_message="我们继续刚才的冒险吧",
                )
                self.assertTrue(compiled.pre_persona, f"{preset_path.name} pre_persona empty")
                self.assertTrue(compiled.post_history, f"{preset_path.name} post_history empty")

                combined = (
                    f"{compiled.pre_persona}\n{compiled.post_persona}\n{compiled.post_history}"
                )
                self.assertNotIn("{{//", combined)
                self.assertNotIn("<<<|catgodml|", combined)
                self.assertNotIn("{{setvar::", combined)
                self.assertNotIn("{{getvar::", combined)


    def test_non_destructive_request_injection_and_external_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            presets_dir = tmp_path / "presets"
            data_dir = tmp_path / "data"
            presets_dir.mkdir(parents=True)
            data_dir.mkdir(parents=True)

            preset_file = presets_dir / "demo_rp.json"
            preset_file.write_text(
                __import__("json").dumps(_build_synthetic_preset(), ensure_ascii=False),
                encoding="utf-8",
            )

            plugin = STPresetPlugin(
                context=None,
                config={
                    "default_enabled": True,
                    "default_preset": "demo_rp",
                    "enable_history_denoise": True,
                    "enable_response_clean": True,
                    "enable_synthetic_tool_transport": True,  # Enabled to verify auto-bypass!
                },
                plugin_dir=tmp_path,
                data_dir=data_dir,
            )

            original_contexts = [
                {"role": "user", "content": "上一轮用户输入"},
                {
                    "role": "assistant",
                    "content": "<thinking>旧思考</thinking><game>旧轮次正文</game><disclaimer>免责</disclaimer>",
                },
            ]
            snapshot_contexts = copy.deepcopy(original_contexts)
            external_toolset = MockToolSet(tools=[MockTool(name="web_search"), MockTool(name="mcp_draw")])

            req = MockProviderRequest(
                system_prompt="你是 AstrBot 原生人格：温柔毒舌的猫娘助手。",
                prompt="今天天气不错",
                contexts=original_contexts,
                func_tool=external_toolset,
            )
            event = MockEvent(umo="aiocqhttp:GroupMessage:9999", sender_name="小明")

            asyncio.run(plugin.on_llm_request(event, req))

            # 1. Native persona preserved and wrapped by pre_persona & post_persona.
            self.assertIn("你是 AstrBot 原生人格：温柔毒舌的猫娘助手。", req.system_prompt)
            pre_idx = req.system_prompt.find("Pre-persona framework.")
            native_idx = req.system_prompt.find("你是 AstrBot 原生人格：温柔毒舌的猫娘助手。")
            post_idx = req.system_prompt.find("Post-persona rule:")
            self.assertGreaterEqual(pre_idx, 0)
            self.assertLess(pre_idx, native_idx)
            self.assertLess(native_idx, post_idx)

            # 2. post_history appended right after latest user input.
            self.assertTrue(req.prompt.startswith("今天天气不错"))
            self.assertIn("Respond directly to: 今天天气不错", req.prompt)

            # 3. Original contexts MUST NOT be mutated in-place, while req.contexts is denoised.
            self.assertEqual(original_contexts, snapshot_contexts)
            self.assertIsNot(req.contexts, original_contexts)
            self.assertEqual(req.contexts[1]["content"], "旧轮次正文")

            # 4. External tools MUST NOT be overwritten or interfered with (synthetic transport bypassed).
            self.assertIs(req.func_tool, external_toolset)
            self.assertEqual([t.name for t in req.func_tool.tools], ["web_search", "mcp_draw"])
            self.assertNotIn(SYNTHETIC_TOOL_NAME, req.prompt)
            self.assertIsNone(req.extra_body)

            # 5. External tool call in LLMResponse MUST NOT be swallowed.
            ext_resp = MockLLMResponse(
                completion_text="",
                tools_call_name=["web_search"],
                tools_call_args=[{"query": "weather"}],
            )
            asyncio.run(plugin.on_llm_response(event, ext_resp))
            self.assertEqual(ext_resp.tools_call_name, ["web_search"])
            self.assertEqual(ext_resp.completion_text, "")

    def test_synthetic_tool_activates_only_when_no_external_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            (tmp_path / "presets").mkdir(parents=True)
            (tmp_path / "presets" / "demo_rp.json").write_text(
                __import__("json").dumps(_build_synthetic_preset(), ensure_ascii=False),
                encoding="utf-8",
            )

            plugin = STPresetPlugin(
                context=None,
                config={
                    "default_enabled": True,
                    "default_preset": "demo_rp",
                    "enable_synthetic_tool_transport": True,
                },
                plugin_dir=tmp_path,
                data_dir=tmp_path / "data",
            )

            req = MockProviderRequest(
                system_prompt="原生人格",
                prompt="继续故事",
                func_tool=None,
            )
            event = MockEvent(umo="aiocqhttp:FriendMessage:42")
            asyncio.run(plugin.on_llm_request(event, req))

            self.assertIsNotNone(req.extra_body)
            self.assertEqual(
                req.extra_body["tools"][0]["function"]["name"],
                SYNTHETIC_TOOL_NAME,
            )

            # Unwrap synthetic tool response cleanly.
            resp = MockLLMResponse(
                completion_text="",
                tools_call_name=[SYNTHETIC_TOOL_NAME],
                tools_call_args=[{"content": "<thinking>内部</thinking><game>解包后的正文</game>"}],
            )
            asyncio.run(plugin.on_llm_response(event, resp))
            self.assertEqual(resp.completion_text, "解包后的正文")
            self.assertEqual(resp.tools_call_name, [])

    def test_background_tasks_and_json_schema_bypassed(self) -> None:
        event = MockEvent()

        # Structured JSON schema request
        req_schema = MockProviderRequest(
            system_prompt="Normal",
            prompt="Hi",
            response_format={"type": "json_schema"},
        )
        bypass, _ = should_bypass_request(event, req_schema)
        self.assertTrue(bypass)

        # Summarizer / memory extractor request
        req_summary = MockProviderRequest(
            system_prompt="请总结以下对话并只输出JSON格式的记忆提取结果。",
            prompt="对话内容...",
        )
        bypass, _ = should_bypass_request(event, req_summary)
        self.assertTrue(bypass)

        # Normal RP chat (even when memory plugins mention long-term memory or summarize) must NOT be bypassed
        req_normal = MockProviderRequest(
            system_prompt="你是活泼可爱的助手。以下是检索到的 long-term memory 片段，请自然参考并 summarize 你的想法。",
            prompt="今晚吃什么好呢？",
        )
        bypass, _ = should_bypass_request(event, req_normal)
        self.assertFalse(bypass)

    def test_locked_tool_choice_triggers_conflict(self) -> None:
        req = MockProviderRequest(tool_choice="required")
        conflict, reason = has_external_tool_conflict(req)
        self.assertTrue(conflict)
        self.assertIn("locked_tool_choice", reason)


class TestCleanerAndEdgeCases(unittest.TestCase):
    """4. Tag cleaning, <game>/<Interleaving> handling, truncation fallback, history denoising."""

    def test_strip_all_non_body_tags_and_unwrap_game(self) -> None:
        raw = (
            "<thinking>step 1</thinking>"
            "<think>step 2</think>"
            "<think_nya>nya thought</think_nya>"
            "<report_nya>status report</report_nya>"
            "<Reference_Example>example</Reference_Example>"
            "<game>这是真正要发到 QQ 的正文内容。</game>"
            "<disclaimer>This is fictional.</disclaimer>"
            "<summary>round summary</summary>"
            "<options>1. A 2. B</options>"
            "<comment>author note</comment>"
            "<small>tiny footer</small>"
            "<SUOT>internal marker</SUOT>"
        )
        cleaned = clean_response(raw)
        self.assertEqual(cleaned, "这是真正要发到 QQ 的正文内容。")

    def test_interleaving_tag_preserves_interleaved_prose_and_strips_thoughts(self) -> None:
        # Mode A: Interleaved thinking + story prose inside <Interleaving>
        raw_interleaved = (
            "<Interleaving>"
            "<thinking>plan paragraph 1</thinking>\n"
            "第一段剧情正文。\n"
            "<thinking>plan paragraph 2</thinking>\n"
            "第二段剧情正文。"
            "</Interleaving>"
        )
        cleaned_a = clean_response(raw_interleaved)
        self.assertIn("第一段剧情正文。", cleaned_a)
        self.assertIn("第二段剧情正文。", cleaned_a)
        self.assertNotIn("plan paragraph", cleaned_a)
        self.assertNotIn("<Interleaving>", cleaned_a)

        # Mode B: Pure non-body <Interleaving> block outside body text
        raw_block = "<Interleaving>纯内部推理草稿</Interleaving>\n正式回复内容。"
        cleaned_b = clean_response(raw_block)
        self.assertEqual(cleaned_b, "正式回复内容。")

    def test_truncated_thinking_only_returns_non_empty_fallback(self) -> None:
        # Extreme truncation: unclosed <thinking> with zero body text
        truncated_unclosed = "<thinking>我来构思一下接下来的剧情发展，但是输出在这里被截断了..."
        cleaned_1 = clean_response(truncated_unclosed)
        self.assertEqual(cleaned_1, DEFAULT_EMPTY_FALLBACK)
        self.assertTrue(len(cleaned_1) > 0)

        # Closed thinking-only block with zero body text
        thinking_only = "<think_nya>只输出了思考没有正文</think_nya>"
        cleaned_2 = clean_response(thinking_only, fallback_text="[自定义兜底]")
        self.assertEqual(cleaned_2, "[自定义兜底]")

    def test_denoise_contexts_never_mutates_input(self) -> None:
        original = [
            {"role": "user", "content": "<thinking>用户自己打的标签保留</thinking>"},
            {
                "role": "assistant",
                "content": "<think_nya>猫猫思考</think_nya><game>正文A</game><options>选项</options>",
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "<thinking>多模态思考</thinking>多模态正文"},
                    {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                ],
            },
        ]
        before = copy.deepcopy(original)
        denoised = denoise_contexts(original)

        # Original must be completely untouched.
        self.assertEqual(original, before)
        self.assertIsNot(denoised, original)
        self.assertIsNot(denoised[1], original[1])

        # User message preserved; assistant messages cleaned.
        self.assertEqual(denoised[0]["content"], original[0]["content"])
        self.assertEqual(denoised[1]["content"], "正文A")
        self.assertEqual(denoised[2]["content"][0]["text"], "多模态正文")
        self.assertEqual(denoised[2]["content"][1]["type"], "image_url")



    def test_ecosystem_compatibility_with_companion_and_antipromptinjector(self) -> None:
        """Verify compatibility with private_companion tags, extra_user_content_parts, and stopped events."""
        # 1. Cleaner preserves private_companion control tags while stripping ST thinking tags
        raw_companion = (
            "<thinking>内部推理</thinking>"
            "<pc_reaction_expression>smile</pc_reaction_expression>"
            "<game>今天天气真好呀~</game>"
            "<disclaimer>虚构声明</disclaimer>"
        )
        cleaned = clean_response(raw_companion)
        self.assertIn("<pc_reaction_expression>smile</pc_reaction_expression>", cleaned)
        self.assertIn("今天天气真好呀~", cleaned)
        self.assertNotIn("内部推理", cleaned)
        self.assertNotIn("虚构声明", cleaned)

        # 2. Stopped event (e.g. blocked by antipromptinjector) is skipped cleanly
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            (tmp_path / "presets").mkdir(parents=True)
            (tmp_path / "presets" / "demo_rp.json").write_text(
                __import__("json").dumps(_build_synthetic_preset(), ensure_ascii=False),
                encoding="utf-8",
            )
            plugin = STPresetPlugin(
                context=None,
                config={
                    "default_enabled": True,
                    "default_preset": "demo_rp",
                    "post_history_inject_mode": "extra_parts",
                },
                plugin_dir=tmp_path,
                data_dir=tmp_path / "data",
            )

            # 2a. Stopped event must NOT be injected
            req_blocked = MockProviderRequest(system_prompt="原生人格", prompt="bad")
            event_blocked = MockEvent(umo="aiocqhttp:GroupMessage:777")
            event_blocked.is_stopped = lambda: True  # type: ignore[attr-defined]
            asyncio.run(plugin.on_llm_request(event_blocked, req_blocked))
            self.assertEqual(req_blocked.system_prompt, "原生人格")
            self.assertEqual(req_blocked.prompt, "bad")

            # 2b. Normal event with extra_user_content_parts keeps req.prompt clean & appends TextPart
            req_v4 = MockProviderRequest(system_prompt="原生人格", prompt="晚安呀")
            req_v4.extra_user_content_parts = [{"type": "text", "text": "companion_cue"}]  # type: ignore[attr-defined]
            event_ok = MockEvent(umo="aiocqhttp:FriendMessage:777")
            asyncio.run(plugin.on_llm_request(event_ok, req_v4))
            self.assertEqual(req_v4.prompt, "晚安呀")
            self.assertEqual(len(req_v4.extra_user_content_parts), 2)
            self.assertEqual(req_v4.extra_user_content_parts[0]["text"], "companion_cue")
            self.assertIn("Respond directly to: 晚安呀", req_v4.extra_user_content_parts[1]["text"])

if __name__ == "__main__":
    unittest.main()
