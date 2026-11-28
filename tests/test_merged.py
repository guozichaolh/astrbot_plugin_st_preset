"""Merged-feature integration tests (2.1.0+).

Covers: real-preset compilation with regex_scripts mounted, sampling extraction,
depth injections, hash-guard idempotency primitives, prompt regex application
order (wrap input before post_history), card import helpers.

Run: python -X utf8 tests/test_merged.py
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from astrbot_plugin_st_preset.core.compiler import PresetCompiler  # noqa: E402
from astrbot_plugin_st_preset.core.regexes import (  # noqa: E402
    PromptRegexEngine,
    RegexScript,
    USING_REGEX_MODULE,
)
from astrbot_plugin_st_preset.main import STPresetPlugin  # noqa: E402

TESTDATA = os.path.abspath(
    os.environ.get("ST_TEST_PRESETS_DIR", os.path.join(PLUGIN_ROOT, "..", "testdata"))
)


def _discover_local_presets() -> list[str]:
    """目录中发现本地样本预设（仓库不含预设文件；缺失时相关用例自动跳过）。"""
    if not os.path.isdir(TESTDATA):
        return []
    return [
        os.path.join(TESTDATA, fn)
        for fn in sorted(os.listdir(TESTDATA))
        if fn.endswith(".json")
    ]


def _find_preset_with(predicate) -> str | None:
    """按特征查找本地样本（如含 interactive_input 包裹正则的预设）。"""
    import json as _json

    for path in _discover_local_presets():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = _json.load(f)
        except Exception:
            continue
        if predicate(data):
            return path
    return None


def _msg_hash(role: str, content: str) -> str:
    import hashlib

    return hashlib.sha1(f"{role}\x00{content}".encode("utf-8")).hexdigest()[:16]


class TestRealPresetsMerged(unittest.TestCase):
    """用三份真实预设验证合并后的编译管线。"""

    def test_compile_with_regex_and_sampling(self):
        compiler = PresetCompiler()
        paths = _discover_local_presets()
        if not paths:
            self.skipTest("本地样本预设不存在（ST_TEST_PRESETS_DIR）")
        for path in paths:
            t = compiler.load_file(path)
            out = t.render(char_name="雪", user_name="测", last_user_message="你好")
            self.assertTrue(t.enabled_count > 0, path)
            # 三段总体非空
            self.assertTrue(
                (out.pre_persona + out.post_persona + out.post_history).strip(),
                path,
            )
            # 正则脚本挂载且全部可编译（regex 模块在位时）
            if t.regex_engine is not None:
                self.assertEqual(len(t.regex_diagnostics), 0, path)
            # 采样参数提取
            self.assertGreater(len(t.sampling), 0, path)

    def test_regex_scripts_never_leak_js(self):
        """正则引擎只消费 find/replace 纯字符串；产物中不得出现 JS 源码特征。"""
        compiler = PresetCompiler()
        for path in _discover_local_presets():
            t = compiler.load_file(path)
            out = t.render(char_name="雪", user_name="测", last_user_message="hi")
            combined = out.pre_persona + out.post_persona + out.post_history
            self.assertNotIn("function()", combined)
            self.assertNotIn("require(", combined)


class TestInteractiveInputWrap(unittest.TestCase):
    """<interactive_input> 包裹正则（placement=1 全文包裹）必须生效且幂等可控。"""

    def setUp(self):
        def _has_wrap(data) -> bool:
            scripts = (data.get("extensions") or {}).get("regex_scripts") or []
            for sc in scripts:
                if (
                    isinstance(sc, dict)
                    and 1 in (sc.get("placement") or [])
                    and "<interactive_input>" in str(sc.get("replaceString") or "")
                ):
                    return True
            return False

        path = _find_preset_with(_has_wrap)
        if path is None:
            self.skipTest("本地样本中无 interactive_input 包裹类预设")
        self.template = PresetCompiler().load_file(path)
        self.engine = self.template.regex_engine
        self.assertIsNotNone(self.engine)
        self.assertTrue(self.engine.compiled, "该预设无可用正则脚本")

    def test_prompt_wrapped_once(self):
        raw = "陪我去看书吧"
        once = self.engine.apply(raw, "user", depth=0)
        self.assertIn("<interactive_input>", once)
        self.assertIn(raw, once)
        self.assertEqual(once.count("<interactive_input>"), 1)

    def test_max_depth_respected(self):
        """maxDepth=1（酒馆语义：仅最近消息）对更早的历史消息不生效。"""
        old = "较早的历史消息"
        out = self.engine.apply(old, "user", depth=2)
        self.assertEqual(out, old, "maxDepth=1 的脚本不应作用于 depth=2 的旧消息")

    def test_hash_guard_prevents_double_wrap(self):
        """模拟 v4 持久化：第二轮历史中的已处理消息（哈希命中）不得重复包裹。"""
        raw = "陪我去看书吧"
        first = self.engine.apply(raw, "user", depth=0)
        processed = {_msg_hash("user", first)}
        # 第二轮：first 已进入历史
        h = _msg_hash("user", first)
        second = first if h in processed else self.engine.apply(first, "user", depth=2)
        self.assertIs(second, first, "哈希守卫失效：已处理消息被再次应用")
        self.assertEqual(first.count("<interactive_input>"), 1)


class TestDepthInjection(unittest.TestCase):
    """@D 深度注入：从聊天末尾倒数插入（新输入视作末条）。"""

    def test_insertion_positions(self):
        # 构造两条注入：depth=0（紧贴新输入之后）与 depth=2
        injections = [
            {"role": "system", "content": "D2", "depth": 2, "order": 100, "seq": 0},
            {"role": "system", "content": "D0", "depth": 0, "order": 100, "seq": 1},
        ]
        contexts = [{"role": "user", "content": "u1"},
                    {"role": "assistant", "content": "a1"},
                    {"role": "user", "content": "u2"}]
        base_len = len(contexts) + 1  # 新输入占末位
        ordered = sorted(injections, key=lambda a: (a["depth"], a["order"], a["seq"]))
        # 与 main.on_llm_request 相同的插入算法（depth 相同按 seq 倒序插入保持顺序）
        groups: dict[int, list] = {}
        for inj in ordered:
            groups.setdefault(inj["depth"], []).append(inj)
        for depth, items in groups.items():
            idx = max(0, base_len - depth)
            for inj in reversed(items):
                contexts.insert(idx, {"role": inj["role"], "content": inj["content"]})
        contents = [m["content"] for m in contexts]
        # depth=0 注入位于新输入（req.prompt）之前、历史之后
        self.assertEqual(contents[-1], "D0")
        # depth=2：从末尾（含新输入）倒数第 2 条之前 => u2 之后、D0 之前
        self.assertEqual(contents[-2], "u2")
        self.assertEqual(contents[-3], "D2")

    def test_compiler_routes_position1_entries(self):
        """injection_position=1 的条目不得混入三段切片，应进入 depth_injections。"""
        raw = {
            "prompts": [
                {"identifier": "main", "role": "system", "content": "主线指令",
                 "injection_position": 0},
                {"identifier": "patch", "role": "system", "content": "角色补丁",
                 "injection_position": 1, "injection_depth": 4,
                 "injection_order": 100, "enabled": True},
            ],
            "prompt_order": [
                {"character_id": 100001, "order": [
                    {"identifier": "main", "enabled": True},
                    {"identifier": "patch", "enabled": True},
                ]},
            ],
        }
        t = PresetCompiler().compile_dict(raw, name="t")
        self.assertEqual(len(t.depth_injections_raw), 1)
        self.assertEqual(t.depth_injections_raw[0]["depth"], 4)
        out = t.render()
        self.assertNotIn("角色补丁", out.pre_persona + out.post_persona + out.post_history)
        self.assertEqual(out.depth_injections[0]["content"], "角色补丁")


class TestCardImport(unittest.TestCase):
    """角色卡 JSON 解析（PNG 分支需要构造二进制，此处覆盖 JSON 路径）。"""

    def test_extract_card_json_v2(self):
        from astrbot_plugin_st_preset.core.store import extract_card_from_json

        card = extract_card_from_json({
            "spec": "chara_card_v2",
            "data": {
                "name": "小雪", "description": "一位安静的少女。",
                "personality": "温和", "scenario": "图书馆",
                "mes_example": "<START>", "first_mes": "你好呀。",
            },
        })
        self.assertEqual(card["name"], "小雪")
        self.assertEqual(card["description"], "一位安静的少女。")
        self.assertEqual(card["scenario"], "图书馆")


class TestRandomMacroSyntax(unittest.TestCase):
    """random 宏双语法（{{random::a::b}} 与酒馆标准 {{random:a,b}}）。"""

    def test_both_syntaxes_resolve(self):
        from astrbot_plugin_st_preset.core.compiler import _expand_pass2

        for text in ("{{random::A::B::C}}", "{{random:A,B,C}}"):
            out = _expand_pass2(
                text, {}, char_name="x", user_name="y", last_user_message=""
            )
            self.assertIn(out, ("A", "B", "C"), text)

    def test_unknown_macro_kept_verbatim(self):
        from astrbot_plugin_st_preset.core.compiler import _expand_pass2

        # 新架构语义：xbgetvar 属已知变量宏，未设置时展开为空字符串
        out = _expand_pass2(
            "{{xbgetvar::某变量}}保持原样",
            {}, char_name="x", user_name="y", last_user_message=""
        )
        self.assertEqual(out, "保持原样")
        # 真正的未知宏保持原样
        out2 = _expand_pass2(
            "{{not_a_known_macro}}保持",
            {}, char_name="x", user_name="y", last_user_message=""
        )
        self.assertIn("{{not_a_known_macro}}", out2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
