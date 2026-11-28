"""酒馆预设内正则脚本(extensions.regex_scripts)的提示词侧执行引擎。

酒馆语义：
- placement: [1]=用户输入  [2]=AI输出  [5]=斜杠命令(忽略)
- markdownOnly=True 且 promptOnly=False：仅前端展示，不影响提示词 -> 跳过
- 其余情况都作用于提示词
- findRegex 形如 /pattern/flags 时带标志；否则按字面模式（无 g 标志，只替换第一处）

JS 与 Python 正则的差异在这里统一处理：
- 优先使用 regex 模块（支持 JS 风格变长 lookbehind，如 (?<!<details>\\s*)），
  未安装时退回标准库 re（变长 lookbehind 的脚本会编译失败并列入诊断）
- 命名组 (?<name>) -> (?P<name>)
- 替换串 $1 / $<name> / $& / $$ -> \\g<1> / \\g<name> / \\g<0> / $
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

try:  # 变长 lookbehind 等高级特性需要 regex 模块（JS 语法兼容）
    import regex as _rx
    _RX = _rx
    USING_REGEX_MODULE = True
except ImportError:  # pragma: no cover
    _RX = re
    USING_REGEX_MODULE = False

from .preset import RegexScript

_NAMED_GROUP_RE = re.compile(r"\(\?<(?![=!])(\w+)>")
_SLASH_WRAPPED_RE = re.compile(r"^/(.+)/([gimsuy]*)$", re.DOTALL)
_REPLACE_TOKEN_RE = re.compile(r"\$(?:\$|&|(\d{1,2})|<([^>$]+)>)")


class CompiledRegex:
    def __init__(self, script: RegexScript, pattern, is_global: bool, replacement: str):
        self.script = script
        self.pattern = pattern
        self.is_global = is_global
        self.replacement = replacement

    @property
    def name(self) -> str:
        return self.script.name


def _convert_named_groups(pattern: str) -> str:
    return _NAMED_GROUP_RE.sub(r"(?P<\1>", pattern)


def _convert_replacement(repl: str) -> str:
    def sub(m: "re.Match[str]") -> str:
        tok = m.group(0)
        if tok == "$$":
            return "$"
        if tok == "$&":
            return r"\g<0>"
        if m.group(1) is not None:
            return r"\g<%s>" % m.group(1)
        return r"\g<%s>" % m.group(2)

    return _REPLACE_TOKEN_RE.sub(sub, repl)


def _build_pattern(script: RegexScript) -> Tuple[Optional[object], bool, Optional[str]]:
    """返回 (compiled_pattern, is_global, error)。跳过条件在调用方处理。"""
    raw = script.find.strip()
    is_global = False
    flags = 0
    m = _SLASH_WRAPPED_RE.match(raw)
    if m:
        pattern = m.group(1)
        for ch in m.group(2):
            if ch == "g":
                is_global = True
            elif ch == "i":
                flags |= re.IGNORECASE
            elif ch == "m":
                flags |= re.MULTILINE
            elif ch == "s":
                flags |= re.DOTALL
    else:
        pattern = raw
    pattern = _convert_named_groups(pattern)
    try:
        return _RX.compile(pattern, flags), is_global, None
    except Exception as e:  # re.error / regex._regex_core.error
        return None, is_global, str(e)


def compile_script(script: RegexScript) -> Optional[CompiledRegex]:
    """跳过(不适用/禁用)与编译失败都返回 None；诊断用 diagnose()。"""
    if script.disabled or not script.affects_prompt:
        return None
    pattern, is_global, _err = _build_pattern(script)
    if pattern is None:
        return None
    return CompiledRegex(script, pattern, is_global,
                         _convert_replacement(script.replace))


def diagnose(scripts: List[RegexScript]) -> List[str]:
    """返回「适用于提示词但无法编译」的脚本名与原因（供 /preset info 展示）。"""
    out: List[str] = []
    for s in scripts:
        if s.disabled or not s.affects_prompt:
            continue
        _p, _g, err = _build_pattern(s)
        if err is not None:
            note = f"{s.name}（{err}）"
            if not USING_REGEX_MODULE:
                note += "［提示: 安装 regex 模块可支持 JS 变长断言］"
            out.append(note)
    return out


class PromptRegexEngine:
    """对提示词内消息执行预设自带正则脚本。"""

    def __init__(self, scripts: List[RegexScript]):
        self.compiled: List[CompiledRegex] = []
        for s in scripts:
            c = compile_script(s)
            if c is not None:
                self.compiled.append(c)

    def apply(self, text: str, role: str, depth: Optional[int] = None) -> str:
        """role: 'user' | 'assistant'；depth 为消息在历史中的深度（末尾为 0）。"""
        if not text or not self.compiled:
            return text
        placement = 1 if role == "user" else 2
        for c in self.compiled:
            if placement not in c.script.placement:
                continue
            if not self._depth_ok(c, depth):
                continue
            count = 0 if c.is_global else 1
            try:
                text = c.pattern.sub(c.replacement, text, count=count)
            except Exception:
                continue
        return text

    @staticmethod
    def _depth_ok(c: CompiledRegex, depth: Optional[int]) -> bool:
        mn, mx = c.script.min_depth, c.script.max_depth
        if mn in (None, "") and mx in (None, ""):
            return True
        if depth is None:
            return False
        mn_v = mn if isinstance(mn, int) else None
        mx_v = mx if isinstance(mx, int) else None
        if mn_v is not None and depth < mn_v:
            return False
        if mx_v is not None and depth > mx_v:
            return False
        return True


def compile_all(scripts: List[RegexScript]) -> PromptRegexEngine:
    return PromptRegexEngine(scripts)
