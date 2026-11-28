"""酒馆(SillyTavern)宏引擎。

以"最内层优先、反复迭代至收敛"的方式处理 {{...}} 宏，
与 SillyTavern 的宏展开行为保持一致（支持嵌套，如
{{setvar::a::{{getvar::b}}}}）。

未知宏保持原样（与酒馆行为一致），例如 {{xbgetvar::...}}。
"""

from __future__ import annotations

import random
import re
import time
from typing import Callable, Dict, List, Optional


# 内层宏匹配：不跨越 "{{" 的最短 "{{...}}"，保证先处理最内层
MACRO_RE = re.compile(r"\{\{(?:(?!\{\{).)*?\}\}", re.DOTALL)
COMMENT_RE = re.compile(r"^\{\{//", re.DOTALL)


class MacroEngine:
    """一次请求构建期间共享的宏状态（变量、身份、上下文摘要）。"""

    def __init__(
        self,
        *,
        char_name: str = "Assistant",
        user_name: str = "User",
        persona: str = "",
        last_user_message: str = "",
        last_char_message: str = "",
        rng: Optional[random.Random] = None,
    ) -> None:
        self.vars: Dict[str, str] = {}
        self.global_vars: Dict[str, str] = {}
        self.char_name = char_name
        self.user_name = user_name
        self.persona = persona
        self.last_user_message = last_user_message
        self.last_char_message = last_char_message
        self.rng = rng or random.Random()
        # {{pick}} 需要在同一会话内保持稳定，用稳定的 salt 参与种子
        self.pick_salt = ""
        self._pick_cache: Dict[str, str] = {}

    # ------------------------------------------------------------------
    def set_var(self, name: str, value: str) -> None:
        self.vars[name.strip()] = value

    def get_var(self, name: str) -> str:
        return self.vars.get(name.strip(), "")

    # ------------------------------------------------------------------
    def render(self, text: str, max_passes: int = 20) -> str:
        if not text:
            return text
        for _ in range(max_passes):
            result = MACRO_RE.sub(self._dispatch, text)
            if result == text:
                break
            text = result
        return text

    # ------------------------------------------------------------------
    def _dispatch(self, m: "re.Match[str]") -> str:
        body = m.group(0)
        inner = body[2:-2]  # 去掉两侧 {{
        if COMMENT_RE.match(body):
            return ""
        # setvar / getvar / var
        if inner.startswith("setvar::") or inner.startswith("setglobalvar::"):
            parts = inner.split("::", 2)
            if len(parts) == 3:
                _, name, value = parts
                value = value[1:] if value.startswith(" ") else value
                if inner.startswith("setglobalvar::"):
                    self.global_vars[name.strip()] = value
                else:
                    self.vars[name.strip()] = value
            return ""
        if inner.startswith("getvar::") or inner.startswith("var::"):
            name = inner.split("::", 1)[1]
            return self.vars.get(name.strip(), "")
        if inner.startswith("getglobalvar::"):
            name = inner.split("::", 1)[1]
            return self.global_vars.get(name.strip(), "")

        lower = inner.lower()
        handler = _SIMPLE_HANDLERS.get(lower)
        if handler:
            return handler(self)

        # 带参数宏
        for prefix, fn in _PARAM_HANDLERS:
            if lower.startswith(prefix):
                arg = inner[len(prefix):]
                return fn(self, arg)
        # 未知宏保持原样（酒馆同样保留未知宏）
        return body

    # ------------------------------------------------------------------
    def _macro_trim(self) -> str:
        # {{trim}} 占位删除，配合 _collapse_trim 处理周围空白
        return "\x00TRIM\x00"

    def _macro_user(self) -> str:
        return self.user_name

    def _macro_char(self) -> str:
        return self.char_name

    def _macro_persona(self) -> str:
        return self.persona

    def _macro_time(self) -> str:
        return time.strftime("%H:%M")

    def _macro_date(self) -> str:
        return time.strftime("%Y-%m-%d")

    def _macro_weekday(self) -> str:
        import datetime

        names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        return names[datetime.datetime.now().weekday()]

    def _macro_lastmessage(self) -> str:
        return self.last_char_message or self.last_user_message

    def _macro_lastusermessage(self) -> str:
        return self.last_user_message

    def _macro_lastcharmessage(self) -> str:
        return self.last_char_message

    # 带参数
    def _macro_random(self, arg: str) -> str:
        options = _split_options(arg)
        if not options:
            return ""
        chosen = self.rng.choice(options)
        return _expand_range(chosen, self.rng)

    def _macro_pick(self, arg: str) -> str:
        options = _split_options(arg)
        if not options:
            return ""
        key = arg
        if key in self._pick_cache:
            return self._pick_cache[key]
        idx = random.Random(f"{self.pick_salt}::{arg}").randrange(len(options))
        val = _expand_range(options[idx], self.rng)
        self._pick_cache[key] = val
        return val

    def _macro_roll(self, arg: str) -> str:
        m = re.match(r"^\s*(\d*)d(\d+)([+-]\d+)?\s*$", arg.strip())
        if not m:
            return ""
        count = int(m.group(1) or 1)
        sides = int(m.group(2))
        mod = int(m.group(3) or 0)
        rolls = [self.rng.randint(1, sides) for _ in range(max(1, min(count, 100)))]
        total = sum(rolls) + mod
        return str(total)

    def _macro_trimspaces(self, arg: str) -> str:
        return arg.strip()


def _split_options(arg: str) -> List[str]:
    if not arg:
        return []
    return [o for o in arg.split(",") if o != ""]


def _expand_range(option: str, rng: random.Random) -> str:
    m = re.match(r"^\s*(-?\d+)\s*[-~]\s*(-?\d+)\s*$", option)
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        if lo > hi:
            lo, hi = hi, lo
        return str(rng.randint(lo, hi))
    return option


_SIMPLE_HANDLERS: Dict[str, Callable[[MacroEngine], str]] = {
    "trim": lambda e: "\x00TRIM\x00",
    "user": MacroEngine._macro_user,
    "char": MacroEngine._macro_char,
    "persona": MacroEngine._macro_persona,
    "time": MacroEngine._macro_time,
    "date": MacroEngine._macro_date,
    "weekday": MacroEngine._macro_weekday,
    "lastmessage": MacroEngine._macro_lastmessage,
    "lastusermessage": MacroEngine._macro_lastusermessage,
    "lastcharmessage": MacroEngine._macro_lastcharmessage,
    # 常见但与本插件无关的宏 -> 直接消掉，避免残留
    "newline": lambda e: "\n",
    "noop": lambda e: "",
    "original": lambda e: "",
}

_PARAM_HANDLERS: List[tuple] = [
    ("random:", MacroEngine._macro_random),
    ("pick:", MacroEngine._macro_pick),
    ("roll:", MacroEngine._macro_roll),
    ("trimspaces:", MacroEngine._macro_trimspaces),
]


def finalize(text: str) -> str:
    """渲染后处理：落实 {{trim}} 占位符并清理多余空行。"""
    if "\x00TRIM\x00" in text:
        # {{trim}}：去掉其前后换行与缩进
        text = re.sub(r"[ \t]*\x00TRIM\x00[ \t]*", "", text)
        text = re.sub(r"\n[ \t]*\n[ \t]*(?=\n)", "\n", text)
    return text
