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


def test_reviewer_technical_failure_does_not_lock(executed, monkeypatch):
    """审查器返回坏格式是技术故障,不能算「被拒两次」——更不该把只读命令锁死。"""
    monkeypatch.setattr(H.reviewer, "review", lambda *a, **k: ReviewResult(
        "deny", "审查器返回的格式无法解析,按拒绝处理", available=False))
    c = _main("auto")
    with ctx.use(c):
        first = H.host_shell("Remove-Item -Recurse -Force build",
                             "清理构建目录", cwd=str(ROOT))
        second = H.host_shell("Remove-Item -Recurse -Force build",
                              "清理构建目录", cwd=str(ROOT))
    assert "HS-REVIEW-002" in first
    assert "技术故障" in first
    assert "justify" not in first, "技术故障不该诱导 agent 用 justify 重试"
    assert "HS-LOCK-001" not in second
    assert not c.host_denied, "技术故障不该计入被拒次数"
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


# ============================== 后台命令 ==============================

class _FakeJob:
    def __init__(self, jid="bg1", timeout=None):
        self.id = jid
        self.timeout = timeout
        self.cwd = ROOT


def test_background_starts_job(executed, monkeypatch):
    calls = []
    monkeypatch.setattr(H.reviewer, "review", lambda *a, **k: ReviewResult(
        "allow", "用户要求启动开发服务器", "启动开发服务器"))

    def fake_start(spec, command, cwd, purpose, mode, timeout):
        calls.append({"command": command, "cwd": cwd, "purpose": purpose,
                      "mode": mode, "timeout": timeout})
        return _FakeJob(timeout=timeout)

    monkeypatch.setattr(H.jobs, "start", fake_start)
    with ctx.use(_main("auto")):
        out = H.host_shell("python app.py", "用户要求启动开发服务器",
                           cwd=str(ROOT), background=True)
    assert "已启动" in out and "bg1" in out
    assert calls and calls[0]["command"] == "python app.py"
    assert calls[0]["timeout"] is None, "后台默认不限时"
    assert not executed, "后台命令不应该走前台执行器"


def test_manual_background_shows_run_mode(executed, monkeypatch):
    bodies = []

    def confirm(title, body):
        bodies.append(body)
        return True

    monkeypatch.setattr(H.jobs, "start", lambda *a, **k: _FakeJob())
    c = _main("manual")
    c.confirm = confirm
    with ctx.use(c):
        out = H.host_shell("python app.py", "用户要求启动开发服务器",
                           cwd=str(ROOT), background=True)
    assert "后台常驻" in bodies[0]
    assert "已启动" in out
    assert not executed


def test_background_rejects_self_detach(executed, monkeypatch):
    called = []
    monkeypatch.setattr(H.jobs, "start", lambda *a, **k: called.append(1) or _FakeJob())
    with ctx.use(_main("auto")):
        out = H.host_shell("Start-Process notepad", "启动记事本",
                           cwd=str(ROOT), background=True)
    assert "HS-BG-001" in out
    assert not called
    assert not executed


def test_background_review_gets_flag(executed, monkeypatch):
    seen = {}

    def fake_review(command, purpose, cwd, env, info, findings, **kwargs):
        seen.update(kwargs)
        return ReviewResult("allow", "用户要求启动服务", "启动开发服务器")

    monkeypatch.setattr(H.reviewer, "review", fake_review)
    monkeypatch.setattr(H.jobs, "start",
                        lambda *a, **k: _FakeJob())
    with ctx.use(_main("auto")):
        out = H.host_shell("Remove-Item -Recurse -Force build",
                           "用户要求启动开发服务器", cwd=str(ROOT),
                           background=True)
    assert "已启动" in out
    assert seen.get("background") is True, "审查器必须知道这是后台常驻命令"


def test_background_start_failure_is_reported(executed, monkeypatch):
    monkeypatch.setattr(H.reviewer, "review", lambda *a, **k: ReviewResult(
        "allow", "用户要求启动开发服务器", "启动开发服务器"))

    def boom(*a, **k):
        raise RuntimeError("同时运行的后台命令已到上限(8 个)")

    monkeypatch.setattr(H.jobs, "start", boom)
    with ctx.use(_main("auto")):
        out = H.host_shell("python app.py", "用户要求启动开发服务器",
                           cwd=str(ROOT), background=True)
    assert "HS-BG-002" in out
    assert "上限" in out
    assert not executed


def test_host_job_registered_main_only():
    assert registry.TOOL_AGENTS["host_job"] == ("main",)
    assert registry.is_long_running("host_job")


def test_host_job_list_empty(monkeypatch):
    monkeypatch.setattr(H.jobs, "list_current", lambda *a, **k: [])
    with ctx.use(_main("auto")):
        out = H.host_job("list")
    assert "没有后台命令" in out


def test_host_job_unknown_id(monkeypatch):
    monkeypatch.setattr(H.jobs, "get", lambda *a, **k: None)
    with ctx.use(_main("auto")):
        out = H.host_job("log", job_id="bg9")
    assert "没有 bg9" in out


def test_host_job_bad_action():
    with ctx.use(_main("auto")):
        out = H.host_job("dance")
    assert "list / log / kill / wait" in out


def test_host_job_wait_marks_notified(monkeypatch):
    """wait 已经亲手把结果交出去了,下一步不该再自动通报一遍。"""
    job = _FakeJob()
    marked = []
    monkeypatch.setattr(H.jobs, "get", lambda jid: job)
    monkeypatch.setattr(H.jobs, "wait_until", lambda *a, **k: False)
    monkeypatch.setattr(H.jobs, "notice_text", lambda j: "done")
    monkeypatch.setattr(H.jobs, "mark_notified", lambda items: marked.extend(items))
    with ctx.use(_main("auto")):
        out = H.host_job("wait", job_id="bg1")
    assert out == "done"
    assert marked == [job]
