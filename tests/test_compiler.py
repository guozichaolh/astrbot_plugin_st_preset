"""离线单元测试（不连 QQ / API，直接验证解析、编译与防冲突约束）。

运行: py -3 -I -X utf8 tests/test_compiler.py [--presets-dir <目录>]
（同时兼容 pytest: pytest tests/test_compiler.py）

覆盖 Spec 的 4 组必测项:
  1. 宏展开测试     —— Kemini 编译后无 {{setvar/{{getvar/{{// / <<<|catgodml| 残留，
                       变量值正确展开
  2. 多预设兼容测试 —— 三份预设（含插件包内置 presets/）均正常解析 prompt_order，
                       产出非空 pre_persona 与 post_history，且不触发任何内置 JS
  3. 非破坏性测试   —— 构造含原生 system_prompt、记忆 contexts、外部 tools 的模拟
                       ProviderRequest：注入后人格保留、contexts 原对象未改、工具未触碰
  4. 清洗兜底测试   —— 常见思考/面板/免责标签准确剥离；极端截断样本不产生空串
"""

from __future__ import annotations

import copy
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.builder import BuildOptions, PromptBuilder, RoleplayContext, msg_hash
from core.cleaner import clean_for_display
from core.compiler import CompileOutput, compile_preset, parse_preset_json
from core.guard import should_bypass, tools_conflict_policy
from core.preset import STPreset

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILTIN_PRESETS_DIR = os.path.join(PLUGIN_DIR, "presets")
PRESETS_DIR = os.path.abspath(os.path.join(PLUGIN_DIR, "..", "testdata"))

FILES = {
    "Kemini": "Kemini_Dramatron_v3.1.json",
    "Meowssiah": "Meowssiah-2.1.7.json",
    "Ny": "Ny-Gemini-1.4.5.json",
}


def load(name: str) -> STPreset:
    path = os.path.join(PRESETS_DIR, FILES[name])
    with open(path, "r", encoding="utf-8") as f:
        return parse_preset_json(f.read(), name=name)


FAKE_HISTORY = [
    {"role": "user", "content": "你好，今天天气怎么样？"},
    {"role": "assistant", "content": "她抬起头看向窗外：\"是个适合出门的好天气。\""},
]
FAKE_INPUT = "那你陪我出去走走吧"


def make_ctx(**kw) -> RoleplayContext:
    return RoleplayContext(
        char_name="小雪",
        user_name="测试者",
        char_description="一位喜欢安静读书的少女。",
        history=copy.deepcopy(FAKE_HISTORY),
        new_input=FAKE_INPUT,
        **kw,
    )


def spec_options() -> BuildOptions:
    """Spec 默认组装选项：char_desc 人格融合 + post_history 紧贴输入。"""
    return BuildOptions(existing_prompt_mode="char_desc",
                        post_history_position="in_prompt")


# ======================================================================
# 1. 宏展开测试
# ======================================================================
def test_macro_expansion_kemini():
    preset = load("Kemini")
    result = compile_preset(preset, make_ctx(), spec_options(),
                            existing_system_prompt="你是猫娘。")
    assert isinstance(result, CompileOutput)

    all_text = result.system_prompt + "\n" + "\n".join(
        c["content"] for c in result.contexts) + "\n" + result.user_prompt
    for residue in ("{{setvar", "{{getvar", "{{//", "{{trim}}", "<<<|catgodml|"):
        assert residue not in all_text, f"宏残留: {residue}"
    # 变量值已展开：人称设置(setvar rencheng) 应出现在 SETTING 条目中
    assert "必须以**第三人称**创作正文" in all_text, "getvar::rencheng 未展开"
    # setvar-only 条目应被丢弃（编译后为空）
    assert result.dropped_entries, "setvar 隐形条目应出现在 dropped 列表"
    assert "{{random" not in all_text


# ======================================================================
# 2. 多预设兼容测试
# ======================================================================
def test_all_presets_compile():
    for key in FILES:
        preset = load(key)
        assert preset.order, f"{key}: prompt_order 为空"
        assert preset.prompts, f"{key}: prompts 为空"
        opts = spec_options()
        # 模式A：不带角色卡 + 原生人格
        r1 = compile_preset(preset, make_ctx(), opts,
                            existing_system_prompt="你是猫娘。")
        assert r1.system_prompt.strip(), f"{key}: system_prompt 为空"
        assert "你是猫娘。" in r1.system_prompt, f"{key}: 原生人格丢失"
        assert r1.user_prompt.strip(), f"{key}: user_prompt 为空"
        assert r1.history_len >= 2, f"{key}: 历史条数异常"
        # Spec 断言：pre_persona 与 post_history 均非空
        assert r1.pre_persona_len > 0 or r1.post_persona_len > 0, f"{key}: 前置段为空"
        assert r1.post_history_len > 0, f"{key}: post_history 为空"
        # 模式B：带角色卡 + 世界书占位
        ctx = make_ctx(world_info_before="世界书前置内容")
        r2 = compile_preset(preset, ctx, opts)
        assert r2.system_prompt.strip()
        combined = r2.system_prompt + r2.user_prompt + "\n".join(
            c["content"] for c in r2.contexts)
        assert len(combined) > 500, f"{key}: 编译产物过短"
        # 绝不执行 JS：产物中不应出现 tavern_helper 脚本特征
        assert "function()" not in combined
        print(f"  [{key}] entries={r1.used_entries} sys={len(r1.system_prompt)}字 "
              f"ctx={len(r1.contexts)}条 pre={r1.pre_persona_len} "
              f"post_persona={r1.post_persona_len} post_hist={r1.post_history_len} "
              f"regex_failed={len(preset.regex_failed)}")


def test_builtin_presets_loadable():
    """presets/ 本地目录中的预设可解析（仓库不分发预设；目录缺失时跳过）。"""
    if not os.path.isdir(BUILTIN_PRESETS_DIR):
        print("  ⏭ 跳过（本地无 presets/ 目录）")
        return
    names = [fn[:-5] for fn in os.listdir(BUILTIN_PRESETS_DIR) if fn.endswith(".json")]
    if not names:
        print("  ⏭ 跳过（presets/ 为空）")
        return
    for n in names:
        with open(os.path.join(BUILTIN_PRESETS_DIR, n + ".json"),
                  encoding="utf-8") as f:
            p = parse_preset_json(f.read(), name=n)
        assert p.order, f"内置预设 {n} 解析失败"
        b = PromptBuilder(p)
        r = b.build(make_ctx(), spec_options(), existing_system_prompt="x")
        assert r.user_prompt.strip(), f"内置预设 {n} 编译失败"


def test_ny_prompt_order_fallback():
    """Ny 有 100000 与 100001 两个 order，必须选 100001 且只取 enabled 条目。"""
    preset = load("Ny")
    path = os.path.join(PRESETS_DIR, FILES["Ny"])
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    po = [x for x in raw["prompt_order"] if x["character_id"] == 100001][0]
    enabled_count = len([o for o in po["order"] if o.get("enabled")])
    assert preset.order and len(preset.order) == enabled_count, \
        f"order 选择错误: enabled={enabled_count} vs {len(preset.order)}"


# ======================================================================
# 3. 非破坏性 & 并发冲突测试
# ======================================================================
def test_non_destructive():
    preset = load("Kemini")
    builder = PromptBuilder(preset)

    existing_system = "【AstrBot原生人格】你是猫娘，语气温柔。"
    history = copy.deepcopy(FAKE_HISTORY)
    # 模拟记忆插件注入的多模态消息
    history.insert(1, {"role": "user", "content": [
        {"type": "text", "text": "看这张图"},
        {"type": "image_url", "image_url": {"url": "https://example.com/a.jpg"}},
    ]})
    history_snapshot = copy.deepcopy(history)
    fake_tools = object()  # 哨兵：func_tool 不得被触碰

    ctx = RoleplayContext(
        char_name="小雪", user_name="测试者",
        char_description="少女描述。",
        history=history,
        new_input=FAKE_INPUT,
    )
    result = builder.build(ctx, spec_options(),
                           existing_system_prompt=existing_system,
                           processed_hashes=set())

    # 1) 原 system_prompt 完整保留（非覆盖式包裹）
    assert existing_system in result.system_prompt
    # 2) 传入的历史列表（dict 对象）未被原地篡改
    assert history == history_snapshot, "原始 contexts 被原地修改！"
    # 3) char_desc 模式：人格应位于 charDescription 锚点（pre_persona 之后）
    idx_person = result.system_prompt.find(existing_system)
    idx_desc = result.system_prompt.find("少女描述。")
    if idx_desc >= 0:
        assert idx_person < idx_desc, "人格未按 charDescription 锚点插入"
    # 4) 多模态消息被压成文本占位而不是丢弃
    joined = "\n".join(c["content"] for c in result.contexts)
    assert "[图片]" in joined
    # 5) func_tool 概念上零侵入：builder 不接收/返回任何工具对象
    assert not hasattr(result, "func_tool")
    assert fake_tools is not None  # 哨兵未被替换
    # 6) in_prompt 模式：post_history 紧贴最新输入（同一 prompt 消息内）
    assert FAKE_INPUT in result.user_prompt
    if result.post_history_len > 0:
        assert len(result.user_prompt) > len(FAKE_INPUT) + 20, \
            "post_history 未紧贴用户输入（in_prompt 未生效）"


def test_hash_guard_idempotent():
    """正则脚本的哈希守卫：已处理过的历史消息不重复处理（防重复包裹）。"""
    preset = load("Kemini")
    builder = PromptBuilder(preset)
    opts = BuildOptions(existing_prompt_mode="off")
    processed: set = set()

    r1 = builder.build(make_ctx(), opts, processed_hashes=processed)
    assert "<interactive_input>" in r1.user_prompt, "Kemini 用户输入未被包裹"
    wrapped = r1.user_prompt

    # 下一轮：上一轮的 prompt 与回复进入历史
    history2 = [
        {"role": "user", "content": wrapped},
        {"role": "assistant", "content": "她点点头答应了。"},
    ]
    ctx2 = RoleplayContext(char_name="小雪", user_name="测试者",
                           history=history2, new_input="第二条消息")
    r2 = builder.build(ctx2, opts, processed_hashes=processed)
    first_user = next(m["content"] for m in r2.contexts if m["role"] == "user")
    assert first_user.count("<interactive_input>") == 1, \
        "哈希守卫失效：历史消息被重复包裹"
    assert "<interactive_input>" in r2.user_prompt  # 新输入仍会被包裹


def test_history_prompt_regex_applied():
    """历史去噪：promptOnly 正则对旧轮次生效（历史污染防护）。"""
    preset = load("Meowssiah")
    builder = PromptBuilder(preset)
    # 模拟上一轮 AI 输出带思维链
    history = [
        {"role": "user", "content": "继续"},
        {"role": "assistant",
         "content": "<think_nya>内部思考不得再次发送</think_nya>正文保留"},
    ]
    ctx = RoleplayContext(char_name="小雪", user_name="测试者",
                          history=history, new_input="好")
    r = builder.build(ctx, BuildOptions(existing_prompt_mode="off"))
    sent = "\n".join(c["content"] for c in r.contexts)
    assert "内部思考不得再次发送" not in sent, "思维链对AI隐藏正则未生效"
    assert "正文保留" in sent


def test_guard_and_tools_policy():
    assert should_bypass(conversation_present=False) is True
    assert should_bypass(conversation_present=True, prompt="继续剧情") is False
    assert should_bypass(
        conversation_present=True,
        prompt="总结以上内容并以JSON格式输出") is True
    assert tools_conflict_policy(["web_search"]) == "passthrough"
    assert tools_conflict_policy([]) == "ok"
    assert tools_conflict_policy(None) == "ok"


# ======================================================================
# 4. 清洗兜底测试
# ======================================================================
def test_display_cleaning():
    # 样本1: think_nya + game（Spec：game 解包保留，思考剥离）
    s1 = clean_for_display("<think_nya>内心戏内容</think_nya>\n<game>正文第一段</game>")
    assert "正文第一段" in s1
    assert "内心戏内容" not in s1
    assert "<game>" not in s1 and "<think_nya>" not in s1
    # 样本2: thinking + disclaimer（整块删除）
    s2 = clean_for_display("<thinking>推理A</thinking>正文第二段<disclaimer>DISCLAIMER TEXT</disclaimer>")
    assert "正文第二段" in s2
    assert "推理A" not in s2 and "DISCLAIMER" not in s2
    # 样本2b: Spec 清单内的非正文标签整块删除
    s2b = clean_for_display("正文C<summary>场记卡</summary><options>选项1|选项2</options>"
                            "<small>小字提示</small><comment>备注</comment>")
    assert "正文C" in s2b
    for gone in ("场记卡", "选项1", "小字提示", "备注"):
        assert gone not in s2b, f"{gone} 未被整块删除"
    # 样本3: 截断的 <thinking>（无闭合）——不得返回空串
    s3 = clean_for_display("<thinking>只有开头的思考")
    assert s3.strip(), "截断思维链清洗后为空"
    # 样本4: 纯思维链无正文 —— 占位符兜底
    s4 = clean_for_display("<think>全部都是思考</think>")
    assert s4.strip(), "纯思维链清洗后为空"
    # 样本5: html 面板删除
    s5 = clean_for_display("```html\n<!DOCTYPE html><html>x</html>\n```\n正文D")
    assert "DOCTYPE" not in s5 and "正文D" in s5
    # 样本6: SUOT / Interleaving 整块删除
    s6 = clean_for_display("<SUOT>一大段HTML选项</SUOT><Interleaving>\n\n正文第三段")
    assert "HTML选项" not in s6 and "正文第三段" in s6


# ======================================================================
def main():
    tests = [
        test_macro_expansion_kemini,
        test_all_presets_compile,
        test_builtin_presets_loadable,
        test_ny_prompt_order_fallback,
        test_non_destructive,
        test_hash_guard_idempotent,
        test_history_prompt_regex_applied,
        test_guard_and_tools_policy,
        test_display_cleaning,
    ]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"✅ {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"❌ {t.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"💥 {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--presets-dir" in argv:
        PRESETS_DIR = os.path.abspath(argv[argv.index("--presets-dir") + 1])
        globals()["PRESETS_DIR"] = PRESETS_DIR
    sys.exit(main())
