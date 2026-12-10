"""vmserver 的超时收尾:杀进程组,别把管道里的子进程留下。

`Popen(shell=True)` 跑的是 `/bin/sh -c ...`;只 `proc.kill()` 杀掉的是 sh,真正干活
的子进程(apk 下载、composer 解包)会活下来继续占 CPU/带宽/磁盘,而宿主已经看到
「已中断」、可能重发一条 —— 于是两份同时在跑。这里钉住:
  · 命令用 `start_new_session=True` 起,自成一个进程组;
  · 超时时 `os.killpg` 整组杀,拿不到组才退回 `proc.kill()`;
  · 杀不干净时,已经收到的半截输出要捡回来(超时报错往往就靠它看懂)。
"""
from __future__ import annotations

import subprocess

import pytest

import vmserver


@pytest.fixture(autouse=True)
def _unix_bits(monkeypatch):
    """测试机是 Windows,而 guest 是 Linux —— 这几个符号只在那一边存在。"""
    if not hasattr(vmserver.signal, "SIGKILL"):
        monkeypatch.setattr(vmserver.signal, "SIGKILL", 9, raising=False)
    if not hasattr(vmserver.os, "getpgid"):
        monkeypatch.setattr(vmserver.os, "getpgid", lambda pid: pid, raising=False)
    if not hasattr(vmserver.os, "killpg"):
        monkeypatch.setattr(vmserver.os, "killpg", lambda pgid, sig: None, raising=False)


class _Conn:
    def __init__(self) -> None:
        self.sent = b""

    def sendall(self, data: bytes) -> None:
        self.sent += data


class _Proc:
    """假进程:第一次 communicate 超时,之后按剧本返回。"""

    pid = 4321
    returncode = -9

    def __init__(self, second=("ok", b"partial+trace")) -> None:
        self.second = second
        self.calls = 0
        self.killed = False
        self.kwargs: dict = {}

    def communicate(self, timeout=None):
        self.calls += 1
        if self.calls == 1:
            raise subprocess.TimeoutExpired("x", timeout, output=b"partial")
        kind, value = self.second
        if kind == "timeout":
            raise subprocess.TimeoutExpired("x", timeout, output=value)
        return value, None

    def kill(self) -> None:
        self.killed = True


def _exec(monkeypatch, proc, timeout=1):
    monkeypatch.setattr(vmserver.subprocess, "Popen", lambda *a, **k: (
        proc.kwargs.update(k), proc)[1])
    conn = _Conn()
    vmserver.handle_exec(conn, {"command": "apk add x", "timeout": timeout})
    import json
    return json.loads(conn.sent.decode("utf-8"))


def test_the_command_starts_in_its_own_process_group(monkeypatch):
    proc = _Proc()
    _exec(monkeypatch, proc)

    assert proc.kwargs.get("start_new_session") is True, \
        "没有新 session/进程组,超时就只能杀 sh"


def test_timeout_kills_the_whole_group(monkeypatch):
    killed: list[int] = []
    monkeypatch.setattr(vmserver.os, "getpgid", lambda pid: 7777, raising=False)
    monkeypatch.setattr(vmserver.os, "killpg",
                        lambda pgid, sig: killed.append(pgid), raising=False)
    proc = _Proc()

    out = _exec(monkeypatch, proc)

    assert killed == [7777], "killpg 没被调用 —— 子进程会继续跑"
    assert not proc.killed, "整组能杀就别退回只杀外壳"
    assert out["timed_out"] is True
    assert "partial" in out["output"]


def test_falls_back_to_killing_the_shell_when_the_group_is_gone(monkeypatch):
    monkeypatch.setattr(vmserver.os, "getpgid", lambda pid: 1, raising=False)

    def _boom(pgid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(vmserver.os, "killpg", _boom, raising=False)
    proc = _Proc()

    _exec(monkeypatch, proc)

    assert proc.killed is True


def test_partial_output_survives_when_the_group_does_not_die(monkeypatch):
    """有进程自己 setsid 跑了、管道没人关:3 秒后还是超时,也要把半截输出留下。"""
    monkeypatch.setattr(vmserver.os, "getpgid", lambda pid: 7, raising=False)
    monkeypatch.setattr(vmserver.os, "killpg", lambda pgid, sig: None, raising=False)
    proc = _Proc(second=("timeout", b"partial-only"))

    out = _exec(monkeypatch, proc)

    assert out["timed_out"] is True
    assert out["output"] == "partial-only"
