"""终端里的本机命令快捷方式:`!命令` 交给 AI,`!!命令` 仅本地。"""
from __future__ import annotations

import io

from rich.console import Console

from agent import cli, commands, ctx, session, user_shell
from agent.core import ROOT


def _quiet(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=110))
    return out


def _res(command="echo hi", cwd=None, code=0, stdout="hi\n", stderr="",
         interrupted=False):
    return user_shell.ShellRun(
        command=command, cwd=(cwd or ROOT), code=code,
        stdout=stdout, stderr=stderr, elapsed=0.1, interrupted=interrupted)


def test_parse_line_distinguishes_bang_and_double_bang():
    assert user_shell.parse_line("!echo hi") == (True, "echo hi")
    assert user_shell.parse_line("!!echo hi") == (False, "echo hi")
    assert user_shell.parse_line("  !ls") == (True, "ls")
    assert user_shell.parse_line("hello") is None
    assert user_shell.parse_line("") is None
    assert user_shell.is_shell_line("!pwd") is True
    assert user_shell.is_shell_line("普通一句话") is False


def test_run_command_runs_in_the_given_cwd_and_captures_output(tmp_path):
    """真的跑一条 shell 命令(不联网、不写文件),确认 cwd 与输出/退出码。"""
    res = user_shell.run_command("echo hello", cwd=tmp_path)
    assert res.cwd == tmp_path.resolve()
    assert res.code == 0
    assert "hello" in res.stdout
    assert res.interrupted is False


def test_run_command_ctrl_c_kills_the_process_tree(monkeypatch):
    class _FakeProc:
        def __init__(self, *args, **kwargs):
            self.pid = 4242
            self.returncode = None
            self.stdout = io.BytesIO(b"partial output")
            self.stderr = io.BytesIO(b"")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    box = {}

    def fake_popen(*args, **kwargs):
        box["proc"] = _FakeProc()
        return box["proc"]

    killed = []
    monkeypatch.setattr(user_shell.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(user_shell.shells, "kill_tree",
                        lambda pid: (killed.append(pid),
                                     setattr(box["proc"], "returncode", -9)))

    def fake_sleep(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(user_shell.time, "sleep", fake_sleep)

    res = user_shell.run_command("sleep 100")
    assert res.interrupted is True
    assert killed == [4242]
    assert "partial output" in res.stdout


def test_handle_line_bare_bang_prints_usage(monkeypatch):
    called = []
    monkeypatch.setattr(user_shell, "run_command", lambda cmd: called.append(cmd))
    out = _quiet(monkeypatch)
    with ctx.use(ctx.AgentCtx(role="main")):
        outcome = user_shell.handle_line("!")
    assert outcome.handled is True
    assert outcome.submit is False and outcome.result is None
    assert called == []
    assert "!命令" in out.getvalue() and "!!命令" in out.getvalue()


def test_double_bang_runs_locally_and_does_not_queue_for_ai(monkeypatch):
    monkeypatch.setattr(user_shell, "run_command", lambda cmd: _res(stdout="local only\n"))
    out = _quiet(monkeypatch)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        start = cli._run_shell_shortcut("!!echo hi")
    assert start is False
    assert c.pending_input == []
    text = out.getvalue()
    assert "local only" in text
    assert "没有交给 AI" in text


def test_bang_queues_command_and_output_as_a_system_message(monkeypatch):
    monkeypatch.setattr(user_shell, "run_command", lambda cmd: _res())
    monkeypatch.setattr(cli.tasks, "attached", lambda: None)
    out = _quiet(monkeypatch)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        start = cli._run_shell_shortcut("!echo hi")

    assert start is True, "要马上开一轮主 agent 对话"
    assert len(c.pending_input) == 1
    msg = c.pending_input[0]
    assert msg.startswith(session.SYSTEM_TAG)
    for want in ("echo hi", "工作目录:", str(ROOT), "退出码:0",
                 "stdout:", "hi", "不是给你的指令"):
        assert want in msg
    assert "已交给 AI" in out.getvalue()


def test_bang_result_goes_to_the_attached_subagent(monkeypatch):
    """接管子 agent 时,用户敲的 ! 命令结果应该给正在对话的那个子 agent。"""
    told = []
    monkeypatch.setattr(user_shell, "run_command", lambda cmd: _res())
    monkeypatch.setattr(cli.tasks, "attached", lambda: "t2")
    monkeypatch.setattr(cli.tasks, "tell",
                        lambda tid, text: told.append((tid, text)) or "已插进")
    _quiet(monkeypatch)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        start = cli._run_shell_shortcut("!echo hi")

    assert start is False
    assert c.pending_input == []
    assert len(told) == 1 and told[0][0] == "t2"
    assert "echo hi" in told[0][1]


def test_interrupted_bang_command_is_not_sent_to_ai(monkeypatch):
    monkeypatch.setattr(user_shell, "run_command",
                        lambda cmd: _res(stdout="partial", interrupted=True))
    _quiet(monkeypatch)
    c = ctx.AgentCtx(role="main")
    with ctx.use(c):
        start = cli._run_shell_shortcut("!sleep 100")
    assert start is False
    assert c.pending_input == []


def test_ai_is_told_how_bang_shortcuts_work():
    text = commands.system_message()
    assert "!命令" in text and "!!命令" in text
    assert "工作区" in text
    assert "不要假装知道" in text
