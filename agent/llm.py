from __future__ import annotations

import os

from . import ctx, prompts, ui
from .ui import Markdown
from .core import (
    CONVERSATION_TITLE,
    MODEL,
    MAX_CONTEXT_TOKENS,
    REASONING_EFFORT,
    REASONING_VERBOSE,
    REQUEST_TIMEOUT,
    SESSION_HEADER,
    client,
)
from .tools.registry import TOOLS

# ---------------- 核心循环 ----------------

# 前置思考是一次**独立请求**:它不参与主会话,只把用户输入转成结构化结果。
# 下面四个是它的预算/范围,和主循环无关;改它们不影响普通对话。
PRETHINK_TIMEOUT = float(os.environ.get("PRETHINK_TIMEOUT", "60"))
PRETHINK_MAX_TOKENS = int(os.environ.get("PRETHINK_MAX_TOKENS", "1200"))
PRETHINK_CONTEXT_MESSAGES = int(os.environ.get("PRETHINK_CONTEXT_MESSAGES", "12"))
PRETHINK_CONTEXT_CHARS = int(os.environ.get("PRETHINK_CONTEXT_CHARS", "1500"))
PRETHINK_INPUT_CHARS = int(os.environ.get("PRETHINK_INPUT_CHARS", "12000"))

# 所有对话请求共用的超时参数(见 core.REQUEST_TIMEOUT)。**必须显式传**:
# 不传就是 SDK 默认的 600 秒,一次卡死的请求会让整轮僵在那儿。
TIMEOUT_KW = {"timeout": REQUEST_TIMEOUT} if REQUEST_TIMEOUT > 0 else {}

# 用量**记在当前 agent 的上下文里**(见 ctx.py),不再是进程级的一份 ——
# 否则子 agent 和主 agent 的账会混在一起,连"该压谁的上下文"都判不出来。


def _record_usage(usage) -> None:
    """记录 API 返回的用量(流式要开 include_usage 才有)。记在**发这次请求的** agent 账上。"""
    if usage is None:
        return
    c = ctx.current()
    last, total = c.last_usage, c.total_usage
    # prompt_tokens 就是"这个 agent 现在的上下文有多大"
    last["prompt"] = getattr(usage, "prompt_tokens", 0) or 0
    last["completion"] = getattr(usage, "completion_tokens", 0) or 0
    last["cache_hit"] = getattr(usage, "prompt_cache_hit_tokens", 0) or 0
    # **未命中的那部分也要记**:它才是"这次请求有多少是全价"。
    # (API 可能不给这个字段,那就按 prompt - hit 算 —— 两者必有其一。)
    last["cache_miss"] = getattr(usage, "prompt_cache_miss_tokens", None)
    if last["cache_miss"] is None:
        last["cache_miss"] = max(0, last["prompt"] - last["cache_hit"])
    total["requests"] += 1
    total["completion"] += last["completion"]
    total["prompt"] += last["prompt"]
    total["cache_hit"] += last["cache_hit"]
    total["cache_miss"] += last["cache_miss"]
    if not c.is_sub and not c.usage_unreadable:
        # **每收到一次用量就落盘。** 一轮里可能调用多次工具、发多次请求;只在轮末写
        # 的话,中途崩溃/被强杀就丢掉这一轮的钱 —— 而成本账恰恰最需要覆盖这种时候。
        # 盘上那份这次没读出来时**不写** —— 否则会用内存里的零把旧账覆盖掉。
        try:
            from . import session
            session.save_usage(session.current_session_id(), total)
        except Exception:  # noqa: BLE001 - 记账失败不该影响对话
            pass


def active_model() -> str:
    """当前 agent 实际使用的模型:子 agent 派活时固定的,没设就用全局默认。"""
    return getattr(ctx.current(), "model", "") or MODEL


def active_effort() -> str:
    """当前 agent 实际使用的思考强度;空串 = 请求里不发送 reasoning_effort。"""
    return getattr(ctx.current(), "reasoning_effort", "") or REASONING_EFFORT


def context_limit() -> int:
    """当前 agent 的上下文窗口上限;子 agent 可按模型单独配置。"""
    override = getattr(ctx.current(), "context_limit", 0)
    return override if override else MAX_CONTEXT_TOKENS


def context_ratio() -> float:
    """**当前 agent** 最近一次请求的上下文占用比例(0~1),用于判断要不要自动压缩。

    每个 agent 要压的是自己的上下文,所以这个值必须跟着上下文走,不能是全局的一份。
    """
    limit = context_limit()
    if limit <= 0:
        return 0.0
    return ctx.current().last_usage.get("prompt", 0) / limit


def _cache_rate(prompt: int, hit: int) -> float:
    """缓存命中率(0~100)。命中数来自 API 的 prompt_cache_hit_tokens。"""
    return (hit / prompt * 100) if prompt else 0.0


def _in_out(u: dict) -> str:
    """输入那一截的写法:`输入 45,678(命中 43,210 / 94.6%)`。

    **只报百分比是不够的**:94.6% 可能是"45,678 里命中 43,210",也可能是"1,000 里命中 946" ——
    前者没省多少,后者是省了大头。绝对数一起给,才看得出这次到底花了多少。
    """
    p, h = u.get("prompt", 0), u.get("cache_hit", 0)
    if not p:
        return "输入 0"
    return f"输入 {p:,}(命中 {h:,} / {_cache_rate(p, h):.1f}%)"


def begin_turn() -> None:
    """记下本轮起点(在 run() 开头调一次),之后 _turn_usage() 就能给出这一轮的真实消耗。

    为什么不能只看最后一次请求:一轮里每调一次工具就多发一次请求,每次都要重发整个
    历史。用户问一句话触发了三次工具调用,那是四次请求 —— 只看最后那次,消耗被少算成
    四分之一,而且上下文越大、工具越多,少算得越离谱。
    """
    c = ctx.current()
    c.turn_start = dict(c.total_usage)


def _turn_usage() -> dict:
    """**当前 agent** 本轮至今的消耗(字段与 total_usage 相同)。"""
    c = ctx.current()
    return {k: c.total_usage.get(k, 0) - c.turn_start.get(k, 0) for k in c.total_usage}


def usage_line() -> str:
    """每轮结尾的一行摘要:当前上下文大小 + **本轮**消耗(还没有数据时返回空串)。

    两个口径刻意分开:
    - **上下文**:取最后一次请求的 prompt —— 那才是"现在的历史有多长",报本轮之和没意义
    - **其余**:一律报本轮 —— 缓存命中率、输出 token 都是"这一轮整体如何",只报最后一次
      会把中间几次工具调用白算进去的那部分漏掉
    """
    used = ctx.current().last_usage.get("prompt")
    if not used:
        return ""
    t = _turn_usage()
    limit = context_limit()
    pct = (used / limit * 100) if limit else 0.0
    return (f"上下文 {used:,}/{limit:,}({pct:.1f}%)"
            f" · 本轮 {t['requests']} 次请求"
            f" · {_in_out(t)}"
            f" · 输出 {t['completion']:,} tokens")


def usage_detail() -> str:
    """给 /tokens 用的用量:当前上下文 + **本轮**消耗 + 本会话累计。

    分三段是因为口径不同,混在一起最容易误读 —— 上下文是"现在有多大",本轮是"这句话
    花了多少",累计是"这个会话一共花了多少"。只报最后那次请求是没意义的:一轮里调了几次
    工具就有几次请求,每次都重发了整个历史。
    """
    c = ctx.current()
    if not c.last_usage.get("prompt") and not c.total_usage.get("requests"):
        return "(还没有用量数据)"
    lines = []
    if c.last_usage.get("prompt"):
        used = c.last_usage["prompt"]
        limit = context_limit()
        pct = (used / limit * 100) if limit else 0.0
        lines.append(f"上下文 {used:,}/{limit:,} tokens({pct:.1f}%)")
    else:
        # 重启后还没发过请求:累计账在盘上,但"现在上下文多大"确实不知道。
        lines.append("上下文:(重启后还没有新请求)")
    t = _turn_usage()
    if t["requests"]:
        lines.append(f"本轮:{t['requests']} 次请求,{_in_out(t)},"
                     f"输出 {t['completion']:,} tokens")
    ac, ar = c.total_usage["completion"], c.total_usage["requests"]
    lines.append(f"本会话:{ar} 次请求,{_in_out(c.total_usage)},"
                 f"累计输出 {ac:,} tokens")
    return "\n".join(lines)


def session_headers() -> dict[str, str]:
    """按配置给请求带会话标识头;**默认返回空 dict**。

    只有少数第三方网关要求这个(缺了会 400),它属于**兼容配置**,不是默认行为 ——
    DeepSeek 官方不需要。配了 SESSION_HEADER(填头名)才会带上。

    **不能缓存成常量**:`/switch` 会在运行中换掉会话 id(见 session.current_session_id)。
    子 agent 是另一段独立对话,加任务 id 后缀区分开 —— 共用主会话的 id 会让多个子 agent
    的路由与缓存互相干扰。
    """
    if not SESSION_HEADER:
        return {}
    from . import session          # 延迟导入:session 依赖 core,顶层导入容易成环
    sid = session.current_session_id()
    c = ctx.current()
    value = f"{sid}-{c.task_id}" if c.is_sub and c.task_id else sid
    return {SESSION_HEADER: value}


# 「这个会话已经要过标题了」。标题只在首轮请求上要,拿到后不再要 ——
# 否则没拿到标题的会话会每轮都让服务端等最多 5 秒。
_title_attempted: set[str] = set()


def reset_title_attempt(sid: str | None = None) -> None:
    """`/reset` 之后清掉标记,让新对话能重新生成标题。"""
    if sid is None:
        _title_attempted.clear()
    else:
        _title_attempted.discard(sid)


def _title_request() -> tuple[bool, str]:
    """这次请求要不要让官方顺带生成标题。返回 (要不要, 记在哪个会话上)。"""
    if not CONVERSATION_TITLE:
        return False, ""
    c = ctx.current()
    if c.is_sub:                       # 子 agent 是任务,不需要会话标题
        return False, ""
    from . import session
    sid = session.current_session_id()
    if sid in _title_attempted or session.session_title(sid):
        return False, ""
    # 标记要等请求**真的跑完**再记(见 stream_model)—— 请求失败/被打断不该算「要过了」,
    # 否则一次网络抖动就把这个会话唯一一次官方标题用掉了。
    return True, sid


def _chunk_title(obj) -> str:
    """从 chunk/delta 里取标题。SDK 的模型可能把未知字段放进 model_extra。"""
    value = getattr(obj, "title", None)
    if not value:
        extra = getattr(obj, "model_extra", None) or {}
        value = extra.get("title")
    if isinstance(value, str):
        return " ".join(value.split())[:60]
    return ""


def _reasoning_of(delta) -> str:
    """取这一帧里的思考文本。

    不同网关放的字段名不一样:DeepSeek / vLLM 用 reasoning_content,
    OpenRouter 风格用 reasoning,结构化时还有 reasoning_details,个别网关用
    thinking。都认 —— 否则换个网关,思考就静默消失了。
    """
    extra = getattr(delta, "model_extra", None) or {}
    for name in ("reasoning_content", "reasoning", "thinking"):
        value = getattr(delta, name, None)
        if value is None:
            value = extra.get(name)
        if isinstance(value, str) and value:
            return value
    details = getattr(delta, "reasoning_details", None) or extra.get("reasoning_details")
    if isinstance(details, list):
        parts = [part.get("text", "") for part in details if isinstance(part, dict)]
        joined = "".join(p for p in parts if isinstance(p, str))
        if joined:
            return joined
    return ""


def _content_text(content) -> str:
    """消息 content 的纯文本视图。图片等多段内容只取文字段,不带上 data URL。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif part.get("type") == "image_url":
                parts.append("[图片]")
        return "\n".join(p for p in parts if p)
    return "" if content is None else str(content)


def _prethink_transcript(messages: list[dict]) -> str:
    """给前置思考器看的一小段最近对话。

    **不能把整段主会话原样塞进去**:主会话里有系统提示词、工具结果、图片,全发一遍
    等于让前置思考也付一次全价上下文。它只需要理解「刚才在聊什么」,所以只取最近的
    用户/助手消息,并逐条截断。
    """
    from . import session as _session
    # 程序插进对话的消息(长期记忆、压缩摘要、子 agent 通报)不是用户说的话 ——
    # 不排除的话,前置思考会把整段记忆当成"用户刚说的"来理解当前请求。
    recent = [m for m in messages
              if m.get("role") in ("user", "assistant")
              and not _session.is_system_message(m)]
    if PRETHINK_CONTEXT_MESSAGES > 0:
        recent = recent[-PRETHINK_CONTEXT_MESSAGES:]
    lines = []
    for m in recent:
        text = _content_text(m.get("content")).strip()
        if not text:
            continue
        if len(text) > PRETHINK_CONTEXT_CHARS:
            text = text[:PRETHINK_CONTEXT_CHARS] + "…(已截断)"
        who = "用户" if m.get("role") == "user" else "助手"
        lines.append(f"{who}: {text}")
    return "\n\n".join(lines) if lines else "(没有更早的对话)"


def prethink(user_input: str, messages: list[dict]) -> str:
    """独立的前置思考调用:把用户输入转成结构化结果。

    **它不参与主会话**:不传 tools、不写 messages、不落盘;结果由调用方替换用户原始
    输入,主 agent 只看到结构化结果。失败返回空串,调用方回退到原始输入 —— 前置思考
    失败不能挡住对话。
    """
    transcript = _prethink_transcript(messages)
    raw = user_input
    if len(raw) > PRETHINK_INPUT_CHARS:
        raw = raw[:PRETHINK_INPUT_CHARS] + "\n\n(输入过长,以上是截断后的部分)"
    try:
        prethink_req = {
            "model": active_model(),
            "messages": [
                {"role": "system", "content": prompts.load("prethink_instruction")},
                {"role": "user", "content": prompts.load(
                    "prethink_input", transcript=transcript, user_input=raw)},
            ],
            "max_tokens": PRETHINK_MAX_TOKENS,
            "timeout": PRETHINK_TIMEOUT,
            "extra_headers": session_headers(),
        }
        effort = active_effort()
        if effort:
            prethink_req["reasoning_effort"] = effort
        resp = client.chat.completions.create(**prethink_req)
        _record_usage(getattr(resp, "usage", None))
        text = (resp.choices[0].message.content or "").strip()
    except Exception:  # noqa: BLE001 - 前置思考失败不能挡住主会话
        return ""
    if text and not text.lstrip().startswith("# 前置思考结果"):
        text = "# 前置思考结果\n\n" + text
    return text


def stream_model(messages: list[dict]) -> tuple[str, list[dict], str]:
    """流式调用模型:实时显示思考(reasoning_content),返回 (正文, tool_calls, 思考文本)。

    - 模型有思考就显示(暗色斜体),没有就自然跳过 —— 自适应,无需开关。
      固定输入行模式下由 ui.ReasoningStream 在输入行上方逐行就地刷新:每个写入都
      以换行收尾,`你 >` 不会被粘到半句话后面。
    - 思考文本会**随 assistant 消息回传**(见 run())。DeepSeek V4 规则:请求携带 tools 时,
      历史所有轮的 reasoning_content 必须完整回传,否则 API 返回 400;
      (旧模型如 deepseek-reasoner 规则相反、不该回传 —— 将来若换非 DeepSeek 提供方需注意区分。)
    - 正文在真终端上**边到边流式渲染**(见 ui.MarkdownStream);管道/重定向/测试仍然
      攒完整段再交给调用方渲染。真正留在 scrollback 里的永远是一次完整的 Markdown,
      流式只是让人别盯着空屏等。
    - tool_calls 在流式下是分片到达的,按 index 合并 id / name / arguments。
    """
    content_parts: list[str] = []
    reason_parts: list[str] = []
    tool_slots: dict[int, dict] = {}   # index -> {"id","type","function":{"name","arguments"}}
    console = ctx.out()
    md = ui.MarkdownStream(console)
    # 思考正文的屏幕输出单独一层:逐行模式下逐字打,固定输入行模式下逐行就地重写
    # (直接 end="" 会把 `你 >` 粘在半句话后面,见 ui.ReasoningStream)。
    reason = ui.ReasoningStream(console, verbose=REASONING_VERBOSE)

    want_title, title_sid = _title_request()
    request = {
        "model": active_model(), "messages": messages, "tools": TOOLS, "stream": True,
        "stream_options": {"include_usage": True},  # 让末尾那一帧带上 token 用量
        "extra_headers": session_headers(),         # 配了才带,默认空
        **TIMEOUT_KW,
    }
    effort = active_effort()
    if effort:
        request["reasoning_effort"] = effort
    if want_title:
        # 官方在**首轮回答时顺带生成**标题,不额外计费,也不用多一次请求。
        # 第三方网关未必认这个字段,所以默认只在官方基址上开(auto)。
        request["extra_body"] = {"title": {"enabled": True}}
    stream = client.chat.completions.create(**request)
    try:
        for chunk in stream:
            # 跨线程取消(见 ctx.cancel_requested)。每帧检查一次 —— 流在等下一帧时
            # 卡在 HTTP 读里,和键盘中断一样只能等它回来;但至少不会把这一帧之后的内容
            # 继续画完、再接着调工具。
            if ctx.cancel_requested():
                try:
                    stream.close()
                except Exception:  # noqa: BLE001 - 关不掉就算了,下面照样抛中断
                    pass
                raise KeyboardInterrupt
            _record_usage(getattr(chunk, "usage", None))
            if want_title:
                # 流式下标题在最后一个 chunk 的 delta.title;也兼容顶层的 title。
                title = _chunk_title(chunk)
                if not title and getattr(chunk, "choices", None):
                    title = _chunk_title(chunk.choices[0].delta)
                if title:
                    from . import session
                    session.set_session_title(title_sid, title)
                    want_title = False
            if not getattr(chunk, "choices", None):  # 纯用量帧等没有 choices 的 chunk
                continue
            delta = chunk.choices[0].delta
            rc = _reasoning_of(delta)
            if rc:
                reason_parts.append(rc)
                reason.feed(rc)
            if delta.content:
                reason.finish()
                content_parts.append(delta.content)
                md.feed(delta.content)
            for tcd in (delta.tool_calls or []):
                idx = tcd.index
                if idx is None:
                    # 提供方没给 index 时不能一律并到 0 —— 那会把并行的多个工具调用
                    # 合成一个。改用"带 id 视为新的一次调用、否则续写最后一个"来定位。
                    if getattr(tcd, "id", None):
                        idx = len(tool_slots)
                    elif tool_slots:
                        idx = max(tool_slots)
                    else:
                        idx = 0
                slot = tool_slots.setdefault(
                    idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if getattr(tcd, "id", None):
                    slot["id"] = tcd.id
                fn = getattr(tcd, "function", None)
                if fn is not None:
                    if getattr(fn, "name", None):
                        slot["function"]["name"] = fn.name
                    if getattr(fn, "arguments", None):
                        slot["function"]["arguments"] += fn.arguments
    except BaseException:
        # 中途被打断/网络断:把已经收到的正文留在屏幕上,再把中断原样交上去。
        # 不这么做的话,用户看到的是 live 区消失、正文一个字都不剩。
        try:
            reason.finish()
        finally:
            md.abort()          # 换行失败也要收掉 Live(光标/重定向不能泄漏)
        raise
    reason.finish()
    md.finish()

    # 流正常跑完还没拿到标题,才算「这次要过了」:服务器没给(拒答/网关不认这个字段)
    # 就别每轮再等那 5 秒。中途抛异常则走不到这里,下一轮还能再要。
    if want_title:
        _title_attempted.add(title_sid)

    tool_calls = [tool_slots[i] for i in sorted(tool_slots)]
    content = "".join(content_parts)

    # **已经正式打过的正文要记下来**,cli 渲染最终答复时对一眼就不再打第二遍。
    # 只在「真的打出去了」时记:流式失败(live 起不来)时仍是空串,由 cli 正常渲染。
    ctx.current().streamed_reply = content if md.final_printed else ""

    # 这一轮**还要继续调工具**时,它说的那几句话也当场打出来 —— 通常是"我先看看这个文件"
    # 这类过程说明。原来这些话是隐形的:run() 只在最后一轮 return content,中间轮只把
    # content 存进 messages,而 cli 只渲染最终 reply —— 于是用户只能靠事后重放才看得到。
    # 既然就在上下文里,没道理不显示。(最后一轮不打,那个由 cli 用它自己的样式渲染。)
    # 流式已经打过的不再重复;非终端(管道/重定向/测试)照旧在这里一次性打出来。
    if tool_calls and content.strip() and not md.final_printed:
        console.print("AI >", style="bold green", markup=False)
        console.print(Markdown(content.strip()))

    return content, tool_calls, "".join(reason_parts)

