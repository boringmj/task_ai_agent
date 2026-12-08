"""host_shell 工具的端到端(执行器换掉,不真的跑命令)。

**重点验证的是「拒绝不会卡住」和「审查器只是收紧、不能放宽」**:
- manual 下要等用户确认;没有确认钩子就拒绝。
- auto 下 deny/block 直接返回,不读 stdin。
- 审查器说 allow 也越不过 block;说 deny 就不执行。
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from agent import ctx
from agent.core import ROOT
from agent.hostguard import audit
from agent.hostguard import envelope as he
from agent.hostguard.envelope import Envelope
from agent.hostguard.review import ReviewResult
from agent.tools import host as H
from agent.tools import registry


@pytest.fixture
def executed(monkeypatch):
    calls = []

    def fake_execute(spec, command, cwd, timeout):
        calls.append({"dialect": spec.dialect, "command": command,
                      "cwd": cwd, "timeout": timeout})
        return 0, f"ran:{command}", "", 0.01, False

    monkeypatch.setattr(H, "_execute", fake_execute)
    return calls


def _main(mode="manual", confirm=True, *, network=False, review=True, sub=False,
          dirs=(ROOT,)):
    c = ctx.AgentCtx(role="sub" if sub else "main")
    c.host_envelope = Envelope(
        mode=mode, allow_dirs=tuple(dirs), network=network, review=review)
    c.confirm = (lambda title, body: confirm) if confirm is not None else None
    c.user_turns = ["帮我把这个项目的构建产物清理掉,然后重新构建。"]
    return c


def test_registered_main_only():
    assert registry.TOOL_AGENTS["host_shell"] == ("main",)
    assert registry.is_long_running("host_shell")


def test_off_denies(executed):
    with ctx.use(_main("off")):
        out = H.host_shell("echo hi", "验证命令输出", cwd=str(ROOT))
    assert "当前关闭" in out
    assert not executed


def test_subagent_denied(executed):
    with ctx.use(_main("manual", sub=True)):
        out = H.host_shell("echo hi", "验证命令输出", cwd=str(ROOT))
    assert "只给主 agent" in out
    assert not executed


def test_manual_allowlist_runs_without_prompt(executed):
    asked = []

    def confirm(title, body):
        asked.append(body)
        return False

    c = _main("manual")
    c.confirm = confirm
    with ctx.use(c):
        out = H.host_shell("ls -la", "看一下目录", cwd=str(ROOT))
    assert "ran:ls -la" in out
    assert not asked, "只读白名单不该弹确认"
    assert executed


def test_manual_confirm_false_denies(executed):
    asked = []

    def confirm(title, body):
        asked.append(body)
        return False

    c = _main("manual")
    c.confirm = confirm
    with ctx.use(c):
        out = H.host_shell("Remove-Item -Recurse -Force build",
                           "清理构建目录", cwd=str(ROOT))
    assert "HS-USER-001" in out
    assert asked and "Remove-Item" in asked[0]
    assert not executed


def test_manual_confirm_true_runs(executed):
    c = _main("manual")
    with ctx.use(c):
        out = H.host_shell("Remove-Item -Recurse -Force build",
                           "清理构建目录", cwd=str(ROOT))
    assert "ran:Remove-Item" in out
    assert executed


def test_manual_without_confirm_hook_denies(executed):
    c = _main("manual", confirm=None)
    with ctx.use(c):
        out = H.host_shell("Remove-Item -Recurse -Force build",
                           "清理构建目录", cwd=str(ROOT))
    assert "HS-USER-001" in out
    assert not executed


def test_auto_block_denies_without_waiting(executed):
    with ctx.use(_main("auto")):
        out = H.host_shell("rm -rf *", "清理目录", cwd=str(ROOT))
    assert "HS-DEL-001" in out
    assert not executed


def test_auto_review_deny(executed, monkeypatch):
    monkeypatch.setattr(H.reviewer, "review", lambda *a, **k: ReviewResult(
        "deny", "这条命令和用户请求无关"))
    with ctx.use(_main("auto")):
        out = H.host_shell("Remove-Item -Recurse -Force build",
                           "清理构建目录", cwd=str(ROOT))
    assert "HS-REVIEW-001" in out
    assert "无关" in out
    assert not executed


def test_auto_review_allow(executed, monkeypatch):
    monkeypatch.setattr(H.reviewer, "review", lambda *a, **k: ReviewResult(
        "allow", "用户要求清理构建产物", "清理构建产物"))
    with ctx.use(_main("auto")):
        out = H.host_shell("Remove-Item -Recurse -Force build",
                           "清理构建目录", cwd=str(ROOT))
    assert "ran:Remove-Item" in out
    assert executed


def test_auto_review_off_denies_review_level(executed):
    with ctx.use(_main("auto", review=False)):
        out = H.host_shell("Remove-Item -Recurse -Force build",
                           "清理构建目录", cwd=str(ROOT))
    assert "HS-REVIEW-000" in out
    assert not executed


def test_auto_deny_level_skips_reviewer(executed, monkeypatch):
    called = []
    monkeypatch.setattr(H.reviewer, "review",
                        lambda *a, **k: called.append(1) or ReviewResult("allow", ""))
    with ctx.use(_main("auto")):
        out = H.host_shell("curl http://example.com", "下载", cwd=str(ROOT))
    assert "HS-NET-001" in out
    assert not called, "确定性拒绝不该再问审查器"
    assert not executed


def test_auto_cwd_outside_allowed_denies(executed, tmp_path):
    with ctx.use(_main("auto")):
        out = H.host_shell("echo hi", "查看目录内容", cwd=str(tmp_path))
    assert "HS-PATH-001" in out
    assert not executed


def test_empty_purpose_denies(executed):
    with ctx.use(_main("manual")):
        out = H.host_shell("echo hi", "  ", cwd=str(ROOT))
    assert "HS-EMPTY-002" in out
    assert not executed


def test_same_command_denied_twice_locks(executed, monkeypatch):
    monkeypatch.setattr(H.reviewer, "review", lambda *a, **k: ReviewResult(
        "deny", "不行"))
    c = _main("auto")
    with ctx.use(c):
        first = H.host_shell("Remove-Item -Recurse -Force build",
                             "清理构建目录", cwd=str(ROOT))
        second = H.host_shell("Remove-Item -Recurse -Force build",
                              "清理构建目录", cwd=str(ROOT))
    assert "HS-REVIEW-001" in first
    assert "HS-LOCK-001" in second
    assert not executed


def test_audit_and_history_are_written(executed):
    c = _main("manual")
    with ctx.use(c):
        H.host_shell("ls -la", "看一下目录", cwd=str(ROOT))
    entries = audit.read(5)
    assert entries and entries[-1]["command"] == "ls -la"
    assert entries[-1]["verdict"] == "run"
    assert c.host_history and c.host_history[-1]["command"] == "ls -la"


def test_trusted_still_blocks_catastrophic(executed):
    with ctx.use(_main("trusted")):
        out = H.host_shell("rm -rf *", "清理", cwd=str(ROOT))
    assert "HS-DEL-001" in out
    assert not executed


def test_trusted_runs_unknown(executed):
    with ctx.use(_main("trusted")):
        out = H.host_shell("Remove-Item -Recurse -Force build",
                           "清理构建目录", cwd=str(ROOT))
    assert "ran:Remove-Item" in out
    assert executed


def test_trusted_still_respects_network_envelope(executed):
    with ctx.use(_main("trusted", network=False)):
        out = H.host_shell("curl http://example.com", "下载文档", cwd=str(ROOT))
    assert "HS-NET-001" in out
    assert not executed


def test_raw_user_input_is_recorded_for_reviewer(model):
    """审查器必须拿到**原始**用户输入,不是前置思考改写后的版本。"""
    from agent import loop

    c = ctx.AgentCtx(role="main")
    messages = [{"role": "system", "content": "测试"}]
    model.reply("好的")
    with ctx.use(c):
        loop.run("帮我清理构建产物", messages)
    assert c.user_turns == ["帮我清理构建产物"]


def test_audit_redacts_secret_values():
    from agent.hostguard import audit
    audit.record({
        "command": "curl -H 'Authorization: token sk-abcdefgh12345678' "
                   "--data 'password=hunter2'",
        "purpose": "测试脱敏",
    })
    entry = audit.read(1)[-1]
    assert "sk-abcdefgh12345678" not in entry["command"]
    assert "hunter2" not in entry["command"]
    assert "token" in entry["command"]


def test_trusted_cwd_outside_allowed_denies(executed, tmp_path):
    """trusted 下 cwd 也得在授权目录内 —— 否则 git clone/npm install 会隐式写到外面。"""
    with ctx.use(_main("trusted")):
        out = H.host_shell("git clone https://example.com/x.git",
                           "取一个仓库", cwd=str(tmp_path))
    assert "HS-PATH-001" in out
    assert not executed
