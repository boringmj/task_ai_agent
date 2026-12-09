"""固定输入行下的思考正文:换行、就地重写、不擦掉别人的话。

原来思考是逐字 `print(..., end="")` 打出去的。patch_stdout 只在遇到换行时才把
文字交给终端,于是 `你 >` 被画在半句话后面 —— 排版就是乱的;而且每帧都触发一次
整屏重绘,看起来一顿一顿。

这里钉住新的三条底线:
  · 每次写入都以换行收尾 —— 输入行永远单独占一行;
  · 当前行就地重写,行太长按显示宽度自己折;
  · 别的线程插进来一行之后不再回退重写(上面那行已经不是我们的了)。
"""
from __future__ import annotations

import io
from types import SimpleNamespace as NS

import pytest
from rich.cells import cell_len
from rich.console import Console

from agent import ctx, llm, ui


@pytest.fixture(autouse=True)
def _tui_off():
    """TUI 状态是模块级的;每条用例自己开,结束时一律收干净。"""
    yield
    ui.set_tui(False)


def _console(width: int = 80) -> Console:
    # 不用 force_terminal:测试要的是**写出去的字符**,不是真的把界面上色。
    return Console(file=io.StringIO(), width=width)


def _written(console: Console) -> str:
    return console.file.getvalue()


def _reasoning(width: int = 80, verbose: bool = True) -> tuple[ui.ReasoningStream, Console]:
    console = _console(width)
    ui.set_tui(True)
    return ui.ReasoningStream(console, verbose=verbose), console


def _chunk(content=None, reasoning=None):
    return NS(choices=[NS(delta=NS(content=content, tool_calls=None,
                                   reasoning_content=reasoning))], usage=None)


def _fake_client(frames):
    return NS(chat=NS(completions=NS(create=lambda **kw: iter(frames))))


# ============================== 换行 ==============================

def test_every_write_ends_with_a_newline():
    """每次落笔都以换行收尾 —— 否则 `你 >` 会粘在半句话后面。"""
    reason, console = _reasoning()

    for piece in ("我", "先", "看", "看"):
        reason.feed(piece)
        assert _written(console).endswith("\n"), \
            "有一次写入没以换行收尾,输入行会被拼到同一行"

    reason.finish()
    assert _written(console).endswith("\n")


def test_the_quiet_hint_also_gets_its_own_line():
    """折叠模式只留一行提示;这行也得有换行,不能把 `你 >` 拽上来。"""
    reason, console = _reasoning(verbose=False)
    text = "想了很久,但屏幕上一个字都不该出现"
    reason.feed(text)

    shown = _written(console)
    assert shown == "* 思考中...\n"
    assert "想了很久" not in shown
    assert ui.status_text() == f"思考中… {len(text)} 字"


def test_the_thinking_status_is_cleared_when_thinking_ends():
    reason, _ = _reasoning()
    reason.feed("想想")
    assert "思考中… 2 字" in ui.status_text()
    reason.finish()
    assert ui.status_text() == ""


# ============================== 就地重写 ==============================

def test_the_current_line_is_rewritten_in_place():
    """第二段开始,屏幕上那一行是「回到上一行、擦掉、重写」,而不是又落一行。"""
    reason, console = _reasoning()

    reason.feed("你")
    first = _written(console)
    reason.feed("好")

    shown = _written(console)
    assert shown == first + ui._CURSOR_UP_CLEAR + "你好\n"
    assert ui._CURSOR_UP_CLEAR not in first, "第一笔还没有可重写的上一行"


def test_a_model_newline_finalizes_the_line():
    """模型自己换行之后,下一段是**新的一行**,不能回退擦掉上面那行。"""
    reason, console = _reasoning()

    reason.feed("第一行\n")
    reason.feed("第二行")

    tail = _written(console).split(ui._CURSOR_UP_CLEAR)[-1]
    assert "第一行\n" in _written(console)
    assert not tail.startswith("第一行"), "把已经定稿的那行擦掉了"
    assert tail.endswith("第二行\n")


def test_a_partial_line_is_flushed_when_thinking_ends():
    reason, console = _reasoning()
    reason.feed("最后半句")
    reason.finish()
    assert _written(console).endswith("最后半句\n")


def test_a_bare_newline_after_a_foreign_write_does_not_add_a_blank_line():
    """那一行屏幕上已经完整了;再补一个换行就凭空多一个空行。"""
    reason, console = _reasoning()
    reason.feed("已经写完的一行")
    before = _written(console)

    ui._mark_foreign()            # 别的线程插了一行
    reason.feed("\n")

    assert _written(console) == before


def test_an_intentional_blank_line_is_still_written():
    """模型自己给的空行要照落,不能和上面的情况混为一谈。"""
    reason, console = _reasoning()
    reason.feed("第一行\n")
    reason.feed("\n")
    assert _written(console).endswith("第一行\n\n")


def test_a_crlf_split_across_chunks_is_one_break():
    """CRLF 被 SSE 分帧切开时,不能变成两个换行。"""
    reason, console = _reasoning()
    reason.feed("第一行\r")
    reason.feed("\n第二行")

    shown = _written(console)
    assert "第一行\n第二行\n" in shown
    assert "\n\n" not in shown


def test_escape_sequences_are_stripped_before_width_math():
    """思考里混进 ANSI/控制字符时,不能真的移动光标(折行位置会算歪)。"""
    reason, console = _reasoning()
    reason.feed("甲\x1b[31m乙\x08丙")

    shown = _written(console).replace(ui._CURSOR_UP_CLEAR, "")
    assert "\x1b[31m" not in shown
    assert "\x08" not in shown
    assert "甲[31m乙丙" in shown


def test_reasoning_after_content_reopens_a_block():
    """有的网关会在正文之后又给一段思考:要重新开一块,不能静默丢掉。"""
    reason, console = _reasoning()
    reason.feed("第一段")
    reason.finish()
    reason.feed("第二段")

    shown = _written(console)
    assert shown.count("* 思考") >= 2
    assert "第二段" in shown
    assert ui.status_text() == "思考中… 6 字"


def test_painting_writes_the_file_without_the_console_lock(monkeypatch):
    """思考行直接写文件,不走 console.print。

    走 print 的话,它要先拿 rich Console 的锁,而别的线程是「先 Console 锁、
    再 _write_lock」—— 和这里「先 _write_lock、再 Console 锁」正好反过来。
    这条用例把 print 换成炸弹,确认思考行已经不再碰它。
    """
    console = _console()
    ui.set_tui(True)
    try:
        reason = ui.ReasoningStream(console, verbose=True)
        reason.feed("你好")                  # 头部提示仍走 print

        def _boom(*args, **kwargs):
            raise AssertionError("思考行不该经过 console.print")

        monkeypatch.setattr(console, "print", _boom)
        reason.feed("再见")
        reason.finish()
    finally:
        ui.set_tui(False)
    assert "你好再见\n" in _written(console)


# ============================== 折行 ==============================

def test_long_lines_wrap_by_display_width():
    """模型一整段不换行时自己折;CJK 按两列算,不能按字符数。"""
    reason, console = _reasoning(width=20)      # 每行最多 18 列
    reason.feed("字" * 40)

    lines = [ln.replace(ui._CURSOR_UP_CLEAR, "")
             for ln in _written(console).split("\n") if ln]
    assert len(lines) >= 3, "没有折行,一整行会被终端/输入行挤乱"
    for line in lines:
        assert cell_len(line) <= 18, f"这一行超宽了:{line!r}"


# ============================== 别人的输出 ==============================

def test_a_foreign_write_stops_the_in_place_rewrite():
    """子 agent 通报/后台命令插了一行进来:上面那行不是我们的了,只能另起一行。"""
    reason, console = _reasoning()
    reason.feed("我们的")
    before = _written(console)

    ui._mark_foreign()            # 模拟另一个线程往终端写了一行
    reason.feed("续写")

    shown = _written(console)[len(before):]
    assert ui._CURSOR_UP_CLEAR not in shown, "回退重写会擦掉别人的输出"
    assert shown == "续写\n", "只该补还没显示的部分,不能把整行重打一遍"

    # 这一笔之后又贴着输入行了,下一次可以照常就地更新。
    reason.feed("!")
    assert ui._CURSOR_UP_CLEAR in _written(console)[len(before) + len(shown):]


def test_a_prompt_exit_stops_the_rewrite_for_one_frame():
    """输入行退出后光标下移了一行;这一笔要另起一行,别擦掉输入行的残影。"""
    reason, console = _reasoning()
    reason.feed("第一")
    mark = len(_written(console))

    ui.note_prompt_exit()          # UI 线程刚关掉输入行
    reason.feed("第二")
    shown = _written(console)[mark:]
    assert ui._CURSOR_UP_CLEAR not in shown, "会擦掉输入行留下的那一行"
    assert shown == "第二\n"

    # 这一笔之后光标又贴着我们的行了,可以照常就地更新。
    reason.feed("第三")
    assert ui._CURSOR_UP_CLEAR in _written(console)[mark + len(shown):]


def test_only_writes_from_other_threads_mark_the_line_dirty():
    out = io.StringIO()
    gate = ui.install_write_gate(out)
    clean = ui._foreign_epoch_now()

    with ui._own_writes():
        gate.write("自己写的")
        gate.flush()
    assert ui._foreign_epoch_now() == clean

    gate.write("别人写的")
    assert ui._foreign_epoch_now() > clean
    assert out.getvalue() == "自己写的别人写的"


# ============================== 别的执行流不掺和 ==============================

def test_subagent_reasoning_goes_to_its_own_buffer():
    """子 agent 的思考进自己的缓冲区,不碰主终端的状态栏,也不发光标控制。"""
    buf = io.StringIO()
    console = Console(file=buf, width=80)
    ui.set_tui(True)
    try:
        c = ctx.AgentCtx(role="sub", task_id="t1", console=console)
        with ctx.use(c):
            reason = ui.ReasoningStream(console, verbose=True)
            reason.feed("子 agent 的思考")
            reason.finish()
        assert ui.status_text() == ""
    finally:
        ui.set_tui(False)

    shown = buf.getvalue()
    assert "子 agent 的思考" in shown
    assert ui._CURSOR_UP_CLEAR not in shown


# ============================== 接进流式请求 ==============================

def test_stream_model_remembers_reasoning_and_puts_the_prompt_on_its_own_line(monkeypatch):
    monkeypatch.setattr(llm, "REASONING_VERBOSE", True)
    monkeypatch.setattr(llm, "client", _fake_client([
        _chunk(reasoning="想"),
        _chunk(reasoning="一下"),
        _chunk(content="好"),
    ]))
    console = _console()
    c = ctx.AgentCtx(role="main", console=console)
    ui.set_tui(True)

    with ctx.use(c):
        content, _calls, reasoning = llm.stream_model([])

    shown = _written(console)
    assert content == "好"
    assert reasoning == "想一下", "思考仍要完整回传"
    assert shown.endswith("\n")
    assert ui.status_text() == ""


def test_stream_model_still_streams_char_by_char_outside_the_tui(monkeypatch):
    """逐行模式保持原样:思考逐字打,结束时补换行(测试和管道都靠这个)。"""
    monkeypatch.setattr(llm, "REASONING_VERBOSE", True)
    monkeypatch.setattr(llm, "client", _fake_client([
        _chunk(reasoning="甲乙"), _chunk(content="好"),
    ]))
    console = _console()
    c = ctx.AgentCtx(role="main", console=console)   # TUI 没开

    with ctx.use(c):
        llm.stream_model([])

    shown = _written(console)
    assert "* 思考\n" in shown
    assert "甲乙" in shown
    assert ui._CURSOR_UP_CLEAR not in shown
