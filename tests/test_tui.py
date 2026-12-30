"""L2 固定输入行的**非终端**部分:选择开关、确认请求、输入路由、取消。

真正的 prompt_toolkit 界面没法在 pytest 里跑(它要控制台),但最容易错的不是画界面,
而是**线程边界上的语义**:确认请求怎么交接、接管时字去哪里、轮内输入排到哪、
Ctrl+C 怎么变成事件。这些都能在这里钉住。
"""
from __future__ import annotations

import io
import queue
import threading
import time

import pytest
from rich.console import Console

from agent import cli, ctx, session, tasks, tui


@pytest.fixture(autouse=True)
def _drain_confirm():
    """确认请求是模块级队列;上一条用例的残留不能飘到下一条。"""
    def drain():
        while True:
            try:
                tui._CONFIRM_Q.get_nowait()
            except queue.Empty:
                return
    drain()
    yield
    drain()


def _quiet(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=80))
    return out


class _FakeStd:
    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self):
        return self._tty


class _Alive:
    def is_alive(self):
        return True


# ============================== 开关 ==============================

def test_tui_requires_a_real_terminal(monkeypatch):
    monkeypatch.setenv("AGENT_TUI", "1")
    monkeypatch.setattr(tui.sys, "stdin", _FakeStd(False))
    monkeypatch.setattr(tui.sys, "stdout", _FakeStd(False))
    assert tui.available() is False


def test_tui_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("AGENT_TUI", "0")
    monkeypatch.setattr(tui.sys, "stdin", _FakeStd(True))
    monkeypatch.setattr(tui.sys, "stdout", _FakeStd(True))
    assert tui.available() is False


def test_tui_is_available_on_a_real_terminal(monkeypatch):
    monkeypatch.setenv("AGENT_TUI", "auto")
    monkeypatch.setattr(tui.sys, "stdin", _FakeStd(True))
    monkeypatch.setattr(tui.sys, "stdout", _FakeStd(True))
    # 测试机不一定是开了 VT 的 Windows 11;这条只验开关逻辑,不验老控制台。
    monkeypatch.setattr(tui, "core_console",
                        type("_C", (), {"legacy_windows": False})())
    assert tui.available() is True


def test_the_repaint_interval_is_configurable(monkeypatch):
    """默认 0.1 秒;写坏了退回默认,越界夹到 0~1 秒。"""
    monkeypatch.delenv("AGENT_TUI_FLUSH", raising=False)
    assert tui._flush_seconds() == 0.1

    monkeypatch.setenv("AGENT_TUI_FLUSH", "0.05")
    assert tui._flush_seconds() == 0.05

    monkeypatch.setenv("AGENT_TUI_FLUSH", "抱错了")
    assert tui._flush_seconds() == 0.1

    monkeypatch.setenv("AGENT_TUI_FLUSH", "-3")
    assert tui._flush_seconds() == 0.0


# ============================== manual 确认 ==============================

def test_confirm_request_is_answered_by_the_ui(monkeypatch):
    _quiet(monkeypatch)
    box: dict = {}

    def worker():
        box["answer"] = tui._confirm_host_shell("标题", "命令正文", timeout=5)

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    req = tui._CONFIRM_Q.get(timeout=2)
    assert req.title == "标题" and "命令正文" in req.body
    req.answer = True
    req.done.set()
    th.join(2)
    assert box["answer"] is True


def test_confirm_times_out_as_deny(monkeypatch):
    _quiet(monkeypatch)
    started = time.time()
    assert tui._confirm_host_shell("标题", "正文", timeout=0.3) is False
    assert time.time() - started < 2
    req = tui._CONFIRM_Q.get_nowait()
    assert req.expired is True


def test_confirm_honors_the_host_stop_event(monkeypatch):
    _quiet(monkeypatch)
    me = ctx.AgentCtx(role="main")
    stop = threading.Event()
    me.host_confirm_stop = stop
    box: dict = {}

    def worker():
        with ctx.use(me):
            box["answer"] = tui._confirm_host_shell("标题", "正文", timeout=5)

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    tui._CONFIRM_Q.get(timeout=2)
    stop.set()
    th.join(2)
    assert box["answer"] is False


# ============================== 换行键 ==============================

def test_shift_and_ctrl_enter_become_newline():
    """事件层:Shift+Enter / Ctrl+Enter -> ControlJ;无修饰 Enter -> ControlM。"""
    if tui._ShiftEnterReader is None:
        pytest.skip("非 Windows 或没有 prompt_toolkit")
    from prompt_toolkit.input.win32 import KEY_EVENT_RECORD

    reader = object.__new__(tui._ShiftEnterReader)

    def ev(ch, state):
        e = KEY_EVENT_RECORD()
        e.KeyDown = 1
        e.RepeatCount = 1
        e.VirtualKeyCode = 0x0D
        e.VirtualScanCode = 0x1C
        e.uChar.UnicodeChar = ch
        e.ControlKeyState = state
        return e

    for state in (0x0010, 0x0008, 0x0018):       # Shift / Ctrl / 两者
        keys = reader._event_to_key_presses(ev("\r", state))
        assert [str(k.key) for k in keys] == ["Keys.ControlJ"]
    keys = reader._event_to_key_presses(ev("\r", 0))
    assert [str(k.key) for k in keys] == ["Keys.ControlM"], "普通 Enter 必须仍是提交"


def test_empty_enter_does_not_return_from_the_prompt():
    """空回车要原地吞掉;返回一次就会在外层再画一行 `你 >`。"""
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as inp:
        s = PromptSession(input=inp, output=DummyOutput(), multiline=True,
                          key_bindings=tui._enter_bindings())
        box: dict = {}

        def work():
            box["v"] = s.prompt("> ")

        th = threading.Thread(target=work, daemon=True)
        th.start()
        time.sleep(0.2)
        inp.send_text("\r")          # 空回车:不该结束 prompt
        time.sleep(0.3)
        inp.send_text("abc\r")
        th.join(2)

    assert box.get("v") == "abc"


def test_enter_submits_and_control_j_inserts_a_newline():
    """绑定层:多行编辑区里 c-m 提交、c-j 换行。"""
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as inp:
        s = PromptSession(input=inp, output=DummyOutput(), multiline=True,
                          key_bindings=tui._enter_bindings())
        box: dict = {}

        def work():
            box["v"] = s.prompt("> ")

        th = threading.Thread(target=work, daemon=True)
        th.start()
        time.sleep(0.2)
        for key in ["abc", "\n", "def", "\r"]:
            inp.send_text(key)
            time.sleep(0.1)
        th.join(2)

    assert box.get("v") == "abc\ndef"


def test_watcher_finishes_a_turn_without_reopening_the_prompt(monkeypatch):
    """轮末的 drain / 下一轮都在 prompt 里做,不能 app.exit(那会多一行 `你 >`)。"""
    import asyncio

    t = tui.TUI([], "s")

    class _Dead:
        def is_alive(self):
            return False

        def join(self):
            pass

    t.turn = _Dead()
    calls = []

    def drain():
        calls.append("drain")
        t.turn = None

    monkeypatch.setattr(t, "_drain", drain)
    monkeypatch.setattr(t, "_start_pending_input", lambda: calls.append("pending"))
    monkeypatch.setattr(t, "_start_idle_work", lambda: calls.append("idle"))

    class _App:
        def __init__(self):
            self.is_running = True
            self.exits = []

        def exit(self, result=None):
            self.exits.append(result)
            self.is_running = False

    app = _App()

    async def scenario():
        task = asyncio.create_task(t._watch(app))
        await asyncio.sleep(0.3)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert calls == ["drain", "pending", "idle"]
    assert app.exits == [], "轮末不该退出 prompt"


def test_watcher_yields_for_queued_commands(monkeypatch):
    import asyncio

    t = tui.TUI([], "s")

    class _Dead:
        def is_alive(self):
            return False

        def join(self):
            pass

    t.turn = _Dead()
    t.pending_commands.append("/help")

    class _App:
        def __init__(self):
            self.is_running = True
            self.exits = []

        def exit(self, result=None):
            self.exits.append(result)
            self.is_running = False

    app = _App()
    asyncio.run(t._watch(app))
    assert app.exits == [tui._TUI_IDLE]
    assert t.pending_commands == ["/help"], "指令要留给外层执行"


def test_mid_turn_real_input_is_still_submitted(monkeypatch):
    """模型在跑时输入的真实内容照常提交,不能为了少画框把它清掉。"""
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    _quiet(monkeypatch)
    t = tui.TUI([], "s")
    t.turn = _Alive()

    with create_pipe_input() as inp:
        s = PromptSession(input=inp, output=DummyOutput(), multiline=True,
                          key_bindings=tui._enter_bindings(t))
        box: dict = {}

        def work():
            box["v"] = s.prompt("> ")

        th = threading.Thread(target=work, daemon=True)
        th.start()
        time.sleep(0.2)
        inp.send_text("补充\r")
        th.join(2)

    assert box.get("v") == "补充", "真实输入被清掉了"


# ============================== 输入路由 ==============================

def test_attached_input_goes_to_the_subagent(monkeypatch):
    _quiet(monkeypatch)
    calls = []
    monkeypatch.setattr(tasks, "attached", lambda: "t2")
    monkeypatch.setattr(tasks, "tell", lambda tid, text: calls.append((tid, text)) or "ok")
    t = tui.TUI([], "s")

    t._submit("补充一句")

    assert calls == [("t2", "补充一句")]
    assert t.turn is None


def test_command_interrupt_does_not_escape_tui(monkeypatch):
    """/pick 等指令执行中按 Ctrl+C:只打断这条指令,不能带着 traceback 退出程序。"""
    out = _quiet(monkeypatch)
    entered = threading.Event()

    def boom(text, messages):
        entered.set()
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_handle_command", boom)
    t = tui.TUI([], "s")
    t._submit("/pick")
    assert entered.wait(2), "/pick 应放进后台线程执行"
    t._pick_thread.join(2)
    t._poll_pick()
    assert "指令已中断" in out.getvalue()
    assert t.exit is False

    entered.clear()
    t2 = tui.TUI([], "s")
    t2.pending_commands.append("/pick")
    t2._run_pending_commands()
    assert entered.wait(2)
    t2._pick_thread.join(2)
    t2._poll_pick()
    assert t2.exit is False and t2.pending_commands == []


def test_pick_runs_async_and_cancel_event_reaches_worker(monkeypatch):
    out = _quiet(monkeypatch)
    started = threading.Event()

    def fake_handle(text, messages):
        started.set()
        ev = ctx.current().cancel_event
        deadline = time.time() + 3
        while time.time() < deadline:
            if ev is not None and ev.is_set():
                raise KeyboardInterrupt
            time.sleep(0.01)
        return True, False

    monkeypatch.setattr(cli, "_handle_command", fake_handle)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        t = tui.TUI([], "s")
        t._submit("/pick")
        assert started.wait(2)
        assert t._pick_running() is True
        assert t._cancel_pick() is True
        t._pick_thread.join(2)
        t._poll_pick()
    assert not t._pick_running()
    assert c.cancel_event is None
    assert "指令已中断" in out.getvalue()


def test_finished_pick_queues_message_for_a_turn(monkeypatch):
    """后台 /pick 完成后,_poll_pick 要清掉取消事件并启动它排入的那一轮。"""
    out = _quiet(monkeypatch)

    def fake_handle(text, messages):
        ctx.current().pending_input.append(session.SYSTEM_TAG + "选中的元素")
        return True, False

    monkeypatch.setattr(cli, "_handle_command", fake_handle)
    started = []

    def fake_run(messages, text):
        started.append(text)
        ctx.current().pending_input.clear()

    monkeypatch.setattr(cli, "_run_turn", fake_run)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        t = tui.TUI([], "s")
        t._submit("/pick")
        t._pick_thread.join(2)
        t._poll_pick()
        t.turn.join(2)
    assert started == [None]
    assert c.cancel_event is None, "取消事件要清掉,下一轮才能新建"
    assert not c.pending_input
    assert "指令已中断" not in out.getvalue()


def test_escape_key_cancels_active_pick(monkeypatch):
    """终端输入 Esc 键时,如果 /pick 在等待,就触发取消钩子。"""
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    _quiet(monkeypatch)
    with create_pipe_input() as inp:
        t = tui.TUI([], "s")
        c = ctx.AgentCtx(role="main")
        c.cancel_event = threading.Event()
        called = []
        c.cancel = lambda: called.append(1)
        t._pick_ctx = c
        t._pick_thread = object()           # 标记活跃(pick 正在等待)
        s = PromptSession(input=inp, output=DummyOutput(), multiline=True,
                          key_bindings=tui._enter_bindings(t))
        s.app.ttimeoutlen = 0.05
        box: dict = {}

        def work():
            try:
                box["v"] = s.prompt("> ")
            except KeyboardInterrupt:
                box["interrupted"] = True

        th = threading.Thread(target=work, daemon=True)
        th.start()
        time.sleep(0.25)
        inp.send_text("\x1b")
        deadline = time.time() + 2
        while time.time() < deadline and not c.cancel_event.is_set():
            time.sleep(0.02)
        assert c.cancel_event.is_set(), "Esc 没触发取消"
        assert called == [1]
        inp.send_text("\x03")              # 让测试里的 prompt 退出
        th.join(2)
    assert th.is_alive() is False


def test_command_while_a_turn_runs_is_queued(monkeypatch):
    _quiet(monkeypatch)
    monkeypatch.setattr(tasks, "attached", lambda: None)
    t = tui.TUI([], "s")
    t.turn = _Alive()

    t._submit("/help")

    assert t.pending_commands == ["/help"]


def test_message_while_a_turn_runs_goes_to_pending_input(monkeypatch):
    _quiet(monkeypatch)
    monkeypatch.setattr(tasks, "attached", lambda: None)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        t = tui.TUI([], "s")
        t.turn = _Alive()
        t._submit("补充一句")

    assert c.pending_input == ["补充一句"]


def test_cancel_sets_the_event():
    c = ctx.AgentCtx(role="main")
    c.cancel_event = threading.Event()
    with ctx.use(c):
        tui.TUI([], "s")._cancel()
    assert c.cancel_event.is_set()


def test_the_turn_worker_runs_in_the_main_context_and_clears_cancel(monkeypatch):
    c = ctx.AgentCtx(role="main")
    seen: dict = {}

    def fake_run(messages, text):
        seen["role"] = ctx.current().role
        seen["cancel"] = ctx.current().cancel_event is not None
        seen["text"] = text

    monkeypatch.setattr(cli, "_run_turn", fake_run)
    with ctx.use(c):
        t = tui.TUI([], "s")
        t._start_turn("你好")
        t.turn.join(2)

    assert seen == {"role": "main", "cancel": True, "text": "你好"}
    assert c.cancel_event is None, "一轮结束后要清掉,下一轮才能换新的 Event"


# ============================== 唤醒判断 ==============================

def test_ask_confirm_routes_y_to_the_request(monkeypatch):
    import time as _time

    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    _quiet(monkeypatch)
    with create_pipe_input() as inp:
        session = PromptSession(input=inp, output=DummyOutput(), refresh_interval=0.1)
        t = tui.TUI([], "s", session=session)
        req = tui._Confirm(title="标题", body="正文", deadline=_time.time() + 5)
        t.confirm = req
        th = threading.Thread(target=lambda: t._ask_confirm(req), daemon=True)
        th.start()
        _time.sleep(0.3)
        inp.send_text("y\r")
        th.join(2)

    assert req.answer is True
    assert req.done.is_set()
    assert t.confirm is None


def test_ask_text_empty_enter_submits(monkeypatch):
    """/pick 的补充说明:空回车要能提交(表示不写说明),不能像主输入那样被吞掉。"""
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    _quiet(monkeypatch)
    with create_pipe_input() as inp:
        t = tui.TUI([], "s")
        t.session = PromptSession(
            input=inp, output=DummyOutput(), multiline=True,
            key_bindings=tui._enter_bindings(t))
        box: dict = {}
        th = threading.Thread(target=lambda: box.setdefault("v", t._ask_text("说明 > ")),
                              daemon=True)
        th.start()
        time.sleep(0.25)
        inp.send_text("\r")
        th.join(2)
    assert box.get("v") == ""
    assert t._asking is False


def test_ask_text_returns_typed_text(monkeypatch):
    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    _quiet(monkeypatch)
    with create_pipe_input() as inp:
        t = tui.TUI([], "s")
        t.session = PromptSession(
            input=inp, output=DummyOutput(), multiline=True,
            key_bindings=tui._enter_bindings(t))
        box: dict = {}
        th = threading.Thread(target=lambda: box.setdefault("v", t._ask_text("说明 > ")),
                              daemon=True)
        th.start()
        time.sleep(0.25)
        inp.send_text("这个按钮改一下\r")
        th.join(2)
    assert box.get("v") == "这个按钮改一下"
    assert t._asking is False


def test_ask_text_interrupt_returns_none_without_leaking(monkeypatch):
    _quiet(monkeypatch)
    t = tui.TUI([], "s")

    class _Session:
        def prompt(self, *args, **kwargs):
            raise KeyboardInterrupt

    t.session = _Session()
    assert t._ask_text("说明 > ") is None
    assert t._asking is False, "异常后也要复位,否则下次空回车会被意外提交"


def test_the_loop_answers_a_manual_confirm(monkeypatch):
    """工作线程的确认请求真的会被 UI 循环接住,并把 y 送回工作线程。"""
    import contextlib

    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    _quiet(monkeypatch)
    monkeypatch.setattr(tui, "_stdout_to_prompt",
                        lambda *a, **k: contextlib.nullcontext(io.StringIO()))
    seen: dict = {}

    def fake_run(messages, text):
        seen["allowed"] = ctx.current().confirm("标题", "命令正文", timeout=5)

    monkeypatch.setattr(cli, "_run_turn", fake_run)

    with create_pipe_input() as inp:
        session = PromptSession(input=inp, output=DummyOutput(), refresh_interval=0.1)
        c = ctx.AgentCtx(role="main")
        t = tui.TUI([], "s", session=session)

        def loop():
            with ctx.use(c):
                t.run()

        th = threading.Thread(target=loop, daemon=True)
        th.start()
        time.sleep(0.3)
        inp.send_text("跑一下\r")
        # 等 UI 把请求从队列取走(或者至少已经入队)
        deadline = time.time() + 3
        while time.time() < deadline and not (t.confirm or not tui._CONFIRM_Q.empty()):
            time.sleep(0.05)
        time.sleep(0.2)
        inp.send_text("y\r")
        deadline = time.time() + 3
        while time.time() < deadline and "allowed" not in seen:
            time.sleep(0.05)
        inp.send_text("/exit\r")
        th.join(3)

    assert seen.get("allowed") is True
    assert not th.is_alive()


def test_ctrl_c_cancels_the_turn_without_exiting(monkeypatch):
    """Ctrl+C 打在输入框上:置工作线程的 cancel_event,程序继续跑。"""
    import contextlib

    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    _quiet(monkeypatch)
    monkeypatch.setattr(tui, "_stdout_to_prompt",
                        lambda *a, **k: contextlib.nullcontext(io.StringIO()))
    seen: dict = {}

    def fake_run(messages, text):
        ev = ctx.current().cancel_event
        deadline = time.time() + 3
        while time.time() < deadline:
            if ev is not None and ev.is_set():
                seen["cancelled"] = True
                return
            time.sleep(0.05)
        seen["cancelled"] = False

    monkeypatch.setattr(cli, "_run_turn", fake_run)

    with create_pipe_input() as inp:
        session = PromptSession(input=inp, output=DummyOutput(), refresh_interval=0.1)
        c = ctx.AgentCtx(role="main")
        t = tui.TUI([], "s", session=session)

        def loop():
            with ctx.use(c):
                t.run()

        th = threading.Thread(target=loop, daemon=True)
        th.start()
        time.sleep(0.3)
        inp.send_text("跑一下\r")
        time.sleep(0.3)
        inp.send_text("\x03")          # Ctrl+C
        deadline = time.time() + 3
        while time.time() < deadline and "cancelled" not in seen:
            time.sleep(0.05)
        inp.send_text("/exit\r")
        th.join(3)

    assert seen.get("cancelled") is True, "Ctrl+C 没有传到工作线程"
    assert not th.is_alive(), "Ctrl+C 把输入循环弄没了"


def test_the_prompt_and_status_bar_are_drawn(monkeypatch):
    """注入一个真 VT 输出,确认提示符和底部状态栏真的画出来了(不只是逻辑跑通)。"""
    import contextlib

    from prompt_toolkit import PromptSession
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    _quiet(monkeypatch)
    monkeypatch.setattr(tui, "_stdout_to_prompt",
                        lambda *a, **k: contextlib.nullcontext(io.StringIO()))
    monkeypatch.setattr(cli, "_run_turn", lambda messages, text: None)

    buf = io.StringIO()
    with create_pipe_input() as inp:
        c = ctx.AgentCtx(role="main")
        t = tui.TUI([], "s")
        t.session = PromptSession(
            input=inp,
            output=Vt100_Output(buf, lambda: Size(rows=24, columns=80),
                                enable_cpr=False),
            rprompt=t._rprompt,
            refresh_interval=0.1,
        )

        def loop():
            with ctx.use(c):
                t.run()

        th = threading.Thread(target=loop, daemon=True)
        th.start()
        time.sleep(0.5)
        inp.send_text("/exit\r")
        th.join(3)

    rendered = buf.getvalue()
    assert "你 > " in rendered, "提示符没画出来"
    # 右侧状态单独验:空闲时为空,有活时才出现。
    assert "".join(fragment[1] for fragment in t._rprompt()) == ""
    t.turn = _Alive()
    assert "正在处理" in "".join(fragment[1] for fragment in t._rprompt())
    assert not th.is_alive()


def test_the_whole_loop_works_through_a_pipe(monkeypatch):
    """用 prompt_toolkit 的 pipe 输入把主循环跑一遍:提交 -> 后台一轮 -> /exit。

    这不能替代真终端上的观感测试,但能把「prompt 返回值 / 唤醒 / 退出」这些最容易
    写错的接线钉住 —— 比如监视器让出提示符时返回的是哨兵,不是用户输入。
    """
    import contextlib

    from prompt_toolkit import PromptSession
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    _quiet(monkeypatch)
    monkeypatch.setattr(tui, "_stdout_to_prompt",
                        lambda *a, **k: contextlib.nullcontext(io.StringIO()))
    seen = []

    def fake_run(messages, text):
        seen.append(text)

    monkeypatch.setattr(cli, "_run_turn", fake_run)

    with create_pipe_input() as inp:
        session = PromptSession(input=inp, output=DummyOutput(), refresh_interval=0.1)
        c = ctx.AgentCtx(role="main")
        t = tui.TUI([], "s", session=session)

        def loop():
            # ContextVar 不跟着新线程走 —— 测试线程也得自己进主 agent 的上下文,
            # 和 _turn_worker 里是同一个规矩。
            with ctx.use(c):
                t.run()

        th = threading.Thread(target=loop, daemon=True)
        th.start()
        time.sleep(0.3)
        inp.send_text("你好\r")
        time.sleep(0.3)
        inp.send_text("/exit\r")
        th.join(3)

    assert not th.is_alive(), "输入循环没有退出"
    assert seen == ["你好"], "提交的话没有进后台一轮"


def test_should_wake_only_for_confirm_requests(monkeypatch):
    """一轮结束/排队指令都在 prompt 里原地处理,只有确认请求需要让出 prompt。"""
    monkeypatch.setattr(cli, "_has_pending_work", lambda: False)
    t = tui.TUI([], "s")
    assert t._should_wake() is False

    t.pending_commands.append("/help")
    assert t._should_wake() is False, "指令等一轮结束再处理,不该踢掉 prompt"

    t.pending_commands.clear()
    t.turn = _Alive()
    assert t._should_wake() is False

    class _Dead:
        def is_alive(self):
            return False

    t.turn = _Dead()
    assert t._should_wake() is False, "轮末收尾在 prompt 里做,不重开输入框"

    tui._CONFIRM_Q.put(tui._Confirm(title="t", body="b", deadline=time.time() + 5))
    assert t._should_wake() is True

    t.confirm = tui._Confirm(title="t", body="b", deadline=time.time() + 5)
    assert t._should_wake() is False, "正在等 y/n,别把确认提示符踢掉"


# ============================== 本机命令快捷方式(! / !!) ==============================

def _fake_shell_run(cmd):
    from agent import user_shell
    return user_shell.ShellRun(command=cmd, cwd=cli.ROOT, code=0,
                               stdout="ok\n", stderr="", elapsed=0.1)


def test_bang_command_runs_and_starts_ai_turn(monkeypatch):
    _quiet(monkeypatch)
    from agent import user_shell
    monkeypatch.setattr(user_shell, "run_command", _fake_shell_run)
    monkeypatch.setattr(tasks, "attached", lambda: None)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        t = tui.TUI([], "s")
        started = []
        monkeypatch.setattr(t, "_start_turn", lambda text: started.append(text))
        t._submit("!echo hi")

    assert started == [None]
    assert len(c.pending_input) == 1
    assert c.pending_input[0].startswith("[系统]")


def test_double_bang_command_does_not_start_a_turn(monkeypatch):
    _quiet(monkeypatch)
    from agent import user_shell
    monkeypatch.setattr(user_shell, "run_command", _fake_shell_run)
    monkeypatch.setattr(tasks, "attached", lambda: None)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        t = tui.TUI([], "s")
        started = []
        monkeypatch.setattr(t, "_start_turn", lambda text: started.append(text))
        t._submit("!!echo hi")

    assert started == []
    assert c.pending_input == []


def test_bang_command_while_a_turn_runs_is_queued(monkeypatch):
    _quiet(monkeypatch)
    from agent import user_shell
    monkeypatch.setattr(user_shell, "run_command", _fake_shell_run)
    monkeypatch.setattr(tasks, "attached", lambda: None)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        t = tui.TUI([], "s")
        t.turn = _Alive()
        t._submit("!echo hi")

        assert t.pending_commands == ["!echo hi"], "轮内命令要排队等本轮结束"
        assert c.pending_input == []

        t.turn = None
        started = []
        monkeypatch.setattr(t, "_start_turn", lambda text: started.append(text))
        t._run_pending_commands()

    assert started == [None]
    assert len(c.pending_input) == 1
