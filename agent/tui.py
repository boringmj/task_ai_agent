"""L2:常驻输入行(交互式终端)。

**它解决的到底是什么**:老 REPL 一轮是**同步**跑在主线程里的 —— 模型/工具不结束,
`_read_multiline` 就不会被调用,用户看起来像被锁死。这里把一轮放进工作线程,主线程
只负责 prompt_toolkit 的输入行:输出由 `patch_stdout` 让到输入行上面。**它不是全屏
TUI,也不是固定底部面板** —— 输入行会随输出重绘(见 README 的已知限制)。
Ctrl+C 不再靠主线程抛 `KeyboardInterrupt`(工作线程收不到),改成 UI 线程置
`ctx.cancel_event`,由 stream / 长工具轮询 / 步间三处自己检查。

**只在真终端上启用**(见 cli.main)。管道/重定向/测试仍走老的 `cli._session_loop`:
它们要的是完整、可解析的逐行文本,不是光标控制。

**和老 REPL 的分工**:
  · 启动(`_bootstrap_session`)、指令处理(`_handle_command`)、一轮的执行(`_run_turn`)
    都是同一份代码 —— 差别只在输入方式、Ctrl+C 和 manual 确认怎么接;
  · rich 的 `Live` 在这里让位给输入行右侧的状态(`ui.TUI_ACTIVE`),否则两套光标
    控制会互相擦;
  · 正文不再边到边画(那需要 Live),但每收到一段会更新右侧状态的字数;完整正文在
    轮末由 cli 一次性渲染;
  · 思考正文走 `ui.ReasoningStream`:在输入行上方的同一行里就地刷新,每次都带
    换行,`你 >` 不会被粘到半句话后面。这里再把 patch_stdout 的重绘间隔从 0.2 秒
    压到 0.1 秒 —— 不然每秒最多 5 帧,逐字到达的思考看着一顿一顿。
"""
from __future__ import annotations

import os
import queue
import signal
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import cli, ctx, tasks, ui, user_shell
from .core import console as core_console

# 老 REPL 的 _IDLE 是"先别等输入,回去看看后台";这里是 prompt_toolkit 的退出结果。
_TUI_IDLE = object()

_YES = {"y", "yes", "是", "允许", "执行", "ok", "确认"}
_NO = {"n", "no", "否", "拒绝", "取消", "cancel", "q", ""}

# 工作线程里的 manual 确认请求 -> UI 线程。**queue 而不是共享变量**:两边都可能先到,
# 而且确认可能因为超时/中断而作废,队列让作废请求自然被跳过。
_CONFIRM_Q: "queue.Queue[_Confirm]" = queue.Queue()


@dataclass
class _Confirm:
    title: str
    body: str
    deadline: float
    answer: bool | None = None
    done: threading.Event = field(default_factory=threading.Event)
    expired: bool = False


def _enable_vt() -> bool:
    """尽力给 stdout 打开 VT 处理。成功返回 True;非 Windows 视为成功。

    rich 在 import 时就按**当时的**控制台模式决定了 `legacy_windows`。Windows 上
    这个位默认可能没开 —— 那样 rich 会用 Win32 legacy 渲染,直接写控制台句柄、
    绕开 `patch_stdout`,把输入行冲烂。所以进入 TUI 前显式打开它,并把 rich 那个
    标记改掉;打不开就说明是老控制台,退回逐行。
    """
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE,
                                            ctypes.POINTER(wintypes.DWORD)]
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = kernel32.GetStdHandle(-11 & 0xFFFFFFFF)   # STD_OUTPUT_HANDLE
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & 0x0004:                       # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:  # noqa: BLE001
        return False


def available() -> bool:
    """这次该不该用固定输入行。

    `AGENT_TUI=0` 强制回老 REPL;默认 auto:真终端 + prompt_toolkit 装得上才用。
    管道/重定向/测试一律 false —— 它们不能承受光标控制。
    """
    mode = os.environ.get("AGENT_TUI", "auto").strip().lower()
    if mode in ("0", "false", "off", "no", "否"):
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    if getattr(core_console, "is_dumb_terminal", False):
        return False
    if getattr(core_console, "legacy_windows", False):
        if not _enable_vt():
            return False
        try:
            core_console.legacy_windows = False   # rich 改用 ANSI,才能走 patch_stdout
        except Exception:  # noqa: BLE001
            return False
    try:
        import prompt_toolkit  # noqa: F401 - 只探可用性
    except Exception:  # noqa: BLE001 - 没装就退回逐行
        return False
    return True


def _confirm_host_shell(title: str, body: str, timeout: float = 90.0) -> bool:
    """工作线程里的 manual 确认:把请求交给 UI,等它答复(y/n)。

    命令正文由**程序**原样打印,不经过模型转述;UI 只负责把 y/n 收回来。
    超时/被 Ctrl+C 打断都按拒绝处理 —— 不能把一轮挂死。
    """
    req = _Confirm(title=title, body=body, deadline=time.time() + timeout)
    try:
        cli.console.print("─" * 46, style="dim")
        cli.console.print(f"! {title}", style="yellow", markup=False)
        cli.console.print(body, markup=False)
        cli.console.print(f"[y] 执行   [n] 拒绝   ({int(timeout)} 秒无响应按拒绝)",
                          style="dim", markup=False)
    except Exception:  # noqa: BLE001 - 打不出来也要继续等答复
        pass
    _CONFIRM_Q.put(req)
    while not req.done.wait(0.25):
        stop = getattr(ctx.current(), "host_confirm_stop", None)
        if stop is not None and stop.is_set():
            req.answer = False
            req.expired = True
            req.done.set()
            try:
                cli.console.print("\n已中断,按拒绝处理。", style="dim", markup=False)
            except Exception:  # noqa: BLE001
                pass
            return False
        if time.time() >= req.deadline:
            req.answer = False
            req.expired = True
            req.done.set()
            try:
                cli.console.print("\n等待超时,已拒绝。", style="dim", markup=False)
            except Exception:  # noqa: BLE001
                pass
            return False
    return bool(req.answer)


# prompt_toolkit 的 Windows 输入层有两套读法:
#   · Vt100ConsoleInputReader:现代 Windows 默认走它,但 `_get_keys` **只转发 u_char**,
#     把 ControlKeyState 丢了 —— Shift+Enter / Ctrl+Enter 和 Enter 完全一样;
#   · ConsoleInputReader:读 KEY_EVENT_RECORD,能看到修饰键。
# 所以 TUI 强制用后者,并在事件层把「带 Shift/Ctrl 的 Enter」收成 ControlJ(=换行);
# 无修饰的 Enter 仍是 ControlM(=提交)。这样不需要终端支持 CSI-u / kitty 协议。
try:
    from prompt_toolkit.input.win32 import ConsoleInputReader as _ConsoleInputReader
    from prompt_toolkit.key_binding.key_processor import KeyPress as _KeyPress
    from prompt_toolkit.keys import Keys as _Keys
except Exception:  # noqa: BLE001 - 非 Windows / 没装 prompt_toolkit
    _ConsoleInputReader = None
    _KeyPress = None
    _Keys = None


if _ConsoleInputReader is not None:

    class _ShiftEnterReader(_ConsoleInputReader):
        """把 Shift+Enter 和 Ctrl+Enter 变成 ControlJ,其余键保持原样。"""

        def _event_to_key_presses(self, ev):
            state = ev.ControlKeyState
            ctrl = state & (self.LEFT_CTRL_PRESSED | self.RIGHT_CTRL_PRESSED)
            if ev.KeyDown and ev.VirtualKeyCode == 0x0D and (
                    state & self.SHIFT_PRESSED or ctrl):
                return [_KeyPress(_Keys.ControlJ, "\n")]
            return super()._event_to_key_presses(ev)

else:
    _ShiftEnterReader = None


def _make_input():
    """TUI 的输入口:Windows 上用能看见修饰键的 ConsoleInputReader。"""
    from prompt_toolkit.input import create_input

    if sys.platform != "win32" or _ShiftEnterReader is None:
        return create_input()

    from prompt_toolkit.input.win32 import Win32Input

    inp = Win32Input()
    old = inp.console_input_reader
    try:
        old.close()
    except Exception:  # noqa: BLE001
        pass
    inp._use_virtual_terminal_input = False   # 不要走丢修饰键的那条路
    inp.console_input_reader = _ShiftEnterReader()
    return inp


def _enter_bindings(tui=None):
    """Enter 提交、ControlJ(Shift/Ctrl+Enter 映射而来)换行。

    `multiline=True` 让 prompt_toolkit 用多行编辑区显示换行;默认的 Enter 在
    multiline 下是换行,这里显式绑成提交,和用户要的「Enter 提交」一致。
    """
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.filters import Condition

    kb = KeyBindings()
    pick_active = Condition(
        lambda: tui is not None and getattr(tui, "_pick_running", lambda: False)())

    @kb.add("c-m")
    def _submit(event):
        # **空回车不提交、也不让 prompt 返回**。返回一次,外层循环就会再进一次
        # `session.prompt()`,终端上就多印一行 `你 >`;一轮正在跑时连按几下回车,
        # 屏幕立刻变成一排 `你 > ... 正在处理…`。
        # 确认框和临时询问(如 /pick 的补充说明)例外:空回车仍算提交 ——
        # 确认框里是拒绝,询问里是「不写说明直接发送」。
        if not event.current_buffer.text.strip():
            if tui is not None and (getattr(tui, "confirm", None) is not None
                                    or getattr(tui, "_asking", False)):
                event.current_buffer.validate_and_handle()
            return
        # **真实输入一律照常提交**,包括模型响应期间输入的 —— 内容会留在
        # scrollback 的 `你 > 内容` 行里,不能为了少画一个框把它清掉。
        # 只清理空输入(上面);轮末不再重开 prompt(见 _watch)。
        event.current_buffer.validate_and_handle()

    @kb.add("c-j")
    def _newline(event):
        event.current_buffer.insert_text("\n")

    # 非 VT 输入路径下,Ctrl+Enter 可能被拆成 Escape + ControlJ。
    @kb.add("escape", "c-j")
    def _newline2(event):
        event.current_buffer.insert_text("\n")

    # /pick 等待选择期间,终端按 Esc 取消(只在 pick 活跃时生效,eager 避免等
    # escape 序列超时才响应;此时不会有 Ctrl+Enter 提交流程需要它让路)。
    @kb.add("escape", filter=pick_active, eager=True)
    def _cancel_pick(event):
        if tui is not None:
            tui._cancel_pick()

    return kb


def _is_pick_command(raw: str) -> bool:
    """输入的指令主名是不是 /pick(带参数时也要认出来,好交给异步路径取消)。"""
    s = (raw or "").lstrip()
    if not s.startswith("/"):
        return False
    return s.split(None, 1)[0].lower() == "/pick"


def _flush_seconds() -> float:
    """两次重绘之间至少隔多久,默认 0.1 秒(每秒最多 10 帧)。

    `patch_stdout()` 内部就是 `StdoutProxy(raw=True)`,但它的
    `sleep_between_writes`(默认 0.2 秒)不开放 —— 一个批次写完后先睡 0.2 秒
    再接下一批,也就是**每秒最多重绘 5 次**。逐字到达的思考在这点刷新率下看着
    就是一顿一顿的;其实每次重绘只差一行字,0.1 秒一帧跟得上出字速度,也便宜。
    老机器/慢终端嫌重绘贵,就把 `AGENT_TUI_FLUSH` 调大。
    """
    raw = os.environ.get("AGENT_TUI_FLUSH")
    if raw is None:
        return 0.1
    try:
        # 上限别卡得太死:慢终端上就是想「少刷几次」。
        return max(0.0, min(5.0, float(raw)))
    except (TypeError, ValueError):
        return 0.1


@contextmanager
def _stdout_to_prompt(every: float | None = None):
    """把 stdout 挪到输入行上方,重绘间隔见 `_flush_seconds`。"""
    from prompt_toolkit.patch_stdout import StdoutProxy

    every = _flush_seconds() if every is None else every
    proxy = StdoutProxy(raw=True, sleep_between_writes=every)
    with proxy:
        out, err = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = proxy
        try:
            yield proxy
        finally:
            sys.stdout, sys.stderr = out, err


class TUI:
    """主线程:输入框 + 后台一轮。所有 prompt_toolkit 对象只在主线程用。"""

    def __init__(self, messages: list[dict], session_id: str, session=None) -> None:
        self.messages = messages
        self.session_id = session_id
        self.session = session              # PromptSession;测试时注入 pipe 输入
        self.turn: threading.Thread | None = None
        self.pending_commands: list[str] = []
        self.confirm: _Confirm | None = None
        self._asking = False               # 正在临时询问一行文字(见 _ask_text)
        # /pick 异步执行:主线程保持输入框可用,才能接住终端 Esc;完成/取消后清理。
        self._pick_thread: threading.Thread | None = None
        self._pick_ctx = None
        self.exit = False

    # ---------------------------------------------------------------- 主循环

    def run(self) -> None:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.history import InMemoryHistory

        # 启动期 agent.py 把 SIGINT 设成了忽略;这里把中断还给交互层。
        # prompt_toolkit 在 prompt 期间会自己接 Ctrl+C(见下面的 KeyboardInterrupt)。
        # 测试会在工作线程里跑这套循环 —— signal 只能在主线程设,设不了就算了
        # (生产入口永远在主线程)。
        try:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        except ValueError:
            pass
        ctx.current().confirm = _confirm_host_shell
        ctx.current().ask_text = self._ask_text
        # 输入不再走旧的 _INPUT 队列;主 agent 的轮内输入由 _submit 追加到 pending_input。
        ctx.current().input_poll = None
        ui.set_tui(True)

        try:
            if self.session is None:
                # 历史只放进程内:**不把用户敲过的话另写一份到磁盘**。对话本身已经落进
                # 会话存档了;再开一个 history 文件只会多一份可能带敏感内容的副本。
                self.session = PromptSession(
                    history=InMemoryHistory(),
                    input=_make_input(),
                    # 多行编辑区:换行后输入区会向上长,而不是挤成一行。
                    multiline=True,
                    key_bindings=_enter_bindings(self),
                    # 状态放在输入行右侧,而不是底部工具栏:底部栏会把提示符顶到
                    # 屏幕上方、中间留一大片空;右侧只在有事时出现,也不占行。
                    rprompt=self._rprompt,
                    refresh_interval=0.25,
                    enable_history_search=True,
                )
                # 单独按 Esc 取消 /pick 时别等默认的 0.5 秒转义序列超时。
                try:
                    self.session.app.ttimeoutlen = 0.1
                except Exception:  # noqa: BLE001 - 老版本/测试注入对象没有该属性
                    pass

            # **整个会话期间都代理 stdout**(不只是 prompt 那一刻)—— 工作线程的输出
            # 可能正好落在两次 prompt 之间;那时没有 app,代理会直接写,也不会冲掉输入行。
            with _stdout_to_prompt() as proxy:
                # 思考行要就地重写,得知道「上面那行还是不是我们的」;这一层记下
                # 别的线程往终端写没写过(见 ui._WriteGate)。
                saved_out, saved_err = sys.stdout, sys.stderr
                sys.stdout = sys.stderr = ui.install_write_gate(proxy)
                try:
                    while not self.exit:
                        try:
                            self._drain()
                            if self.exit:
                                break
                            self._poll_pick()
                            self._run_pending_commands()
                            if self.exit:
                                break
                            req = self._take_confirm()
                            if req is not None:
                                self._ask_confirm(req)
                                continue
                            if self._start_pending_input():
                                continue
                            if self._start_idle_work():
                                continue
                            try:
                                text = self.session.prompt(
                                    self._prompt(),
                                    pre_run=self._pre_run,
                                )
                            finally:
                                # 退出时 prompt_toolkit 把光标放到了输入行下面一行;
                                # 思考行得知道这件事(见 ui.note_prompt_exit)。
                                ui.note_prompt_exit()
                        except KeyboardInterrupt:
                            self._on_interrupt()
                            continue
                        except EOFError:
                            # 控制台上 Ctrl+D 只是"想退出输入";退出仍然只认 /exit。
                            cli.console.print("(退出用 /exit)", style="dim")
                            continue
                        if text is _TUI_IDLE:
                            # 后台监视器让出的提示符:回去处理唤醒原因,这**不是**输入。
                            continue
                        self._submit(text)
                finally:
                    # 就算 _stdout_to_prompt 是被替掉的(测试),也要把 stdout 还回去。
                    sys.stdout, sys.stderr = saved_out, saved_err
        finally:
            self._shutdown()

    # ---------------------------------------------------------------- 提示符 / 状态栏

    def _prompt(self):
        from prompt_toolkit.formatted_text import FormattedText
        tid = tasks.attached()
        if tid:
            # 用 FormattedText 而不是字符串:提示符里的 [t2] 是**普通文字**,不能被
            # 当成 HTML/markup 解析(和旧 REPL 的 `[t2] > ` 同一个理由)。
            return FormattedText([("class:prompt", f"[{tid}] > ")])
        return FormattedText([("class:prompt", "你 > ")])

    def _rprompt(self):
        from prompt_toolkit.formatted_text import FormattedText
        if self._pick_running():
            return FormattedText([("class:rprompt", "/pick 等待选择 · 终端 Esc 取消")])
        if self.confirm is not None:
            left = max(0, int(self.confirm.deadline - time.time()))
            return FormattedText([("class:rprompt", f"确认[y/n] · 剩余 {left}s")])
        status = ui.status_text()
        if not status and self.turn is not None and self.turn.is_alive():
            status = "正在处理…"
        # 空闲时什么都不显示:输入行保持干净,提示符本身就是全部信息。
        return FormattedText([("class:rprompt", status)]) if status else FormattedText()

    # ---------------------------------------------------------------- 唤醒 / 收尾

    def _pre_run(self) -> None:
        from prompt_toolkit.application import get_app
        app = get_app()
        # 后台任务在 app 的 loop 里跑;app 退出时 prompt_toolkit 会取消它。
        app.create_background_task(self._watch(app))

    async def _watch(self, app) -> None:
        import asyncio

        while app.is_running:
            await asyncio.sleep(0.2)
            if not app.is_running:
                return
            # **一轮结束时不要退出 prompt。** 退出一次,外层就会再画一行 `你 >`;
            # 模型响应期间输入过内容时,结束时就会看到两个输入框。这里在 prompt
            # 还活着的时候把收尾/下一轮做掉:答案从上面滚过,输入行还是同一行。
            if self.turn is not None and not self.turn.is_alive():
                if self.pending_commands:
                    # 指令要改对话/会话,交回外层(run 循环)执行,这里必须让出 prompt。
                    try:
                        app.exit(result=_TUI_IDLE)
                    except Exception:  # noqa: BLE001
                        pass
                    return
                self._drain()
                self._start_pending_input()
                self._start_idle_work()
                continue
            if self._should_wake() and not self.session.default_buffer.text.strip():
                try:
                    app.exit(result=_TUI_IDLE)
                except Exception:  # noqa: BLE001 - app 刚好已经结束,不用再管
                    pass
                return
            # /pick 在线程里跑:完成时在这儿收尾并处理它排入的 pending_input。
            if self._poll_pick():
                continue

    def _should_wake(self) -> bool:
        """还需要让出 prompt 的事:**只剩确认请求**(其余在一轮结束时原地处理)。"""
        if self.confirm is not None:
            return False                 # 正在等 y/n,别把确认提示符踢掉
        return not _CONFIRM_Q.empty()

    def _drain(self) -> None:
        """本轮已经结束就收线。**输入不在这里接** —— 先让排队指令跑完。"""
        t = self.turn
        if t is None:
            # 没有正在跑的一轮,确认请求必然是旧一轮的残渣。
            self._invalidate_confirms()
            return
        if not t.is_alive():
            t.join()
            self.turn = None
            ctx.current().cancel_event = None
            # 这一轮都结束了,还挂着的确认请求只可能来自已经被取消的那条工具线程;
            # 不作废的话,它会跳出来让用户确认一件已经不会再执行的事。
            self._invalidate_confirms()

    def _invalidate_confirms(self) -> None:
        if self.confirm is not None:
            req = self.confirm
            req.answer = False
            req.expired = True
            req.done.set()
            self.confirm = None
        while True:
            try:
                req = _CONFIRM_Q.get_nowait()
            except queue.Empty:
                return
            req.answer = False
            req.expired = True
            req.done.set()

    def _start_pending_input(self) -> bool:
        """上一轮结束时没赶上下一个安全点的输入:单独起一轮把它送进去。

        不这么做的话,那些行会留到用户下一次发言之后 —— 顺序就反了。
        """
        if self.turn is not None:
            return False
        if not ctx.current().pending_input:
            return False
        self._start_turn(None)
        return True

    def _start_idle_work(self) -> bool:
        if self.turn is not None:
            return False
        try:
            pending = cli._has_pending_work()
        except Exception:  # noqa: BLE001
            return False
        if not pending:
            return False
        cli.console.print()
        cli.console.print("(有系统消息/后台结果待处理,主 agent 主动处理)", style="dim")
        self._start_turn(None)
        return True

    def _shutdown(self) -> None:
        if self._pick_running():
            self._cancel_pick()
        ev = getattr(ctx.current(), "cancel_event", None)
        if ev is not None:
            ev.set()
        if self._pick_thread is not None and self._pick_thread.is_alive():
            self._pick_thread.join(timeout=3)
        # 先作废确认请求,再等一轮结束 —— 否则工作线程可能正卡在「等 y/n」上,
        # 白白等满 join 的超时。
        self._invalidate_confirms()
        if self.turn is not None and self.turn.is_alive():
            self.turn.join(timeout=3)
        ctx.current().cancel_event = None
        ctx.current().confirm = None
        ctx.current().ask_text = None
        # 万一是异常路径退出来的,提示符 app 可能还开着;收掉它再关 stdout 代理。
        try:
            app = getattr(self.session, "app", None)
            if app is not None and app.is_running:
                app.exit()
        except Exception:  # noqa: BLE001
            pass
        ui.set_tui(False)

    # ---------------------------------------------------------------- 输入分发

    def _submit_mid_turn(self, text: str) -> None:
        """一轮正在跑时收到的话/指令:不退出 prompt,只排进对应队列。

        由 key binding 直接调用(正常路径),`_submit` 也用它兜住注入的 session。
        """
        raw = (text or "").rstrip()
        if not raw.strip():
            return
        # `!`/`!!` 本机命令也要排队:它会占终端/跑长命令,不能和正在跑的一轮抢。
        if user_shell.is_shell_line(raw):
            self.pending_commands.append(raw)
            cli.console.print("(!命令已排队,本轮结束后执行)", style="dim")
            return
        tid = tasks.attached()
        # 接管状态下,**不带头斜杠的话就是说给那个子 agent 的**。
        if tid and not raw.lstrip().startswith("/"):
            cli.console.print(tasks.tell(tid, raw), style="dim")
            return
        if raw.strip().lower() in cli._EXIT_WORDS:
            raw = "/exit"
        if raw.lstrip().startswith("/"):
            # 指令要改对话/会话/模式,不能和正在跑的一轮并发改。先排队;
            # /exit 额外先把这一轮停下来,不然要等它自然结束才能退。
            self.pending_commands.append(raw)
            if raw.startswith("/exit"):
                self._cancel()
            cli.console.print("(指令已排队,本轮结束后执行)", style="dim")
            return
        # 交给模型的原话,**在下一个安全点**由 loop._take_pending 插进对话。
        # 不能直接往 messages 里塞:它可能正卡在 tool 配对中间。
        ctx.current().pending_input.append(raw)
        cli.console.print("(已收到,下一步送达;Ctrl+C 停下这一轮)", style="dim")

    def _submit(self, text: str) -> None:
        raw = (text or "").rstrip()
        if not raw.strip():
            return
        if self._pick_running():
            cli.console.print("(/pick 正在等待选择;按 Esc 取消后再操作)", style="dim")
            return
        # 一轮刚好在这行提交前结束:先把状态收干净,这行才不会当成"上一轮的输入"。
        if self.turn is not None and not self.turn.is_alive():
            self._drain()
        if self.turn is not None:
            # 绝大多数轮内输入已经由 key binding 消费;这里是注入 session /
            # 默认绑定的兜底路径。
            self._submit_mid_turn(raw)
            return

        # 终端本机命令快捷方式:在接管判断之前处理,属于用户自己的终端操作。
        if user_shell.is_shell_line(raw):
            try:
                start_turn = cli._run_shell_shortcut(raw)
            except KeyboardInterrupt:
                cli.console.print("(命令已中断)", style="dim")
                return
            except Exception as exc:  # noqa: BLE001 - 用户输入不能弄崩 TUI
                cli.console.print(
                    f"! 终端命令处理失败:{type(exc).__name__}: {exc}",
                    style="yellow", markup=False)
                return
            if start_turn:
                self._start_turn(None)
            return

        tid = tasks.attached()
        if tid and not raw.lstrip().startswith("/"):
            cli.console.print(tasks.tell(tid, raw), style="dim")
            return
        if raw.strip().lower() in cli._EXIT_WORDS:
            raw = "/exit"
        if raw.lstrip().startswith("/"):
            if _is_pick_command(raw):
                # /pick 要等用户在浏览器里点选(最长 2 分钟),不能堵住主线程:
                # 放到后台线程,输入框继续活着,才能接住终端 Esc。
                self._start_pick_command(raw)
                return
            try:
                handled, should_exit = cli._handle_command(raw, self.messages)
            except KeyboardInterrupt:
                # 指令执行期间(如 /pick 等浏览器点选)按 Ctrl+C:
                # 只打断这条指令,别让 KeyboardInterrupt 穿过 _submit 退出整个程序。
                cli.console.print("(指令已中断)", style="dim")
                return
            if should_exit:
                self.exit = True
            elif not handled:
                # 像 `/reports/x.md 看一下` 这种:不是指令,是一句话。
                self._start_turn(raw)
            return
        self._start_turn(raw)

    def _pick_running(self) -> bool:
        return self._pick_thread is not None

    def _start_pick_command(self, raw: str) -> None:
        if self._pick_running():
            return
        c = ctx.current()
        c.cancel_event = threading.Event()
        self._pick_ctx = c

        def worker():
            try:
                with ctx.use(c):
                    try:
                        _handled, should_exit = cli._handle_command(
                            raw, self.messages)
                    except KeyboardInterrupt:
                        cli.console.print("(指令已中断)", style="dim")
                        return
                    except Exception as exc:  # noqa: BLE001
                        cli.console.print(
                            f"! 指令执行失败:{type(exc).__name__}: {exc}",
                            style="yellow", markup=False)
                        return
                if should_exit:
                    self.exit = True
            finally:
                pass

        th = threading.Thread(target=worker, daemon=True, name="tui-pick")
        self._pick_thread = th
        th.start()

    def _cancel_pick(self) -> bool:
        """取消正在等待的 /pick:置取消信号并触发浏览器动作取消钩子。"""
        c = self._pick_ctx
        if c is None:
            return False
        ev = getattr(c, "cancel_event", None)
        if ev is not None:
            ev.set()
        cancel = getattr(c, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001
                pass
        return True

    def _poll_pick(self) -> bool:
        """后台 /pick 线程结束后收尾(清状态、处理它排入的待输入)。"""
        th = self._pick_thread
        if th is None or th.is_alive():
            return False
        th.join()
        c = self._pick_ctx
        self._pick_thread = None
        self._pick_ctx = None
        if c is not None:
            c.cancel_event = None
        self._start_pending_input()
        return True

    def _run_pending_commands(self) -> None:
        if self._pick_running():
            return
        while self.pending_commands and self.turn is None and not self.exit:
            text = self.pending_commands.pop(0)
            if _is_pick_command(text):
                self._start_pick_command(text)
                return
            if user_shell.is_shell_line(text):
                try:
                    start_turn = cli._run_shell_shortcut(text)
                except KeyboardInterrupt:
                    cli.console.print("(命令已中断)", style="dim")
                    continue
                except Exception as exc:  # noqa: BLE001
                    cli.console.print(
                        f"! 终端命令处理失败:{type(exc).__name__}: {exc}",
                        style="yellow", markup=False)
                    continue
                if start_turn:
                    self._start_turn(None)
                continue
            try:
                handled, should_exit = cli._handle_command(text, self.messages)
            except KeyboardInterrupt:
                cli.console.print("(指令已中断)", style="dim")
                return
            if should_exit:
                self.exit = True
                return
            if not handled:
                self._start_turn(text)
                return

    def _take_confirm(self) -> _Confirm | None:
        while True:
            try:
                req = _CONFIRM_Q.get_nowait()
            except queue.Empty:
                return None
            if req.done.is_set():        # 已经超时/中断的请求,跳过
                continue
            if self.turn is None or not self.turn.is_alive():
                # 没有活着的一轮:这条请求只可能来自已经作废的工具线程。
                req.answer = False
                req.expired = True
                req.done.set()
                continue
            self.confirm = req
            return req

    def _ask_confirm(self, req: _Confirm) -> None:
        from prompt_toolkit.formatted_text import FormattedText
        try:
            while not req.done.is_set() and not self.exit:
                try:
                    try:
                        text = self.session.prompt(
                            FormattedText([("class:prompt", "确认[y/n] > ")]),
                            pre_run=lambda: self._pre_confirm(req),
                            rprompt=self._rprompt,
                        )
                    finally:
                        ui.note_prompt_exit()
                except KeyboardInterrupt:
                    req.answer = False
                    req.expired = True
                    req.done.set()
                    self._cancel()
                    cli.console.print("(已中断,按拒绝处理)", style="dim")
                    break
                except EOFError:
                    continue
                if text is _TUI_IDLE:
                    # 监视器发现确认已经超时/被作废,让出了提示符。
                    break
                ans = text.strip().lower()
                if ans in _YES:
                    req.answer = True
                    req.done.set()
                    cli.console.print("已允许。", style="dim")
                    break
                if ans in _NO:
                    req.answer = False
                    req.done.set()
                    cli.console.print("已拒绝。", style="dim")
                    break
                cli.console.print("请输入 y(执行)或 n(拒绝)。", style="dim")
        finally:
            self.confirm = None

    def _ask_text(self, prompt: str = "说明 > ") -> str | None:
        """临时问一行用户输入(目前给 /pick 补元素说明用)。

        指令在 `_submit` / `_run_pending_commands` 里执行,这时外层那次
        `session.prompt()` 已经退出,所以可以同步再开一次 prompt。Ctrl+C / EOF
        返回 None(放弃这次发送),**不能把 KeyboardInterrupt 放出去** ——
        `_submit` 不在主循环的 try 里,放出去会把整个 TUI 循环带走。
        """
        from prompt_toolkit.formatted_text import FormattedText
        self._asking = True
        try:
            try:
                return self.session.prompt(
                    FormattedText([("class:prompt", prompt)]))
            except KeyboardInterrupt:
                return None
            except EOFError:
                return None
        finally:
            self._asking = False
            ui.note_prompt_exit()

    def _pre_confirm(self, req: _Confirm) -> None:
        from prompt_toolkit.application import get_app
        app = get_app()
        app.create_background_task(self._watch_confirm(app, req))

    async def _watch_confirm(self, app, req: _Confirm) -> None:
        import asyncio

        while app.is_running and not req.done.is_set():
            await asyncio.sleep(0.2)
        if app.is_running:
            # 工作线程已经超时/被中断 —— 把提示符收回来,别让用户对着一个
            # 已经没有意义的 y/n 提示发呆。
            try:
                app.exit(result=_TUI_IDLE)
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 一轮

    def _start_turn(self, text: str | None) -> None:
        c = ctx.current()
        # **Event 要在起线程之前挂上**:UI 线程按 Ctrl+C 时拿到的是同一个对象;
        # 等线程起来再建会漏掉最开始那一下。
        c.cancel_event = threading.Event()
        self.turn = threading.Thread(
            target=self._turn_worker, args=(c, text), daemon=True, name="agent-turn")
        self.turn.start()

    def _turn_worker(self, c, text: str | None) -> None:
        try:
            # ContextVar 不跟着新线程走(见 ctx.py):必须自己 use 主 agent 的上下文,
            # 否则权限、输出口、用量全落到默认上下文里。
            # **c 必须由 _start_turn 传进来** —— 工作线程里现取 `ctx.current()` 拿到的是
            # 默认上下文,不是主 agent 那一份(实测:取消事件和权限全丢了)。
            with ctx.use(c):
                cli._run_turn(self.messages, text)
        except BaseException as exc:  # noqa: BLE001 - 工作线程的异常不能把 UI 弄死
            try:
                cli.console.print(
                    f"! 轮次异常:{type(exc).__name__}: {exc}",
                    style="yellow", markup=False)
            except Exception:  # noqa: BLE001
                pass
        finally:
            c.cancel_event = None

    def _cancel(self) -> None:
        ev = getattr(ctx.current(), "cancel_event", None)
        if ev is not None:
            ev.set()

    def _on_interrupt(self) -> None:
        """Ctrl+C:打断当前操作,**永不退出程序**。"""
        # 正在确认:先把它按拒绝收掉,再取消这一轮(和老 REPL 的落点一致)。
        req = self.confirm
        if req is not None:
            req.answer = False
            req.expired = True
            req.done.set()
            self.confirm = None
        if self._pick_running():
            self._cancel_pick()
            try:
                cli.console.print("(正在取消 /pick 选择…)", style="dim")
            except Exception:  # noqa: BLE001
                pass
            try:
                self.session.default_buffer.reset()
            except Exception:  # noqa: BLE001
                pass
            return
        if self.turn is not None and self.turn.is_alive():
            self._cancel()
            try:
                cli.console.print("(已请求停止这一轮…)", style="dim")
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                cli.console.print("(Ctrl+C 只打断当前操作;退出用 /exit)", style="dim")
            except Exception:  # noqa: BLE001
                pass
        try:
            self.session.default_buffer.reset()   # 清掉没提交的半行
        except Exception:  # noqa: BLE001
            pass


def run() -> None:
    """启动固定输入行。**启动期和指令处理复用 cli 的实现**,这里只换输入层。"""
    messages, session_id = cli._bootstrap_session()
    cli.console.print(
        "回车提交;跑的时候也可以直接打字,消息会在下一步送达;"
        "Ctrl+C 只打断当前操作,不会退出程序(退出用 /exit)。", style="dim")
    cli.console.print("本机命令:!命令 在工作区执行并交给 AI;!!命令 仅在本机执行。",
                      style="dim", markup=False)
    TUI(messages, session_id).run()
