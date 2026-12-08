"""终端的**原地刷新**能力:工具进度行、流式正文、参数截断。

这里只做 L1:不接管屏幕、不换输入模型,靠 rich 的 `Live` 在最后一行原地重绘。
一旦不是真终端(管道 / 重定向 / 测试的 StringIO),一律退回逐行输出 —— 那些场景
要的是**完整、可解析**的文本,不是光标控制。

**为什么可以放心用 `Live`**:rich 在 live 期间会把 `sys.stdout` 换成 `FileProxy`。
别的线程(子 agent 接管输出、宿主机命令的审查提示)照常写 stdout,那些行会被让到
live 区**上面**,不会把进度行冲烂。这也是不自己写光标控制的原因 —— 那套要自己
处理并发写,而这里已经有现成的。

开关都在环境里:`LIVE_OUTPUT=0` 关掉全部原地刷新,`TOOL_ARGS_LIMIT` 调参数截断。
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager

from rich.live import Live
from rich.markdown import Markdown
from rich.text import Text

from . import ctx


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "off", "no", "否")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


LIVE_OUTPUT = _env_bool("LIVE_OUTPUT", True)
# 工具参数在屏幕上截到多少字(还有个隐式上限:必须给状态行留出位置,见 _ToolState)。
# `VERBOSE=full` 时默认只受终端宽度限制;显式设 TOOL_ARGS_LIMIT 仍以它为准。
_VERBOSE_LEVEL = os.environ.get("VERBOSE", "quiet").strip().lower()
TOOL_ARGS_LIMIT = _env_int(
    "TOOL_ARGS_LIMIT",
    0 if _VERBOSE_LEVEL in ("full", "全部", "2", "verbose") else 160,
)
REFRESH_PER_SECOND = 6.0
# 正文流式重绘的最小间隔。每次都要重新解析一段 Markdown,按帧率节流,别每来一个字就解析。
_STREAM_INTERVAL = 0.08
# **执行中会和用户对话的工具不能占用最后一行。** `host_shell` 在 manual 模式下会弹
# y/n 确认,提示符和用户输入如果和 Live 区共用一个光标位置,读起来会乱 —— 安全确认
# 的优先级高于一行进度。它们照旧逐行输出。
_NO_LIVE = {"host_shell"}

# ---- L2:固定输入行模式下的状态 ----
# 这时屏幕最后几行归 prompt_toolkit 管,不能再用 Live 抢光标。工具/正文的进度改由
# 输入行右侧的状态读这几个值(见 prompt_toolkit 的 rprompt)。全部加锁:
# 工作线程写、UI 线程读。
TUI_ACTIVE = False
_status_lock = threading.RLock()
_tool_status: tuple[str, float, str] | None = None   # (名字, 开始时间, 截短参数)
_stream_status = ""                                   # 「AI 输出中… N 字」


def set_tui(active: bool) -> None:
    """由 tui.py 在进入/退出固定输入行时置。置上后不再用 rich Live。"""
    global TUI_ACTIVE, _tool_status, _stream_status
    with _status_lock:
        TUI_ACTIVE = bool(active)
        _tool_status = None
        _stream_status = ""


def set_tool_status(name: str, args: str) -> None:
    global _tool_status
    with _status_lock:
        _tool_status = (name, time.monotonic(), args)


def clear_tool_status() -> None:
    global _tool_status
    with _status_lock:
        _tool_status = None


def set_stream_status(chars: int) -> None:
    global _stream_status
    with _status_lock:
        _stream_status = f"AI 输出中… {chars} 字"


def clear_stream_status() -> None:
    global _stream_status
    with _status_lock:
        _stream_status = ""


def _main_tui() -> bool:
    """只有**主 agent**的进度才进主终端的工具栏。

    子 agent 是另一条执行流:它的工具和正文如果也写这个全局状态,主 agent 的状态栏
    就会被别人的活刷来刷去,而且它的输出本来就该进自己的缓冲区(接管时才看得到)。
    """
    try:
        return TUI_ACTIVE and not ctx.current().is_sub
    except Exception:  # noqa: BLE001 - 判不出来就当不是主 agent
        return False


def status_text() -> str:
    """输入行右侧那格状态。工具优先于正文流;都没有返回空串。

    这里**不带参数**:右侧空间有限,长参数会被挤掉;完整参数在工具结束那行和 /ops
    的账里。状态只需要回答"现在在干什么、跑了多久、能不能停"。
    """
    with _status_lock:
        if _tool_status is not None:
            name, started, _args = _tool_status
            return f"• {name}  {time.monotonic() - started:.1f}s  Ctrl+C 停止"
        return _stream_status


def clip(text: str, limit: int) -> tuple[str, int]:
    """把一段文本压成单行并截断,返回 (要显示的文本, 被藏起来的字数)。

    和 `core.clip_text` 的区别:这个返回二元组,调用方要把「藏了多少」放在自己
    选的位置(比如参数行的右括号外面),而不是固定拼在文本里。
    """
    one = " ".join(str(text).split())
    if limit <= 0 or len(one) <= limit:
        return one, 0
    return one[:limit] + "…", len(one) - limit


def clip_args(text: str, limit: int | None = None) -> str:
    """工具参数那一行用的截断文本。0 = 不截断。"""
    shown, hidden = clip(text, TOOL_ARGS_LIMIT if limit is None else limit)
    return shown + (f" +{hidden} 字" if hidden else "")


def live_ok(console) -> bool:
    """这个输出口能不能做原地刷新。

    子 agent 的输出口是一块内存缓冲区(`tasks._buffer_console`),`is_terminal` 为假,
    所以它们照旧逐行写缓冲 —— 既不会被 Live 的光标控制污染,也不会跟主终端抢屏幕。
    """
    if not LIVE_OUTPUT or TUI_ACTIVE:
        return False
    if not getattr(console, "is_terminal", False):
        return False
    if getattr(console, "is_dumb_terminal", False):
        return False
    # 老 Windows 控制台不支持 VT 光标控制。rich 会走 legacy 渲染路径,那里的
    # Control 基本被丢掉 —— 强行 Live 只会每次刷新打一整行。退回逐行输出。
    return not bool(getattr(console, "legacy_windows", False))


class _ToolState:
    """一行工具进度:名字、截断后的参数、已跑多久、最后一句结果。"""

    def __init__(self, name: str, args: str, width: int = 80) -> None:
        self.name = name
        # **按终端宽度截,而不是只按 TOOL_ARGS_LIMIT。** 否则宽参数会把后面的
        # 耗时/结果顶出屏幕(实测:截断后仍然 160 字,终端一窄就整行被折没)。
        # 完整参数始终在 /ops 的账里,屏幕上不值得为它牺牲状态。
        limit = max(12, int(width) - len(name) - 34)
        if TOOL_ARGS_LIMIT > 0:
            limit = min(limit, TOOL_ARGS_LIMIT)
        self.args, self.hidden = clip(args, limit)
        self.started = time.monotonic()
        self.done = False
        self.note = ""

    def plain(self) -> Text:
        """非终端用的一行(不带耗时和提示,免得写进日志里像状态机)。"""
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append("• ", style="dim")
        line.append(self.name, style="bold")
        line.append("(", style="dim")
        line.append(self.args, style="dim")
        line.append(")", style="dim")
        if self.hidden:
            line.append(f" +{self.hidden} 字", style="dim")
        return line

    def render(self) -> Text:
        """终端用的一行。刷新线程每次重算耗时;结束后只留结果。

        **状态放在参数前面。** 参数可能很长,放在后面被 ellipsis 吃掉的是它而不是
        耗时/成败 —— 后者才是这一行存在的理由。完整参数在 /ops 里,不靠这一行。
        """
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append("• ", style="dim")
        line.append(self.name, style="bold")
        line.append(f"  {time.monotonic() - self.started:.1f}s", style="dim")
        if self.done:
            if self.note:
                line.append("  " + self.note, style="dim")
        else:
            line.append("  可继续输入 · Ctrl+C 停止", style="dim")
        line.append("  (", style="dim")
        line.append(self.args, style="dim")
        line.append(")", style="dim")
        if self.hidden:
            line.append(f" +{self.hidden} 字", style="dim")
        return line


def _result_note(result) -> str:
    """把工具结果压成最后那行的一句摘要 —— 正文仍然只在对话里,这里只报规模/成败。"""
    if not isinstance(result, str):
        return "完成"
    text = result.strip()
    if not text:
        return "完成"
    first = text.splitlines()[0]
    # 工具的错误统一以「错误:」开头(见 registry.dispatch / host._deny)。别拿「!」
    # 或「失败」这类词猜 —— 读一份恰好以它们开头的文件就会误报成工具失败。
    bad = first.startswith("错误")
    if bad:
        reason = first[3:] if first.startswith("错误:") else first
        shown, hidden = clip(reason, 60)
        return "! " + shown + ("…" if hidden else "")
    lines = text.count("\n") + 1
    if len(text) <= 200 and lines <= 3:
        return "完成"
    return f"完成 · {lines} 行/{len(text)} 字"


class _Progress:
    """调用方放工具结果的小盒子(只为让结束那行能报规模)。"""

    result: object = None


def _finish(live: Live | None, console, state: _ToolState) -> None:
    """收掉 live 区,再落一行最终结果。失败只吞掉渲染错误,不影响工具本身。"""
    if live is not None:
        try:
            live.stop()
        except Exception:  # noqa: BLE001 - 渲染收尾失败不该影响工具
            pass
    try:
        console.print(state.render(), no_wrap=True, overflow="ellipsis")
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def tool_progress(console, name: str, args: str):
    """包住一次工具调用:跑的时候一行原地刷新,跑完落一行摘要。

    用法:``with tool_progress(...) as prog: prog.result = dispatch(...)``。
    工具自己抛中断/异常时照样收尾(标成「中断」)再原样抛出 —— 让 cli 那一层的
    「被打断的一轮」处理逻辑保持原样。
    """
    state = _ToolState(name, args, width=getattr(console, "width", 80) or 80)
    prog = _Progress()

    # L2:最后一行归 prompt_toolkit,状态显示在它下面的工具栏;这里只更新状态、
    # 结束时报一行结果。**不用 Live**,否则两套光标控制会打架。
    # 只对主 agent 生效:子 agent 的输出口是缓冲区,不该去刷主终端的状态栏。
    if _main_tui():
        set_tool_status(name, state.args)
        try:
            yield prog
        except BaseException:
            state.done = True
            state.note = "中断"
            clear_tool_status()
            try:
                console.print(state.render(), no_wrap=True, overflow="ellipsis")
            except Exception:  # noqa: BLE001
                pass
            raise
        else:
            state.done = True
            state.note = _result_note(prog.result)
            clear_tool_status()
            try:
                console.print(state.render(), no_wrap=True, overflow="ellipsis")
            except Exception:  # noqa: BLE001
                pass
        return

    if name in _NO_LIVE or not live_ok(console):
        try:
            console.print(state.plain(), no_wrap=True, overflow="ellipsis")
        except Exception:  # noqa: BLE001
            pass
        yield prog
        return

    live: Live | None = None
    try:
        live = Live(
            get_renderable=state.render,
            console=console,
            refresh_per_second=REFRESH_PER_SECOND,
            transient=True,             # 结束时先擦掉,再由 _finish 落最终一行
            vertical_overflow="crop",   # 一行状态,不需要保留溢出
        )
        live.start()
    except Exception:  # noqa: BLE001 - Live 起不来就退回普通一行
        if live is not None:
            try:
                live.stop()       # 可能已经藏了光标/换了 stdout,先收干净
            except Exception:
                pass
        live = None
        try:
            console.print(state.plain(), no_wrap=True, overflow="ellipsis")
        except Exception:
            pass

    try:
        yield prog
    except BaseException:
        state.done = True
        state.note = "中断"
        _finish(live, console, state)
        raise
    else:
        state.done = True
        state.note = _result_note(prog.result)
        _finish(live, console, state)


class MarkdownStream:
    """边收边画的正文。

    实现上是「临时 live 区 + 结束时整段正式渲染」:live 区只给人看个进度,滚出去就没了;
    真正留在 scrollback 里的永远是最后那一次完整 Markdown 渲染 —— 这样既不会因为
    半截 Markdown(没闭合的代码块、表格)把屏幕弄乱,也不会出现「同一段话印两遍」。
    """

    def __init__(self, console) -> None:
        self.console = console
        self.parts: list[str] = []
        self.live: Live | None = None
        self.did_stream = False
        self.final_printed = False
        self._last = 0.0

    @property
    def text(self) -> str:
        return "".join(self.parts)

    def feed(self, delta: str) -> None:
        self.parts.append(delta)
        if _main_tui():
            # 固定输入行模式下正文不在 live 区里画;状态栏至少让人知道还在出字。
            set_stream_status(len(self.text))
        if not live_ok(self.console):
            return
        now = time.monotonic()
        if self.live is None:
            try:
                # **不用后台刷新线程**:正文没变时重绘纯属白烧 CPU,而 Markdown
                # 解析正是这里最贵的一步。来新内容时显式 refresh 一次就够了。
                self.live = Live(
                    Markdown(self.text),
                    console=self.console,
                    auto_refresh=False,
                    transient=True,
                    vertical_overflow="crop",
                )
                self.live.start()
                self.console.print("AI >", style="bold green", markup=False)
                self.live.update(Markdown(self.text), refresh=True)
                self.did_stream = True
                self._last = now
                return
            except Exception:  # noqa: BLE001 - 画不出来不该影响正文
                # 可能已经藏了光标/换了 stdout;先把 Live 收干净再退回。
                if self.live is not None:
                    try:
                        self.live.stop()
                    except Exception:
                        pass
                self.live = None
                return
        if now - self._last >= _STREAM_INTERVAL:
            try:
                self.live.update(Markdown(self.text), refresh=True)
            except Exception:  # noqa: BLE001
                pass
            self._last = now

    def finish(self) -> str:
        """收掉 live 区,把完整正文正式渲染一遍(只渲染一次)。"""
        text = self.text
        if _main_tui():
            clear_stream_status()
        if self.live is not None:
            try:
                self.live.stop()
            except Exception:  # noqa: BLE001 - 收尾失败也要落正文
                pass
            finally:
                self.live = None
            if text.strip():
                try:
                    self.console.print(Markdown(text))
                    self.final_printed = True
                except Exception:  # noqa: BLE001
                    pass
        return text

    def abort(self) -> None:
        """流式中途被打断/出错:收掉 live 区,把已经收到的部分留在屏幕上。"""
        if _main_tui():
            clear_stream_status()
        if self.live is None:
            return
        text = self.text
        try:
            self.live.stop()
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.live = None
        if text.strip():
            try:
                self.console.print(Markdown(text))
            except Exception:  # noqa: BLE001
                pass
