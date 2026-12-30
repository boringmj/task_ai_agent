from __future__ import annotations

import atexit
import os
import queue
import signal
import sys
import threading
import time
from datetime import datetime

from . import prompts
from .core import (
    AUTO_COMPACT_RATIO,
    MODEL,
    PRETHINK_VERBOSE,
    REASONING_VERBOSE,
    ROOT,
    SCRATCH_MAX_AGE_DAYS,
    SESSION_RESUME_CHARS,
    SESSION_RESUME_MESSAGES,
    TITLE_FALLBACK,
    TRASH_MAX_AGE_DAYS,
    console,
    model_context_limit,
    purge_scratch,
    scratch_scope,
)
from .ctx import FsGrant
from .commands import Context as CommandContext
from .commands import all_commands, dispatch as dispatch_command
from .commands import system_message as commands_system_message
from . import skills
from . import ctx
from . import memory_history
from . import session
from . import tasks
from . import user_shell
from .llm import usage_line
from . import loop
from .loop import load_system_prompt, run
from .session import (
    claim_owner,
    current_session_id,
    load_session,
    release_owner,
    session_note as session_note_text,
    touch_session,
)
from .tools.container import docker_cleanup_stale, docker_health
from .tools.trash import purge_trash
from .tools.vm import (VM_AUTOSTART, vm_autostart_note, vm_kickoff, vm_state_get,
                       session_reset_hint, vm_status)
from .ui import Markdown, clip as _clip


def _replay_history(history: list[dict], source: str = "上次会话") -> None:
    """把恢复/切换回来的对话**按当时的样子重放一遍** —— 和实时对话用同一套渲染。

    source 只改开头那句说明:启动恢复时是"上次会话",/switch 之后是"刚切到的会话"。

    刻意不做成"摘要式预览":那样和真实对话长得不一样,一眼看去分不清哪些是
    刚才发生的、哪些是上次的。这里逐条重放:用户输入、思考、工具调用、
    AI 回答,顺序与样式都和跑的时候一致(tool 消息在实时里本来就不显示,
    这里同样跳过)。

    唯一做了裁剪的是**思考**和**工具参数** —— 前者动辄几千字、后者可能塞着
    整个文件内容(如 write_file 的 content),照原样打会刷屏。AI 的回答和用户的
    输入完整显示,那才是对话本身。SESSION_RESUME_CHARS=0 表示连这两处也不裁。
    """
    if SESSION_RESUME_MESSAGES <= 0 or not history:
        return
    readable = [m for m in history if m.get("role") in ("user", "assistant")]
    shown = readable[-SESSION_RESUME_MESSAGES:]
    if not shown:
        return

    console.print("─" * 46, style="dim")
    console.print(
        f"↓ 以下是{source}的重放(共 {len(readable)} 条,最近 {len(shown)} 条)"
        f" —— 已接着继续,不用重说",
        style="dim", markup=False,
    )
    for m in shown:
        content = m.get("content")
        if isinstance(content, list):        # 图片等注入消息,不是用户打的字
            continue
        text = (content or "").strip()

        if m.get("role") == "user":
            # 程序自己插进对话的那些(压缩摘要、子 agent 通报)**不是用户打的字**。
            # 它们以 user 身份进对话是必要的(否则模型不当回事),但重放时按 `你 >`
            # 打出来就成了"用户说过这句话" —— 实测屏幕上会冒出一行
            # 「你 > (以上对话已压缩…」。所以按前缀分开渲染(见 session.SYSTEM_TAG)。
            if session.is_system_message(m):
                body = text[len(session.SYSTEM_TAG):].strip()
                console.print("系统 > ", style="bold magenta", end="")
                # 记忆可能很长(几十行),重放时整段倒出来只是刷屏。
                if memory_history.is_update_message(m):
                    console.print("(长期记忆已更新)", style="dim", markup=False)
                elif memory_history.is_memory_message(m):
                    console.print("(长期记忆)", style="dim", markup=False)
                elif not PRETHINK_VERBOSE and body.startswith("# 前置思考结果"):
                    # 折叠模式下实时就不刷全文,重放时也别把它倒回来。
                    console.print("(前置思考)", style="dim", markup=False)
                else:
                    console.print(body, style="dim", markup=False)
            else:
                console.print("你 > ", style="bold cyan", end="")
                console.print(text, markup=False)
            continue

        # ---- assistant:思考 → 工具调用 → 回答,顺序与实时一致 ----
        reasoning = (m.get("reasoning_content") or "").strip()
        if reasoning and REASONING_VERBOSE:
            shown, hidden = _clip(reasoning, SESSION_RESUME_CHARS)
            console.print("* 思考", style="dim", markup=False)
            console.print(shown, style="dim italic", markup=False,
                          highlight=False, soft_wrap=True, end="")
            # 藏了就说清楚藏了多少,别让思考"戛然而止"
            console.print(f"    (完整思考还有 {hidden} 字未显示)" if hidden else "",
                          style="dim", markup=False)
        # **话要说在工具调用前面** —— 同一次响应里 content 和 tool_calls 是一起回来的,
        # 语义上就是"先说一句、再去调"。反过来渲染的话,满屏 • 里夹着几行 AI >,读起来
        # 像是"这轮只有工具调用",而那几句话恰恰是实时界面里看不到的(见下方说明)。
        if text:
            console.print("AI >", style="bold green")
            # 与实时一致:拿到完整文本后交由 Markdown 渲染
            console.print(Markdown(text))
        for call in (m.get("tool_calls") or []):
            fn = call.get("function", {})
            shown, hidden = _clip(fn.get("arguments") or "", SESSION_RESUME_CHARS)
            # 提示放在右括号**外面**,否则读起来像 `…未显示))`
            tail = f"    (参数还有 {hidden} 字未显示)" if hidden else ""
            console.print(f"• {fn.get('name', '?')}({shown}){tail}",
                          style="dim", markup=False, highlight=False)
    console.print("─" * 46, style="dim")


def _render_reply(reply: str) -> None:
    """把模型这一轮的答复渲染出来(用户发起的轮次和被子 agent 叫醒的轮次共用)。

    **已经流式打过的正文不再打第二遍。** 真终端上 `stream_model` 会边收边画,结束时
    把完整 Markdown 落在屏幕上;这里只补用量行。判据是**内容相同**,不是「这轮流式过」——
    中途出错时 `run()` 返回的是错误串,和流过的正文不一样,照样要正常渲染。
    """
    me = ctx.current()
    already = getattr(me, "streamed_reply", "")
    me.streamed_reply = ""
    if not (reply.strip() and already == reply):
        console.print("AI >", style="bold green")
        # Markdown 要拿到完整文本才能正确解析,所以是等模型说完再一次性渲染
        console.print(Markdown(reply) if reply.strip() else "(模型没有返回内容)")
    line = usage_line()
    if line:
        console.print(line, style="dim")
    console.print()


def _restore_notice(restored_count: int) -> dict:
    """会话恢复时追加的那条提示(**追加在历史末尾**,不是开头)。

    两个要点:

    1. **位置在末尾**。插在历史前面会让整段已恢复历史的前缀失配、缓存全 miss;
       追加在末尾则前缀完整命中,只有这条和新提问要重新算 —— 这正是"持久化能
       提高缓存命中"的地方。它自己也会被持久化,下次恢复时同样在匹配的前缀里。
    2. **用 system 角色**。它讲的是程序级状态(本次是恢复、VM 被重启),不是用户
       说的话,也不该被当成助手说过的话。注意 session 落盘时只过滤**开头连续**
       的 system 消息,所以这条中段的 system 能存下来。
    """
    return {
        "role": "system",
        "content": prompts.load(
            "resume_notice",
            count=restored_count,
            now=datetime.now().strftime("%Y-%m-%d %H:%M"),
            # 临时区路径**每个会话不同**,所以恢复提示里也要给一份 —— 漏传的话
            # `{scratch}` 会原样发给模型(它只能猜),而且不会报错。
            scratch=scratch_scope(current_session_id(), "main"),
        ),
    }


def _cleanup_trash_on_start() -> None:
    """启动时删除超过保留期(默认 7 天)的回收站文件。

    必须传 TRASH_MAX_AGE_DAYS —— 若调 purge_trash()(无参),会变成"清空全部",
    把还没过保留期的文件也一起删了,那就违背"只删 7 天以上"的本意了。
    """
    try:
        result = purge_trash(TRASH_MAX_AGE_DAYS)
        if "删除 0 个" not in result:  # 只在确有清理时提示,免得每次启动都罗嗦
            console.print(f"回收站:{result}", style="dim")
    except Exception as exc:  # noqa: BLE001 - 回收站清理失败不应阻止 agent 启动
        console.print(f"回收站清理失败(不影响使用):{exc}", style="dim")
    # 临时区同理:它本来是一次性的,但**不立刻删** —— 出事了要回头看当时产出的中间
    # 文件,那正是排错时最想要的东西。所以和回收站一样按天清。
    try:
        note = purge_scratch(SCRATCH_MAX_AGE_DAYS)
        if note:
            console.print(f"临时区:{note}", style="dim")
    except Exception as exc:  # noqa: BLE001
        console.print(f"临时区清理失败(不影响使用):{exc}", style="dim")


_EXIT_WORDS = {"exit", "quit"}      # 裸敲也等价于 /exit,两处用法见下
# 等输入时的轮询间隔:每这么久醒一次,看有没有子 agent 的事要处理。
# 别调太小(白烧 CPU),也别太大(叫醒不及时)。
_IDLE_POLL = 0.4


def _has_pending_work() -> bool:
    """有没有"不用等用户、现在就能处理"的事(子 agent/后台命令/系统待处理消息)。"""
    try:
        # /pick 等指令留下的系统消息:不用等用户再敲一句话,直接起一轮送进去
        if ctx.current().pending_input:
            return True
    except Exception:  # noqa: BLE001 - 判断失败不该拦住读输入
        pass
    try:
        if tasks.needs_attention():
            return True
    except Exception:  # noqa: BLE001 - 判断失败不该拦住读输入
        pass
    try:
        from .hostguard import jobs
        return jobs.has_pending()
    except Exception:  # noqa: BLE001
        return False


class _Idle:
    """哨兵:没读到输入,但该先回去看看子 agent 有没有事。"""

    def __repr__(self) -> str:      # pragma: no cover - 只为调试好看
        return "_IDLE"


_IDLE = _Idle()
_INPUT: "queue.Queue" = queue.Queue()
# 轮内收到、但**不是给模型**的行(终端指令 / exit / quit)。它们不能在这一轮里执行
# (命令会改对话、会话、模式),先存起来,等这轮结束、回到输入循环时原样交回去。
_STASHED: list[str] = []


def _reopen_console_stdin() -> bool:
    """重开控制台输入设备。成功返回 True。

    为什么需要它:Windows 上 Ctrl+C 会把正在进行的那次控制台读打断,`readline()`
    返回空串 —— **而且后续的读也会立刻返回空串**(实测连续两次,所以"再读一次就知道
    真假"的办法不管用)。控制台本身并没有关,重开 `CONIN$` 就能继续读。
    """
    if os.name != "nt":
        return False
    try:
        enc = getattr(sys.stdin, "encoding", None) or "utf-8"
        sys.stdin = open("CONIN$", "r", encoding=enc, errors="replace", newline="")
        return True
    except OSError:
        return False


def _stdin_reader_loop() -> None:
    """读 stdin,把整行塞进 `_INPUT`;真正的 EOF 塞 `None`。

    **控制台上的空读永远不算 EOF。** 这是踩过两次的坑:Ctrl+C 会把控制台的那次读
    打断,`readline()` 返回空串,而且之后的读**仍然**返回空串。把它当 EOF,主循环就会
    走 `再见。break` —— 表现就是"按 Ctrl+C 程序直接退了",怎么改主循环的判断都没用。
    控制台还在,重开输入设备继续读即可。

    只有**非控制台**(管道 / 重定向 / 文件)的空串才是真 EOF —— 那种情况下确实没有
    更多输入了,退出是对的(测试、脚本、`echo ... | agent.py` 都靠这个)。

    代价:控制台上 **Ctrl+Z 不再退出**(它产生的也是一次空读,和被打断的读没法区分)。
    退出用 `/exit`;管道输入仍然按 EOF 正常结束。
    """
    while True:
        try:
            line = sys.stdin.readline()
        except Exception:  # noqa: BLE001 - 读崩了也走下面的判断
            line = ""
        if line == "":
            if sys.stdin.isatty() and _reopen_console_stdin():
                # 控制台还在:这不是 EOF,是读被打断了(或者是 Ctrl+Z —— 一并忽略)。
                time.sleep(0.05)          # 极端情况下别空转烧 CPU
                continue
            _INPUT.put(None)              # 非控制台 / 重开失败 → 真 EOF
            return
        _INPUT.put(line)


def _start_input_reader() -> None:
    """把 stdin 的读取挪进一条后台线程。

    **为什么非得这样**:主 agent 空闲时要能被子 agent 叫醒。而在这之前,主线程是**阻塞
    在 `sys.stdin.readline()` 里的** —— 卡在系统调用上,子 agent 干完了也叫不动它,只能
    干等用户下次敲键盘。把读取挪到线程里,主线程就能"等输入,但每隔一会儿醒一次,
    看看有没有子 agent 的事要处理"。

    读取线程只负责把整行塞进队列,**不打印任何东西**,也不做任何解析 —— 提示符、
    多行规则、Ctrl+C 全留在主线程(不然两条线程都会碰终端)。
    """
    threading.Thread(target=_stdin_reader_loop, daemon=True,
                     name="stdin-reader").start()


def _take_line(timeout: float):
    """等一行输入,超时返回 _IDLE(表示"可以先去看看别的事")。"""
    try:
        return _INPUT.get(timeout=timeout)
    except queue.Empty:
        return _IDLE


def _poll_input(limit: int = 4) -> list[str]:
    """轮内取用户已经敲下的行(不阻塞)。

    **为什么要有这个**:一轮可能跑几分钟(模型 + 长工具),而输入读线程一直在收行。
    不在这里取走的话,用户趁这会儿打的字要等到整轮结束才被看见 —— 表现就是"程序
    卡住了,我说什么都没用"。取到的行由 loop 在下一个安全点追加进对话。

    终端指令 / `!` 本机命令不能塞给模型(前者要改对话/会话/模式,后者要执行本机
    shell),只能在输入循环里处理。所以这类行放进 `_STASHED`,等这一轮结束再按原样
    交给 `_read_multiline`。
    """
    out: list[str] = []
    while len(out) < limit:
        item = _take_line(0)
        if item is _IDLE:
            break
        if item is None:          # 真正的 EOF:放回去,别在这一层吞掉退出信号
            _INPUT.put(None)
            break
        text = item.rstrip("\r\n")
        if not text.strip():
            continue
        if (text.lstrip().startswith("/") or user_shell.is_shell_line(text)
                or text.strip().lower() in _EXIT_WORDS):
            _STASHED.append(text)
            continue
        out.append(text)
    return out


def _ask_text(prompt: str = "说明 > ") -> str | None:
    """临时问一行用户输入(目前给 /pick 补元素说明用)。

    和 `_read_multiline` 的差别:这里 Enter 就提交,不需要空行结束。返回:
      · 字符串(可能是空串,表示用户没写说明);
      · None —— Ctrl+C 取消这次发送,或遇到真 EOF(下一轮输入循环照常退出)。
    Ctrl+C 在这里**只取消当前这次发送**,不会退出程序 —— 和整个终端的约定一致。
    """
    need_prompt = True
    while True:
        try:
            if need_prompt:
                console.print(prompt, style="bold cyan", end="", markup=False)
                need_prompt = False
            item = _take_line(_IDLE_POLL)
            if item is _IDLE:
                continue
            if item is None:
                # 真正的 EOF 放回去:让后面的 _read_multiline 照常收到并退出,
                # 不能在这一层把退出信号吞掉(否则管道输入会卡在等输入上)。
                _INPUT.put(None)
                sys.stdout.write("\n")
                sys.stdout.flush()
                return None
            return item.rstrip("\r\n")
        except KeyboardInterrupt:
            sys.stdout.write("\n")
            sys.stdout.flush()
            return None


# manual 模式下确认宿主机命令的超时:到点按拒绝。**不能无限等** —— 那会把一轮对话
# 挂死,而且用户走开之后回来只会看到一条不知道等了多久的提示。
_HOST_CONFIRM_TIMEOUT = 90.0
_YES = {"y", "yes", "是", "允许", "执行", "ok", "确认"}
_NO = {"n", "no", "否", "拒绝", "取消", "cancel", "q", ""}


def _confirm_host_shell(title: str, body: str, timeout: float = _HOST_CONFIRM_TIMEOUT) -> bool:
    """在终端里给用户看一条待执行的宿主命令,等 y/n。

    命令由**程序**原样打印,不经过模型转述;AI 自述只作为其中一行、标明「自述」。
    这是 manual 模式的全部意义:用户看到的是真正要跑的那串字。
    """
    if not sys.stdin.isatty():
        console.print("! 非交互环境,宿主机命令已拒绝。", style="yellow", markup=False)
        return False
    console.print("─" * 46, style="dim")
    console.print(f"! {title}", style="yellow", markup=False)
    console.print(body, markup=False)
    console.print("[y] 执行   [n] 拒绝   ("
                  f"{int(timeout)} 秒无响应按拒绝)", style="dim", markup=False)
    deadline = time.time() + timeout
    need_prompt = True
    while time.time() < deadline:
        stop = getattr(ctx.current(), "host_confirm_stop", None)
        if stop is not None and stop.is_set():
            console.print("\n已中断,按拒绝处理。", style="dim", markup=False)
            return False
        # **提示符只打一次**。每隔 0.25 秒重打一次会把上面的命令正文顶出屏幕 ——
        # 那样用户就只能凭记忆按 y,manual 模式也就失去意义了。
        if need_prompt:
            console.print("确认 > ", style="bold cyan", end="", markup=False)
            need_prompt = False
        item = _take_line(0.25)
        if item is _IDLE:
            continue
        if item is None:
            sys.stdout.write("\n")
            return False
        text = item.strip().lower()
        if text in _YES:
            console.print("已允许。", style="dim", markup=False)
            return True
        if text in _NO:
            console.print("已拒绝。", style="dim", markup=False)
            return False
        console.print("请输入 y(执行)或 n(拒绝)。", style="dim", markup=False)
        need_prompt = True
    console.print("\n等待超时,已拒绝。", style="dim", markup=False)
    return False


def _read_multiline(prompt: str = "你 > "):
    """读取一段输入,空行提交 —— 支持粘贴多行并保留换行。

    console.input() 只读单行,没法粘贴多行代码/文本。改为逐行读取,
    用户输入完(或粘贴完)按一个空行结束。空行只作提交信号,不会进消息。

    例外:**第一行本身就是终端指令**(以 / 开头)、本机命令快捷方式(以 ! 开头)或
    裸的 exit/quit 时,回车即执行,不必再敲空行 —— 它们天生是单行的。

    **Ctrl+C 只清空当前输入,永不退出程序。** 交互式(控制台)下退出只有一个入口:
    `/exit`(或裸敲 exit/quit)。只有**非控制台**输入(管道 / 重定向 / 文件)结束时,
    才会通过 EOF 退出 —— 那时确实没有更多输入了。

    为什么走到这么绝对:**中断的落点不由用户决定** —— 主线程卡在长阻塞调用里时,
    中断会挂起,等调用返回才落地,而那时程序往往已经回到提示符了(VM 任务/模型请求
    期间按的那一下,实测就落在这里)。原来"提示符下 Ctrl+C = 退出",于是用户只是想把
    刚才那一轮停下来,结果整个程序退了。上一版改成"连按两次退出",但**连按两次本来就是
    人在着急时的习惯动作** —— 只要有任一 Ctrl+C 能退出,这个问题就还会以别的样子回来。
    所以干脆让 Ctrl+C 在任何位置都只做打断/清行。

    返回:输入文本 / `None`(**真正的 EOF**,该退出)/ `_IDLE`(先别等了,回去处理
    子 agent 的事)。
    """
    lines: list[str] = []
    need_prompt = True   # 初次进入、以及每次被打断后,都要补一个提示符

    while True:
        try:
            if need_prompt:
                # markup=False:**提示符里会有方括号**(接管时是 "[t2] > ")。开着 markup 的话
                # rich 会把 `[t2]` 当样式标记、**静默吃掉** —— 实测用户看到的提示符是一个光秃秃的
                # " > ",完全看不出自己正在接管某个子 agent,于是也就不知道该怎么退出来。
                console.print(prompt, style="bold cyan", end="", markup=False)
                need_prompt = False

            # 轮内收下、但不该交给模型的行(指令 / exit)在这里原样交回去 ——
            # 它们的顺序就是用户敲下的顺序,和普通输入走同一套处理。
            line = _STASHED.pop(0) if _STASHED else _take_line(_IDLE_POLL)
            if line is _IDLE:
                # 等输入的时候定期醒一次,有子 agent 的事就让它插进来。
                #
                # **判断的是"有没有已经按过回车的完整行",不是"用户是不是正在打字"。**
                # 读取线程用的是 readline(),字符在回车之前缓冲在 C 层 —— 这里根本看不见。
                # 所以真正的保护是:用户已经提交过一行(多行输入的续行)时不让位,免得把
                # 话截断。他**正在敲、还没回车**的那几个字盖不住,那条通报的输出会插进
                # 他的输入行里 —— 这是这套做法的固有粗糙处,要根治得自己实现行编辑
                # (逐字符读 + 退格/方向键/粘贴),为这点收益不值得。
                if not lines and _has_pending_work():
                    return _IDLE
                # **接管时:子 agent 说完一段,提示符得自己回来。**
                # 它是另一条线程直接写 stdout 的 —— 不像主 agent 的输出那样"打完就轮到
                # 提示符"。不补的话用户看到的是:它输出完了,而 `[t2] > ` 不见了,得**再敲
                # 一次回车**才回来(实测)。续行(`+ `)进行中不补,那会儿他正打字。
                if not lines and tasks.attach_settle():
                    console.print(prompt, style="bold cyan", end="", markup=False)
                continue
            if line is None:        # 真 EOF(非控制台输入结束;见 _stdin_reader_loop)
                sys.stdout.write("\n")
                return None
            if line in {"\n", "\r\n"}:  # 空行 = 提交
                break
            lines.append(line.rstrip("\r\n"))
            if len(lines) == 1 and (lines[0].lstrip().startswith("/")
                                    or user_shell.is_shell_line(lines[0])
                                    or lines[0].strip().lower() in _EXIT_WORDS):
                break               # 指令:回车即走,连续行提示符都不打
            # 续行提示符用 ASCII 的 "+",别用省略号 —— 那个符号在终端里基本等于
            # "加载中/思考中",看到它会以为程序正忙、在那儿干等一个不会来的回复。
            console.print("+ ", style="dim", end="", markup=False)
        except KeyboardInterrupt:
            # 打断的是"这段输入",不是"整个程序"。恢复打印用裸 write(不走 Rich):
            # 这时可能刚被打断在 console.print 的 os.get_terminal_size() 里,
            # 再走一次 Rich 有二次异常的风险。
            #
            # **这里不返回 None** —— 不管按几次都不退出(见函数开头那段说明)。
            # 中断可能是一次、也可能是几次积压后一起落地,按次数区分没有意义。
            sys.stdout.write("\n")
            if lines:
                lines.clear()
                sys.stdout.write("(已清空输入;Ctrl+C 不会退出程序,退出用 /exit)\n")
            else:
                sys.stdout.write("(Ctrl+C 只打断当前操作,不会退出;退出用 /exit)\n")
            # **必须立刻 flush**:这个提示是写给"正着急按 Ctrl+C 的人"看的,
            # 而 stdout 被重定向成管道时是块缓冲 —— 不 flush 的话它要等到下次
            # 缓冲满了才出现(实测:连按三次都看不到这行)。
            sys.stdout.flush()
            need_prompt = True                  # 补回提示符,接着读
            continue

    return "\n".join(lines)


def _make_stdio_forgiving() -> None:
    """把标准输入输出的编码错误策略改成"替换",消掉一整类编码崩溃。

    **stdout/stderr**:真实控制台上 rich 走 WriteConsoleW,什么字符都能显示;
    但输出被重定向到文件或管道时,它退回用系统区域编码(中文 Windows 是 GBK),
    而 `•`(U+2022)、`✻`(U+273B) 这类字符 GBK 表示不了 —— 会抛
    UnicodeEncodeError 把整个进程带走。宁可显示成 "?",也不该让会话崩掉。

    **stdin** 更要紧:Python 给它的默认策略是 surrogateescape —— 解不出的字节
    会变成**孤立代理字符**(如 \\udca8)留在消息里,之后每次请求发给 API 时
    utf-8 都编不出来,整个会话会持续报 "surrogates not allowed"。换成 replace
    后最多丢一个字符,不会把会话搞废。
    """
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001 - 老解释器或被替换过的流,失败就算了
            pass


def _on_exit() -> None:
    # **先停后台宿主机命令,再拍最后一张快照。** 顺序反过来的话,快照拍完它们还在
    # 往工作区写,最后那几笔就落在快照之外了。停的时候只等一小会儿(见 jobs.shutdown),
    # 不为一个赖着不退的进程把退出拖住。
    try:
        from .hostguard import jobs
        jobs.shutdown()
    except Exception:  # noqa: BLE001 - 收尾失败不该阻止退出
        pass

    # 关掉浏览器窗口(先于其余收尾:保证 profile 的 cookie 落盘)
    try:
        from .tools import browser as browser_tool
        browser_tool.close_all()
    except Exception:  # noqa: BLE001 - 收尾失败不该阻止退出
        pass

    # 退出前补拍最后一张快照 —— 后台子 agent 可能在用户最后一次敲键盘**之后**还改过
    # 文件,那些改动不会再有轮末快照了,这儿补上(force 绕过"本轮动过文件"的门控,
    # 因为最后那一轮可能什么都没动)。尽力而为,失败不该阻止退出。
    try:
        from . import snapshot
        snapshot.end_of_turn(force=True)
    except Exception:  # noqa: BLE001
        pass

    # 先把还在跑的子 agent 叫停并等一小会儿 —— 它们是 daemon 线程,主线程一退
    # 解释器就开始关停,那时还有线程碰 stdout 会直接 Fatal error(见 tasks.shutdown)
    try:
        tasks.shutdown()
    except Exception:  # noqa: BLE001 - 收尾失败不该阻止退出
        pass

    """退出收尾:把 last 指向当前会话,再摘掉自己的占用标记。

    两个都要现取会话 id,**别用启动时那个 session_id** —— /switch 会换掉它,而局部变量
    切完就过期了:拿旧的会把 last 指回上一个会话,还会摘错占用标记(新会话的摘不掉,
    下次启动就以为它还被占着)。这和 rewrite_session 那处是同一个坑。

    last 只在**正常退出**时这样更新;被强杀、崩溃时 atexit 不跑,那种情况靠下次启动时
    的 register_session 兜底 —— 两处都要有,不能只留一个。
    """
    sid = current_session_id()
    touch_session(sid)
    release_owner(sid)


def main() -> None:
    """入口:**建主 agent 的上下文,然后在它里面跑整个会话**。

    为什么要包这一层:待注入的图片、搜索配额、用量这些状态现在都挂在上下文上
    (见 agent/ctx.py)—— 整个会话——包括工具调用——必须跑在**主 agent 那个上下文里**,
    否则它们会落到 ctx 的兜底上下文上,用量统计和搜索配额就都不生效了。

    输入层二选一:真终端 + prompt_toolkit → 固定输入行(L2,见 tui.py);
    其余情况(管道/重定向/没装库/AGENT_TUI=0)→ 老的逐行 REPL。两条路共用启动、
    指令处理和一流的执行,只有输入/Ctrl+C 不同。
    """
    with ctx.use(ctx.AgentCtx(
            role="main", fs=_main_grant(),
            model=MODEL, reasoning_effort="",
            context_limit=model_context_limit(MODEL))):
        from . import tui
        if tui.available():
            try:
                tui.run()
            except Exception as exc:  # noqa: BLE001 - 至少告诉用户怎么退回逐行
                console.print(
                    f"! 固定输入行出错({type(exc).__name__}: {exc})", style="yellow")
                console.print("(可以设 AGENT_TUI=0 用逐行模式;这次按出错退出)", style="dim")
                raise
        else:
            _session_loop()


def _exit_or_detach() -> bool:
    """/exit 被敲下时,到底该退程序还是只退出接管。返回 True = 真的退出。

    **为什么要拦一道**:用户想"退出接管"时最容易试的就是 /exit —— 它原来会直接把
    agent 关掉,而用户以为自己只是从子 agent 里出来了(实测)。退出程序是有代价的动作
    (收尾会话、收拢子 agent),不该被一次误试触发。

    抽成函数是为了**能测**:这段判断原来埋在 `_session_loop` 中间,只有真跑起整个 REPL
    才碰得到,而 REPL 一旦跑起来就没法在测试里断言"它到底退没退"。
    """
    was = tasks.attached()
    if not was:
        return True
    console.print(tasks.detach(), markup=False)
    console.print(f"(刚才在接管 {was} —— /exit 先退到主终端。"
                  f"真要退出程序,再敲一次 /exit。)", style="dim")
    return False


def _main_grant() -> FsGrant:
    """主 agent 的授权:不限制 + 一块**跟着当前会话**走的临时区。

    路径每次现算,不缓存 —— 会话是会变的(`/switch`),而"存下来以后再用"在这个项目里
    踩过三次(见 session.current_session_id 的说明)。切换时由 `cmd_switch` 直接换掉
    上下文里那一份(它知道新会话是谁,而这一层不知道什么时候会切)。
    """
    return FsGrant.for_main(scratch_scope(current_session_id(), "main"))


def _system_messages() -> list[dict]:
    """开场那几条 system 消息(**主 agent 的全部"说明书"**)。

    抽成函数是为了**能测**:它们是"给谁看什么"的装配处,错一条(比如工具指南没带上)
    不会有任何报错,只会让主 agent 看着少了点什么却说不出来。子 agent 那边对应的是
    `tasks._build_messages`。

    **顺序按"多久变一次"排**:角色提示词和工具指南几乎不变,技能清单会变 ——
    越稳的越靠前,变了的那部分才不会把前面的前缀缓存一起打掉。

    **长期记忆不在这里。** 它是会变的东西,放进系统前缀的话,每改一次记忆,后面
    整段对话都要重算。现在它作为对话的第一条 user 消息冻结,变更只追加通知
    (见 memory_history)。
    """
    messages = [
        # **前两条是主/子逐字相同的共用块 —— 顺序不能动。**
        # DeepSeek 的缓存按前缀命中,所以"所有 agent 都一样的部分"必须排在最前面:
        # 主 agent 自己那条请求就会把它们铺进缓存,后面每个子 agent 一上来就白吃
        # (实测:并发派出的子 agent 一条都没预热,却都命中了这一段)。
        # 详见 core. 那条注释和 prompts/common.md 的说明。
        {"role": "system", "content": prompts.load("common")},
        {"role": "system", "content": prompts.load("tools_guide")},
        # 分叉点:从这一条起主/子各走各的(所以它必须排在共用块**后面**)
        {"role": "system", "content": load_system_prompt()},
        # 终端指令清单单独成一条 system 消息,而不是并进主提示词 —— 它是程序自动生成的
        # "数据",里面写明信任边界,免得描述文字被当成系统指令(详见 commands.system_message)
        {"role": "system", "content": commands_system_message()},
        # 技能清单同理:只放"名字 + 什么时候用",正文留在磁盘上按需读(见 agent/skills.py)
        # 清单按角色渲染:主 agent 看得见**全部**技能(包括它自己加载不了的,否则没法
        # 合理分配任务),子 agent 只看得见它能加载的
        {"role": "system", "content": skills.prompt_section(role="main")},
    ]
    # **宿主机授权放在最后** —— 它最容易变(用户随时 /hostshell),放前面会把
    # 前面的前缀缓存一起打掉。关闭时不加这一条,省 token。
    from .hostguard import envelope as host_envelope
    section = host_envelope.prompt_section()
    if section:
        messages.append({"role": "system", "content": section})
    return messages


def _abort_turn(messages: list[dict],
                note: str = "\n[已取消 —— 上面已经发生的都留着]") -> None:
    """给「被打断/出错的一轮」收尾:**不回滚,只补合法性**。

    已经说过的话、已经跑完的工具调用全都留着 —— 用户按 Ctrl+C 想停下的是"还在跑的
    那个东西",不是"把刚才发生的事都抹掉"。

    但半截历史里可能留着一个**没有配对结果的 tool_calls**(正好在工具执行途中被打断),
    那个直接发给 API 会 400。对策是补一条说明:已经发生的照原样留着,被打断的那一步
    补一句"结果未知"(不编一个成功 —— 它可能压根没执行)。
    """
    # 长任务被取消时,工具会把**具体状态**挂在 ctx 上(如"容器已终止,这条命令没有
    # 结果")。把它写进 tool 结果 —— 只打在终端上模型看不见,下一轮就会按"没跑成"重试。
    me = ctx.current()
    cancel_note = getattr(me, "cancel_note", "")
    if cancel_note:
        me.cancel_note = ""
    n = session.repair_dangling(messages, note=cancel_note)
    if n:
        session.append_messages(messages[len(messages) - n:], current_session_id())
    console.print(note, style="bold red")


def _run_turn(messages: list[dict], text: str | None) -> None:
    """跑一轮并渲染。**打断和出错都在这里收尾,绝不掀翻整个会话。**

    两条入口共用它,而不是各写一份 try:
      · 用户发起的(`text` 是输入);
      · 主 agent 被后台子 agent 叫醒的(`text=None` —— `run(None, …)` 不会追加用户消息)。

    第二个入口原来**完全没被 try 包住**:在那条路上按 Ctrl+C 会直接穿到最外层兜底,
    于是用户看着 agent 自己干活、想把它停下来,结果整个程序退了(实测报障)。
    两条路走同一个函数,就不会再出现"一条保护了、另一条忘了"。
    """
    # 记忆可能刚被用户手工改过(清空/重写)—— 每轮开跑前先对齐磁盘。
    # **只追加通知,不改历史里那份旧的**(它是缓存前缀,见 memory_history)。
    # 放在这里而不是 loop 里:主 agent 的两条入口(用户输入、后台叫醒)都经过它。
    memory_history.sync(messages, session.current_session_id())
    try:
        reply = run(text, messages)
    except KeyboardInterrupt:
        _abort_turn(messages)
        return
    except Exception as exc:  # noqa: BLE001
        # 未预期的错误(网络、工具内部崩了……)同样不能掀翻会话。**不回滚**:理由同上,
        # 而且用户往往正是靠那些已经发生的信息才看得懂出了什么事。
        _abort_turn(messages, f"\n[出错,本轮中止]{type(exc).__name__}: {exc}")
        return
    _render_reply(reply)
    if text:
        _ensure_session_title(text)


def _fallback_title(text: str) -> str:
    """官方没给标题时的兜底:取用户第一句话的前几十个字符。"""
    one = " ".join((text or "").split())
    return one[:30] + ("…" if len(one) > 30 else "")


def _ensure_session_title(text: str) -> None:
    """首轮结束后还没有标题,就用用户这句话兜底。

    官方标题通常在流里已经存下了(见 llm.stream_model);没拿到(拒答、出错、
    第三方网关不认这个字段)时才走这里 —— 会话列表里总得有个能认的名字。
    兜底本身不花请求,所以只看 TITLE_FALLBACK(显式关掉标题时才关)。
    """
    if not TITLE_FALLBACK or not text.strip():
        return
    # 走模块属性而不是顶层导入的 current_session_id —— 测试里要能替换它。
    sid = session.current_session_id()
    if session.session_title(sid):
        return
    session.set_session_title(sid, _fallback_title(text))


def _load_session_usage(sid: str) -> None:
    """把会话累计用量装回当前上下文。

    `turn_start` 也要一起对齐 —— 否则重启后第一次 `/tokens` 会把整个历史算成
    「本轮」(turn_start 是空的,差值就是全部)。
    """
    me = ctx.current()
    loaded = session.load_usage(sid)
    if loaded is None:
        # 盘上那份暂时读不了(被占用/权限):本进程先按零显示,但**不要落盘**,
        # 否则会用内存里的零把旧账覆盖掉。
        loaded = session.empty_usage()
        me.usage_unreadable = True
    else:
        me.usage_unreadable = False
    me.total_usage = loaded
    me.turn_start = dict(me.total_usage)
    me.last_usage = {}


def _bootstrap_session() -> tuple[list[dict], str]:
    """把"启动到可以收输入"这一段做完,返回 (对话历史, 当前会话 id)。

    老 REPL(`_session_loop`)和 L2 的固定输入行(`tui.py`)共用这一段 —— 会话恢复、
    启动提示、历史重放是两条路都要的,**只写一份**。各自不同的只有输入方式和
    Ctrl+C/取消的实现,那些留在各自的循环里。
    """
    _make_stdio_forgiving()
    # 宿主机命令的授权。信封在这里定下来,之后只有 /hostshell 能改;
    # 确认钩子由各自的输入层挂上(老 REPL 是终端 y/n,L2 是 UI 弹确认)。
    from .hostguard import envelope as host_envelope
    ctx.current().host_envelope = host_envelope.from_env()
    messages: list[dict] = _system_messages()
    # 定下本次的活跃会话。规则(见 session._resolve_session):接回本工作区最后跑过的
    # 那一个,但**如果它正被另一个活着的 agent 用着,就另开一个新的**,不去抢 ——
    # 抢的话两边会共用一个对话历史和一块虚拟机磁盘,互相覆盖。
    session_id = current_session_id()
    _load_session_usage(session_id)  # 重启后「本会话累计」仍算得出来
    claim_owner(session_id)          # 立刻登记占用,让别人知道这个会话正在被用
    session_note = session_note_text()
    history, resume_note = load_session(session_id)
    # **记忆不算「聊过天」。** `/new` 之后的会话文件里只剩一条冻结记忆;把它当历史的话,
    # 下次启动会显示「已恢复 1 条消息」、给模型发恢复提示,还重放一条空对话。
    dialogue = [m for m in history if not memory_history.is_any_memory(m)]
    if history and not dialogue:
        resume_note = "无历史对话"
    messages.extend(history)
    # **长期记忆在对话里的位置,在这一刻定下来。**
    # 新会话:把它冻结成对话的第一条 user 消息(之后永不改动);
    # 老会话:没有就追加一份,有就比对哈希,变了再追加一条「以此为准」的通知。
    memory_history.ensure(messages, session_id)
    # 恢复会话时把最近的**真实用户消息**补进审查器的任务范围。不补的话,重启后
    # 用户还没开口、agent 先要跑宿主命令时,审查器会因为没有任务上下文而拒绝
    # (fail-closed 是对的,但这里明明有现成的上下文)。系统插进对话的摘要/通报不算。
    raw_user = [
        m.get("content") for m in dialogue
        if m.get("role") == "user" and isinstance(m.get("content"), str)
        and not session.is_system_message(m)
    ]
    ctx.current().user_turns = raw_user[-5:]
    if dialogue:
        # 接回历史后追加一条提示(追加在末尾以保住前缀缓存,详见 _restore_notice)
        messages.append(_restore_notice(len(dialogue)))
    atexit.register(_on_exit)
    _cleanup_trash_on_start()
    # 上次被强杀/崩溃留下的孤儿浏览器(命令行带本项目的 profile 路径)会锁住 profile,
    # 启动时先清掉 —— 只杀命令行里带我们 profile 的进程,不碰用户自己的浏览器。
    try:
        from .tools import browser as browser_tool
        n = browser_tool.cleanup_orphans()
        if n:
            console.print(f"已清理 {n} 个上次残留的浏览器进程", style="dim")
    except Exception:  # noqa: BLE001 - 清理失败不该挡住启动
        pass
    # 预处理 Docker 健康状态(非阻断):可用则做残留清理,不可用仅警告,agent 照常启动
    ok, msg = docker_health()
    if ok:
        n = docker_cleanup_stale()
        if n:
            console.print(f"已清理 {n} 个上次残留的容器", style="dim")
    console.print(f"Docker:{msg if ok else '! 不可用 —— ' + msg}", style="dim" if ok else "yellow")
    # 虚拟机**默认不跟着会话起来**(见 VM_AUTOSTART):多数会话用不到它,而它是一台
    # 完整机器。要用的时候 vm_start 就行,十几秒。
    try:
        if VM_AUTOSTART:
            vm_kickoff()  # 后台线程启动/配置虚拟机,不阻塞
            ready = vm_state_get()["status"] == "ready"
            console.print(f"VM:{vm_status()}", style="dim" if ready else "yellow")
        else:
            console.print(f"VM:{vm_autostart_note()}", style="dim")
    except Exception as exc:  # noqa: BLE001
        console.print(f"VM:启动失败(不影响 agent)—— {exc}", style="yellow")
    console.print("指令:" + "、".join(n for n, *_ in all_commands())
                  + f"(/help 有说明);上下文到 {AUTO_COMPACT_RATIO:.0%} 自动压缩。",
                  style="dim")
    console.print(f"工作区:{ROOT}", style="dim")
    title = session.session_title(session_id)
    # markup=False:标题来自模型或用户首句,里面只要有 [/xxx] 这类片段,
    # rich 会当成闭合标签解析并抛 MarkupError —— 在进主循环之前就把程序弄挂了。
    console.print(f"会话:{session_id}{' 「' + title + '」' if title else ''}"
                  f" — {session_note};{resume_note}", style="dim", markup=False)
    # 上次进程退出时没跑完的子 agent:标成「中断」。**不自动续跑** —— 中断那一步的
    # 副作用是未知的,由主 agent 决定接着干还是重派。
    #
    # 通报**不在这里塞进对话**:它由 loop 在每一步开头统一注入(见 _inject_notices)。
    # 两边都发就重复了 —— 而 "中断" 的任务同样属于 needs_attention,走那条路自然会被
    # 报上去。这里只打一行给**人**看(启动时就知道有这么回事,不用等敲第一句话)。
    interrupted = tasks.recover()
    for note in interrupted:
        console.print(f"! {note.splitlines()[0]}", style="yellow")
    # **把"已经通报过"这件事从对话历史里恢复回来。** delivered 只在内存里,重启后是空的 ——
    # 不重算的话,用户昨天已经看过、也早就处理过的那些报告会再喊一遍(用户的原话:
    # 已经消费过的消息不要反复吵闹)。历史就在手边,翻得到就不用再喊。
    loop.reconcile_announced(messages)
    _replay_history(dialogue)  # 把上次对话按原样重放一遍，接着聊(记忆不算对话)
    console.print()
    return messages, session_id


def _run_shell_shortcut(text: str) -> bool:
    """执行终端里的 `!`/`!!` 快捷命令,返回是否该马上开一轮主 agent 对话。

    `!` 成功执行后:如果正接管着子 agent,就把结果插给那个子 agent;否则排进主
    agent 的 pending_input,由调用方起一轮(和 `/pick` 交元素同一个投递机制)。
    `!!` 只在本机跑,不投递。
    """
    outcome = user_shell.handle_line(text)
    if not outcome.handled or not outcome.submit or outcome.result is None:
        return False
    payload = user_shell.format_for_ai(outcome.result)
    tid = tasks.attached()
    if tid:
        console.print(tasks.tell(tid, payload), style="dim")
        return False
    ctx.current().pending_input.append(payload)
    console.print("(命令与输出已交给 AI)", style="dim", markup=False)
    return True


def _handle_command(text: str, messages: list[dict]) -> tuple[bool, bool]:
    """跑一条终端指令。返回 (是否是指令, 是否该退出程序)。

    两条输入路径共用:老 REPL 每句话都先走这里(不是指令就返回 (False, False) 交给
    模型);L2 只在明确是指令时才走。**只声明"做了什么",收尾的副作用集中在这一处** ——
    会话重置后要同步记忆、切会话后要重放,漏一处就会看到旧状态。
    """
    cmd_ctx = CommandContext(messages)
    cmd_result = dispatch_command(text, cmd_ctx)
    if cmd_result is None:
        return False, False
    # **还在接管里的 /exit:先退到主终端,别把整个程序关掉**(见 _exit_or_detach)
    if "exit" in cmd_ctx.events and not _exit_or_detach():
        return True, False
    # 会话被重置 → 顺带说清虚拟机没跟着重置。为什么补在这层:只有装配层
    # 同时认识"会话"和"VM"两边;命令层只声明事实,不去 import VM 模块。
    if "session_reset" in cmd_ctx.events:
        cmd_result += session_reset_hint()
        # `/new` 是重新开始一场对话:累计用量也跟着归零(会话目录和旧账本还在,
        # 但 `/tokens` 的「本会话」不该把已经丢弃的那段对话算进来)。
        sid = current_session_id()
        session.clear_usage(sid)
        _load_session_usage(sid)
        # 新对话要重新冻结当前记忆(它就是新对话的第一条)。
        memory_history.freeze(messages, sid)
    if cmd_result:
        # 用终端默认亮度,别加 dim —— dim 是留给背景信息的(Docker/VM 状态、
        # 工作区路径那些)。命令结果是用户主动敲的、正要读的内容,/help 一次
        # 列八条指令,暗色下几乎看不清。
        #
        # markup=False:指令的返回文本里**到处是方括号**,而且是当普通文字用的
        # (「t1 [running]」「/subtasks t1 enter」)。开着 markup 会把它们当样式
        # 标记:实测 `[running]` 被**静默吃掉**(列表里那个状态就这么没了,不报错),
        # `[...]` 里带斜杠的则直接抛 MarkupError。指令输出是我们自己拼的纯文本,
        # 从来没用过富文本标记,所以关掉它只有收益。
        console.print(cmd_result, markup=False)
    if "session_switched" in cmd_ctx.events:
        # 切完会话,把新会话的历史按原样重放一遍 —— 只说一句"已切到 X",
        # 用户看不到里面聊过什么。和启动时的重放共用同一套渲染,长得一样。
        _replay_history(messages, source="刚切到的会话")
        # 换会话 = 换账本:累计用量跟着切过去,不能把上一个会话花的钱算在新会话头上。
        sid = current_session_id()
        _load_session_usage(sid)
        # 换过去的是**那个会话自己的历史**:它可能已经有冻结的记忆,也可能没有。
        memory_history.ensure(messages, sid)
        # 切过来的这段历史里已经通报过的,别再喊一遍(和启动时同一个理由:
        # delivered 只活在内存里,而任务属于某个会话,换个会话就该重新对一遍)
        loop.reconcile_announced(messages)
    return True, "exit" in cmd_ctx.events      # /exit、/quit —— 收尾动作由调用方做


def _session_loop() -> None:
    # 宿主机命令的确认钩子。信封由 _bootstrap_session 定,这里挂输入实现。
    ctx.current().confirm = _confirm_host_shell
    # /pick 选中元素后的补充说明询问(Enter 提交,空串表示不写说明)。
    # 管道/重定向时不问:每一行都是脚本里预置的输入,不能当成说明吃掉。
    ctx.current().ask_text = _ask_text if sys.stdin.isatty() else None
    # 轮内也能直接打字:只有真终端才开。管道/重定向时每一行本来就算是下一轮输入,
    # 中途抽走会打乱脚本的预期(它们要的是"一行一轮")。
    if sys.stdin.isatty():
        ctx.current().input_poll = _poll_input
    messages, _session_id = _bootstrap_session()
    console.print("多行输入用空行提交;跑的时候也可以直接打字,消息会在下一步送达;"
                  "Ctrl+C 只打断当前操作,不会退出程序(退出用 /exit)。", style="dim")
    console.print("本机命令:!命令 在工作区执行并交给 AI;!!命令 仅在本机执行。",
                  style="dim", markup=False)

    # **启动完成,把 Ctrl+C 还给 REPL。** `agent.py` 在导入前把它设成了忽略 —— 那一段
    # 没有任何东西接得住 KeyboardInterrupt(实测:启动后一两秒按 Ctrl+C,进程直接以
    # 0xC000013A 退出)。从这里开始,中断由主循环接:清行 / 打断当前轮,**永不退出**。
    signal.signal(signal.SIGINT, signal.default_int_handler)
    # 读线程**在这里**才起:启动期的中断不会再打断它的控制台读(见本轮开头的说明)。
    _start_input_reader()

    while True:
        try:
            # 接管着某个子 agent 时,提示符换成它 —— 一眼能看出"现在敲的话是说给谁听的"
            watched = tasks.attached()
            # **闲置时被子 agent 叫醒** —— 不用等用户敲键盘。
            # 在等输入的过程中,`_read_multiline` 每隔一会儿回来看一眼:有子 agent
            # 出结果了就返回 _IDLE,那儿我们直接把这一轮跑掉。用户什么都没说,
            # 主 agent 自己就把通报处理了。
            if _has_pending_work():
                # 提示符后面可能已经有用户打了一半的字 —— 先换行,让这一块自成一段,
                # 免得我们的输出和他的输入糊在同一行上。
                console.print()
                console.print("(有系统消息/后台结果待处理,主 agent 主动处理)", style="dim")
                # **这条分支必须和用户发起的那条走同一个受保护的入口** ——
                # 原来它裸着:在这里按 Ctrl+C 会一路穿到最外层兜底,直接退出程序。
                _run_turn(messages, None)
                continue

            user_input = _read_multiline(f"[{watched}] > " if watched else "你 > ")
            if user_input is _IDLE:
                continue                # 回去处理子 agent 的事
            if user_input is None:      # 空闲时 Ctrl+C / EOF = 退出
                console.print("再见。", style="dim")
                break
            text = user_input.rstrip()  # 去掉粘贴时多带的结尾空行,保留行内缩进
            if not text.strip():
                continue
            # 终端本机命令快捷方式:!命令 执行并交给 AI,!!命令 仅本机执行。
            # 在接管判断之前处理 —— 它属于用户自己的终端操作,不该发给子 agent。
            if user_shell.is_shell_line(text):
                try:
                    start_turn = _run_shell_shortcut(text)
                except KeyboardInterrupt:
                    console.print("(命令已中断)", style="dim")
                    continue
                except Exception as exc:  # noqa: BLE001 - 用户输入不能把会话带崩
                    console.print(f"! 终端命令处理失败:{type(exc).__name__}: {exc}",
                                  style="yellow", markup=False)
                    continue
                if start_turn:
                    _run_turn(messages, None)
                continue
            # 接管状态下,**不带头斜杠的话就是说给那个子 agent 的**(而不是主 agent)。
            # 带斜杠仍然是指令 —— 否则用户被困在里面,连 /subtasks off 都敲不出来。
            if watched and not text.lstrip().startswith("/"):
                console.print(tasks.tell(watched, text), style="dim")
                continue
            # 裸敲的 exit / quit 当成 /exit:老习惯要接住,但退出只留一个入口 ——
            # 否则"纯字符退出"和"指令退出"两套逻辑各走各的,早晚对不上。
            if text.strip().lower() in _EXIT_WORDS:
                text = "/exit"

            # 后台子 agent 干完了 → 在这儿把通报塞进对话,主 agent 下一句话就带着它。
            # 放在用户输入**之前**追加:子 agent 是在用户上一句话的上下文里干完的,
            # 通报属于那件事的后续,不该排在新问题后面。
            # 后台子 agent 的通报**不在这里收** —— 由 loop 在每一步开头收(见
            # loop._inject_notices)。那两个位置看起来一样(都是"用户输入之前"),
            # 但 loop 那个多覆盖一种情况:**主 agent 还在干活时子 agent 干完了** ——
            # 那时它下一步就会看到,不用等用户再敲一次键盘。收在一个地方就够了。
            #
            # 终端指令(/compact、/reset、/tokens…)。注册在 agent/commands/ 里,
            # 系统提示词中那段说明也由同一份注册表生成,不用两头各维护一遍。
            # 处理逻辑集中在 _handle_command —— L2 的输入循环也要用同一份。
            handled, should_exit = _handle_command(text, messages)
            if handled:
                if should_exit:     # /exit、/quit —— 收尾动作由这层做
                    break
                continue

            # 一轮的**打断/出错收尾都在 _run_turn 里**(两条入口共用,见那里的说明)。
            # 消息是产生一条落一条的(见 loop._persist),这里不用再整体落盘。
            _run_turn(messages, text)
        except KeyboardInterrupt:
            # 兜底:任何没被 _run_turn 接住的中断(例如渲染 Markdown 那一下),
            # **不退出程序**。用户按 Ctrl+C 想停下的是刚才那一轮,不是关掉整个会话;
            # 而且这种"迟到"的中断多半是阻塞调用期间按的、直到这里才落地 —— 把它
            # 当成"用户想退出"是误判。退出只有 /exit 与真正的 EOF。
            #
            # 这里的打印**自己也要包一层**:连按的时候,第二个中断可能正好在
            # "处理第一个中断"的这段时间里落地 —— 那会从这个 except 里逃出去、
            # 一路穿出主循环,进程就崩了(还是"Ctrl+C 把程序弄没了",只是换了条路)。
            try:
                sys.stdout.write("\n[已打断]\n")
                sys.stdout.flush()
            except KeyboardInterrupt:
                pass
            continue


if __name__ == "__main__":
    main()
