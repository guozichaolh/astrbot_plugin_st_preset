"""模型输出 -> 聊天平台展示文本清洗器。

酒馆预设假设有 SillyTavern 前端渲染（HTML 面板、<game> 包裹、思维链折叠等），
QQ/微信等平台无法渲染这些内容。此清洗器只影响展示（result_chain），
不影响写进会话历史的原始文本（保证下一轮正则脚本仍按酒馆语义处理）。
"""

from __future__ import annotations

import re

# 思维链/推理块（含变体标签）
THINK_BLOCK_RE = re.compile(
    r"<(?:think|thinking|think_nya|report_nya|thought|os)~?>[\s\S]*?</(?:think|thinking|think_nya|report_nya|thought|os)~?>",
    re.IGNORECASE,
)
THINK_BLOCK_RE2 = re.compile(
    r"<(?:think|thinking|think_nya|report_nya)~?>[\s\S]*$",  # 未闭合的思考块（截断）
    re.IGNORECASE,
)
HTML_FENCE_RE = re.compile(r"```html[\s\S]*?```", re.IGNORECASE)
HTML_DOC_RE = re.compile(r"<!DOCTYPE[\s\S]*?</html>", re.IGNORECASE)

# 解包标签（保留内部正文）—— Spec 仅要求 <game> 解包
UNWRAP_TAGS_DEFAULT = ["game"]

# 整块删除的非正文标签（Spec 清单：思考类在 THINK_BLOCK_RE 中另行处理）
STRIP_BLOCKS_DEFAULT = [
    "SUOT", "Interleaving", "disclaimer", "Reference_Example",
    "comment", "summary", "options", "small", "Interactive",
]


def _unwrap_tag(text: str, tag: str, header: str = "") -> str:
    pat = re.compile(
        rf"<\s*{re.escape(tag)}(\s[^>]*)?\s*>([\s\S]*?)<\s*/\s*{re.escape(tag)}\s*>",
        re.IGNORECASE,
    )

    def rep(m: "re.Match[str]") -> str:
        inner = m.group(2).strip()
        if not inner:
            return ""
        return f"{header}{inner}{header}" if header else inner

    return pat.sub(rep, text)


def _strip_block_tag(text: str, tag: str) -> str:
    return re.sub(
        rf"<\s*{re.escape(tag)}(\s[^>]*)?\s*>[\s\S]*?<\s*/\s*{re.escape(tag)}\s*>",
        "",
        text,
        flags=re.IGNORECASE,
    )


def clean_for_display(
    text: str,
    *,
    strip_think: bool = True,
    strip_html_panels: bool = True,
    unwrap_tags: list | None = None,
    strip_blocks: list | None = None,
    summary_header: str = "\n【小结】\n",
    max_blank_lines: int = 2,
) -> str:
    if not text:
        return text
    out = text

    if strip_html_panels:
        out = HTML_FENCE_RE.sub("", out)
        out = HTML_DOC_RE.sub("", out)

    if strip_think:
        out = THINK_BLOCK_RE.sub("", out)
        out = THINK_BLOCK_RE2.sub("", out)

    tags = unwrap_tags if unwrap_tags is not None else UNWRAP_TAGS_DEFAULT
    for tag in tags:
        out = _unwrap_tag(out, tag)

    for tag in (strip_blocks if strip_blocks is not None else STRIP_BLOCKS_DEFAULT):
        out = _strip_block_tag(out, tag)

    # 残留的孤立标签清理
    out = re.sub(
        r"</?\s*(?:game|summary|options|small|background|SUOT|Interleaving|disclaimer|Reference_Example|comment)\s*>",
        "", out, flags=re.IGNORECASE)

    if max_blank_lines >= 0:
        pat = r"\n{%d,}" % (max_blank_lines + 1)
        out = re.sub(pat, "\n" * max_blank_lines, out)
    out = out.strip()
    if not out:
        # 清洗兜底：全部内容是思维链/面板时不能返回空串（QQ 发送会报错）
        return "（此轮无正文内容：思维链/面板内容已折叠）"
    return out
