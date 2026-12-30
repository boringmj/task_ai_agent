from __future__ import annotations

from . import compaction, ctx, memory_history, prompts, session, snapshot, ui
from .core import (
    AUTO_COMPACT_RATIO,
    MAX_CONTEXT_TOKENS,
    MAX_STEPS,
    PRETHINK,
    PRETHINK_VERBOSE,
    cap_tool_result,
    client,
)
from .llm import (_record_usage, stream_model, context_ratio, begin_turn,
                  session_headers, prethink, active_model, active_effort)
from .tools.media import inject_pending_images
from .tools.net import reset_turn_searches
from .tools.registry import TOOLS, dispatch, dispatch_interruptibly, is_long_running

_TOOLS_TOKENS: int | None = None


def _context_limit() -> int:
    """当前 agent 的上下文窗口上限;子 agent 按模型可单独覆盖。"""
    override = getattr(ctx.current(), "context_limit", 0)
    return override if override else MAX_CONTEXT_TOKENS


def _tool_schema_tokens() -> int:
    """工具 schema 自己占多少 —— 算预算时必须扣掉,否则压缩请求会「看起来没超」。"""
    global _TOOLS_TOKENS
    if _TOOLS_TOKENS is None:
        _TOOLS_TOKENS = compaction.estimate_payload(TOOLS)
    return _TOOLS_TOKENS


def compact(messages: list[dict], keep_recent: int = 0) -> str:
    """把较早的对话压成一段摘要、替换掉那段历史 —— 释放上下文。

    **先收缩,再摘要。** 摘要请求本身也可能超窗口(历史里有一条超大工具结果时必超),
    所以先把喂给它的历史按 token 预算确定性压到窗口以内;这一层不调模型、不会失败。
    模型摘要失败时用规则摘要接手 —— 压缩的目标是「让会话能继续」,不是「必须调通一次
    模型」,不能把用户卡在 /new 前。

    省 token 的关键:历史还宽裕时带同一套 tools,前缀与刚才的对话一致,能命中 DeepSeek
    的前缀缓存(实测:带 tools 命中 6912 tokens,不带则 0)。收缩过的历史已经紧张,
    这时反而要**去掉 tools**,既省 schema 也免得它跑去调工具。

    keep_recent > 0 时尾部保留若干条消息不动(自动压缩用,免得把刚拿到的工具结果压掉)。
    """
    head_start = 0
    while head_start < len(messages) and messages[head_start].get("role") == "system":
        head_start += 1                      # 开头的 system prompt 始终保留(长期记忆在对话里,见下)
    cut = len(messages)
    if keep_recent > 0:
        cut = max(head_start, len(messages) - keep_recent)
        while cut > head_start and messages[cut].get("role") != "user":
            cut -= 1                         # 往前挪到 user 消息,别把 assistant/tool 配对拆开
    head, tail = messages[head_start:cut], messages[cut:]
    if len(head) < 2:
        if keep_recent > 0:
            # **只有一轮对话时,keep_recent 会把 head 削空。** 自动压缩不能因此放弃 ——
            # 那就退一步压全部,否则超窗的请求永远等不到压缩。
            return compact(messages, keep_recent=0)
        return "对话过短, 无法压缩。"

    instruction = prompts.load("compact_instruction")
    instruction_tokens = compaction.estimate_messages(
        [{"role": "user", "content": instruction}])
    # 预算 = 窗口 - 预留 - 指令。**先算预算再决定喂多少**,顺序反了的话压缩请求自己
    # 就可能超限。工具 schema 不在这里扣,它只在真的带 tools 时由下面单独检查。
    limit = _context_limit()
    if limit <= 0:
        budget = 10 ** 9                     # 没配上限 = 不收缩
    else:
        budget = max(2000, limit
                     - compaction.COMPACT_RESERVE_TOKENS - instruction_tokens)
    bounded, shrunk = compaction.shrink(
        head, budget, keep_recent=max(compaction.KEEP_RECENT, keep_recent))
    req = bounded + [{"role": "user", "content": instruction}]

    # 带 tools 的条件:历史本来就得下(没收缩),并且加上 schema 仍留有余量。
    # 收缩过 = 已经到窗口边缘:不带 tools,既省 schema 也避免它跑去调工具。
    room = (limit <= 0
            or compaction.estimate_messages(req) + _tool_schema_tokens()
            <= limit * 0.95)
    use_tools = (not shrunk) and room

    def ask(with_tools: bool) -> str:
        # **这里不套 REQUEST_TIMEOUT。** 压缩是非流式调用,那个值在流式下是「多久
        # 没收到数据算断」,在这里会变成整次请求的硬上限 —— 大上下文压缩很容易被
        # 120 秒切断。留给 SDK 默认(600 秒)。
        kwargs = {"tools": TOOLS} if with_tools else {}
        req_extra = {"model": active_model(), "messages": req,
                     "max_tokens": compaction.COMPACT_MAX_TOKENS,
                     "extra_headers": session_headers()}
        effort = active_effort()
        if effort:
            req_extra["reasoning_effort"] = effort
        resp = client.chat.completions.create(**req_extra, **kwargs)
        # 压缩也要花钱 —— 不记账的话「本会话花了多少」永远少这一块。
        _record_usage(getattr(resp, "usage", None))
        return (resp.choices[0].message.content or "").strip()

    summary = ""
    error = ""
    try:
        summary = ask(use_tools)
        if not summary and use_tools:        # 模型跑去调工具了 —— 退一步,不带 tools 再试一次
            summary = ask(False)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        if use_tools:                        # 带 tools 失败也不代表这次请求没救
            try:
                summary = ask(False)
                error = ""
            except Exception as exc2:  # noqa: BLE001
                error = f"{type(exc2).__name__}: {exc2}"

    used_fallback = False
    if not summary:
        if not error:
            error = "模型没有返回文本"
        # **只在历史确实被收缩过(或错误明说 context)时才动历史。** 一次临时的
        # 503/限流不该把一整场对话换成有损摘要 —— 那种情况原样留着,下次还能再压。
        if shrunk or "context" in error.lower():
            # 历史已经收缩到窗口以内,规则摘要一定写得出来;保留原历史只会让下一轮
            # 再失败一次,把用户逼到 /new。
            summary = "（模型摘要不可用,以下按规则生成）\n" + compaction.digest(bounded)
            used_fallback = True
        else:
            return f"压缩失败:{error}。历史没有改动,可以稍后重试。"

    # **压缩会把历史里那份冻结的长期记忆摘要掉。** 正好在那一刻把当前记忆补回去 ——
    # 这时前缀本来就已经被压缩打断了,补进去不额外付出缓存代价。子 agent 不掺和:
    # 它的记忆在自己的系统前缀里,不在会话历史里。
    removed_memory = (not ctx.current().is_sub
                      and memory_history.has_memory_message(head))
    memory_msg = memory_history.update_message() if removed_memory else None
    if removed_memory:
        memory_history.mark_seen(session.current_session_id())

    # 以 user 身份进对话,但**打上系统前缀** —— 否则重放时屏幕上会冒出一行
    # "你 > (以上对话已压缩…",像是用户自己说了这句话(见 session.SYSTEM_TAG)。
    replacement = [{
        "role": "user",
        "content": session_tag() + " " + prompts.load("compact_summary", summary=summary),
    }]
    if memory_msg is not None:
        replacement.append(memory_msg)
    messages[head_start:] = replacement + tail
    note = f"已压缩上下文: {len(head)} 条消息 → 1 条摘要({len(summary)} 字)"
    if shrunk:
        note += ";摘要前已裁掉旧工具输出或超长消息"
    if used_fallback:
        note += f";模型摘要失败({error}),已用规则摘要兜底"
    return note


def session_tag() -> str:
    """程序插进对话的消息统一带的那个前缀(定义在 session 层,别各写各的)。"""
    from . import session
    return session.SYSTEM_TAG


def _persist(msg: dict) -> None:
    """**产生一条就落一条。** 主 agent 和子 agent 走的是同一个循环,落盘位置按当前上下文分。

    为什么要逐条而不是"这一轮完了整体写一次":
      · 一轮里可能有几十次工具调用、跑好几分钟。整体写意味着**中途崩溃/被打断就全丢**,
        而中途被打断是常态(用户按 Ctrl+C、进程被杀、网络断)。
      · 用户按 Ctrl+C 想留下的是"已经发生过的",不是"什么都没有"。整体写把这两者绑死在一起了。

    落盘失败一律吞掉 —— 存不下不该打断对话(session 那边也是这个口径)。
    """
    c = ctx.current()
    try:
        if c.is_sub:
            from . import tasks
            tasks.append_message(c.task_id, msg)
        else:
            from . import session
            session.append_messages([msg], session.current_session_id())
    except Exception:  # noqa: BLE001 - 持久化失败不该影响对话
        pass


def _persist_rewrite(messages: list[dict]) -> None:
    """整体重写。**只在历史被改写过时用**(如自动压缩把前半段换成了摘要)——
    那种情况下追加会把"压缩前"和"压缩后"的消息混在一个文件里。"""
    c = ctx.current()
    try:
        if c.is_sub:
            from . import tasks
            tasks.rewrite_messages(c.task_id, messages)
        else:
            from . import session
            session.rewrite_session(messages, session.current_session_id())
    except Exception:  # noqa: BLE001
        pass


def _inject_notices(messages: list[dict]) -> None:
    """把后台子 agent 跑完的通报插进主 agent 的对话。

    **插在每一步的开头,不能随便什么时候插。** 主 agent 的历史里,
    `assistant(带 tool_calls)` 后面必须**紧跟**它的 tool 结果 —— 中间插一条 user
    进去,那个历史就是非法的,下一次请求直接 400。子 agent 是在**另一个线程**里跑完的,
    它随时可能来插一脚;所以不是"来了就写",而是**排进队列、由主 agent 在安全点自取**。
    代价是最多等一步(那一步通常就是一次工具调用),换来的是历史永远是合法的。

    **以 user 身份发,但要写明这不是用户打的字。** 用 user 是因为它确实是给主 agent 的
    一条新输入(该被当成待办去处理,而不是一段参考信息);写明来源是因为不写的话,
    主 agent 会以为用户刚说了句话,可能去回应一个根本不在场的人。
    """
    if ctx.current().is_sub:
        return                      # 子 agent 不该收别的子 agent 的通报
    from . import tasks
    for t in tasks.needs_attention():
        # 已经交给主 agent 过的就不再重复打扰(比如它 wait=true 干等拿到的那份)
        t.delivered = True
        messages.append({
            "role": "user",
            "content": session_tag() +
                       " 你之前派出去的后台子 agent 有结果了(**这不是用户打的字**)。\n\n"
                       + tasks.report(t)["message"] +
                       "\n\n**你自己判断怎么接**:手头这件事正做到一半、或者现在处理它会打断"
                       "你的思路 —— 那就先不管它,把手上的做完再说。手头正好告一段落、"
                       "或者它的结果恰好是你下一步要用的,就现在处理。别为了「及时」"
                       "硬把正在做的事切断。",
        })
        _persist(messages[-1])

    # 宿主机后台命令跑完了。和子 agent 的通报同一个模型:它是待办,不是背景信息。
    # 先注入、再标记已通报 —— 标记放前面的话,注入失败就永远丢了。
    from .hostguard import jobs as host_jobs
    finished = host_jobs.pending_notices()
    for job in finished:
        messages.append({
            "role": "user",
            "content": session_tag() + " " + host_jobs.notice_text(job),
        })
        _persist(messages[-1])
    if finished:
        host_jobs.mark_notified(finished)


def _take_pending(messages: list[dict]) -> None:
    """把半路插给**当前 agent** 的话,在安全点追加进对话。

    这是 `tasks.tell` 的另一头(用户接管子 agent 时敲的话走这条路)。**为什么要排队而不是
    写的人直接追加**:写的人(另一个线程)不知道它现在停在哪一步 —— 它可能正好卡在
    "assistant(带 tool_calls) 写了、tool 结果还没写"的中间态(一次 vm_run 能跑几十秒),
    这时插一条 user 进去,下一次请求就是非法的(API 直接 400),而它只会表现为"莫名失败"。

    所以和通报同一个套路(见 _inject_notices):**排进队列,由它自己在每一步的开头自取**。
    这一步的开头是安全的 —— 上一步的 tool 结果已经全部写完,末尾不存在半截的配对。
    """
    c = ctx.current()
    if not c.pending_input:
        return
    while c.pending_input:
        text = c.pending_input.pop(0)
        messages.append({"role": "user", "content": text})
        _persist(messages[-1])


def _take_input(messages: list[dict]) -> None:
    """把用户趁这一轮在跑时敲下的行接进对话(只在**安全点**调,见下面的循环)。

    和 `_take_pending` 是同一个道理:不能在工具配对中间插 user 消息,否则下一次请求
    直接 400。这里调用的位置在每一步开头 —— 上一步的 tool 结果已经全部写完,末尾
    不存在半截配对。

    只做**主 agent**:子 agent 的输入来自主 agent 的 `tasks.tell`,不走这条。
    """
    c = ctx.current()
    if c.is_sub:
        return
    # 接管着某个子 agent 时,**用户打的字是说给它的**,不是给主 agent 的。那些行要由
    # 输入循环交给 `tasks.tell`;这里半路截走会悄悄送去另一个对话。留在队列里,
    # 等这轮结束、提示符回来再处理。
    try:
        from . import tasks
        if tasks.attached():
            return
    except Exception:  # noqa: BLE001 - 判断失败就保守地不截
        return
    poll = getattr(c, "input_poll", None)
    if poll is None:
        return                  # 非交互环境(管道/重定向/测试)
    try:
        lines = poll()
    except Exception:  # noqa: BLE001 - 取输入失败不该打断这一轮
        return
    for text in lines:
        messages.append({"role": "user", "content": text})
        _persist(messages[-1])
        try:
            ctx.out().print("(已收到输入,下一步一起处理)", style="dim", markup=False)
        except Exception:  # noqa: BLE001
            pass


def reconcile_announced(messages: list[dict]) -> None:
    """重算"哪些通报**已经在这个对话里**了":在的算已通报,不在的重新报一次。

    **不能无脑清标记然后重报** —— 压缩保留尾巴,那条通报如果正好在尾巴里,重报就变成
    重复了(主 agent 收到同一份报告两遍)。所以这里**扫一遍在场的消息**:谁的通知还在,
    就仍旧算"已通报";被摘要掉的,才重新报一次。

    **`Task.delivered` 只活在内存里**,所以它有两个时刻会归零,都得在这儿补回来:

      · **压缩之后** —— 通报可能正好落进被摘要掉的那一段。那种情况要**重报**:它是一条
        **待办**,不是背景信息,不该跟着消息一起消失。
      · **进程退出再启动 / 切回某个会话之后** —— 对话历史是从盘上读回来的,而 `delivered`
        是新的。不重算的话,主 agent 会把**用户早就看过、也早就处理过**的报告再收一遍:
        实测就是这个现象 —— 都聊完、退出、第二天进来,一屏"某个子 agent 有结果了"。
        对话历史就在这儿,它自己翻得到,没必要再喊一次。

    反过来说,**历史里没有**那条通报(被 /reset 清过、或者本来就是新会话),就照报不误 ——
    主 agent 确实不知道这件事。
    """
    # 后台命令的通报也可能被压缩吃掉 —— 同一个道理,它是待办,要重报。
    # **单独一层 try**:没有子 agent 任务时下面会提前 return,不能让它把这块也跳掉。
    try:
        from .hostguard import jobs as host_jobs
        host_jobs.reconcile_announced(messages)
    except Exception:  # noqa: BLE001
        pass

    try:
        from . import tasks
        # **必须带上已经通报过的那些** —— 这里要干的正是把它们的状态**重算一遍**
        # (压缩吃掉了就改回未通报,重报一次)。用默认的那个集合会一个都看不见,
        # 这段逻辑就永远不生效(见 needs_attention 的说明)。
        wanting = tasks.needs_attention(include_delivered=True)
        if not wanting:
            return
        marks = {t.id: f"[子 agent {t.id}" for t in wanting}
        alive = set()
        for m in messages:
            c = m.get("content")
            if not isinstance(c, str):
                continue
            for tid, mark in marks.items():
                if mark in c:
                    alive.add(tid)
        for t in wanting:
            t.delivered = t.id in alive
    except Exception:  # noqa: BLE001
        pass


def run_pending(messages: list[dict], max_steps: int | None = None) -> str | None:
    """**没有用户输入、但有子 agent 的事要处理时,替主 agent 起一轮。**

    这是"主 agent 闲置时被叫醒"的实现:用户没说话,但后台子 agent 出结果了 ——
    那就直接让它处理,不用干等用户下次敲键盘。

    和 `run()` 的唯一区别:**不追加 user 消息**。触发这一轮的是系统插进来的通报
    (由 `_inject_notices` 在第一步开头放进对话),不是谁说了句话 —— 凭空追加一条空的
    用户消息,模型会以为用户说了什么。

    没有待办就返回 None(什么都不做,调用方继续等输入)。
    """
    if not _has_notices():
        return None
    return run(None, messages, max_steps=max_steps)


def _has_notices() -> bool:
    """有没有等着主 agent 处理的事(子 agent 结果 / 后台命令结束)。"""
    try:
        from . import tasks
        if tasks.needs_attention():
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from .hostguard import jobs
        return jobs.has_pending()
    except Exception:  # noqa: BLE001
        return False


def run(user_input: str | None, messages: list[dict], max_steps: int | None = None) -> str:
    """跑一轮:把 user_input 加进对话,循环"模型 → 工具 → 模型"直到它不再要工具。

    主 agent 和子 agent 用的是**同一个循环** —— 差别只在步数上限和各自的上下文
    (子 agent 的上下文是它自己那份,见 ctx.py)。同一套逻辑跑两种角色,才不会出现
    "主 agent 会做的事子 agent 不会"这种莫名其妙的不一致。

    这一层只做包装:**不管一轮怎么收场(说完、报错、被步数上限砍、挂起等回话),
    收尾都给工作区拍一张时点快照**(见 agent/snapshot.py)。放在 finally 里,
    因为收场路径有五条,逐条挂必漏一条。快照失败不影响对话 —— 它是安全网,
    网破了不该带倒主流程。
    """
    try:
        return _run_turn(user_input, messages, max_steps=max_steps)
    finally:
        try:
            snapshot.end_of_turn()
        except Exception:  # noqa: BLE001 - 双保险:end_of_turn 自己已兜过一层
            pass


def _run_turn(user_input: str | None, messages: list[dict], max_steps: int | None = None) -> str:
    """一轮的实现(由 run 包装,见那边的说明)。"""
    steps = max_steps or MAX_STEPS
    # 搜索配额和待注入图片都按轮重置 —— 而且重置的是**当前 agent** 的那一份
    reset_turn_searches()  # 子 agent 跑自己的循环时,重置的是它自己的配额
    ctx.current().pending_images.clear()  # 避免上一轮的图带到下一轮
    ctx.current().file_ops_this_turn = False  # 快照门控的轮次起点(见 snapshot.end_of_turn)
    ctx.current().snapshot_before_taken = False  # 本轮还没拍轮前基线(见 snapshot.pre_turn)
    ctx.current().streamed_reply = ""       # 上一轮流式打过的正文,别让这一轮误判成"已打过"
    ctx.current().failed = False            # 上一轮的失败旗子别带到这一轮(主 agent 复用上下文)
    begin_turn()           # 记下用量起点 —— 一轮里每调一次工具就多发一次请求,
                           # 结尾那行统计要把这一轮的全部算进来,不能只看最后一次

    if user_input is not None:
        # None = 这一轮不是用户发起的(见 run_pending),别凭空塞一条空的用户消息 ——
        # 那会让模型以为用户说了句空话。
        if not ctx.current().is_sub:
            # **原始输入,在前置思考改写之前** —— 宿主命令的审查器要用它判断范围。
            # 改写后的版本是 agent 的理解,拿它去审等于让 agent 自己作证。
            turns = ctx.current().user_turns
            turns.append(user_input)
            del turns[:-5]
        content = user_input
        # **前置思考只给主 agent,而且只在用户发起时。** 子 agent 拿到的是主 agent 写好的
        # 任务描述,它的歧义处理是 suspend;自动唤醒那一轮没有用户输入,也不该重做一遍。
        if PRETHINK and not ctx.current().is_sub:
            if not PRETHINK_VERBOSE:
                # 只留一行进度提示。它打在请求**之前**,所以等待期间屏幕上不是空的。
                try:
                    ctx.out().print("* 前置思考中...", style="dim", markup=False)
                except Exception:  # noqa: BLE001 - 打不出来不该影响对话
                    pass
            structured = prethink(user_input, messages)
            if structured:
                # 用系统前缀标记:它是程序转换出来的用户输入,不是用户亲手打的字。
                # 重放时会渲染成「系统 >」,免得看起来像用户自己说了这么一大段。
                content = session_tag() + " " + structured
                if PRETHINK_VERBOSE:
                    try:
                        ctx.out().print("(前置思考)", style="dim", markup=False)
                        ctx.out().print(structured, style="dim", markup=False,
                                        highlight=False, soft_wrap=True)
                    except Exception:  # noqa: BLE001 - 打不出来不该影响对话
                        pass
            else:
                try:
                    ctx.out().print("! 前置思考失败,按原始输入继续。",
                                    style="yellow", markup=False)
                except Exception:  # noqa: BLE001
                    pass
        messages.append({"role": "user", "content": content})
        _persist(messages[-1])

    auto_compressed = False
    for _ in range(steps):
        # 跨线程取消:UI 线程置了 Event,就在这里抛,和按 Ctrl+C 走同一条收尾路径
        # (见 cli._run_turn 的 KeyboardInterrupt 分支)。放在最前面:别让已经取消的一轮
        # 再发一次请求、再起一次工具。
        if ctx.cancel_requested():
            raise KeyboardInterrupt
        # 每一步的开头先收通报 —— 这是"安全点"(见 _inject_notices:插在 tool 配对中间
        # 会让历史非法)。子 agent 干完了就在这儿被吸收进对话,**不用等用户再说话**。
        _inject_notices(messages)
        _take_pending(messages)
        _take_input(messages)

        # 上下文快满了就先压缩(工具调用过程中也照做),免得下一次请求超限;每轮最多压一次。
        # **两个判据都要**:usage 是上一次请求的真实值,但它看不到「上一次请求之后又塞进来
        # 的几条大工具结果」;本地估算正好补上这个空档(宁可多压一次,也别让请求 400)。
        _limit = _context_limit()
        if not auto_compressed and (
                context_ratio() >= AUTO_COMPACT_RATIO
                or (_limit > 0
                    and compaction.estimate_messages(messages) >= _limit * 0.95)):
            auto_compressed = True
            note = compact(messages, keep_recent=2)
            _persist_rewrite(messages)      # 历史被换掉了,只能整体重写
            # **压缩会把通报吃掉。** 那条"某个子 agent 干完了等你处理"如果正好在被
            # 摘要掉的那一段里,主 agent 就再也不知道这件事了 —— 而它是**待办**,不是
            # 背景信息,不该跟着消息一起消失。所以把"已通报"的标记清掉,让
            # _inject_notices 在下一步把还没处理的重报一遍(finish_task 关掉的不会重报,
            # 它已经不在 needs_attention 里了)。
            reconcile_announced(messages)
            ctx.out().print(f"[自动压缩上下文] {note}", style="dim")
        if ctx.cancel_requested():
            raise KeyboardInterrupt
        try:
            content, tool_calls, reasoning = stream_model(messages)
        except Exception as exc:  # noqa: BLE001 - 网络/流中断,给提示而不是崩掉
            # **留个旗子。** 光返回错误串的话,子 agent 的收尾会把它当成一份正常报告、
            # 状态记成 done —— 主 agent 收到「[完成]」,拿到的却是一句报错。主 agent
            # 不看这个旗子(用户照样看到错误提示),只有 tasks._run 用它定状态。
            ctx.current().failed = True
            return f"错误: 调用模型失败({type(exc).__name__}: {exc})"

        # 把模型这一轮的回复放回对话历史,messages 就是 agent 的全部记忆。
        # reasoning_content 必须一并带着:DeepSeek V4 在带 tools 的请求里要求历史轮
        # 完整回传思维链,漏了会 400 —— 即使该轮没有实际调用工具也一样。
        assistant_msg: dict = {
            "role": "assistant",
            "content": content,
            "reasoning_content": reasoning,
        }
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls
        messages.append(assistant_msg)
        _persist(assistant_msg)

        # 模型不再要求调用工具 —— 说明它已经能回答了,循环结束
        if not tool_calls:
            return content

        for call in tool_calls:
            fname = call["function"]["name"]
            fargs = call["function"]["arguments"]
            # 一行进度:跑的时候原地刷新耗时,跑完收成一句摘要(见 agent/ui.py)。
            # 参数**在屏幕上**截短、且只留一行;完整参数进 /ops 的账,需要时去翻。
            # 渲染失败(老终端编码不支持某个字符)不该中断整个回合,更不能让这一步
            # 之后的历史缺 tool 结果 —— 那会直接让下一次请求 400。
            with ui.tool_progress(ctx.out(), fname, fargs) as progress:
                # 长任务(容器命令)放工作线程执行,主线程轮询等 —— 否则等待期间
                # 主线程卡在 C 调用里,Ctrl+C 出不来(见 dispatch_interruptibly)。
                result = (dispatch_interruptibly(fname, fargs) if is_long_running(fname)
                          else dispatch(fname, fargs))
                progress.result = result
            # **进历史前先限长。** 单条结果如果自己就比窗口大,后面没有任何压缩能救 ——
            # 压缩请求带着它一样超限。工具自己的上限管不住所有来源(比如抓网页),
            # 这里是最后一道统一闸门。
            result = cap_tool_result(result)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": result,
                }
            )
            _persist(messages[-1])

        # 这一轮若调用了 img,把登记好的图片作为 image_url 注入,给下一轮模型看
        n_before = len(messages)
        inject_pending_images(messages)
        for m in messages[n_before:]:       # 注入的那条也要落盘
            _persist(m)

        # 被叫停了(见 tasks.kill)。**放在工具跑完之后 check** —— 正在执行的那次
        # 工具调用不打断,否则可能把它做到一半的文件留在那儿;但不会再走下一步。
        # 跨线程取消也在这里兜一道:流没检查到、工具刚好在这之后返回,都不该再走一步。
        if ctx.cancel_requested():
            raise KeyboardInterrupt
        if ctx.current().cancelled:
            return "（已按用户要求中止。之前做完的部分都在对话里,没有被撤销。）"

        # 子 agent 交了问题上来(申请权限、要问用户)→ 停在这儿,别接着往下跑。
        # 接手的是 tasks.py:它把状态记成"等回话",把问题交给主 agent。
        # **停在这儿而不是抛出异常**:对话历史是完整的(最后一条是 tool 结果),
        # 后面 resume 时直接往下走就行。
        if ctx.current().suspend:
            return content

    # **别让这个字符串自己承担语义**。它会被当成 body 交给调用方,而调用方看正文
    # 猜不出这是"干完了"还是"被砍了" —— 所以另外立个旗子说清楚。
    ctx.current().truncated = True
    return f"[强制终止] 已达到最大步数 {steps},对话强制中止"


def load_system_prompt() -> str:
    """读主系统提示词(prompts/system.md),并把代码里的常量注入进去。

    文案都在 prompts/ 下按用途分文件放着,改措辞不用动代码(见 agent/prompts.py)。

    注意:**终端指令清单不在这里**。它由 commands.system_message() 读
    prompts/commands_list.md 生成成另一条 system 消息(见 cli.main)—— 那份清单是
    程序自动生成的"数据",不该混进系统提示词正文,免得其中的描述被当成系统指令照做。
    """
    from .core import scratch_scope
    from .session import current_session_id
    # 临时区**按会话分**(见 core.scratch_scope):多会话可以共用一个工作区,而任务号
    # 是每个进程各自从 t1 数起的 —— 只按任务号分的话两个会话会撞在同一个目录上。
    text = prompts.load("system", max_steps=MAX_STEPS,
                        scratch=scratch_scope(current_session_id(), "main"))
    if PRETHINK:
        # 单独成文件,开关只影响这一段的去留;关掉时 system.md 保持原样。
        text += "\n\n" + prompts.load("prethink")
    return text
