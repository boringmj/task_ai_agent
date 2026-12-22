"""终端原地刷新的最小护栏。

这块的难点不是「画得好看」,而是**不能弄坏原来的两条路**:
  · 非终端(管道 / 重定向 / 测试)必须继续逐行输出,不能冒出光标控制;
  · 正文在终端上流式打完之后,cli 那层不能再打第二遍。
所以这里测的是「边界」和「只打一次」,不是视觉。
"""
from __future__ import annotations

import io
from types import SimpleNamespace as NS

import pytest
from rich.console import Console

from agent import cli, ctx, llm, loop, session, ui


def _plain() -> Console:
    return Console(file=io.StringIO(), width=80)


def _tty() -> Console:
    # legacy_windows 显式关掉:不然在没开 VT 的老控制台上,这条测试会走 / 不走
    # Live 取决于跑测试的那台机器 —— 那测的就不是代码了。
    return Console(file=io.StringIO(), width=80, force_terminal=True,
                   legacy_windows=False)


def _chunk(content=None, tool_calls=None, reasoning=None):
    return NS(choices=[NS(delta=NS(content=content, tool_calls=tool_calls,
                                   reasoning_content=reasoning))], usage=None)


def _fake_client(frames):
    return NS(chat=NS(completions=NS(create=lambda **kw: iter(frames))))


# ============================== 截断 ==============================

def test_tool_result_note_uses_the_error_prefix_not_a_bang():
    """读一份以「!」开头的文件,不该被误报成工具失败。"""
    assert ui._result_note("! 这是文件内容\n第二行").startswith("完成")
    assert ui._result_note("错误:不存在").startswith("!")


def test_clip_reports_how_much_it_hid(monkeypatch):
    monkeypatch.setattr(ui, "TOOL_ARGS_LIMIT", 10)
    out = ui.clip_args("字" * 50)
    assert out.startswith("字" * 10)
    assert "+40 字" in out
    assert ui.clip("a b\nc", 0) == ("a b c", 0)


# ============================== 工具进度行 ==============================

def test_tool_progress_plain_when_not_a_terminal(monkeypatch):
    monkeypatch.setattr(ui, "LIVE_OUTPUT", False)
    console = _plain()
    with ui.tool_progress(console, "read_file", '{"path":"a"}') as progress:
        progress.result = "ok"
    text = console.file.getvalue()
    assert "• read_file" in text
    # 非终端不该出现状态提示(那会写进日志里,像程序卡住了)
    assert "Ctrl+C" not in text


def test_tool_progress_live_leaves_one_summary(monkeypatch):
    monkeypatch.setattr(ui, "LIVE_OUTPUT", True)
    console = _tty()
    with ui.tool_progress(console, "read_file", '{"path":"a"}') as progress:
        progress.result = "第一行\n第二行\n第三行\n第四行"
    text = console.file.getvalue()
    assert "read_file" in text
    assert "完成" in text and "4 行" in text


def test_tool_progress_marks_interrupt(monkeypatch):
    monkeypatch.setattr(ui, "LIVE_OUTPUT", True)
    console = _tty()
    with pytest.raises(KeyboardInterrupt):
        with ui.tool_progress(console, "read_file", "{}"):
            raise KeyboardInterrupt
    assert "中断" in console.file.getvalue()


def test_tool_progress_uses_the_tui_status_line():
    """固定输入行模式下不再开 Live,进度走底部状态栏;结束落一行结果。"""
    buf = io.StringIO()
    console = Console(file=buf, width=80)
    ui.set_tui(True)
    try:
        with ui.tool_progress(console, "read_file", '{"path":"a"}') as progress:
            assert "read_file" in ui.status_text()
            progress.result = "ok"
        assert ui.status_text() == ""
    finally:
        ui.set_tui(False)
    assert "read_file" in buf.getvalue()


def test_subagent_progress_does_not_touch_the_main_status():
    """子 agent 的活不能刷主 agent 的状态栏 —— 它该进自己的缓冲区。"""
    console = _plain()
    ui.set_tui(True)
    try:
        c = ctx.AgentCtx(role="sub", task_id="t1", console=console)
        with ctx.use(c):
            with ui.tool_progress(console, "read_file", "{}") as progress:
                assert ui.status_text() == ""
                progress.result = "ok"
        assert ui.status_text() == ""
    finally:
        ui.set_tui(False)


def test_markdown_tables_wrap_instead_of_truncating():
    """表格里的中文长句/长标识符要折行完整显示,不能像 rich 默认那样截成「…」。"""
    md = (
        "| 说明 |\n|---|\n| 完全普通的 PHP 类,换到 Laravel/Symfony 只需在那边把接口绑定好;"
        "base\\LogInterface、base\\CacheInterface、App::make(...)、App::instance(...) |\n"
    )
    buf = io.StringIO()
    Console(file=buf, width=40, force_terminal=False,
            color_system=None).print(ui.Markdown(md))
    out = buf.getvalue()
    assert "…" not in out, "表格单元格被省略号截断了"
    assert "".join(
        "完全普通的 PHP 类,换到 Laravel/Symfony 只需在那边把接口绑定好;"
        "base\\LogInterface、base\\CacheInterface、App::make(...)、App::instance(...)".split()
    ) in "".join(out.split())
    assert "base\\CacheInterface" in "".join(out.split())


def test_markdown_tables_stay_within_console_width():
    md = (
        "| 层次 | 典型写法 | 迁移成本 | 说明 |\n|---|---|---|---|\n"
        "| 依赖了框架契约 | `base\\LogInterface`、`base\\CacheInterface` | 中高 | "
        "要么改成框架无关的自己的接口 + 在新框架里写适配器,要么整个替换 |\n"
    )
    buf = io.StringIO()
    Console(file=buf, width=60, force_terminal=False,
            color_system=None).print(ui.Markdown(md))
    out = buf.getvalue()
    lines = out.splitlines()
    assert "…" not in out, "列变窄时也不能截断"
    joined = "".join(out.split())
    for token in ("base\\", "LogInterface", "CacheInterface", "整个替换"):
        assert token in joined
    from rich.cells import cell_len
    assert all(cell_len(ln) <= 60 for ln in lines)


def test_streaming_updates_the_tui_status_and_clears_it():
    console = _plain()
    ui.set_tui(True)
    try:
        md = ui.MarkdownStream(console)
        md.feed("abc")
        assert "3 字" in ui.status_text()
        md.finish()
        assert ui.status_text() == ""
    finally:
        ui.set_tui(False)


# ============================== 正文流式 ==============================

def test_markdown_stream_keeps_the_whole_text(monkeypatch):
    monkeypatch.setattr(ui, "LIVE_OUTPUT", True)
    console = _tty()
    md = ui.MarkdownStream(console)
    md.feed("**结论**")
    md.feed(":可以。")
    text = md.finish()
    assert text == "**结论**:可以。"
    assert md.did_stream
    assert md.final_printed
    assert "AI >" in console.file.getvalue()


def test_markdown_stream_is_silent_without_a_terminal(monkeypatch):
    monkeypatch.setattr(ui, "LIVE_OUTPUT", False)
    console = _plain()
    md = ui.MarkdownStream(console)
    md.feed("结论")
    assert md.finish() == "结论"
    assert not md.did_stream
    assert not md.final_printed
    assert console.file.getvalue() == ""


def test_stream_model_streams_final_content_and_marks_it(monkeypatch):
    """终端上正文边到边画;打过的内容记在上下文上,让 cli 不再打第二遍。"""
    monkeypatch.setattr(ui, "LIVE_OUTPUT", True)
    monkeypatch.setattr(llm, "client", _fake_client([_chunk(content="结论")]))
    console = _tty()
    c = ctx.AgentCtx(role="main", console=console)

    with ctx.use(c):
        content, calls, _reasoning = llm.stream_model([])

    assert content == "结论"
    assert calls == []
    assert c.streamed_reply == "结论"
    assert "AI >" in console.file.getvalue()


def test_stream_model_does_not_stream_into_pipes(monkeypatch):
    """管道/重定向要的是完整、可解析的文本 —— 不能有光标控制,也不能提前打正文。"""
    monkeypatch.setattr(ui, "LIVE_OUTPUT", True)
    monkeypatch.setattr(llm, "client", _fake_client([_chunk(content="结论")]))
    console = _plain()
    c = ctx.AgentCtx(role="main", console=console)

    with ctx.use(c):
        llm.stream_model([])

    assert console.file.getvalue() == ""
    assert c.streamed_reply == ""


def test_render_reply_skips_content_already_streamed(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=80))
    monkeypatch.setattr(cli, "usage_line", lambda: "")
    c = ctx.AgentCtx(role="main")
    c.streamed_reply = "已经打过"

    with ctx.use(c):
        cli._render_reply("已经打过")
    assert "AI >" not in out.getvalue(), "流式打过的正文又被渲染了一遍"
    assert c.streamed_reply == ""

    with ctx.use(c):
        cli._render_reply("没打过")
    assert "AI >" in out.getvalue()


# ============================== 轮内输入 ==============================

def test_mid_turn_input_is_delivered_at_a_safe_point(model):
    c = ctx.AgentCtx(role="main", console=Console(file=io.StringIO(), width=80))
    pending = [["补充一句"]]
    c.input_poll = lambda: pending.pop(0) if pending else []
    model.reply("好")
    messages: list[dict] = []

    with ctx.use(c):
        loop.run("开始", messages)

    users = [m["content"] for m in model.seen[0] if m.get("role") == "user"]
    assert users == ["开始", "补充一句"]


def test_mid_turn_input_is_not_stolen_while_attached(monkeypatch):
    """接管子 agent 时,用户打的字是说给它的 —— 不能被主 agent 半路截走。"""
    from agent import tasks

    called = []
    c = ctx.AgentCtx(role="main")
    c.input_poll = lambda: called.append(1) or ["给子 agent 的话"]
    monkeypatch.setattr(tasks, "attached", lambda: "t2")

    with ctx.use(c):
        loop._take_input([])

    assert called == []


def test_poll_input_stashes_commands_for_the_next_prompt(monkeypatch):
    """`/xxx` 不能在轮里执行(它会改对话/会话/模式),得原样留到输入循环。"""
    import queue as _queue

    q: _queue.Queue = _queue.Queue()
    q.put("/help\n")
    q.put("补充一句\n")
    monkeypatch.setattr(cli, "_INPUT", q)
    monkeypatch.setattr(cli, "_STASHED", [])

    assert cli._poll_input() == ["补充一句"]
    assert cli._STASHED == ["/help"]

    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=80))
    # 这一行从 stash 里取,不该再阻塞去等队列
    assert cli._read_multiline("> ") == "/help"


# ============================== /verbose ==============================

def test_verbose_command_switches_all_modules(monkeypatch):
    from agent import core
    from agent.commands import Context, dispatch

    for mod in (core, llm, cli):
        monkeypatch.setattr(mod, "REASONING_VERBOSE", False)
    for mod in (core, loop, cli):
        monkeypatch.setattr(mod, "PRETHINK_VERBOSE", False)
    monkeypatch.setattr(ui, "TOOL_ARGS_LIMIT", 160)

    out = dispatch("/verbose 全部", Context(messages=[]))
    assert "全部" in out
    assert llm.REASONING_VERBOSE is True
    assert loop.PRETHINK_VERBOSE is True
    assert ui.TOOL_ARGS_LIMIT == 0

    out = dispatch("/verbose 安静", Context(messages=[]))
    assert "安静" in out
    assert llm.REASONING_VERBOSE is False
    assert loop.PRETHINK_VERBOSE is False
    assert ui.TOOL_ARGS_LIMIT == 160


def test_verbose_command_rejects_an_unknown_level():
    from agent.commands import Context, dispatch
    out = dispatch("/verbose 吵死了", Context(messages=[]))
    assert "不认识" in out
    assert "安静" in out and "全部" in out


# ============================== 重放 ==============================

def test_replay_does_not_show_program_messages_as_user(monkeypatch):
    """压缩摘要以 user 身份进对话,但重放时必须打成「系统 >」,不是「你 >」。"""
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, width=80))
    monkeypatch.setattr(cli, "SESSION_RESUME_MESSAGES", 10)

    cli._replay_history([
        {"role": "user", "content": session.SYSTEM_TAG + " (以上对话已压缩:摘要)"},
        {"role": "user", "content": "我自己说的"},
    ])

    out = buf.getvalue()
    assert "系统 > " in out
    assert "你 > 我自己说的" in out
    assert "你 > " + session.SYSTEM_TAG not in out, "摘要被当成了用户发言"


def test_bang_shell_lines_are_stashed_mid_turn_and_read_single_line(monkeypatch):
    """轮内敲 !/!! 交给下一轮输入循环;空闲读入时不等空行,回车即返回。"""
    import queue as _queue

    q: _queue.Queue = _queue.Queue()
    q.put("!echo hi\n")
    q.put("!!pwd\n")
    q.put("普通一句\n")
    monkeypatch.setattr(cli, "_INPUT", q)
    monkeypatch.setattr(cli, "_STASHED", [])

    assert cli._poll_input() == ["普通一句"]
    assert cli._STASHED == ["!echo hi", "!!pwd"]

    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=80))
    assert cli._read_multiline("> ") == "!echo hi"
    assert cli._read_multiline("> ") == "!!pwd"
