"""终端的**原地刷新**能力:工具进度行、流式正文、流式思考、参数截断。

逐行模式下靠 rich 的 `Live` 在最后一行原地重绘;固定输入行模式(L2,见 tui.py)
下最后几行归 prompt_toolkit,这里改用输入行右侧的状态,外加输入行上方一行可以
反复重写的「思考行」(见 `ReasoningStream`)。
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
import re
import threading
import time
import unicodedata
from contextlib import contextmanager

from rich import box as _rich_box
from rich.cells import cell_len
from rich.containers import Lines
from rich.live import Live
from rich.markdown import Markdown as _RichMarkdown, TableElement as _RichTableElement
from rich.table import Table as _RichTable
from rich.text import Text

from . import ctx


# ---- markdown 表格:折行而不是省略 ----
# rich 的 Markdown 表格默认 overflow 是 ellipsis(Column 默认值),而且它按空白断词:
# 中文长句、命名空间、`#[属性]` 这类不含空格的长串超出列宽时会被直接截成「…」,
# 表格看起来就是「显示不全」。这里把表格列的 overflow 改成 fold,并给折行加中文/
# 标点断点,保证内容完整显示。
_BREAK_AFTER = set("、,，;；/\\|)]}>")
_BREAK_BEFORE = set("({<")


def _is_wide_char(ch: str) -> bool:
    return bool(ch) and unicodedata.east_asian_width(ch) in ("W", "F")


def _fold_offsets(text: str, width: int) -> list[int]:
    """按显示宽度给出折行位置(字符下标),优先在中文/标点边界断。"""
    if width <= 0 or not text:
        return []
    breaks: list[int] = []
    line_start = 0
    line_width = 0
    last_break = -1
    for i, ch in enumerate(text):
        w = cell_len(ch)
        if line_width + w > width and i > line_start:
            cut = last_break if last_break > line_start else i
            breaks.append(cut)
            line_start = cut
            line_width = sum(cell_len(text[k]) for k in range(cut, i))
            last_break = -1
        line_width += w
        nxt = text[i + 1] if i + 1 < len(text) else ""
        can_break = (
            ch.isspace()
            or _is_wide_char(ch) or _is_wide_char(nxt)
            or ch in _BREAK_AFTER
            or nxt in _BREAK_BEFORE
        )
        if can_break and i + 1 < len(text) and not nxt.isspace():
            last_break = i + 1
    return breaks


class _FoldText(Text):
    """表格单元格文本:用支持中文断点的折行替代 rich 的默认折行。"""

    def wrap(self, console, width, *, justify=None, overflow=None,
             tab_size=8, no_wrap=None):
        wrap_justify = justify or self.justify or "default"
        wrap_overflow = overflow or self.overflow or "ellipsis"
        no_wrap = bool(self.no_wrap if no_wrap is None else no_wrap) \
            or overflow == "ignore"
        lines = Lines()
        for line in self.split(allow_blank=True):
            if "\t" in line:
                line.expand_tabs(tab_size)
            if no_wrap:
                new_lines = Lines([line])
            else:
                offsets = _fold_offsets(str(line), width)
                new_lines = line.divide(offsets)
                for ln in new_lines:
                    ln.rstrip_end(width)
            if wrap_justify:
                new_lines.justify(console, width, justify=wrap_justify,
                                  overflow=wrap_overflow)
            for ln in new_lines:
                ln.truncate(width, overflow=wrap_overflow)
            lines.extend(new_lines)
        return lines


def _as_fold_text(content):
    if not isinstance(content, Text):
        return content
    return _FoldText(
        content.plain,
        style=content.style,
        justify=content.justify,
        overflow=content.overflow,
        no_wrap=content.no_wrap,
        end=content.end,
        tab_size=content.tab_size,
        spans=list(content.spans),
    )


class _FoldTableElement(_RichTableElement):
    def __rich_console__(self, console, options):
        table = _RichTable(
            box=_rich_box.SIMPLE,
            pad_edge=False,
            style="markdown.table.border",
            show_edge=True,
            collapse_padding=True,
        )
        if self.header is not None and self.header.row is not None:
            for column in self.header.row.cells:
                heading = column.content.copy()
                heading.stylize("markdown.table.header")
                table.add_column(_as_fold_text(heading), overflow="fold")
        if self.body is not None:
            for row in self.body.rows:
                table.add_row(*[_as_fold_text(element.content)
                                for element in row.cells])
        yield table


class Markdown(_RichMarkdown):
    """项目统一用的 Markdown:表格折行显示完整内容,不被富文本默认截断。"""

    elements = {**_RichMarkdown.elements, "table_open": _FoldTableElement}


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
_thinking_status = ""                                 # 「思考中… N 字」


def set_tui(active: bool) -> None:
    """由 tui.py 在进入/退出固定输入行时置。置上后不再用 rich Live。"""
    global TUI_ACTIVE, _tool_status, _stream_status, _thinking_status
    with _status_lock:
        TUI_ACTIVE = bool(active)
        _tool_status = None
        _stream_status = ""
        _thinking_status = ""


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


def set_thinking_status(chars: int) -> None:
    global _thinking_status
    with _status_lock:
        _thinking_status = f"思考中… {chars} 字"


def clear_thinking_status() -> None:
    global _thinking_status
    with _status_lock:
        _thinking_status = ""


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
        if _thinking_status:
            return _thinking_status
        return _stream_status


# ---- TUI 下「思考行」的并发保护 ----
# 思考行紧贴在输入行上方,靠「回到上一行、擦掉、重写」更新。别的线程往终端写一行
# 之后,那一行就不再是我们的 —— 再回退重写会擦掉别人的话(子 agent 通报、后台命令
# 结果都从别的线程来)。这里记一个序号,重写前对一眼。
_write_lock = threading.RLock()
_foreign_epoch = 0
_prompt_exits = 0
_write_local = threading.local()


def _mark_foreign() -> None:
    global _foreign_epoch
    with _write_lock:
        _foreign_epoch += 1


def _foreign_epoch_now() -> int:
    with _write_lock:
        return _foreign_epoch


def note_prompt_exit() -> None:
    """输入行刚退出(回车提交、Ctrl+C、让出提示符都算)。

    prompt_toolkit 退出时会把光标放到输入行**下面一行**,我们那行思考就多隔了一
    行;这时再「回退一行」擦掉的是输入行的残影 —— 所以记一笔,下一次落笔改为
    另起一行,之后就又能就地更新了。
    """
    global _prompt_exits
    with _write_lock:
        _prompt_exits += 1


def _prompt_exits_now() -> int:
    with _write_lock:
        return _prompt_exits


@contextmanager
def _own_writes():
    """思考行自己的一笔:标记来源,并和别人的写入**串行**。

    检查和写入必须在同一段临界区里:先看一眼「没人插队」、再去排版、最后才真正
    排进队列 —— 中间要是别人写了一行,回退一行就擦到他的输出上了。rich 的打印
    不调用户代码,持锁时间就是一次字符串拼装。
    """
    _write_local.ours = True
    try:
        with _write_lock:
            yield
    finally:
        _write_local.ours = False


class _WriteGate:
    """包在 TUI 的 stdout 外面,记下「我们之外的人写过没有」。

    必须是 TUI 里 patch_stdout 代理的**外面一层**:rich 的 Console 每次打印都从
    `sys.stdout` 现取文件对象,所以这一层能看见所有往终端的写入。思考行的就地重写
    靠它判断自己是不是还贴着输入行。
    """

    def __init__(self, target) -> None:
        self._target = target

    def write(self, data: str) -> int:
        with _write_lock:
            if not getattr(_write_local, "ours", False):
                _mark_foreign()      # RLock:思考行自己持锁时这里只是重入
            return self._target.write(data)

    def flush(self) -> None:
        with _write_lock:
            if not getattr(_write_local, "ours", False):
                _mark_foreign()
            return self._target.flush()

    def __getattr__(self, name):
        return getattr(self._target, name)


def install_write_gate(stream):
    """TUI 启动时把 `sys.stdout` 换成这一层(见 tui._stdout_to_prompt)。"""
    return _WriteGate(stream)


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


# ============================== 思考正文 ==============================

# 思考行最多占多少列。留 2 列余量:写满最后一列会留下「待折行」状态,下一次回退
# 重写就可能算错一行。
_TUI_LINE_MARGIN = 2
# 回到上一行、跳到行首、擦掉整行。**用 CSI 1G 而不是 \r**:rich 会把正文里的
# 回车符吃掉(它按行切分文本),而 ESC 序列会原样写下去。
_CURSOR_UP_CLEAR = "\x1b[1A\x1b[1G\x1b[2K"
# 思考行的暗色斜体。自己带 ANSI:这张表不经过 rich 的 Console(见 _write)。
_DIM_ITALIC = "\x1b[2;3m"
_STYLE_RESET = "\x1b[0m"
# 除 \t、\n 之外的控制字符(含 ESC)。思考正文里混进这些,光标会跑到别处去 ——
# 我们按显示宽度算出来的折行位置就和屏幕对不上了。ESC 序列整段只删 ESC,剩下
# 的 `[31m` 变成可见文字:难看一点,但不会把输入行擦掉。
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _display_safe(text: str) -> str:
    """把会捣乱行宽/光标位置的字符换成普通字符。

    思考正文偶尔会带 `\\r`、制表符或终端转义序列;`\\r` 会把已经画出去的内容原地
    覆盖,制表符在 rich 的 `cell_len` 里算 0 列,ESC 序列会真的移动光标 —— 三者
    都会让「折在第几列」和屏幕实际对不上。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    return _CONTROL_CHARS.sub("", text)


def _split_display_line(text: str, limit: int) -> tuple[str | None, str]:
    """切出一个显示行(不含换行),返回 (head, rest);切不出来时 head 为 None。

    模型自己的换行优先。一行太长就**按显示宽度自己折** —— 不能指望终端自动折:
    不换行的写入会被 patch_stdout 一直留在缓冲区,相关的那次重绘还会让 `你 >`
    粘在这半行后面。CJK / emoji 按两列算(rich 的 cell_len),否则宽字符会把
    折行位置算歪。
    """
    width = 0
    for i, ch in enumerate(text):
        if ch == "\n":
            return text[:i], text[i + 1:]
        w = cell_len(ch)
        if width + w > limit:
            return text[:i], text[i:]
        width += w
    return None, text


class ReasoningStream:
    """模型思考在屏幕上的输出。

    逐行模式照旧:来一段打一段(暗色斜体),思考结束时补一个换行。

    固定输入行模式(TUI)必须换一种写法。原来那套「`print(..., end="")` 逐字打」
    在这里有两个毛病:
      · patch_stdout 只在遇到换行时才把文字放出去;不带换行的写入会让
        prompt_toolkit 把 `你 >` 直接画在半句话后面 —— 排版就乱了;
      · 每一帧都触发一次整屏重绘,而两次重绘之间还固定睡 0.2 秒,看着一顿一顿。
    所以 TUI 下改成**一行一行地长**:
      · 每个显示行都以换行收尾,`你 >` 永远在自己那一行;
      · 当前行用「回到上一行、擦掉、重写」就地更新,出字多快就刷多快;
      · 按终端宽度自己折行(见 `_split_display_line`);
      · 别的线程插进来一行之后不再回退重写(那行不是我们的,重写会擦掉别人的
        话),改为另起一行接着写;
      · 输入行退出时(回车提交 / Ctrl+C)光标会落到输入行下面一行,那一笔同样
        改为另起一行,别擦掉输入行的残影。
    """

    def __init__(self, console, verbose: bool) -> None:
        self.console = console
        self.verbose = bool(verbose)
        self.tui = _main_tui()
        self.started = False
        self.closed = False
        self.chars = 0
        self.line = ""        # 当前逻辑行里还没定稿的文字
        self.shown = ""       # 当前逻辑行里已经显示出去的部分(断行时只补后面)
        self.rewritable = False
        self.epoch = 0
        self.prompt_marks = _prompt_exits_now()
        self.pending_cr = False   # 上一段以 \r 结尾:下一段开头的 \n 属于同一个 CRLF

    # ---------------------------------------------------------------- 公共

    def feed(self, delta: str) -> None:
        if not delta:
            return
        if self.closed:
            # 有的网关会在正文之后又冒出一段思考。原来会重开一个「* 思考」块;
            # 别因为 finish 过就把它静默吞掉。
            self.closed = False
            self.started = False
            self.line = self.shown = ""
            self.rewritable = False
            self.prompt_marks = _prompt_exits_now()
        self.chars += len(delta)
        self._start()
        if not self.tui:
            if self.verbose:
                # 思考文本可能含 [ ] 之类的字符,关掉 markup/highlight,原样输出
                self.console.print(delta, style="dim italic", end="", markup=False,
                                   highlight=False, soft_wrap=True)
            return
        # 右侧状态先动:就算这一行还没写满,用户也能看到「思考中… N 字」在涨。
        set_thinking_status(self.chars)
        if not self.verbose:
            return
        if self.pending_cr:
            # 上一段以 \r 结尾,这一段以 \n 开头:它们是同一个 CRLF,别拆成两个换行。
            self.pending_cr = False
            if delta.startswith("\n"):
                delta = delta[1:]
                if not delta:
                    return
        self.pending_cr = delta.endswith("\r")
        self.line += _display_safe(delta)
        while True:
            head, rest = _split_display_line(self.line, self._limit())
            if head is None:
                break
            self.line = rest
            self._paint(head)
            # 这一行已经定稿:下一条逻辑行还没在屏幕上出现过。
            self.shown = ""
            self.rewritable = False
        if self.line:
            self._paint(self.line)

    def finish(self) -> None:
        """收尾:把最后半行补上换行,清掉状态栏。可以重复调用。"""
        if self.closed:
            return
        self.closed = True
        if self.tui:
            clear_thinking_status()
            # 已经画出去的行本来就以换行收尾;只有上次没画成(比如 Markdown 解析
            # 抛了)才需要再补一次。
            if self.verbose and self.started and self.line != self.shown:
                self._paint(self.line)
            self.line = self.shown = ""
            self.pending_cr = False
            return
        if self.started:
            self.console.print()          # 思考区结束,换行

    # ---------------------------------------------------------------- 内部

    def _start(self) -> None:
        if self.started:
            return
        self.started = True
        if self.verbose:
            self.console.print("* 思考", style="dim", markup=False)
        elif self.tui:
            # TUI 下这行也要以换行收尾,否则 `你 >` 会贴在它后面。
            self.console.print("* 思考中...", style="dim", markup=False)
        else:
            # 逐行模式:只留一行提示,由 finish 补换行。
            self.console.print("* 思考中...", style="dim", markup=False, end="")

    def _limit(self) -> int:
        width = getattr(self.console, "width", 0) or 80
        return max(12, int(width) - _TUI_LINE_MARGIN)

    def _paint(self, text: str) -> None:
        """把「我们那一行」画成 text —— 整行内容,以换行收尾。

        能重写就回到上一行擦掉重写,光标不离开输入行原来的位置;不能重写(上面
        那行不是我们的、或者这一行还没显示过)就只补上还没显示的部分,另起一行
        继续。**宁可多一个断行,也不能擦掉别人的话。**
        """
        try:
            # 决定「能不能回退重写」和真正写下去必须是一步(见 _own_writes)。
            with _own_writes():
                marks = _prompt_exits_now()
                if (self.rewritable and marks == self.prompt_marks
                        and _foreign_epoch_now() == self.epoch):
                    body = _CURSOR_UP_CLEAR + text + "\n"
                elif text.startswith(self.shown):
                    tail = text[len(self.shown):]
                    if not tail:
                        if self.shown:
                            # 这一行屏幕上已经完整了(输入行/别的线程插队之后,
                            # 只是补了个换行);再写一个换行只会多出一个空行。
                            return
                        body = "\n"      # 模型自己要的空行,照常落一行
                    else:
                        body = tail + "\n"
                else:
                    body = text + "\n"   # 兜底:对不上就整行重打,宁可重复不能丢字
                self._write(body)
                self.epoch = _foreign_epoch_now()
                self.prompt_marks = marks
        except Exception:  # noqa: BLE001 - 画不出来不该影响正文
            return
        self.shown = text
        self.rewritable = True

    def _write(self, body: str) -> None:
        """把一行直接写进终端,**不经过 rich 的 Console**。

        不能用 `console.print`:它要先拿 Console 自己的锁,而别的线程的
        `console.print` 是「先 Console 锁、再 `_WriteGate` 里的 `_write_lock`」——
        和这里「先 `_write_lock`、再 Console 锁」正好反过来,两边同时发生就死锁
        (卡死的还是 UI 线程,连 Ctrl+C 都进不来)。样式自己带 ANSI。
        """
        file = self.console.file
        text = body
        if getattr(self.console, "color_system", None) and not getattr(
                self.console, "no_color", False):
            text = _DIM_ITALIC + body + _STYLE_RESET
        file.write(text)
        file.flush()
