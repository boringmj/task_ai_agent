"""`/hostshell` 终端指令:切换模式、目录、网络、审查,以及同步系统提示词。"""
from __future__ import annotations

from dataclasses import replace

import pytest

from agent import commands
from agent import ctx
from agent.core import ROOT
from agent.hostguard import envelope as he
from agent.hostguard.envelope import Envelope


def _run(text: str, messages: list[dict] | None = None):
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


def test_network_switch():
    out, _, c = _run("/hostshell network on")
    assert "开启" in out
    assert c.host_envelope.network is True
    _, _, c = _run("/hostshell network off")
    assert c.host_envelope.network is False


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
