"""`/hostshell` 终端指令:切换模式、目录、网络、审查,以及同步系统提示词。"""
from __future__ import annotations

from dataclasses import replace

import pytest

from agent import commands
from agent import ctx
from agent.core import ROOT
from agent.hostguard import envelope as he
from agent.hostguard.envelope import Envelope


def _run(text: str, messages: list[dict] | None = None, c=None):
    """跑一条 `/hostshell`。**传 c 就沿用同一个上下文** —— 有些用例要连做两步
    (先开 auto 再关网络),信封挂在上下文上,换一个上下文就等于从头开始。"""
    if c is None:
        c = ctx.AgentCtx(role="main")
        c.host_envelope = Envelope(mode="off")
    msgs = messages if messages is not None else [{"role": "system", "content": "# 角色"}]
    with ctx.use(c):
        out = commands.dispatch(text, commands.Context(msgs))
    return out, msgs, c


def test_registered():
    entry = commands.lookup("/hostshell")
    assert entry is not None
    assert entry[0] == "/hostshell"


def test_status_contains_modes():
    out, _, _ = _run("/hostshell")
    assert "off" in out and "manual" in out and "auto" in out and "trusted" in out


def test_default_mode_is_manual_review(monkeypatch):
    """没配 HOST_SHELL_MODE 时默认 manual:能用,但每条非只读命令都要用户确认。"""
    monkeypatch.delenv("HOST_SHELL_MODE", raising=False)
    monkeypatch.delenv("HOST_SHELL_NETWORK", raising=False)
    env = he.from_env()
    assert env.mode == "manual"
    assert env.network is False
    assert Envelope().mode == "manual"
    assert he.prompt_section(env).startswith("# 宿主机命令")


def test_turn_on_auto_and_sync_prompt():
    out, msgs, c = _run("/hostshell auto")
    assert "auto" in out
    assert c.host_envelope.mode == "auto"
    section = [m for m in msgs if str(m.get("content", "")).startswith("# 宿主机命令")]
    assert section, msgs
    assert "auto" in section[-1]["content"]


def test_off_removes_prompt_section():
    _, msgs, _ = _run("/hostshell auto")
    assert any(str(m.get("content", "")).startswith("# 宿主机命令") for m in msgs)
    out, msgs, c = _run("/hostshell off", msgs)
    assert "已关闭" in out
    assert c.host_envelope.mode == "off"
    assert not any(str(m.get("content", "")).startswith("# 宿主机命令") for m in msgs)


def test_dirs_set_and_reset(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    out, _, c = _run(f"/hostshell dirs {d}")
    assert str(d) in out
    assert c.host_envelope.allow_dirs == (ROOT, d.resolve())
    out, _, c = _run("/hostshell dirs reset")
    assert c.host_envelope.allow_dirs == (ROOT,)


def test_dirs_bad_path_changes_nothing():
    out, _, c = _run("/hostshell dirs C:/definitely-not-exists-xyz")
    assert "不存在" in out
    assert c.host_envelope.allow_dirs == (ROOT,)


def test_dirs_add_appends_and_keeps_existing(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    out, _, c = _run(f"/hostshell dirs {a}")
    assert c.host_envelope.allow_dirs == (ROOT, a.resolve())
    out, _, c = _run(f"/hostshell dirs add {b}", c=c)
    assert "追加" in out
    assert c.host_envelope.allow_dirs == (ROOT, a.resolve(), b.resolve())
    # 重复 add 不会产生重复项,也不丢掉已有目录
    out, _, c = _run(f"/hostshell dirs add {a};{b}", c=c)
    assert c.host_envelope.allow_dirs == (ROOT, a.resolve(), b.resolve())


def test_dirs_add_bad_path_changes_nothing(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    _, _, c = _run(f"/hostshell dirs {a}")
    out, _, c = _run("/hostshell dirs add C:/definitely-not-exists-xyz", c=c)
    assert "不存在" in out
    assert c.host_envelope.allow_dirs == (ROOT, a.resolve())


def test_dirs_add_without_path_prints_usage():
    out, _, c = _run("/hostshell dirs add")
    assert "用法" in out
    assert c.host_envelope.allow_dirs == (ROOT,)


def test_model_visible_hint_names_the_dirs_add_subcommand():
    """AI 只拿得到 description + hint(看不到 usage);子命令必须写在 hint 里。"""
    entry = commands.lookup("/hostshell")
    assert entry is not None
    hint = entry[2]
    assert "/hostshell dirs add" in hint
    assert "/hostshell dirs reset" in hint
    sys_msg = commands.system_message()
    assert "/hostshell dirs add" in sys_msg


def test_network_switch():
    out, _, c = _run("/hostshell network on")
    assert "开启" in out
    assert c.host_envelope.network is True
    _, _, c = _run("/hostshell network off")
    assert c.host_envelope.network is False


def test_auto_and_trusted_turn_the_network_on_with_the_mode(monkeypatch):
    """进入 auto/trusted 就是一次完整授权:再单独要求开网络不符合直觉。"""
    monkeypatch.delenv("HOST_SHELL_NETWORK", raising=False)
    _, _, c = _run("/hostshell auto")
    assert c.host_envelope.network is True

    _, _, c = _run("/hostshell trusted")
    assert c.host_envelope.network is True


def test_network_can_still_be_turned_off_after_auto(monkeypatch):
    """「除非显式关闭」:模式打开之后,用户可以再收窄。"""
    monkeypatch.delenv("HOST_SHELL_NETWORK", raising=False)
    _, _, c = _run("/hostshell auto")
    assert c.host_envelope.network is True
    out, _, c = _run("/hostshell network off", c=c)
    assert "关闭" in out
    assert c.host_envelope.mode == "auto"
    assert c.host_envelope.network is False


def test_an_explicit_env_network_off_wins_over_auto(monkeypatch):
    """`.env` 显式写了 0,`/hostshell auto` 不能把它悄悄推翻。"""
    monkeypatch.setenv("HOST_SHELL_NETWORK", "0")
    out, _, c = _run("/hostshell auto")
    assert c.host_envelope.network is False
    assert "保持关闭" in out, "得告诉用户为什么网络没打开"


def test_switching_modes_resets_the_network_per_mode(monkeypatch):
    """网络跟随模式:auto 打开后切到 off/manual,按它们的默认落下。"""
    monkeypatch.delenv("HOST_SHELL_NETWORK", raising=False)
    _, _, c = _run("/hostshell auto")
    assert c.host_envelope.network is True

    _, _, c = _run("/hostshell off", c=c)
    assert c.host_envelope.network is False

    _, _, c = _run("/hostshell auto", c=c)
    assert c.host_envelope.network is True
    _, _, c = _run("/hostshell manual", c=c)
    assert c.host_envelope.network is False


def test_manual_does_not_turn_the_network_on(monkeypatch):
    """manual 每条命令都会弹确认,网络不必额外代开。"""
    monkeypatch.delenv("HOST_SHELL_NETWORK", raising=False)
    _, _, c = _run("/hostshell manual")
    assert c.host_envelope.network is False


def test_env_mode_decides_the_default_network(monkeypatch):
    """`.env`:auto/trusted 默认联网;显式 `HOST_SHELL_NETWORK=0` 才是关。"""
    monkeypatch.setenv("HOST_SHELL_MODE", "auto")
    monkeypatch.delenv("HOST_SHELL_NETWORK", raising=False)
    assert he.from_env().network is True

    monkeypatch.setenv("HOST_SHELL_NETWORK", "0")
    assert he.from_env().network is False

    # 留空 = 没设(取消注释却忘了填值,不能悄悄变成「开」)。
    monkeypatch.setenv("HOST_SHELL_NETWORK", "")
    assert he.from_env().network is True

    monkeypatch.setenv("HOST_SHELL_MODE", "manual")
    monkeypatch.delenv("HOST_SHELL_NETWORK", raising=False)
    assert he.from_env().network is False


def test_review_switch():
    out, _, c = _run("/hostshell review off")
    assert "关闭" in out
    assert c.host_envelope.review is False


def test_log_has_location():
    out, _, _ = _run("/hostshell log 3")
    assert "日志位置" in out or "宿主机命令记录" in out


def test_unknown_subcommand_shows_usage():
    out, _, _ = _run("/hostshell blah")
    assert "不认识" in out


def test_jobs_empty(monkeypatch):
    from agent.hostguard import jobs
    monkeypatch.setattr(jobs, "list_current", lambda *a, **k: [])
    out, _, _ = _run("/hostshell jobs")
    assert "没有后台命令" in out


def test_kill_unknown_job(monkeypatch):
    from agent.hostguard import jobs
    monkeypatch.setattr(jobs, "kill_id", lambda jid: f"没有 {jid} 这个后台命令")
    out, _, _ = _run("/hostshell kill bg9")
    assert "没有 bg9" in out


def test_off_stops_background_jobs(monkeypatch):
    from agent.hostguard import jobs
    monkeypatch.setattr(jobs, "clear_all", lambda: 2)
    out, _, c = _run("/hostshell off")
    assert "已关闭" in out
    assert "已停止 2 个后台命令" in out
    assert c.host_envelope.mode == "off"


def test_session_envelope_is_remembered():
    """切走再切回来,用户给过的 auto 不该悄悄退回 off。"""
    import uuid
    sid = f"s-{uuid.uuid4().hex}"
    he.remember_for_session(sid, Envelope(mode="auto"))
    assert he.for_session(sid).mode == "auto"
    assert he.for_session(f"{sid}-other", Envelope(mode="manual")).mode == "manual"


def test_command_is_visible_to_model():
    text = commands.system_message()
    assert "/hostshell" in text


def test_confirm_prompt_is_printed_once(monkeypatch):
    """确认提示不能每 0.25 秒重打一次,否则会把命令正文顶出屏幕。"""
    from agent import cli

    class FakeConsole:
        def __init__(self):
            self.calls = []

        def print(self, *args, **kwargs):
            self.calls.append((args, kwargs))

    class FakeStdin:
        def isatty(self):
            return True

    fake = FakeConsole()
    monkeypatch.setattr(cli, "console", fake)
    monkeypatch.setattr(cli.sys, "stdin", FakeStdin())
    seq = [cli._IDLE, cli._IDLE, "y\n"]
    monkeypatch.setattr(cli, "_take_line", lambda timeout: seq.pop(0))

    assert cli._confirm_host_shell("标题", "命令正文", timeout=5) is True
    prompts = [a for a, _ in fake.calls if a and a[0] == "确认 > "]
    assert len(prompts) == 1
