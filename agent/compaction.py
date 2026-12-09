"""上下文压缩的预算与兜底 —— **保证任何一次请求都压得进窗口**。

压缩不能建立在「先发一次可能本来就超限的请求」上:历史里只要有一条超大工具结果,
压缩请求自己就会 400,历史原样不动、下一轮再失败,会话只能 /new。这里的收缩全部是
**本地、确定性**的,不调用模型,所以永远能成功;模型摘要只是在收缩后的有界输入上
做的一次 best-effort 尝试 —— 它失败时用规则摘要接手,而不是把会话留在原地。
"""
from __future__ import annotations

import json
import os

from . import session as _session

# 摘要输出上限;和预留一起从窗口里扣掉,剩下的才是能喂给摘要器的历史。
COMPACT_MAX_TOKENS = int(os.environ.get("COMPACT_MAX_TOKENS", "2000"))
# 预留:摘要输出 + 一点余量。工具 schema 不在这里 —— 它只在真的带 tools 时才扣,
# 而且是发送前的最后一道检查(见 loop.compact),不该让收缩为了一个可能不用的东西变小。
COMPACT_RESERVE_TOKENS = int(os.environ.get("COMPACT_RESERVE_TOKENS", "6000"))

# 摘要输入里至少给最后几条消息留位置 —— 刚拿到的东西别还没用上就被压掉。
KEEP_RECENT = 4
# 最近几条工具结果保持完整;更早的替换成占位符。
KEEP_TOOL_RESULTS = 4


# 一张图给一个固定预算。按 data URL 的长度算会把一张截图估成几十万 token,
# 让本地触发阈值每轮都误报;而实际视觉 token 只有几百到几千。
IMAGE_TOKENS = 2000


def _text_tokens(text: str) -> int:
    """粗估 token 数。**宁可估多**,估少会让压缩请求自己超限。

    ASCII 按 4 字符 1 token(代码/英文的经验值);**每个非 ASCII 字符按 1 token** ——
    中文、全角标点、西里尔、emoji 都走保守值,别只认 U+4E00~U+9FFF。中英混排时
    分别计算,不能因为有一行中文就把整段英文也按 1 字 1 token 估(那会过度收缩)。
    """
    if not text:
        return 0
    if text.isascii():
        return len(text) // 4 + 1
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    return non_ascii + (len(text) - non_ascii) // 4 + 1


def _content_tokens(parts: list) -> int:
    """多段 content(图片/文本)的 token 估算。

    图片按固定预算算,不按 data URL 的长度 —— 否则一张截图会被估成几十万 token,
    本地触发阈值每轮都误报。也不 json.dumps 整个结构,避免每步复制几 MB 的 base64。
    """
    total = 0
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "image_url":
            total += IMAGE_TOKENS
        elif isinstance(part, dict) and part.get("type") == "text":
            total += _text_tokens(part.get("text") or "")
        else:
            total += _text_tokens(json.dumps(part, ensure_ascii=False))
    return total


def estimate_messages(messages: list[dict] | None) -> int:
    """估一段历史会占多少 token(含 reasoning 和工具调用参数 —— 它们都要回传)。"""
    total = 0
    for m in messages or []:
        total += 4                                   # 每条消息的角色/格式开销
        content = m.get("content")
        if isinstance(content, str):
            total += _text_tokens(content)
        elif isinstance(content, list):
            total += _content_tokens(content)
        elif content is not None:
            total += _text_tokens(json.dumps(content, ensure_ascii=False))
        total += _text_tokens(m.get("reasoning_content") or "")
        for call in (m.get("tool_calls") or []):
            fn = call.get("function") or {}
            total += _text_tokens(fn.get("name") or "")
            total += _text_tokens(fn.get("arguments") or "")
    return total


def estimate_payload(value) -> int:
    """估一个结构化对象(如工具 schema)序列化后的 token。"""
    return _text_tokens(json.dumps(value, ensure_ascii=False))


def mask_old_tool_outputs(messages: list[dict],
                          keep_last: int = KEEP_TOOL_RESULTS) -> tuple[list[dict], bool]:
    """把较早的工具结果换成占位符 —— 不调用模型,也**不拆 tool 配对**。

    配对关系(assistant.tool_calls ↔ role=tool)原样保留,只动内容;这样历史仍然合法。
    最近 `keep_last` 条保持完整,别把眼下正要用的结果摘掉。
    """
    positions = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    keep = set(positions[-keep_last:]) if keep_last > 0 else set()
    out: list[dict] = []
    changed = False
    for i, m in enumerate(messages):
        content = m.get("content")
        if (i not in keep and m.get("role") == "tool"
                and isinstance(content, str) and len(content) > 200):
            out.append({**m, "content": f"[工具输出已省略:{len(content):,} 字]"})
            changed = True
        else:
            out.append(m)
    return out, changed


def _truncate_long(messages: list[dict], limit: int) -> tuple[list[dict], bool]:
    """把每条消息的正文/工具参数截到 `limit`,并说明藏了多少。"""
    out: list[dict] = []
    changed = False
    for m in messages:
        current = m
        content = current.get("content")
        if isinstance(content, str) and len(content) > limit:
            current = {**current, "content": content[:limit]
                       + f"\n…(已省略 {len(content) - limit:,} 字)"}
            changed = True
        calls = current.get("tool_calls")
        if calls:
            touched = False
            new_calls = []
            for call in calls:
                fn = call.get("function") or {}
                args = fn.get("arguments") or ""
                if len(args) > limit:
                    # 换成**合法 JSON**的占位:历史里出现畸形 arguments 没有必要冒风险。
                    fn = {**fn, "arguments": json.dumps(
                        {"_truncated": f"参数原有 {len(args):,} 字,压缩时省略"},
                        ensure_ascii=False)}
                    call = {**call, "function": fn}
                    touched = True
                new_calls.append(call)
            if touched:
                current = {**current, "tool_calls": new_calls}
                changed = True
        out.append(current)
    return out, changed


def shrink(messages: list[dict], budget: int,
           keep_recent: int = KEEP_RECENT) -> tuple[list[dict], bool]:
    """把历史压到 `budget` token 以内。返回 (新历史, 有没有动过)。

    顺序刻意是「损失从小到大」:先摘旧工具输出,再截长消息,最后才丢整段对话。
    切的时候只切在 user 消息边界 —— assistant(tool_calls) 和它的 tool 结果必须
    待在同一段里,拆开会让下一次请求 400。
    """
    work = list(messages)
    changed = False
    if estimate_messages(work) <= budget:
        return work, False

    work, did = mask_old_tool_outputs(work)
    changed = changed or did
    if estimate_messages(work) <= budget:
        return work, changed

    per = max(2000, min(8000, budget // max(4, len(work))))
    work, did = _truncate_long(work, per)
    changed = changed or did

    keep_n = max(1, keep_recent)
    while estimate_messages(work) > budget and len(work) > keep_n + 1:
        # **从 2 开始找。** 索引 1 已经是 user 时,切在 1 等于没切(列表长度不变),
        # 会死循环 —— 上一次压缩后的历史恰好就是「摘要(user) + 尾巴(user)」这种形状。
        cut = next((i for i in range(2, len(work) - keep_n)
                    if work[i].get("role") == "user"), None)
        if cut is None:
            break
        work = [work[0]] + work[cut:]
        changed = True

    if estimate_messages(work) > budget:
        # 走到这儿说明单条消息自己就比预算大:只能把每条再压到均分额度。
        # 均分只是起点 —— 截断后还超就继续收紧,直到放下或到下限(消息本身的开销)。
        hard = max(100, budget // max(1, len(work)))
        while True:
            work, _ = _truncate_long(work, hard)
            changed = True
            if estimate_messages(work) <= budget or hard <= 100:
                break
            hard = max(100, hard * 3 // 4)
    return work, changed


def _one_line(text, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) > limit:
        return text[:limit] + f"…(另 {len(text) - limit:,} 字)"
    return text


def digest(messages: list[dict], limit_chars: int = 8000) -> str:
    """模型摘要失败时的**规则摘要**:用户说了什么、调过哪些工具、工具结果的开头。

    它一定成功(纯本地)。不如模型摘要通顺,但足以让会话继续,而不是把用户逼到 /new。
    """
    lines: list[str] = []
    for m in messages:
        role = m.get("role")
        # 程序插进对话的记忆/通报不是用户说的话,别在摘要里标成「用户:」。
        if _session.is_system_message(m):
            continue
        if role == "user":
            content = m.get("content")
            said = ("[图片/附件]" if isinstance(content, list)
                    else _one_line(content, 300))
            if said:
                lines.append(f"- 用户:{said}")
        elif role == "assistant":
            content = m.get("content")
            said = ("[图片/附件]" if isinstance(content, list)
                    else _one_line(content, 300))
            if said:
                lines.append(f"- 助手:{said}")
            for call in (m.get("tool_calls") or []):
                fn = call.get("function") or {}
                lines.append(f"- 调用 {fn.get('name') or '?'}"
                             f"({_one_line(fn.get('arguments'), 200)})")
        elif role == "tool":
            content = m.get("content")
            if isinstance(content, str) and content.strip():
                lines.append(f"- 工具结果:{_one_line(content, 200)}")
    text = "\n".join(lines)
    if len(text) > limit_chars:
        text = text[:limit_chars] + f"\n…(还有 {len(text) - limit_chars:,} 字省略)"
    return text
