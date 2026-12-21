"""与会话历史有关的指令:重置、压缩。"""
from __future__ import annotations

from . import Context, command


from .. import prompts
from ..tools.vm import VM_AUTOSTART


@command(
    "/reset",
    "丢弃当前会话的对话历史,重新开始。工作区文件和长期记忆都不受影响。",
    usage="""
/reset           丢掉对话历史,重新开始。
/new             同上(旧名,等价)。
                清的是**这次对话的视图**:对话、/ops 默认视图、/snap 默认视图。
                旧操作账和旧快照**不删除**(证据和后悔药,/ops all、/snap all 仍可查),
                只是默认不再显示。
                工作区文件、长期记忆、虚拟机磁盘都不动。
                长期记忆**每轮开跑前都会重新读一遍** —— 你手工清掉/改过
                .agent/memory.md 的话,下一轮会追加一条最新版通知(历史里那份标明过期)。
                虚拟机里跑着的东西不会被停掉。
                子 agent 会一并停掉(作废,不再通报)—— 但它的对话和产出不删,
                在 sessions/<会话>/tasks/ 下,想翻还翻得到。
""",
    hint="用户想彻底换个话题、不想被前面的对话干扰,或会话被搞乱时。",
    aliases=("/new",),
)
def cmd_reset(ctx: Context) -> str:
    """清空会话:只留下开头的 system 消息(下一轮开始前记忆会按磁盘刷新),并删掉存档。"""
    # 延迟导入,避免 commands ↔ session / loop 之间成环
    from .. import ctx as agent_ctx
    from .. import llm, ops, snapshot, tasks
    from ..session import clear_session, current_session_id

    kept = 0
    while kept < len(ctx.messages) and ctx.messages[kept].get("role") == "system":
        kept += 1
    del ctx.messages[kept:]
    sid = current_session_id()
    clear_session(sid)              # 历史与标题一起清
    # 给审计和快照各画一条「重置分界」:数据都留着(证据和后悔药不该被 /new 抹掉),
    # 但默认视图从线后开始 —— 新对话不跟旧账、旧快照混在一起。
    ops.mark_reset(sid)
    try:
        snapshot.mark_reset(sid)
    except Exception:               # noqa: BLE001 - 分界线画不上不该影响重置
        pass
    llm.reset_title_attempt(sid)    # 新对话可以重新生成标题
    # 新对话没有旧任务了:审查器的任务范围、命令序列、被拒记录都清掉。
    # 不清的话,新对话里的宿主命令会拿上一段的用户请求当依据。
    agent_ctx.current().user_turns.clear()
    agent_ctx.current().host_history.clear()
    agent_ctx.current().host_denied.clear()
    # 轮内打到一半、还没被下一轮取走的输入也属于旧对话;重置后不该再送进去。
    agent_ctx.current().pending_input.clear()
    # **后台宿主机命令也要收掉。** 它们是上一段对话的活,继续跑只会写进一个没人再读的
    # 上下文,而且它们跑完的通报会落进刚清空的新对话。
    from ..hostguard import jobs
    stopped_bg = jobs.clear_session(sid)
    # **子 agent 要一起收掉。** 否则它们还挂着:跑着的继续烧 token(花在一段已经不要了
    # 的对话上),干完的继续按「待办」通报进刚清空的新对话 —— 实测就是这个现象。
    note = tasks.clear_for_reset()
    tasks.mark_reset(sid)       # 之后的合计只算新对话派出去的活

    # 只声明"会话被重置了"这个事实。虚拟机没跟着重置、要不要提醒用户 —— 那是 VM 那边
    # 的事,由 cli 接上(见 commands/__init__.py 里 events 的说明)。
    ctx.events.add("session_reset")
    bg_note = f"已停止 {stopped_bg} 个后台命令。" if stopped_bg else ""
    return ("会话已重置(文件与长期记忆未动;旧操作账和旧快照保留,"
            "/ops all、/snap all 仍可查)。" + (f" {bg_note}" if bg_note else "")
            + (f" {note}" if note else ""))


@command(
    "/sessions",
    "列出这个工作区里用过的会话(每个会话有自己独立的对话历史与虚拟机),标明哪个是当前活跃的。",
    usage="""
/sessions        列出全部会话:id、最后使用时间、当前是哪个。
                状态一栏:「← 当前」「! 被另一个 agent 占用」「(目录已丢失)」「空闲」。
                想切过去用 /switch <id>。
""",
    hint="用户问「以前聊过哪些 / 有几段会话」时。",
)
def cmd_sessions(ctx: Context) -> str:
    from ..session import current_session_id, list_sessions

    rows = list_sessions()
    if not rows:
        return "(这个工作区还没有会话记录)"
    active = current_session_id()
    active_row = next((s for s in rows if s["id"] == active), None)
    active_label = active
    if active_row and active_row.get("title"):
        active_label += f"「{active_row['title']}」"
    lines = [f"当前活跃会话:{active_label}", "", "全部会话(最近在前):"]
    for s in rows:
        # 状态要一眼看出来:哪个是当前、哪个被别的 agent 占着(切不过去)、
        # 哪个是空的、哪个目录已经没了
        if s["id"] == active:
            state = "← 当前"
        elif s["busy"]:
            state = "! 被另一个 agent 占用"
        elif s["missing"]:
            state = "(目录已丢失)"
        else:
            state = "空闲"
        lines.append(f"  {s['id']}  「{s.get('title') or '未命名'}」  "
                     f"最后使用 {s['last_used']}  {state}")
    return "\n".join(lines)


@command(
    "/switch",
    "切换活跃会话。/switch <会话id> 切到那个会话,/switch new 新开一个会话。"
    "只能切到没被别的 agent 占用的会话上;切换会连带把虚拟机换成该会话自己的磁盘"
    "(所以 VM 会重启用)。",
    usage="""
/switch          不带参数:列出全部会话,让你挑一个 id。
/switch <会话id> 切到那个会话,历史连同它的虚拟机磁盘一起换过去。
                切不过去的两种情况:目标被另一个 agent 占着、id 不存在。
/switch new      新开一个会话并切过去。
                原会话还有在跑的子 agent 会被叫停(标成「中断」,切回去能接着做)。
                虚拟机默认不自动启动 —— 要用的时候 agent 自己会起,不用你操心。
""",
    hint="用户在几段不同主题的会话之间来回切时。",
)
def cmd_switch(ctx: Context) -> str:
    """切到指定会话或新建一个,并把历史与虚拟机一并换过去。"""
    from ..session import (current_session_id, list_sessions, load_session,
                           new_session_id, release_owner, session_dir,
                           set_current_session, try_claim)
    from .. import tasks
    from ..tools.vm import vm_switch_session

    target = ctx.args.strip()
    cur = current_session_id()

    if not target:
        # 不带参数就当"列个清单帮我选",不用让用户先去敲 /sessions 看一眼
        lines = [f"当前会话:{cur}", "", "用 `/switch <id>` 切换,或 `/switch new` 新开一个。", ""]
        for s in list_sessions():
            if s["active"]:
                state = "← 当前"
            elif s["busy"]:
                state = "! 被另一个 agent 占用"
            elif s["missing"]:
                state = "(目录已丢失)"
            else:
                state = "空闲"
            lines.append(f"  {s['id']}  「{s.get('title') or '未命名'}」  "
                         f"最后使用 {s['last_used']}  {state}")
        return "\n".join(lines)

    creating = target.lower() in ("new", "新")
    if creating:
        target = new_session_id()
    else:
        if not session_dir(target).exists():
            return f"没有会话 {target}。用 /sessions 查询 id。"

    if target == cur:
        return f"已经在会话 {target} 上了。"

    # 原子认领目标:抢不到说明别人正在用,就不切
    if not try_claim(target):
        return f"会话 {target} 正被另一个 agent 占用(换一个,或 /switch new)。"

    release_owner(cur)          # 先拿到新的,再放旧的 —— 反过来的话认领失败就没主了
    set_current_session(target)
    # 目标任务盘上的子 agent 也读进来,否则 /subtasks 与合计在切过去之后是空的。
    tasks.adopt_session(target)

    hist, note = load_session(target)
    kept = 0
    while kept < len(ctx.messages) and ctx.messages[kept].get("role") == "system":
        kept += 1
    del ctx.messages[kept:]
    ctx.messages.extend(hist)
    # 临时区**跟着会话走**,切完要一起换。不换的话它还指着上一个会话的目录 ——
    # 那是个**静默**的错:路径照样能写,只是写进了别人的地盘(而多会话共用工作区是支持的用法)。
    from .. import ctx as agent_ctx
    from ..core import scratch_scope
    from ..ctx import FsGrant
    new_scratch = scratch_scope(target, "main")
    agent_ctx.current().fs = FsGrant.for_main(new_scratch)
    ctx.messages.append({
        "role": "system",
        "content": prompts.load("switch_notice", session=target,
                                note="(新建的)" if creating else "",
                                scratch=new_scratch),
    })
    # **审查器的任务范围也要跟着会话走。** 不换的话,新会话里的宿主命令会拿上一段
    # 对话的用户请求当依据 —— 那是另一个任务的授权,不能沿用。
    from .. import session as session_mod
    raw_user = [
        m.get("content") for m in hist
        if m.get("role") == "user" and isinstance(m.get("content"), str)
        and not session_mod.is_system_message(m)
    ]
    agent_ctx.current().user_turns = raw_user[-5:]
    # 授权信封是**按会话**的:切到另一个会话,不该继承上一个会话的 auto/trusted。
    # 但切**回来**时得恢复那段对话里用户给过的授权 —— 否则用户设的 auto 会在一次
    # 无关的切换后悄悄变回 off。只在进程内记;重启回到 `.env` 默认。
    from ..hostguard import envelope as host_envelope
    from .host import _sync_info
    host_envelope.remember_for_session(cur, agent_ctx.current().host_envelope)
    agent_ctx.current().host_envelope = host_envelope.for_session(target)
    agent_ctx.current().host_history.clear()
    agent_ctx.current().host_denied.clear()
    # 旧会话里没送出去的轮内输入跟着会话走,别带进新会话。
    agent_ctx.current().pending_input.clear()
    _sync_info(ctx.messages)

    # **先把旧会话的子 agent 停掉。** 它们是在那段对话的上下文里派的活,结果也只通报给
    # 那边;更重要的是 —— 下面 vm_switch_session 会把虚拟机停掉(每会话一块盘),
    # 一个 vm=true 的子 agent 继续跑下去只会撞一堵墙,还把 token 烧在一段你已经离开的
    # 对话上。
    #
    # **标成"中断"而不是"关闭"**:它是能接着干的,只是现在不该干 —— 之后切回这个会话,
    # 主 agent 会被问到这件事,可以 resume 让它继续。切走 ≠ 丢弃。
    stopped = tasks.stop_for_switch(cur)
    # 后台宿主机命令也跟着**旧会话**停:它们输出进的是旧会话的账,切换后这边既看不到
    # 也不该继续让它们占着端口/文件。等切回去再让 agent 重新起。
    from ..hostguard import jobs
    stopped_bg = jobs.clear_session(cur)
    # 浏览器窗口跟着会话走:关掉旧会话的窗口(profile 留在旧会话目录),新会话惰性重开
    try:
        from ..tools import browser as browser_tool
        browser_tool.close_for_session_switch()
    except Exception:  # noqa: BLE001 - 关窗失败不该挡住会话切换
        pass
    vm_switch_session()          # 每会话一块盘,换会话就得换 VM(收掉旧的、清转发)
    # 请终端把刚切到的这段历史重放出来。指令的返回值只是一行文本,打不了对话,
    # 所以照旧只声明事实、由 cli 那层去重放(和 session_reset 一个套路)。
    ctx.events.add("session_switched")
    kind = "已新建并切到" if creating else "已切到"
    # 别再说"虚拟机正在重启" —— 它默认根本不自动启动(见 VM_AUTOSTART),那样说是骗人。
    vm_note = ("虚拟机正在按该会话的磁盘重启。"
               if VM_AUTOSTART else "虚拟机未自动启动(要用时 vm_start)。")
    # 说法要和实际对得上:**叫停是商量式的**,它会在当前这一步做完之后才停
    # (正在跑的那次工具调用不打断),然后落到「中断」。别写成"已经停了"。
    stop_note = (f"原会话还有 {stopped} 个子 agent 在跑,已经通知它们停 —— "
                 f"它们会在当前这一步做完之后停下(标成「中断」,切回去可以接着做)。"
                 if stopped else "")
    bg_note = (f"已停止原会话的 {stopped_bg} 个后台命令。" if stopped_bg else "")
    return (f"{kind}会话 {target}({note}),{vm_note}"
            + (f" {stop_note}" if stop_note else "")
            + (f" {bg_note}" if bg_note else ""))


@command(
    "/compact",
    "把已有的对话历史压缩成一份摘要,释放上下文(会保留用户的偏好、已做的决定、"
    "文件改动和待办)。",
    usage="""
/compact         把前面的对话压成一份摘要,释放上下文。不带参数。
                压缩同样要花一次模型请求(要读完整段历史)。上下文用到 80%
                时会自动压一次,手动压是你想提前腾地方。
                压掉的是对话本身;工作区文件、长期记忆、子 agent 的对话都不受影响。
""",
    hint="上下文占用偏高、对话很长,或用户问「怎么省 token / 怎么清一下上下文」时。",
)
def cmd_compact(ctx: Context) -> str:
    """压缩历史:摘要替换掉较早的对话,并同步把磁盘上的存档改成压缩后的样子。"""
    # loop 依赖 commands(要在提示词里注入指令清单),这里再反向导入就成环了,
    # 所以放到函数里延迟导入 —— 调用时两边模块早已加载完毕。
    from ..loop import compact
    from ..session import current_session_id, rewrite_session

    result = compact(ctx.messages)
    rewrite_session(ctx.messages, current_session_id())
    return result
