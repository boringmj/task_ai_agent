"""vm 工具的 socket 读:Ctrl+C 要及时落地。

vmserver 要等命令跑完才回一行 JSON。原来用 `makefile().readline()` 一直阻塞到那一刻
(长任务就是几百秒),而 Windows 上 SIGINT 只在回到 Python 字节码时才抛出 —— 按多久
都没反应。TUI 下更直接:Ctrl+C 是跨线程置 cancel_event,得由读循环自己查。

这里钉住三条:每 0.5 秒轮询取消;超时是**总时限**;数据分片到达时照常拼起来。
"""
from __future__ import annotations

import socket
import threading

import pytest

import helpers  # noqa: F401 - 先把测试环境钉好
from agent import ctx
from agent.tools import vm


class _Chunks:
    """假 socket:按剧本吐数据;`None` 表示这一次 recv 超时。剧本用完后一直超时。"""

    def __init__(self, script=(), close_when_done: bool = False) -> None:
        self.script = list(script)
        self.close_when_done = close_when_done
        self.timeouts: list[float] = []
        self.send_timeouts: list[float | None] = []
        self.sent = b""
        self.closed = False

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)

    def recv(self, _n: int) -> bytes:
        if self.script:
            item = self.script.pop(0)
            if item is None:
                raise socket.timeout
            return item
        if self.close_when_done:      # 对端断开:recv 返回空串
            return b""
        raise socket.timeout

    def sendall(self, data: bytes) -> None:
        self.sent += data
        self.send_timeouts.append(self.timeouts[-1] if self.timeouts else None)

    def close(self) -> None:
        self.closed = True


def _main_ctx(cancel: bool = False):
    c = ctx.AgentCtx(role="main")
    c.cancel_event = threading.Event()
    if cancel:
        c.cancel_event.set()
    return c


# ============================== 读一行 ==============================

def test_recv_line_joins_chunks_across_timeouts():
    """JSON 一行可能分几次到达;中间的空轮不该把它截断。"""
    sock = _Chunks([b'{"ok": ', None, b'true}\n'])
    line, rest = vm._recv_line(sock, 5)
    assert line == b'{"ok": true}\n'
    assert rest == b""
    assert all(t <= vm._POLL for t in sock.timeouts), "每次 recv 都得是短超时,才能回来查取消"


def test_recv_line_hands_back_bytes_after_the_newline():
    """ack 之后的字节(vmserver 先连上游再回 ack,SSH banner 可能挤在一起)不能丢。"""
    sock = _Chunks([b'{"ok": true}\nSSH-2.0-OpenSSH_9.7'])
    line, rest = vm._recv_line(sock, 5)
    assert line == b'{"ok": true}\n'
    assert rest == b"SSH-2.0-OpenSSH_9.7"


def test_recv_line_can_ignore_cancel_for_the_exit_flush():
    """退出前的 sync 不能被挂起的 Ctrl+C 掐掉 —— 否则 QEMU 被 kill 时页缓存没落盘。"""
    sock = _Chunks([b'{"ok": true}\n'])
    with ctx.use(_main_ctx(cancel=True)):
        line, _rest = vm._recv_line(sock, 5, respect_cancel=False)
    assert line == b'{"ok": true}\n'


def test_recv_line_stops_at_the_deadline():
    """超时是总时限 —— 不能因为对端一直不吭声就无限等。"""
    sock = _Chunks()
    with pytest.raises(TimeoutError):
        vm._recv_line(sock, 0.05)


def test_recv_line_checks_cancel_while_waiting():
    sock = _Chunks()
    with ctx.use(_main_ctx(cancel=True)):
        with pytest.raises(KeyboardInterrupt):
            vm._recv_line(sock, 5)


def test_recv_line_returns_what_it_has_when_the_peer_closes():
    sock = _Chunks([b'{"ok": true}'], close_when_done=True)
    line, rest = vm._recv_line(sock, 5)
    assert line == b'{"ok": true}' and rest == b""


# ============================== 读到关闭 ==============================

def test_recv_all_stops_on_close():
    sock = _Chunks([b"ab", b"cd", b""])
    assert vm._recv_all(sock, 5, 100) == b"abcd"


def test_recv_all_stops_at_the_limit():
    sock = _Chunks([b"1234", b"5678", b"9"])
    assert vm._recv_all(sock, 5, 6) == b"12345678"


def test_recv_all_checks_cancel_while_waiting():
    sock = _Chunks()
    with ctx.use(_main_ctx(cancel=True)):
        with pytest.raises(KeyboardInterrupt):
            vm._recv_all(sock, 5, 100)


# ============================== 接进 vm_run ==============================

def _ready(monkeypatch, sock):
    monkeypatch.setattr(vm, "vm_state_get", lambda: {"status": "ready", "step": ""})
    monkeypatch.setattr(vm, "_vm_vmserver_host_port", 1)
    monkeypatch.setattr(vm, "_vm_token", "t")
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: sock)
    return sock


def test_vm_run_parses_the_response(monkeypatch):
    sock = _ready(monkeypatch, _Chunks([b'{"ok": true, "output": "hi", "rc": 0}\n']))
    with ctx.use(_main_ctx()):
        assert vm.vm_run("true") == "hi"
    assert sock.closed, "无论成功失败都要把 socket 关掉"


def test_vm_run_raises_interrupt_while_waiting(monkeypatch):
    """等待期间按 Ctrl+C:立刻抛出去,而不是等命令自己跑完。"""
    sock = _ready(monkeypatch, _Chunks())
    with ctx.use(_main_ctx(cancel=True)):
        with pytest.raises(KeyboardInterrupt):
            vm.vm_run("sleep 999")
    assert sock.closed


def test_vm_tcp_keeps_a_greeting_that_arrived_with_the_ack(monkeypatch):
    """服务端连上就打招呼(Redis/MySQL 都这样):问候和 ack 挤在一次读里也要留住。"""
    sock = _Chunks([b'{"ok": true, "proxy": true}\n+PONG\r\n'], close_when_done=True)
    _ready(monkeypatch, sock)
    with ctx.use(_main_ctx()):
        out = vm.vm_tcp("127.0.0.1", 6379, "*1\r\n")
    assert "PONG" in out
    assert sock.send_timeouts[-1] == 30, \
        "ack 读留下的 0.5 秒超时不能跟着这一次发送"


def test_vm_fetch_keeps_an_early_response_that_arrived_with_the_ack(monkeypatch):
    body = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"
    sock = _Chunks([b'{"ok": true, "proxy": true}\n' + body], close_when_done=True)
    _ready(monkeypatch, sock)
    with ctx.use(_main_ctx()):
        out = vm.vm_fetch("http://127.0.0.1:8080/x")
    assert "200 OK" in out and "hi" in out


def test_vm_run_reports_the_server_timeout(monkeypatch):
    """宿主等超时和「命令超时」不是一回事:要说清命令可能还在 guest 里跑。"""
    _ready(monkeypatch, _Chunks())
    # 把总时限压到很小,免得测试真的等 timeout+30 秒;辅助函数本身照常跑。
    original = vm._recv_line
    monkeypatch.setattr(vm, "_recv_line", lambda sock, _timeout: original(sock, 0.05))
    with ctx.use(_main_ctx()):
        text = vm.vm_run("sleep 999")
    assert "预期时间内返回" in text
    assert "还在 guest 里跑" in text
